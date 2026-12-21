# Copyright (c) 2025, BrainWise and contributors
# For license information, please see license.txt

"""
Sales Invoice Override
Handles wallet payments that require party information for Receivable accounts.

"""

import frappe
from frappe import _
from erpnext.accounts.doctype.sales_invoice.sales_invoice import SalesInvoice
from erpnext.accounts.utils import get_account_currency
from frappe import _
from frappe.utils import cint, flt


def _get_post_change_gl_entries_setting():
	"""
	Get post_change_gl_entries setting compatible with ERPNext v15 and v16.

	- ERPNext v15: Field is in 'Accounts Settings'
	- ERPNext v16: Field moved to ERPNext's 'POS Settings' (singleton)

	Since pos_next has its own 'POS Settings' doctype (non-singleton) that overrides
	ERPNext's, we read directly from the Singles table for v16 compatibility.

	Returns:
		int: 1 if post_change_gl_entries is enabled, 0 otherwise (default: 0)
	"""
	# Check if field exists in Accounts Settings schema (v15)
	meta = frappe.get_meta("Accounts Settings")
	if meta.has_field("post_change_gl_entries"):
		value = frappe.db.get_single_value("Accounts Settings", "post_change_gl_entries")
		return cint(value) if value is not None else 0

	# For v16, read directly from Singles table using Query Builder to avoid ORM issues
	# ERPNext's POS Settings is a singleton, data stored in Singles table
	Singles = frappe.qb.DocType("Singles")
	result = (
		frappe.qb.from_(Singles)
		.select(Singles.value)
		.where(Singles.doctype == "POS Settings")
		.where(Singles.field == "post_change_gl_entries")
		.limit(1)
		.run()
	)
	return cint(result[0][0]) if result else 0


def _resolve_pos_customer(invoice_doc):
	"""Return a valid Customer name for POS invoices, or None.

	Falls back to the POS Profile default customer only when the invoice
	customer was blank. A non-empty customer that does not exist must fail
	loudly so revenue is not silently reattributed to the walk-in party.
	"""
	customer = (invoice_doc.get("customer") or "").strip()
	if customer:
		if frappe.db.exists("Customer", customer):
			return customer
		frappe.throw(
			_("Customer {0} does not exist. Please select a valid customer.").format(frappe.bold(customer)),
			title=_("Invalid Customer"),
		)

	pos_profile = invoice_doc.get("pos_profile")
	if pos_profile:
		default_customer = frappe.db.get_value("POS Profile", pos_profile, "customer")
		if default_customer and frappe.db.exists("Customer", default_customer):
			return default_customer

	return None


