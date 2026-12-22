# Copyright (c) 2026, BrainWise and contributors
# For license information, please see license.txt

"""Integration tests for Mode-of-Payment-driven multi-currency POS payments:
- Payment currency is derived strictly from Mode of Payment -> Account.account_currency (no Currency field)
- Strict same-day Currency Exchange lookup (stale rates rejected)
- Mixed local + foreign Mode of Payment rows with server-side amount recalculation & exchange rate locking
- GL entries for both local-currency and foreign-currency payment accounts + base-currency change
- Return invoices negate custom_amount_in_payment_currency and amount cleanly
"""

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, flt, nowdate

from pos_next.api.invoices import (
    get_invoice,
    get_invoices,
    submit_invoice,
    update_invoice,
)
from pos_next.api.pos_profile import get_daily_pos_exchange_rate, get_payment_methods
from pos_next.tests.invoice_fixtures import build_invoice


def _pick_foreign_currency(exclude: set[str]) -> str:
    candidates = ["USD", "EUR", "SAR", "AED", "GBP"]
    for code in candidates:
        if code not in exclude and frappe.db.exists("Currency", code):
            frappe.db.set_value("Currency", code, "enabled", 1)
            return code
    other = frappe.db.get_value("Currency", {"name": ["not in", list(exclude)]}, "name")
    if not other:
        frappe.throw("No secondary Currency record exists in test database")
    frappe.db.set_value("Currency", other, "enabled", 1)
    return other


