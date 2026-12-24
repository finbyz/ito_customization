"""Round 2 on the public Student Portal link: one student registers, orders books and prints the ticket.

The link's token gives the school and the roll number gives the student, both checked on every call. A guest
can only take what round_two.py says the student qualified for, and always pays online. A subject the school
already registered is shown but not sold again.

What a student takes is a Round 2 Registration of its own, with `student_result` set. It counts from the
moment the payment is recorded (Round2Registration.set_student_status), even when the browser was closed.
"""

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import add_days, cint, flt, nowdate

from ito_customization.ito_customization import round_two
from ito_customization.ito_customization.academic_year import year_key
from ito_customization.ito_customization.book_order_delivery_charge import (
	apply_delivery_charge,
	get_delivery_charge_rate,
)
from ito_customization.ito_customization.doctype.student_portal.student_portal import (
	IgnorePermissionsContext,
	_resolve_customer_via_token,
)
from ito_customization.ito_customization.portal_billing import billing_access

BOOK_PAGE = "Book Order"
MAX_BOOK_QTY = 50
# Whole schools share one internet address, so the limits are per minute and generous.
LOOKUPS_PER_MINUTE = 60
PAYMENTS_PER_MINUTE = 30


# --------------------------------------------------------------------------------------------------
# Who is asking
# --------------------------------------------------------------------------------------------------


def get_link_school(token, school_code=None):
	"""The school of a link. The Round 1 deadline that expires the link does not close Round 2."""
	customer, error = _resolve_customer_via_token(token=token or "", school_code=school_code, check_expiry=False)
	if error or not token:
		frappe.throw((error or {}).get("message") or _("This link is not valid."), frappe.PermissionError)
	return round_two.get_school(customer)


def get_student(token, roll_no):
	"""(school, student) for the roll number on this school's link.

	The student has `qualified`, the Round 2 subjects, and `not_offered`, the subjects the student also
	qualified in that are not in Round 2 Settings."""
	school = get_link_school(token)
	round_two.require_window(school, "open", "review", "closed")
	roll_no = str(roll_no or "").strip().upper()
	if not roll_no:
		frappe.throw(_("Enter the student's roll number."))
	results = frappe.get_all(
		"Result",
		filters={"school": school.name, "roll_no": roll_no},
		fields=["name", "student_name", "class"],
	)
	if results:
		student = next(
			(s for s in round_two.get_qualified_students(school) if s["roll_no"].strip() == roll_no), None
		) or {
			"result": results[0].name,
			"roll_no": roll_no,
			"student_name": results[0].student_name or "",
			"class": str(results[0].get("class") or ""),
			"qualified": {},
		}
		student = frappe._dict(student, not_offered=get_subjects_not_offered(school, student["result"]))
		if student.qualified or student.not_offered:
			return school, student
		frappe.throw(_("This student did not qualify for Round 2."))
	frappe.throw(_("No Round 1 result was found for roll number {0} in this school.").format(frappe.utils.escape_html(roll_no)))


def get_subjects_not_offered(school, result):
	"""[{name, score}] the student qualified in, that Round 2 Settings does not list."""
	offered = {subject["abbr"] for subject in round_two.get_subjects(little_champ=school.is_lc)}
	names = round_two.get_subject_names(little_champ=school.is_lc)
	qualified = round_two.get_qualified_subjects(school.name, year_key(school.academic_year), names)
	name_of = {code: name for name, code in names.items()}
	return [
		{"name": name_of[code], "score": score}
		for code, score in qualified.get(result, {}).items()
		if code not in offered
	]


def get_own_registration(school, student):
	names = round_two.get_student_registrations(school, student.result)
	return frappe.get_doc(round_two.REGISTRATION, names[0]) if names else None


def get_registered(school, student, own):
	"""{exam code: "school" or "student"} for what is already registered and paid for."""
	registered = {}
	for doc, by in ((own, "student"), (round_two.get_registration(school), "school")):
		for row in doc.students if doc else []:
			if row.result == student.result and row.fee_covered:
				registered[row.abbr] = by
	return registered


