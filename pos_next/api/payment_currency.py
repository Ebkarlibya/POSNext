"""Currency details for POS payment methods."""

import frappe
from frappe import _


@frappe.whitelist()
def get_mode_of_payment_exchange_rate(mode_of_payment, company, posting_date=None):
	"""Return the payment account currency and its rate to the company currency."""
	if not mode_of_payment:
		frappe.throw(_("Mode of Payment is required"))
	if not company:
		frappe.throw(_("Company is required"))

	# Import locally to avoid coupling the invoice module's import path to this API.
	from pos_next.api.invoices import get_payment_account

	account = get_payment_account(mode_of_payment, company).get("account")
	if not account:
		frappe.throw(_("No payment account found for Mode of Payment {0}").format(mode_of_payment))

	from erpnext.accounts.utils import get_account_currency
	from erpnext.setup.utils import get_exchange_rate

	payment_currency = get_account_currency(account)
	company_currency = frappe.get_cached_value("Company", company, "default_currency")
	if not payment_currency or not company_currency:
		frappe.throw(_("Unable to determine payment or company currency"))

	posting_date = posting_date or frappe.utils.nowdate()
	exchange_rate = (
		1
		if payment_currency == company_currency
		else get_exchange_rate(payment_currency, company_currency, posting_date)
	)
	if not exchange_rate:
		frappe.throw(
			_("Exchange rate not found for {0} to {1} on {2}").format(
				payment_currency, company_currency, posting_date
			)
		)

	return {
		"account": account,
		"payment_currency": payment_currency,
		"company_currency": company_currency,
		"exchange_rate": exchange_rate,
	}