def _setup_test_pos_profile(foreign_currency: str):
    """Create an isolated POS Profile with both a local Cash mode and a foreign-currency Cash mode."""
    from pos_next import test_promotions as promo

    company = frappe.defaults.get_global_default("company") or promo._resolve_company()
    company_currency = frappe.get_cached_value("Company", company, "default_currency")
    cash_account = (
        frappe.get_cached_value("Company", company, "default_cash_account")
        or frappe.db.get_value(
            "Account",
            {
                "company": company,
                "account_type": "Cash",
                "account_currency": company_currency,
                "is_group": 0,
                "disabled": 0,
            },
            "name",
        )
        or frappe.db.get_value(
            "Account",
            {"company": company, "account_type": "Cash", "is_group": 0, "disabled": 0},
            "name",
        )
    )
    write_off_account = frappe.get_cached_value(
        "Company", company, "write_off_account"
    ) or frappe.db.get_value(
        "Account",
        {
            "company": company,
            "report_type": "Profit and Loss",
            "is_group": 0,
            "disabled": 0,
        },
        "name",
    )
    cost_center = promo._resolve_cost_center(company)
    warehouse = promo._resolve_warehouse(company)
    price_list = promo._resolve_price_list(company)

    if not frappe.db.exists("Mode of Payment", "Cash"):
        frappe.get_doc(
            {
                "doctype": "Mode of Payment",
                "mode_of_payment": "Cash",
                "type": "Cash",
                "enabled": 1,
            }
        ).insert(ignore_permissions=True)
    mode = frappe.get_doc("Mode of Payment", "Cash")
    company_row = next((r for r in mode.accounts if r.company == company), None)
    if not company_row:
        mode.append("accounts", {"company": company, "default_account": cash_account})
        mode.save(ignore_permissions=True)
    elif not company_row.default_account:
        company_row.default_account = cash_account
        mode.save(ignore_permissions=True)

    # Create a foreign-currency Cash GL Account + Mode of Payment
    cash_parent = frappe.db.get_value(
        "Account",
        {"company": company, "account_type": "Cash", "is_group": 1},
        "name",
    ) or frappe.db.get_value(
        "Account",
        {"company": company, "root_type": "Asset", "is_group": 1},
        "name",
    )
    fx_account_name = frappe.db.get_value(
        "Account",
        {
            "company": company,
            "account_type": "Cash",
            "account_currency": foreign_currency,
            "is_group": 0,
            "disabled": 0,
        },
        "name",
    )
    if not fx_account_name:
        fx_account = frappe.get_doc(
            {
                "doctype": "Account",
                "account_name": f"_PNXT Test Cash {foreign_currency}",
                "parent_account": cash_parent,
                "company": company,
                "account_type": "Cash",
                "account_currency": foreign_currency,
                "is_group": 0,
            }
        ).insert(ignore_permissions=True)
        fx_account_name = fx_account.name

    fx_mop_name = f"_PNXT Cash {foreign_currency}"
    if not frappe.db.exists("Mode of Payment", fx_mop_name):
        frappe.get_doc(
            {
                "doctype": "Mode of Payment",
                "mode_of_payment": fx_mop_name,
                "type": "Cash",
                "enabled": 1,
                "accounts": [{"company": company, "default_account": fx_account_name}],
            }
        ).insert(ignore_permissions=True)

    promo._ensure_customer()
    profile_name = f"_PNXT_MC_POS_PROFILE_{company}"
    if frappe.db.exists("POS Profile", profile_name):
        profile = frappe.get_doc("POS Profile", profile_name)
    else:
        profile = frappe.get_doc(
            {
                "doctype": "POS Profile",
                "__newname": profile_name,
                "name": profile_name,
                "company": company,
                "warehouse": warehouse,
                "selling_price_list": price_list,
                "currency": company_currency,
                "customer": promo.CUSTOMER,
                "write_off_account": write_off_account,
                "write_off_cost_center": cost_center,
                "account_for_change_amount": cash_account,
                "ignore_pricing_rule": 1,
                "disable_rounded_total": 1,
                "disabled": 0,
                "payments": [
                    {"mode_of_payment": "Cash", "default": 1, "allow_in_returns": 1},
                    {
                        "mode_of_payment": fx_mop_name,
                        "default": 0,
                        "allow_in_returns": 1,
                    },
                ],
            }
        ).insert(ignore_permissions=True)

    profile.payments = []
    profile.append(
        "payments", {"mode_of_payment": "Cash", "default": 1, "allow_in_returns": 1}
    )
    profile.append(
        "payments",
        {"mode_of_payment": fx_mop_name, "default": 0, "allow_in_returns": 1},
    )
    profile.account_for_change_amount = cash_account
    profile.disable_rounded_total = 1
    profile.ignore_pricing_rule = 1
    profile.save(ignore_permissions=True)

    settings = frappe.db.get_value("POS Settings", {"pos_profile": profile.name})
    if settings:
        frappe.db.set_value(
            "POS Settings",
            settings,
            {"enable_sales_persons": "Disabled", "allow_return": 1},
        )
    else:
        frappe.get_doc(
            {
                "doctype": "POS Settings",
                "pos_profile": profile.name,
                "enabled": 1,
                "enable_sales_persons": "Disabled",
                "allow_return": 1,
            }
        ).insert(ignore_permissions=True)

    return profile, fx_mop_name, fx_account_name


def _create_test_items(profile) -> list[dict]:
    uom = (
        frappe.db.get_value("UOM", {"enabled": 1}, "name")
        or frappe.db.get_value("UOM", {}, "name")
        or "Nos"
    )
    frappe.db.set_value("UOM", uom, "enabled", 1)
    item_group = (
        frappe.db.get_value("Item Group", {"is_group": 0}, "name") or "All Item Groups"
    )
    code = f"_PNXT_MC_ITEM_{frappe.generate_hash(length=6)}"
    item_doc = frappe.get_doc(
        {
            "doctype": "Item",
            "item_code": code,
            "item_name": code,
            "item_group": item_group,
            "stock_uom": uom,
            "is_stock_item": 0,
            "is_sales_item": 1,
        }
    ).insert(ignore_permissions=True)
    return [
        frappe._dict(name=item_doc.name, item_name=item_doc.item_name, stock_uom=uom)
    ]


def _clear_today_rates(curr_a: str, curr_b: str, target_date: str):
    frappe.db.delete(
        "Currency Exchange",
        {
            "date": target_date,
            "from_currency": ["in", [curr_a, curr_b]],
            "to_currency": ["in", [curr_a, curr_b]],
        },
    )