# --------------------------------------------------------------------------------------------------
# What the page shows
# --------------------------------------------------------------------------------------------------


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=LOOKUPS_PER_MINUTE, seconds=60)
def get_link_state(token: str, school_code: str | None = None):
	"""Whether the link offers Round 2, with its dates. The page shows nothing of Round 2 when it is off."""
	school = get_link_school(token, school_code)
	window = round_two.get_window(school)
	state = {"window": window}
	if window["state"] != "off":
		code = (school.custom_school_code if school.is_lc else school.custom_ito_school_code) or school.name
		state["school"] = {"name": school.customer_name, "code": code, "academic_year": school.academic_year}
		state["books"] = bool(round_two.get_book_offers(little_champ=school.is_lc))
	return state


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=LOOKUPS_PER_MINUTE, seconds=60)
def find_student(token: str, roll_no: str):
	return get_student_state(*get_student(token, roll_no))


def get_student_state(school, student):
	own = get_own_registration(school, student)
	registered = get_registered(school, student, own)
	subjects = [
		{**subject, "score": student.qualified[subject["abbr"]], "registered_by": registered.get(subject["abbr"])}
		for subject in round_two.get_subjects(little_champ=school.is_lc)
		if subject["abbr"] in student.qualified
	]
	fee = round_two.get_fee_summary(school, own)
	return {
		"window": round_two.get_window(school),
		"student": {"roll_no": student.roll_no, "name": student.student_name, "class": student["class"]},
		"subjects": subjects,
		"not_offered": student.not_offered,
		"fee": {
			"rate": fee["rate"],
			"problem": fee["problem"],
			"free_every": fee["free_every"],
			# With the subjects now chosen, these give the amount: free subjects count over all of them.
			"own_subjects": sum(by == "student" for by in registered.values()),
			"paid_entries": fee["covered_entries"],
		},
		"hall_ticket": bool(get_student_tickets(school, student)),
		"books": get_student_books(school, student, registered),
		"delivery_charge_rate": get_delivery_charge_rate(school.name, get_book_company()),
		"orders": get_paid_orders(school, student),
	}


# --------------------------------------------------------------------------------------------------
# Registration and fee
# --------------------------------------------------------------------------------------------------


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=PAYMENTS_PER_MINUTE, seconds=60)
def register(token: str, roll_no: str, subjects: str | list, contact: str | dict):
	"""Save the chosen subjects and return the Razorpay checkout for them."""
	school, student = get_student(token, roll_no)
	round_two.require_window(school, "open")
	# Two tabs of the same student must not each make a registration.
	frappe.db.get_value("Result", student.result, "name", for_update=True)

	own = get_own_registration(school, student)
	registered = get_registered(school, student, own)
	chosen = set(frappe.parse_json(subjects) or [])
	if not chosen:
		frappe.throw(_("Select at least one subject."))
	for abbr in chosen:
		if abbr not in student.qualified:
			frappe.throw(_("{0} did not qualify in {1}.").format(student.student_name, frappe.utils.escape_html(str(abbr))))
		if abbr in registered:
			frappe.throw(_("{0} is already registered in {1}. Reload the page.").format(student.student_name, abbr))

	contact = frappe.parse_json(contact) or {}
	if not str(contact.get("email") or "").strip():
		frappe.throw(_("Enter an email address."))

	doc = own or frappe.new_doc(round_two.REGISTRATION)
	if doc.is_new():
		doc.customer = school.name
		doc.academic_year = school.academic_year
		doc.student_result = student.result
		doc.registration_source = "Student Portal Link"
	round_two.set_contact(doc, contact)
	# Subjects from an earlier try that was not paid for are replaced.
	doc.set("students", [row for row in doc.students if row.fee_covered])
	for subject in round_two.get_subjects(little_champ=school.is_lc):
		if subject["abbr"] in chosen:
			doc.append(
				"students",
				{
					"result": student.result,
					"student_name": student.student_name,
					"roll_no": student.roll_no,
					"class": student["class"],
					"subject": subject["name"],
					"abbr": subject["abbr"],
					"round_1_score": student.qualified[subject["abbr"]],
				},
			)
	doc.save(ignore_permissions=True)
	return round_two.start_payment(school, doc)


