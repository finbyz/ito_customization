"""The draft Sales Order and draft Sales Invoice of a scanned Study Material Order.

Both stay drafts, because the copies come from a scan: a person compares them with the form and submits the
Sales Order, then Accounts submits the invoice. Items and prices come from the book tables of School Subject
and the company from the settings of the Book Order page, as on the school portal.
"""

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, nowdate, strip_html

from ito_customization.ito_customization.book_order_delivery_charge import apply_delivery_charge, get_delivery_charge_rate
from ito_customization.ito_customization.portal_billing import billing_access

ROUND_2 = "Round 2"
PAYMENT_KEYS = {"DD": "dd", "NEFT/RTGS/Transfer": "neft", "Cash Deposit": "cash", "QR Code/UPI": "upi"}


def draft_billing(order) -> list[str]:
	"""Make or refresh both drafts and set them on the order, which the caller saves. Returns what a person
	has to know. A problem with the billing never loses the books that were read."""
	before = order.sales_order, order.sales_invoice
	frappe.db.savepoint("draft_billing")
	try:
		return _draft_billing(order)
	except Exception as exc:
		frappe.db.rollback(save_point="draft_billing")
		frappe.log_error(frappe.get_traceback(), "Book Order Billing")
		frappe.clear_last_message()
		order.sales_order, order.sales_invoice = before
		return [_("The draft Sales Order was not made: {0}").format(strip_html(str(exc)))]


def _draft_billing(order) -> list[str]:
	items, notes = order_items(order)
	status = frappe.db.get_value("Sales Order", order.sales_order, "docstatus") if order.sales_order else None
	if status == 1:
		return [_("Sales Order {0} is already submitted and was not changed").format(order.sales_order)]
	if status is None or status == 2:
		order.sales_order = order.sales_invoice = None
	if not items:
		return notes

	company = order.sales_order and frappe.db.get_value("Sales Order", order.sales_order, "company") or book_company()
	if not order.sales_order and (other := other_sales_order(order, company)):
		return [*notes, _("The school already has the book Sales Order {0}, so no second one was made. Check if it is the same order").format(other)]

	with billing_access(order.customer, company, [item["item_code"] for item in items]):
		sales_order = save_sales_order(order, company, items)
		order.sales_order = sales_order.name
		order.sales_invoice = save_sales_invoice(order, sales_order).name
	return notes


def order_items(order) -> tuple[list[dict], list[str]]:
	"""(lines to bill, notes on the books that have no item or no price in ERP)."""
	from ito_customization.ito_customization.doctype.study_material_order.study_material_order import BOOK_FIELDS

	books = {}
	subjects = list({row.subject for row in order.select_books if row.subject})
	for row in frappe.get_all(
		"School Subject CT",
		filters={"parenttype": "School Subject", "parent": ["in", subjects], "parentfield": ["in", list(BOOK_FIELDS)]},
		fields=["parent", "parentfield", "class", "item", "item_price"],
		order_by="idx desc",  # the first row of a class counts, as on the book order page
	) if subjects else []:
		books[(row.parent, row.parentfield, str(row["class"]))] = (row.item, flt(row.item_price))

	copies, missing = {}, []
	for row in order.select_books:
		for field, label in BOOK_FIELDS.items():
			if not cint(row.get(field)):
				continue
			item, price = books.get((row.subject, field, str(row.class_grade)), (None, 0))
			if item and price:
				copies[(item, price)] = copies.get((item, price), 0) + cint(row.get(field))
			else:
				missing.append(_("{0} {1}, class {2}").format(row.subject, _(label), row.class_grade))
	notes = [_("Not on the Sales Order, no item or price in School Subject: {0}").format("; ".join(missing))] if missing else []
	return [{"item_code": item, "rate": price, "qty": qty} for (item, price), qty in copies.items()], notes


def book_company() -> str:
	from ito_customization.ito_customization.bulk_registration_import import _fallback_account
	from ito_customization.ito_customization.doc_events.web_page import littile_champ_book_order_api as portal

	try:
		return portal._lc_get_razorpay_settings().company
	except Exception:
		frappe.clear_last_message()
		context = frappe._dict(receive_accounts={}, billing_fallback=[])
		return _fallback_account(context, "custom_ito_import_book_account", _("Book Order Receiving Account"))


def other_sales_order(order, company: str) -> str | None:
	return frappe.db.get_value("Sales Order", {
		"customer": order.customer, "company": company, "docstatus": ["<", 2],
		"custom_round": ROUND_2 if order.round == ROUND_2 else ["!=", ROUND_2],
		"custom_round_2_student": ["is", "not set"],
	}, "name", order_by="creation desc")


def save_sales_order(order, company: str, items: list[dict]):
	from ito_customization.ito_customization.doc_events.web_page.littile_champ_book_order_api import _get_delivery_warehouse

	delivery, warehouse = add_days(nowdate(), 7), _get_delivery_warehouse(company)
	doc = frappe.get_doc("Sales Order", order.sales_order) if order.sales_order else frappe.new_doc("Sales Order")
	doc.update({
		"customer": order.customer, "company": company, "transaction_date": nowdate(), "delivery_date": delivery,
		"currency": frappe.db.get_value("Customer", order.customer, "default_currency") or "INR",
		"custom_round": ROUND_2 if order.round == ROUND_2 else "Round 1", "items": [],
	})
	for item in items:
		doc.append("items", {
			**item, "uom": frappe.db.get_value("Item", item["item_code"], "stock_uom"), "warehouse": warehouse, "delivery_date": delivery,
		})
	apply_delivery_charge(doc, get_delivery_charge_rate(order.customer, company), clear_existing_taxes=True)
	return doc.save(ignore_permissions=True)


def save_sales_invoice(order, sales_order):
	from ito_customization.ito_customization.doc_events.web_page.littile_champ_book_order_api import _set_lc_invoice_payment_details

	draft = order.sales_invoice and frappe.db.get_value("Sales Invoice", order.sales_invoice, "docstatus") == 0
	doc = frappe.get_doc("Sales Invoice", order.sales_invoice) if draft else frappe.new_doc("Sales Invoice")
	doc.update({
		"customer": order.customer, "company": sales_order.company, "currency": sales_order.currency, "due_date": nowdate(),
		"remarks": _("Study Material Order {0}").format(order.name), "items": [],
	})
	if doc.meta.has_field("custom_round"):
		doc.custom_round = sales_order.custom_round
	for item in sales_order.items:
		doc.append("items", {
			"item_code": item.item_code, "qty": item.qty, "rate": item.rate, "uom": item.uom, "warehouse": item.warehouse,
			"sales_order": sales_order.name, "so_detail": item.name,
		})
	apply_delivery_charge(doc, get_delivery_charge_rate(order.customer, sales_order.company), clear_existing_taxes=True)
	reference = order.payment_reference
	_set_lc_invoice_payment_details(doc, PAYMENT_KEYS.get(order.payment_mode), {
		"bank_name": order.paid_to_bank if order.payment_mode == "Cash Deposit" else order.payment_bank,
		"dd_no": reference, "utr_no": reference, "transaction_id": reference, "upi_ref": reference,
		"date": order.payment_date, "amount": order.payment_amount,
	})
	return doc.save(ignore_permissions=True)