def _create_exchange_rate(
    from_currency: str,
    to_currency: str,
    rate: float,
    date: str,
    for_selling: int = 1,
    for_buying: int = 1,
):
    return frappe.get_doc(
        {
            "doctype": "Currency Exchange",
            "date": date,
            "from_currency": from_currency,
            "to_currency": to_currency,
            "exchange_rate": rate,
            "for_selling": for_selling,
            "for_buying": for_buying,
        }
    ).insert(ignore_permissions=True)


class TestMultiCurrencyPayments(FrappeTestCase):
    def setUp(self):
        super().setUp()
        from pos_next import test_promotions as promo

        company = (
            frappe.defaults.get_global_default("company") or promo._resolve_company()
        )
        self.company_currency = frappe.get_cached_value(
            "Company", company, "default_currency"
        )
        self.foreign_currency = _pick_foreign_currency({self.company_currency})
        self.profile, self.fx_mop, self.fx_account = _setup_test_pos_profile(
            self.foreign_currency
        )
        self.invoice_currency = self.profile.currency or self.company_currency
        self.items = _create_test_items(self.profile)
        self.today = nowdate()
        _clear_today_rates(self.foreign_currency, self.invoice_currency, self.today)

    def test_payment_methods_expose_inline_currency_and_strict_today_rate(self):
        # Clear any existing records for this currency pair
        frappe.db.delete(
            "Currency Exchange",
            {
                "from_currency": ["in", [self.foreign_currency, self.invoice_currency]],
                "to_currency": ["in", [self.foreign_currency, self.invoice_currency]],
            },
        )

        # 1. With NO Currency Exchange record at all, payment must be blocked
        methods = get_payment_methods(self.profile.name)
        fx_method = next(m for m in methods if m["mode_of_payment"] == self.fx_mop)
        self.assertEqual(fx_method["account_currency"], self.foreign_currency)
        self.assertTrue(fx_method["is_foreign_currency"])
        self.assertFalse(fx_method["has_today_rate"])
        self.assertIsNone(fx_method["exchange_rate"])
        self.assertIsNone(fx_method["rate_date"])

        # Paying with fx_mop without any rate record must be blocked on the server
        cart = build_invoice(self.profile, self.items, lines=1)
        cart["payments"] = [
            {
                "mode_of_payment": self.fx_mop,
                "amount": 11.2,
                "custom_exchange_rate": 11.2,
                "custom_amount_in_payment_currency": 1.0,
            }
        ]
        with self.assertRaises(frappe.ValidationError):
            update_invoice(cart)

        # 2. Add an earlier record (5 days ago): get_payment_methods MUST use it and expose its rate_date
        stale_date = add_days(self.today, -5)
        _create_exchange_rate(
            self.foreign_currency, self.invoice_currency, 11.2, stale_date
        )
        methods_latest = get_payment_methods(self.profile.name)
        fx_latest = next(
            m for m in methods_latest if m["mode_of_payment"] == self.fx_mop
        )
        self.assertTrue(fx_latest["has_today_rate"])
        self.assertAlmostEqual(flt(fx_latest["exchange_rate"]), 11.2, places=4)
        self.assertEqual(fx_latest["rate_date"], str(stale_date))
        self.assertIsNotNone(fx_latest["rate_modified"])

        # 3. Add a newer record for today: it MUST override the older one and update rate_date
        _create_exchange_rate(
            self.foreign_currency, self.invoice_currency, 11.5, self.today
        )
        methods_today = get_payment_methods(self.profile.name)
        fx_today = next(m for m in methods_today if m["mode_of_payment"] == self.fx_mop)
        self.assertTrue(fx_today["has_today_rate"])
        self.assertAlmostEqual(flt(fx_today["exchange_rate"]), 11.5, places=4)
        self.assertEqual(fx_today["rate_date"], str(self.today))

    def test_mixed_local_and_foreign_modes_with_change_and_gl_entries(self):
        _create_exchange_rate(
            self.foreign_currency, self.invoice_currency, 11.5, self.today
        )

        # 115.00 invoice: pay 23.00 in local Cash + 10.00 in fx_mop (@ 11.5 = 115.00) => paid = 138.00, change = 23.00
        cart = build_invoice(self.profile, self.items, lines=1)
        cart["items"][0]["qty"] = 10
        cart["items"][0]["rate"] = 11.5
        cart["items"][0]["price_list_rate"] = 11.5
        cart["payments"] = [
            {
                "mode_of_payment": "Cash",
                "amount": 23.0,
                "custom_exchange_rate": 1.0,
                "custom_amount_in_payment_currency": 23.0,
            },
            {
                "mode_of_payment": self.fx_mop,
                "amount": 999.0,
                "custom_exchange_rate": 999.0,
                "custom_amount_in_payment_currency": 10.0,
            },
        ]

        draft = update_invoice(cart)
        submitted = submit_invoice(
            {"doctype": "Sales Invoice", "name": draft["name"]}, {}
        )

        doc = get_invoice(submitted["name"])
        self.assertEqual(doc["docstatus"], 1)
        self.assertAlmostEqual(flt(doc["grand_total"]), 115.0, places=2)
        self.assertAlmostEqual(flt(doc["paid_amount"]), 138.0, places=2)
        self.assertAlmostEqual(flt(doc["change_amount"]), 23.0, places=2)
        self.assertAlmostEqual(flt(doc["outstanding_amount"]), 0.0, places=2)

        fx_row = next(p for p in doc["payments"] if p["mode_of_payment"] == self.fx_mop)
        self.assertEqual(fx_row["account_currency"], self.foreign_currency)
        self.assertAlmostEqual(flt(fx_row["custom_exchange_rate"]), 11.5, places=4)
        self.assertAlmostEqual(
            flt(fx_row["custom_amount_in_payment_currency"]), 10.0, places=2
        )
        self.assertAlmostEqual(flt(fx_row["amount"]), 115.0, places=2)

        gles = frappe.get_all(
            "GL Entry",
            filters={
                "voucher_type": "Sales Invoice",
                "voucher_no": doc["name"],
                "is_cancelled": 0,
            },
            fields=[
                "account",
                "debit",
                "credit",
                "account_currency",
                "debit_in_account_currency",
            ],
        )
        self.assertAlmostEqual(
            sum(flt(g.debit) for g in gles),
            sum(flt(g.credit) for g in gles),
            places=2,
        )
        fx_gle = next(g for g in gles if g.account == self.fx_account)
        self.assertEqual(fx_gle.account_currency, self.foreign_currency)
        self.assertAlmostEqual(flt(fx_gle.debit), 115.0, places=2)
        self.assertAlmostEqual(flt(fx_gle.debit_in_account_currency), 10.0, places=2)

        history = get_invoices(self.profile.name, search=doc["name"], limit=5)
        hist_inv = next(inv for inv in history if inv["name"] == doc["name"])
        hist_fx = next(
            p for p in hist_inv["payments"] if p["mode_of_payment"] == self.fx_mop
        )
        self.assertEqual(hist_fx["account_currency"], self.foreign_currency)
        self.assertAlmostEqual(flt(hist_fx["custom_exchange_rate"]), 11.5, places=4)

    def test_pure_foreign_mode_overpayment_returns_change_from_local_cash_account(self):
        _create_exchange_rate(
            self.foreign_currency, self.invoice_currency, 11.5, self.today
        )

        # 100.00 LYD invoice paid purely with 10.00 USD (@ 11.5 = 115.00 LYD)
        # Sales Invoice header MUST be recorded in USD with conversion_rate = 11.5
        cart = build_invoice(self.profile, self.items, lines=1)
        cart["items"][0]["qty"] = 10
        cart["items"][0]["rate"] = 10.0
        cart["items"][0]["price_list_rate"] = 10.0
        cart["payments"] = [
            {
                "mode_of_payment": self.fx_mop,
                "amount": 115.0,
                "custom_exchange_rate": 11.5,
                "custom_amount_in_payment_currency": 10.0,
            }
        ]

        draft = update_invoice(cart)
        submitted = submit_invoice(
            {"doctype": "Sales Invoice", "name": draft["name"]}, {}
        )
        inv_doc = frappe.get_doc("Sales Invoice", submitted["name"])

        self.assertEqual(inv_doc.currency, self.foreign_currency)
        self.assertAlmostEqual(flt(inv_doc.conversion_rate), 11.5, places=4)
        self.assertAlmostEqual(flt(inv_doc.base_grand_total), 100.0, places=0)
        self.assertAlmostEqual(flt(inv_doc.paid_amount), 10.0, places=2)
        self.assertAlmostEqual(flt(inv_doc.base_paid_amount), 115.0, places=2)
        self.assertAlmostEqual(flt(inv_doc.payments[0].amount), 10.0, places=2)
        self.assertAlmostEqual(
            flt(inv_doc.payments[0].custom_exchange_rate), 11.5, places=4
        )
        self.assertGreater(flt(inv_doc.base_change_amount), 14.9)

        gles = frappe.get_all(
            "GL Entry",
            filters={
                "voucher_type": "Sales Invoice",
                "voucher_no": inv_doc.name,
                "is_cancelled": 0,
            },
            fields=[
                "account",
                "debit",
                "credit",
                "account_currency",
                "debit_in_account_currency",
            ],
        )
        self.assertAlmostEqual(
            sum(flt(g.debit) for g in gles),
            sum(flt(g.credit) for g in gles),
            places=2,
        )
        fx_gle = next(g for g in gles if g.account == self.fx_account)
        self.assertEqual(fx_gle.account_currency, self.foreign_currency)
        self.assertAlmostEqual(flt(fx_gle.debit_in_account_currency), 10.0, places=2)
        self.assertAlmostEqual(flt(fx_gle.debit), 115.0, places=2)

    def test_return_invoice_negates_foreign_mode_amounts(self):
        _create_exchange_rate(
            self.foreign_currency, self.invoice_currency, 11.5, self.today
        )

        cart = build_invoice(self.profile, self.items, lines=1)
        cart["items"][0]["qty"] = 10
        cart["items"][0]["rate"] = 11.5
        cart["items"][0]["price_list_rate"] = 11.5
        cart["payments"] = [
            {
                "mode_of_payment": self.fx_mop,
                "amount": 115.0,
                "custom_exchange_rate": 11.5,
                "custom_amount_in_payment_currency": 10.0,
            }
        ]
        draft = update_invoice(cart)
        orig = submit_invoice({"doctype": "Sales Invoice", "name": draft["name"]}, {})
        orig_doc = frappe.get_doc("Sales Invoice", orig["name"])
        self.assertEqual(orig_doc.currency, self.foreign_currency)
        self.assertAlmostEqual(flt(orig_doc.grand_total), 10.0, places=2)

        # Return 2 units in the original invoice's currency (2.00 USD)
        return_cart = build_invoice(self.profile, self.items, lines=1)
        return_cart["is_return"] = 1
        return_cart["return_against"] = orig["name"]
        return_cart["currency"] = orig_doc.currency
        return_cart["conversion_rate"] = orig_doc.conversion_rate
        return_cart["price_list_currency"] = orig_doc.price_list_currency
        return_cart["plc_conversion_rate"] = orig_doc.plc_conversion_rate
        return_cart["items"][0]["qty"] = -2
        return_cart["items"][0]["rate"] = 1.0
        return_cart["items"][0]["price_list_rate"] = 1.0
        return_cart["payments"] = [
            {
                "mode_of_payment": self.fx_mop,
                "amount": 2.0,
                "custom_exchange_rate": 11.5,
                "custom_amount_in_payment_currency": 2.0,
            }
        ]
        ret_res = submit_invoice(return_cart, {})
        ret_doc = frappe.get_doc("Sales Invoice", ret_res["name"])

        self.assertEqual(ret_doc.docstatus, 1)
        self.assertEqual(ret_doc.currency, self.foreign_currency)
        self.assertAlmostEqual(
            flt(ret_doc.payments[0].custom_exchange_rate), 11.5, places=4
        )
        self.assertAlmostEqual(
            flt(ret_doc.payments[0].custom_amount_in_payment_currency), -2.0, places=2
        )
        self.assertAlmostEqual(flt(ret_doc.payments[0].amount), -2.0, places=2)