@frappe.whitelist(allow_guest=True, methods=["POST"])
def confirm_payment(
	token: str,
	roll_no: str,
	integration_request: str,
	razorpay_payment_id: str,
	razorpay_order_id: str,
	razorpay_signature: str,
):
	"""Verify a Razorpay payment, of the fee or of books, and return the page as it now stands."""
	from ito_customization.ito_customization.registration_payment import confirm_registration_fee_payment

	school, student = get_student(token, roll_no)
	transaction = frappe.db.get_value(
		"Razorpay Transaction",
		{"razorpay_order_id": razorpay_order_id, "integration_request": integration_request},
		["reference_doctype", "reference_docname"],
		as_dict=True,
	)
	if (
		not transaction
		or transaction.reference_doctype != "Sales Invoice"
		or frappe.db.get_value("Sales Invoice", transaction.reference_docname, "customer") != school.name
	):
		frappe.throw(_("This payment does not belong to this link."), frappe.PermissionError)

	# ERPNext lets only accounts users make a Payment Entry, whatever the flags say.
	with IgnorePermissionsContext():
		result = confirm_registration_fee_payment(
			integration_request, razorpay_payment_id, razorpay_order_id, razorpay_signature
		)
	return {"paid": result["paid"], "state": get_student_state(school, student)}


# --------------------------------------------------------------------------------------------------
# Books
# --------------------------------------------------------------------------------------------------


def get_book_company():
	from multi_company_razorpay.api import get_settings_for_page

	return get_settings_for_page(BOOK_PAGE).company


def get_student_books(school, student, registered):
	"""The Round 2 books for the student's class, in the subjects the student is registered in."""
	names = {s["name"]: s["abbr"] for s in round_two.get_subjects(little_champ=school.is_lc) if s["abbr"] in registered}
	return [
		{
			"subject": subject["subject"],
			"abbr": names[subject["subject"]],
			"label": round_two.BOOK_TYPES[field][0],
			"item": book["item"],
			"price": book["item_price"],
		}
		for subject in round_two.get_books(little_champ=school.is_lc)
		if subject["subject"] in names
		for field in round_two.get_book_fields(school.is_lc)
		for book in subject[field]
		if book["class"] == student["class"]
	]


def get_paid_orders(school, student):
	orders = frappe.get_all(
		"Sales Order",
		filters={"customer": school.name, "custom_round_2_student": student.result, "docstatus": 1},
		fields=["name", "transaction_date", "grand_total"],
		order_by="creation desc",
	)
	items = frappe.get_all(
		"Sales Order Item",
		filters={"parent": ["in", [order.name for order in orders]], "parenttype": "Sales Order"},
		fields=["parent", "item_name", "qty"],
		order_by="idx asc",
	) if orders else []
	return [
		{
			"name": order.name,
			"date": str(order.transaction_date),
			"amount": flt(order.grand_total),
			"books": [{"name": row.item_name, "qty": cint(row.qty)} for row in items if row.parent == order.name],
		}
		for order in orders
	]


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=PAYMENTS_PER_MINUTE, seconds=60)
def order_books(token: str, roll_no: str, books: str | dict):
	"""Save a book order, {item: quantity}, and return its Razorpay checkout. Prices are the server's."""
	school, student = get_student(token, roll_no)
	if round_two.get_currency(school) != "INR":
		frappe.throw(_("Online payment is available in rupees only. Please contact the ITO team."))
	frappe.db.get_value("Result", student.result, "name", for_update=True)

	registered = get_registered(school, student, get_own_registration(school, student))
	if not registered:
		frappe.throw(_("Register for Round 2 before ordering books."))
	offered = {book["item"]: book for book in get_student_books(school, student, registered)}
	rows = []
	for item, qty in (frappe.parse_json(books) or {}).items():
		qty = cint(qty)
		if not qty:
			continue
		if item not in offered:
			frappe.throw(_("One of these books is no longer offered. Reload the page and choose again."))
		if not 0 < qty <= MAX_BOOK_QTY:
			frappe.throw(_("Order between 1 and {0} copies of a book.").format(MAX_BOOK_QTY))
		rows.append((offered[item], qty))
	if not rows:
		frappe.throw(_("Select at least one book."))

	company = get_book_company()
	with billing_access(school.name, company, [book["item"] for book, _qty in rows]):
		invoice = save_book_order(school, student, company, rows)
		return start_book_payment(invoice)