class CustomSalesInvoice(SalesInvoice):
	"""
	Custom Sales Invoice class that handles wallet payments correctly.

	When a wallet payment is made using a Receivable account, ERPNext requires
	party information in the GL entry. This override adds party_type and party
	for wallet payment methods marked with is_wallet_payment.
	"""

	def validate_account_currency(self, account, account_currency=None):
		"""Allow foreign currency only on accounts used by this POS invoice's tenders.

		ERPNext normally limits a Sales Invoice's GL accounts to company or invoice
		currency. POS tenders can be held in a foreign-currency cash/bank account;
		make_gl_entries() supplies the account-currency amount for those rows.
		"""
		valid_currencies = {self.company_currency}
		if self.get("currency"):
			valid_currencies.add(self.currency)

		if account_currency in valid_currencies:
			return super().validate_account_currency(account, account_currency)

		if cint(self.get("is_pos")):
			payment_accounts = {
				payment.get("account")
				for payment in (self.get("payments") or [])
				if payment.get("account")
			}
			if account in payment_accounts:
				account_details = frappe.db.get_value(
					"Account", account, ["account_currency", "company", "disabled", "is_group"], as_dict=True
				)
				if (
					account_details
					and account_details.account_currency == account_currency
					and account_details.company == self.company
					and not cint(account_details.disabled)
					and not cint(account_details.is_group)
				):
					return

		return super().validate_account_currency(account, account_currency)

	def set_paid_amount(self):
		"""Calculate POS paid totals using each foreign tender account's currency."""
		if not cint(self.get("is_pos")):
			return super().set_paid_amount()

		from erpnext.setup.utils import get_exchange_rate

		paid_amount = 0
		base_paid_amount = 0
		conversion_rate = flt(self.conversion_rate) or 1
		posting_date = self.get("posting_date") or frappe.utils.nowdate()

		for payment in self.get("payments") or []:
			amount = flt(payment.amount)
			account_currency = get_account_currency(payment.account) if payment.account else self.company_currency

			if account_currency not in (self.company_currency, self.currency):
				rate = get_exchange_rate(account_currency, self.company_currency, posting_date)
				if not rate:
					frappe.throw(
						_("Exchange rate not found for {0} to {1} on {2}").format(
							account_currency, self.company_currency, posting_date
						)
					)
				base_amount = flt(amount * rate, self.precision("base_paid_amount"))
				payment.base_amount = base_amount
				paid_amount += base_amount / conversion_rate
				base_paid_amount += base_amount
			else:
				payment.base_amount = flt(amount * conversion_rate, self.precision("base_paid_amount"))
				paid_amount += amount
				base_paid_amount += payment.base_amount

		self.paid_amount = flt(paid_amount, self.precision("paid_amount"))
		self.base_paid_amount = flt(base_paid_amount, self.precision("base_paid_amount"))

	def before_save(self):
		"""Recalculate tender totals after ERPNext resolves payment accounts."""
		super().before_save()
		if cint(self.get("is_pos")):
			self.set_paid_amount()

	def before_submit(self):
		"""Persist currency-correct paid totals before ERPNext writes the invoice."""
		super().before_submit()
		if not cint(self.get("is_pos")):
			return

		self.set_paid_amount()
		self.change_amount = max(0, flt(self.paid_amount) - flt(self.grand_total))
		self.outstanding_amount = max(
			0,
			flt(self.grand_total) - flt(self.paid_amount) - flt(self.write_off_amount),
		)

	def make_pos_gl_entries(self, gl_entries):
		"""
		Override to add party information for wallet / receivable payment accounts.

		The standard ERPNext implementation doesn't set party_type/party for
		payment mode accounts, which causes validation errors for Receivable
		accounts (like wallet accounts).
		"""
		if cint(self.is_pos):
			skip_change_gl_entries = not _get_post_change_gl_entries_setting()

			for payment_mode in self.payments:
				if skip_change_gl_entries and payment_mode.account == self.account_for_change_amount:
					change_base_amount = flt(self.change_amount * (self.conversion_rate or 1))
					payment_account_currency = get_account_currency(payment_mode.account)
					if payment_account_currency != self.company_currency:
						from erpnext.setup.utils import get_exchange_rate

						payment_rate = get_exchange_rate(
							payment_account_currency,
							self.company_currency,
							self.posting_date,
						)
						if not payment_rate:
							frappe.throw(
								_("Exchange rate not found for {0} to {1} on {2}").format(
									payment_account_currency, self.company_currency, self.posting_date
								)
							)
						payment_mode.amount -= flt(
							change_base_amount / payment_rate,
							self.precision("amount", payment_mode),
						)
					else:
						payment_mode.amount -= flt(
							self.change_amount,
							self.precision("amount", payment_mode),
						)
					payment_mode.base_amount -= change_base_amount

				against_voucher = self.name
				if self.is_return and self.return_against and not self.update_outstanding_for_self:
					against_voucher = self.return_against

				# Gate and post on base_amount (company currency) only — never fall
				# back to amount (transaction currency) for credit/debit GL fields.
				if not flt(payment_mode.base_amount):
					continue

				# Credit customer receivable (payment received against the invoice)
				gl_entries.append(
					self.get_gl_dict(
						{
							"account": self.debit_to,
							"party_type": "Customer",
							"party": self.customer,
							"against": payment_mode.account,
							"credit": payment_mode.base_amount,
							"credit_in_account_currency": payment_mode.base_amount
							if self.party_account_currency == self.company_currency
							else payment_mode.amount,
							"credit_in_transaction_currency": payment_mode.amount,
							"against_voucher": against_voucher,
							"against_voucher_type": self.doctype,
							"cost_center": self.cost_center,
						},
						self.party_account_currency,
						item=self,
					)
					gl_entries.append(
						self.get_gl_dict(
							{
								"account": payment_mode.account,
								"party_type": party_type,
								"party": party,
								"against": self.customer,
								"debit": payment_mode.base_amount,
								"debit_in_account_currency": payment_mode.base_amount
								if payment_mode_account_currency == self.company_currency
								else payment_mode.amount,
								"cost_center": self.cost_center,
							},
							payment_mode_account_currency,
							item=self,
						)
					)
				)

			if not skip_change_gl_entries:
				if hasattr(self, "get_gle_for_change_amount"):
					gl_entries.extend(self.get_gle_for_change_amount())
				else:
					self.make_gle_for_change_amount(gl_entries)

	def _validate_pos_payment_accounts(self):
		"""Payment modes must not post to the same account as debit_to."""
		if not self.payments or not self.debit_to:
			return

		for payment in self.payments:
			if not payment.account or not flt(payment.amount):
				continue
			if payment.account == self.debit_to:
				frappe.throw(
					_(
						"Mode of Payment {0} uses account {1}, which is the same as the invoice receivable account. "
						"Please set a Cash or Bank account on the Mode of Payment."
					).format(payment.mode_of_payment, self.debit_to),
					title=_("Invalid Payment Account"),
				)

	def validate_pos_paid_amount(self):
		"""
		Allow POS sales to submit without a payment row in two cases:

		1. Pure customer-credit redemption — POSNext redeems existing customer
		   credit after submit through Journal Entries / Payment Entry allocation,
		   so there is no real Mode of Payment row to send.
		2. "Pay on Account" credit sales — the cashier intentionally puts the full
		   amount on the customer's account, leaving the invoice outstanding.

		Both are only honoured when submit_invoice has explicitly marked the
		document via the corresponding flag (set after verifying the POS Settings
		permit the operation), so a tampered client can't bypass the check.
		"""
		if getattr(self.flags, "pos_next_redeemed_customer_credit", 0) or getattr(
			self.flags, "pos_next_credit_sale", 0
		):
			if len(self.payments) == 0 and cint(self.is_pos) and flt(self.grand_total) > 0:
				return

		# ERPNext assigns the Mode of Payment account in before_save, after its
		# initial paid-total calculation. Recalculate here with the resolved account
		# immediately before POS validation and GL entry creation.
		if cint(self.is_pos):
			self.set_paid_amount()
			if self.paid_amount > self.grand_total:
				self.change_amount = flt(
					self.paid_amount - self.grand_total,
					self.precision("change_amount"),
				)
				if self.meta.has_field("base_change_amount"):
					self.base_change_amount = flt(
						self.change_amount * (self.conversion_rate or 1),
						self.precision("base_change_amount"),
					)
			self.outstanding_amount = max(
				0,
				flt(self.grand_total)
				- flt(self.paid_amount)
				- flt(self.write_off_amount),
			)
			if self.meta.has_field("base_outstanding_amount"):
				self.base_outstanding_amount = max(
					0,
					flt(self.base_grand_total)
					- flt(self.base_paid_amount)
					- flt(self.base_write_off_amount),
				)

		super().validate_pos_paid_amount()

	def get_party_and_party_type_for_pos_gl_entry(self, mode_of_payment, account):
		"""
		Get party type and party for POS payment GL entries.

		ERPNext requires party on GL entries against Receivable/Payable accounts.
		Wallet modes and any payment mode linked to a Receivable account need the
		invoice customer as party.
		"""
		party_type, party = "", ""

		if not account or not self.customer:
			return party_type, party

		is_wallet_mode_of_payment = frappe.db.get_value(
			"Mode of Payment", mode_of_payment, "is_wallet_payment"
		)
		account_type = frappe.get_cached_value("Account", account, "account_type")

		if is_wallet_mode_of_payment or account_type == "Receivable":
			party_type, party = "Customer", self.customer

		return party_type, party

	def make_loyalty_point_entry(self):
		"""Skip ERPNext loyalty ledger when this invoice has no program.

		Return invoices copy-map with no_copy on loyalty_program, then fetch the
		customer's current program. ERPNext then recalculates points on the
		original invoice. If that original has loyalty_program=None,
		get_loyalty_program_details_with_points does get_doc("Loyalty Program", None).
		"""
		if not self.loyalty_program:
			return
		return super().make_loyalty_point_entry()

	def set_loyalty_program_tier(self):
		if not self.loyalty_program:
			return
		return super().set_loyalty_program_tier()

	def update_packing_list(self):
		super().update_packing_list()
		self._set_use_serial_batch_fields_on_packed_items()

	def _set_use_serial_batch_fields_on_packed_items(self):
		"""
		Force packed_items for batch/serial-tracked Items to use legacy fields path.

		ERPNext's auto-SBB creation during SLE.on_submit fails to link the bundle
		because SBB.voucher_detail_no gets remapped to the parent SI Item row name
		(set_serial_and_batch_values) while validation expects either a matching SLE
		or a Packed Item with that name. Routing through use_serial_batch_fields=1
		bypasses the broken auto-creation for the row.
		"""
		if not self.get("packed_items"):
			return
		for pi in self.get("packed_items"):
			if pi.get("serial_and_batch_bundle"):
				continue
			tracking = frappe.get_cached_value(
				"Item",
				pi.item_code,
				["has_batch_no", "has_serial_no"],
				as_dict=True,
			)
			if not tracking:
				continue
			if tracking.has_batch_no or tracking.has_serial_no:
				pi.use_serial_batch_fields = 1