def save_book_order(school, student, company, rows):
	"""A draft Sales Order with its draft invoice. Paying the invoice submits both; an unpaid pair is reused."""
	from ito_customization.ito_customization.doc_events.web_page.littile_champ_book_order_api import (
		_get_delivery_warehouse,
	)

	draft = frappe.db.get_value(
		"Sales Order",
		{"customer": school.name, "company": company, "custom_round_2_student": student.result, "docstatus": 0},
	)
	order = frappe.get_doc("Sales Order", draft) if draft else frappe.new_doc("Sales Order")
	delivery_date = add_days(nowdate(), 7)
	warehouse = _get_delivery_warehouse(company)
	rate = get_delivery_charge_rate(school.name, company)
	order.update(
		{
			"customer": school.name,
			"company": company,
			"currency": "INR",
			"transaction_date": nowdate(),
			"delivery_date": delivery_date,
			"custom_round": round_two.ROUND_2,
			"custom_round_2_student": student.result,
			"items": [],
		}
	)
	items = []
	for book, qty in rows:
		values = frappe.db.get_value("Item", book["item"], ["item_name", "stock_uom"], as_dict=True)
		items.append(
			{
				"item_code": book["item"],
				"item_name": values.item_name,
				"uom": values.stock_uom,
				"qty": qty,
				"rate": book["price"],
				"warehouse": warehouse,
			}
		)
	for item in items:
		order.append("items", {**item, "delivery_date": delivery_date})
	apply_delivery_charge(order, rate, clear_existing_taxes=True)
	order.save(ignore_permissions=True)

	draft = frappe.get_all(
		"Sales Invoice Item",
		filters={"sales_order": order.name, "docstatus": 0, "parenttype": "Sales Invoice"},
		pluck="parent",
		limit=1,
	) if draft else None
	invoice = frappe.get_doc("Sales Invoice", draft[0]) if draft else frappe.new_doc("Sales Invoice")
	invoice.update(
		{
			"customer": school.name,
			"company": company,
			"currency": "INR",
			"due_date": nowdate(),
			"custom_round": round_two.ROUND_2,
			"custom_payment_mode": round_two.ONLINE_MODE,
			"remarks": _("Round 2 books for {0}, {1}").format(student.student_name, student.roll_no),
			"items": [],
		}
	)
	for item, row in zip(items, order.items, strict=True):
		invoice.append("items", {**item, "sales_order": order.name, "so_detail": row.name})
	apply_delivery_charge(invoice, rate, clear_existing_taxes=True)
	invoice.save(ignore_permissions=True)
	return invoice


def start_book_payment(invoice):
	from urllib.parse import parse_qs, urlparse

	from multi_company_razorpay.api import create_payment_for_sales_invoice, get_checkout_context

	result = create_payment_for_sales_invoice(
		sales_invoice=invoice.name, amount=flt(invoice.outstanding_amount), page=BOOK_PAGE
	)
	request = parse_qs(urlparse(result["checkout_url"]).query).get("token", [None])[0]
	if not request:
		frappe.throw(_("Unable to start the online payment. Please try again."))
	return get_checkout_context(request)


# --------------------------------------------------------------------------------------------------
# Hall ticket
# --------------------------------------------------------------------------------------------------


def get_student_tickets(school, student):
	docs = round_two.get_ticket_registrations(school, student.result)
	return round_two.get_tickets(docs, results=[student.result]) if docs else []


@frappe.whitelist(allow_guest=True, methods=["GET"])
@rate_limit(limit=PAYMENTS_PER_MINUTE, seconds=60)
def download_hall_ticket(token: str, roll_no: str):
	school, student = get_student(token, roll_no)
	tickets = get_student_tickets(school, student)
	if not tickets:
		frappe.throw(_("The hall ticket is ready once the student is registered for Round 2."))
	round_two.print_tickets(tickets)
