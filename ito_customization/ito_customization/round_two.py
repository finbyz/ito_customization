"""Round 2 registration of ITO and Little Champ schools.

Round 2 has no student upload of its own: the students come from the uploaded Results. A student who
qualified has the subject ticked on the Round 1 row of their Result, and only the uploaded file sets that
tick. The Round 2 rows of a Result hold Round 2 marks and are not used here.

- Round 2 Settings: opens the round, and holds its subjects, exam dates, deadlines and fee item.
  A school's Round 2 dates on the Customer win over the dates in the settings.
- Round 2 Registration: one per school and year, with one row per student and subject taken, and one per
  student who registered on the link.

A Little Champ school goes through the same steps with its own subjects, fee item, books (Text Book and Work
Book) and hall ticket. `little_champ` in this file picks between the two sets in Round 2 Settings.

A student can also register alone, on the school's Student Portal link (round_two_student.py). That makes a
Round 2 Registration of its own, with `student_result` set, billed and paid apart from the school's one. A
subject is registered once: what the student paid for leaves the school's list, and the reverse.

The browser only says which students and subjects are taken. What a student may take, what the fee is
and what is already paid are worked out here. Round 2 invoices carry custom_round and
custom_round_2_registration, so they never count towards the Round 1 fee.
"""

import base64
import io
import json
import re
from collections import defaultdict
from urllib.parse import parse_qs, urlparse

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, now_datetime, nowdate, validate_email_address

from ito_customization.ito_customization import school_student_list as ssl
from ito_customization.ito_customization.academic_year import year_key
from ito_customization.ito_customization.portal_billing import billing_access

SETTINGS = "Round 2 Settings"
REGISTRATION = "Round 2 Registration"
ROUND_1 = "Round 1"
ROUND_2 = "Round 2"
# Round 2 fees go to the same Razorpay account as the school's Round 1 registration fee.
PAYMENT_PAGE = "ITO Registration"
LITTLE_CHAMP_PAYMENT_PAGE = "Little Champ Registration"
ONLINE_MODE = "Pay Online (Razorpay)"

ROLL_HEADERS = {"rollno", "rollnumber", "roll"}
NOT_QUALIFIED = "-"

# How Round 2 Settings can offer a book. Anything else means the book is not offered.
SAME_BOOK = "Same Book as Round 1"
OWN_BOOK = "Separate Round 2 Book"
# {field of the books in School Subject and in the order: (label, field in Round 2 Settings)}
BOOK_TYPES = {
	"practice_workbook_110": ("Practice Workbook", "workbook_offer"),
	"student_guide_220": ("Student Guide", "guide_offer"),
	"prev_year_paper_160": ("Previous Year Paper", "paper_offer"),
	"text_book": ("Text Book", "lc_text_book_offer"),
	"work_book": ("Work Book", "lc_work_book_offer"),
}
LITTLE_CHAMP_BOOKS = ("text_book", "work_book")
# Item attributes of the book items that are variants of an Item Template: (subject, class, is Little Champ).
BOOK_ATTRIBUTES = (("ITO Subject", "ITO Class", False), ("LC Subject", "LC Class", True))


# --------------------------------------------------------------------------------------------------
# Setup: is Round 2 open for this school, and for which subjects
# --------------------------------------------------------------------------------------------------


def subject_code(subject, abbr=None):
	"""The exam code of a subject: its abbreviation, else the code in its name ("Maths Olympiad (IMO)")."""
	in_name = re.search(r"\(([^)]+)\)\s*$", subject or "")
	return (abbr or (in_name.group(1) if in_name else "") or subject or "").strip().upper()


def get_book_fields(little_champ=False):
	return [field for field in BOOK_TYPES if (field in LITTLE_CHAMP_BOOKS) == bool(little_champ)]


def get_subjects(settings=None, little_champ=False):
	"""Round 2 subjects as {name, abbr, exam_date}, in the order of the settings."""
	settings = settings or frappe.get_cached_doc(SETTINGS)
	rows = settings.get("lc_subjects" if little_champ else "subjects") or []
	names = [row.subject for row in rows]
	if not names:
		return []
	abbrs = dict(
		frappe.get_all("School Subject", filters={"name": ["in", names]}, fields=["name", "abbr"], as_list=True)
	)
	return [
		{
			"name": row.subject,
			"abbr": subject_code(row.subject, abbrs.get(row.subject)),
			"exam_date": str(row.exam_date) if row.exam_date else None,
		}
		for row in rows
	]


def get_subject_names(abbrs=None, little_champ=False):
	"""{School Subject: exam code} for the codes, or for every subject. "Maths Olympiad (IMO)" and "International Maths Olympiad"
	are both IMO, and results may carry either name."""
	codes = {
		row.name: subject_code(row.name, row.abbr)
		for row in frappe.get_all("School Subject", filters={"little_champ": cint(little_champ)}, fields=["name", "abbr"])
	}
	return {name: code for name, code in codes.items() if abbrs is None or code in abbrs}


def has_round_2(school):
	"""ITO and Little Champ schools have a switch each in Round 2 Settings. WOF and Chitrakala have no Round 2."""
	if school.is_wof or cint(school.get("is_chitrakala")):
		return False
	return bool(cint(frappe.get_cached_doc(SETTINGS).get("lc_enabled" if school.is_lc else "enabled")))


def get_school(customer=None):
	"""The logged-in school with its Round 2 dates, or `customer` when the caller has checked access to it."""
	school = ssl.get_school_details(customer) if customer else ssl.get_session_school()
	school.update(
		frappe.db.get_value(
			"Customer",
			school.name,
			[
				"is_chitrakala",
				"default_currency",
				"custom_round_2_opens_on",
				"custom_round_2_deadline",
				"custom_round_2_review_deadline",
			],
			as_dict=True,
		)
	)
	return school


def get_window(school):
	"""Where Round 2 stands for the school: off, upcoming, open, review or closed. Deadline days count as open."""
	settings = frappe.get_cached_doc(SETTINGS)

	def date_of(own, common):
		value = school.get(own) or settings.get(f"lc_{common}" if school.is_lc else common)
		return getdate(value) if value else None

	opens = date_of("custom_round_2_opens_on", "registration_opens_on")
	deadline = date_of("custom_round_2_deadline", "application_deadline")
	review = date_of("custom_round_2_review_deadline", "review_window_deadline")
	today = getdate(nowdate())

	if (
		not has_round_2(school)
		or year_key(settings.academic_year) != year_key(school.academic_year)
	):
		state = "off"
	elif opens and today < opens:
		state = "upcoming"
	elif not deadline or today <= deadline:
		state = "open"
	elif review and today <= review:
		state = "review"
	else:
		state = "closed"

	return {
		"state": state,
		"opens_on": str(opens) if opens else None,
		"deadline": str(deadline) if deadline else None,
		"review_deadline": str(review) if review else None,
	}


def require_window(school, *states):
	window = get_window(school)
	if window["state"] in states:
		return
	messages = {
		"off": _("Round 2 registration is not open for your school."),
		"upcoming": _("Round 2 registration has not opened yet."),
		"open": _("This can be changed on the registration form until the deadline."),
		"review": _("The Round 2 deadline has passed, so students and subjects can no longer be changed."),
		"closed": _("Round 2 registration is closed."),
	}
	frappe.throw(messages[window["state"]])


# --------------------------------------------------------------------------------------------------
# Qualified students and the school's registration
# --------------------------------------------------------------------------------------------------


def get_qualified_subjects(school, year, abbr_of):
	"""{Result: {exam code: Round 1 score}} for the subjects ticked as qualified in one academic year."""
	round_1, result = frappe.qb.DocType("Result Round 1"), frappe.qb.DocType("Result")
	rows = (
		frappe.qb.from_(round_1)
		.join(result)
		.on(result.name == round_1.parent)
		.select(round_1.parent, round_1.subject, round_1.academic_year, round_1.score)
		.where(
			(result.school == school)
			& (round_1.parenttype == "Result")
			& (round_1.qualified_round_two == 1)
			& round_1.subject.isin(list(abbr_of))
		)
		.run(as_dict=True)
	)
	qualified = defaultdict(dict)
	for row in rows:
		# A row without a year belongs to the current results.
		if year_key(row.academic_year) in (None, year):
			qualified[row.parent][abbr_of[row.subject]] = f"{flt(row.score):g}"
	return qualified


def get_qualified_students(school, subjects=None):
	"""The school's students who qualified in a Round 2 subject this year, by class and name.

	Each student has `qualified`: {abbr: Round 1 score}.
	"""
	subjects = get_subjects(little_champ=school.is_lc) if subjects is None else subjects
	abbr_of = get_subject_names({subject["abbr"] for subject in subjects}, school.is_lc)
	if not abbr_of:
		return []

	qualified = get_qualified_subjects(school.name, year_key(school.academic_year), abbr_of)
	if not qualified:
		return []

	results = {
		row.name: row
		for row in frappe.get_all(
			"Result",
			filters={"name": ["in", list(qualified)]},
			fields=["name", "student_name", "roll_no", "class"],
		)
	}

	students = [
		{
			"result": name,
			# Saved as "Ap0807..." by Case Format; roll numbers are written in capitals.
			"roll_no": (results[name].roll_no or "").upper(),
			"student_name": results[name].student_name or "",
			"class": str(results[name].get("class") or ""),
			"qualified": taken,
		}
		for name, taken in qualified.items()
	]
	students.sort(key=lambda s: (ssl.class_sort_key(s["class"]), s["student_name"].lower(), s["roll_no"]))
	return students


def get_registration_name(school):
	"""The school's own registration, never one made by a student."""
	for row in frappe.get_all(
		REGISTRATION,
		filters={"customer": school.name, "student_result": ["is", "not set"]},
		fields=["name", "academic_year"],
	):
		if year_key(row.academic_year) == year_key(school.academic_year):
			return row.name
	return None


def get_student_registrations(school, result=None):
	"""Names of the registrations made by the school's students on the Student Portal link this year."""
	return [
		row.name
		for row in frappe.get_all(
			REGISTRATION,
			filters={"customer": school.name, "student_result": result or ["is", "set"]},
			fields=["name", "academic_year"],
			order_by="creation asc",
		)
		if year_key(row.academic_year) == year_key(school.academic_year)
	]


def get_paid_by_students(school):
	"""{Result: {exam code}} of the subjects that students registered and paid for themselves."""
	names = get_student_registrations(school)
	paid = defaultdict(set)
	if names:
		for row in frappe.get_all(
			"Round 2 Registration Student",
			filters={"parenttype": REGISTRATION, "parent": ["in", names], "fee_covered": 1},
			fields=["result", "abbr"],
		):
			paid[row.result].add(row.abbr)
	return paid


def get_school_students(school, doc, subjects=None):
	"""The qualified students as the school registers them: without the subjects a student already paid for,
	which are listed under `by_student`."""
	paid = get_paid_by_students(school)
	covered = {(row.result, row.abbr) for row in doc.students if row.fee_covered} if doc else set()
	students = get_qualified_students(school, subjects)
	for student in students:
		student["by_student"] = [
			abbr
			for abbr in student["qualified"]
			if abbr in paid.get(student["result"], ()) and (student["result"], abbr) not in covered
		]
		for abbr in student["by_student"]:
			del student["qualified"][abbr]
	return students


def get_registration(school, create=False):
	name = get_registration_name(school)
	if name:
		return frappe.get_doc(REGISTRATION, name)
	if not create:
		return None
	doc = frappe.new_doc(REGISTRATION)
	doc.customer = school.name
	doc.academic_year = school.academic_year
	return doc


def get_default_contact(customer):
	"""The Overall Coordinator given at Round 1 registration, else the school's own contact details."""
	teacher = frappe.db.get_value(
		"Teacher",
		{"customer_reference": customer, "subject": "Overall Coordinator"},
		["name1", "phone_number", "email_id"],
		as_dict=True,
	)
	if teacher and teacher.name1:
		return {"name": teacher.name1, "mobile": teacher.phone_number or "", "email": teacher.email_id or ""}
	mobile, email = frappe.db.get_value("Customer", customer, ["mobile_no", "email_id"])
	return {"name": "", "mobile": mobile or "", "email": email or ""}


def set_contact(doc, contact):
	contact = frappe.parse_json(contact) or {}
	name = " ".join(str(contact.get("name") or "").split())
	mobile = str(contact.get("mobile") or "").strip()
	email = str(contact.get("email") or "").strip()
	if not name:
		frappe.throw(_("Enter the name of the contact person for Round 2."))
	digits = re.sub(r"\D", "", mobile)
	if not 7 <= len(digits) <= 15:
		frappe.throw(_("Enter a valid mobile number for the contact person."))
	if email:
		validate_email_address(email, throw=True)
	doc.contact_name, doc.contact_mobile, doc.contact_email = name[:140], mobile[:40], email


# --------------------------------------------------------------------------------------------------
# Fee
# --------------------------------------------------------------------------------------------------


def get_invoices(registration):
	"""The Round 2 fee invoices of a registration that are not cancelled, with the entries they bill."""
	if not registration:
		return []
	invoices = frappe.get_all(
		"Sales Invoice",
		filters={"custom_round_2_registration": registration, "docstatus": ["<", 2]},
		fields=["name", "docstatus", "outstanding_amount", "grand_total", "custom_payment_mode", "custom_amount"],
		order_by="creation desc",
	)
	if not invoices:
		return []
	quantities = defaultdict(float)
	for row in frappe.get_all(
		"Sales Invoice Item",
		filters={"parent": ["in", [invoice.name for invoice in invoices]], "parenttype": "Sales Invoice"},
		fields=["parent", "qty"],
	):
		quantities[row.parent] += flt(row.qty)
	for invoice in invoices:
		invoice.entries = cint(quantities[invoice.name])
		invoice.paid = invoice.docstatus == 1 and flt(invoice.outstanding_amount) <= 0
		# Offline payments count as soon as the school reports them; Accounts checks them afterwards.
		invoice.reported = not invoice.paid and invoice.custom_payment_mode not in (None, "", ONLINE_MODE)
	return invoices


def get_free_every(little_champ):
	"""Little Champ has no free subjects, as in Round 1."""
	return 0 if little_champ else cint(frappe.get_cached_doc(SETTINGS).free_subject_every)


def set_totals(doc):
	"""Counts, fee entries and payment status of a registration, from its rows and its invoices."""
	per_student = defaultdict(int)
	for row in doc.students:
		per_student[row.result] += 1
	every = get_free_every(ssl.is_little_champ_school(doc.customer))

	doc.total_students = len(per_student)
	doc.total_entries = len(doc.students)
	doc.free_entries = sum(count // every for count in per_student.values()) if every else 0
	doc.fee_entries = doc.total_entries - doc.free_entries

	invoices = [] if doc.is_new() else get_invoices(doc.name)
	covered = sum(invoice.entries for invoice in invoices if invoice.paid or invoice.reported)
	doc.covered_entries = covered
	doc.due_entries = max(0, doc.fee_entries - covered)

	if not covered:
		doc.payment_status = "Unpaid"
	elif doc.due_entries:
		doc.payment_status = "Partly Paid"
	elif any(invoice.reported for invoice in invoices):
		doc.payment_status = "To Be Checked"
	else:
		doc.payment_status = "Paid"

	# Entries that are paid for stay; ones added later stay open until they are paid for too.
	if not covered or not doc.due_entries:
		for row in doc.students:
			row.fee_covered = 1 if covered else 0


def get_payment_page(little_champ):
	return LITTLE_CHAMP_PAYMENT_PAGE if little_champ else PAYMENT_PAGE


def get_fee_item(little_champ=False):
	"""The Round 2 fee item. Never falls back to the Round 1 item: that would mix the two fees."""
	item = frappe.get_cached_doc(SETTINGS).get("lc_fee_item" if little_champ else "fee_item")
	if not item or not frappe.db.exists("Item", {"name": item, "disabled": 0}):
		frappe.throw(_("The Round 2 fee is not set up yet. Please contact the ITO team."))
	return item


def get_fee_rate(currency, little_champ=False):
	price = frappe.db.get_value(
		"Item Price",
		{"item_code": get_fee_item(little_champ), "selling": 1, "currency": currency},
		"price_list_rate",
		order_by="modified desc",
	)
	if flt(price) <= 0:
		frappe.throw(_("The Round 2 fee in {0} is not set up yet. Please contact the ITO team.").format(currency))
	return flt(price)


def get_currency(school):
	return "USD" if school.default_currency == "USD" else "INR"


def get_fee_summary(school, doc):
	"""What the payment step shows. A missing fee setup is reported as text, so the list still opens."""
	currency = get_currency(school)
	try:
		rate, problem = get_fee_rate(currency, school.is_lc), None
	except frappe.ValidationError as e:
		frappe.clear_last_message()
		rate, problem = 0, str(e)
	invoices = get_invoices(doc.name) if doc else []
	return {
		"rate": rate,
		"currency": currency,
		"problem": problem,
		"free_every": get_free_every(school.is_lc),
		"total_entries": doc.total_entries if doc else 0,
		"free_entries": doc.free_entries if doc else 0,
		"fee_entries": doc.fee_entries if doc else 0,
		"covered_entries": doc.covered_entries if doc else 0,
		"due_entries": doc.due_entries if doc else 0,
		"due_amount": flt((doc.due_entries if doc else 0) * rate, 2),
		"payment_status": doc.payment_status if doc else "Unpaid",
		"payments": [
			{
				"invoice": invoice.name,
				"mode": invoice.custom_payment_mode or "",
				"amount": flt(invoice.custom_amount) or flt(invoice.grand_total),
				"entries": invoice.entries,
				"status": "Paid" if invoice.paid else "To be checked by ITO",
			}
			for invoice in invoices
			if invoice.paid or invoice.reported
		],
	}


def build_invoice(invoice, school, doc, company, entries, rate, currency):
	from erpnext.accounts.party import find_party_account

	item = get_fee_item(school.is_lc)
	company_values = frappe.db.get_value(
		"Company", company, ["default_income_account", "default_expense_account", "cost_center"], as_dict=True
	)
	invoice.customer = school.name
	invoice.company = company
	invoice.currency = currency
	invoice.selling_price_list = "Standard Selling"
	invoice.due_date = nowdate()
	invoice.debit_to = find_party_account("Customer", school.name, company)
	invoice.custom_round = ROUND_2
	invoice.custom_round_2_registration = doc.name
	invoice.remarks = _("Round 2 registration fee, {0}").format(doc.name)
	invoice.set("items", [])
	invoice.append(
		"items",
		{
			"item_code": item,
			"item_name": frappe.db.get_value("Item", item, "item_name"),
			"uom": frappe.db.get_value("Item", item, "stock_uom"),
			"qty": entries,
			"rate": rate,
			"price_list_rate": rate,
			"income_account": company_values.default_income_account,
			"expense_account": company_values.default_expense_account,
			"cost_center": company_values.cost_center,
		},
	)
	invoice.flags.ignore_user_permissions = True


def report_offline_payment(school, doc, payment):
	"""A draft invoice for a payment the school made by DD, NEFT, cash or UPI, for Accounts to check."""
	from multi_company_razorpay.api import get_settings_for_page

	from ito_customization.ito_customization.manual_registration_invoice import (
		PAYMENT_MODES,
		_find_manual_invoice,
		_set_payment_fields,
		_validate_payment,
	)

	mode = payment.get("mode")
	if mode not in PAYMENT_MODES:
		frappe.throw(_("Choose how you paid."))
	details = frappe.parse_json(payment.get("payment_details")) or {}
	company = get_settings_for_page(get_payment_page(school.is_lc)).company
	currency = get_currency(school)
	rate = get_fee_rate(currency, school.is_lc)
	amount_paid = _validate_payment(details, mode, flt(doc.due_entries * rate, 2))
	if _find_manual_invoice(school.name, company, get_fee_item(school.is_lc), mode, details):
		frappe.throw(_("This payment reference is already used by another invoice."))

	invoice = frappe.new_doc("Sales Invoice")
	build_invoice(invoice, school, doc, company, doc.due_entries, rate, currency)
	_set_payment_fields(invoice, mode, details, amount_paid)
	with billing_access(school.name, company, [get_fee_item(school.is_lc)]):
		invoice.insert(ignore_permissions=True)
	return invoice.name


def remove_from_school(doc):
	"""A subject the student paid for leaves the school's list, unless the school paid for it as well."""
	paid = {(row.result, row.abbr) for row in doc.students if row.fee_covered}
	school = frappe._dict(name=doc.customer, academic_year=doc.academic_year)
	name = get_registration_name(school) if paid else None
	if not name:
		return
	registration = frappe.get_doc(REGISTRATION, name)
	kept = [row for row in registration.students if row.fee_covered or (row.result, row.abbr) not in paid]
	if len(kept) < len(registration.students):
		registration.set("students", kept)
		registration.save(ignore_permissions=True)


def refresh_registration(name):
	if name and frappe.db.exists(REGISTRATION, name):
		frappe.get_doc(REGISTRATION, name).save(ignore_permissions=True)


def on_invoice_change(doc, method=None):
	"""Sales Invoice submitted, cancelled or deleted: bring the registration's payment status up to date."""
	if doc.get("custom_round_2_registration"):
		refresh_registration(doc.custom_round_2_registration)


def on_payment_change(doc, method=None):
	"""Payment Entry submitted or cancelled against a Round 2 fee invoice."""
	invoices = [row.reference_name for row in doc.references if row.reference_doctype == "Sales Invoice"]
	if not invoices:
		return
	for name in set(
		frappe.get_all(
			"Sales Invoice",
			filters={"name": ["in", invoices], "custom_round_2_registration": ["is", "set"]},
			pluck="custom_round_2_registration",
		)
	):
		refresh_registration(name)


# --------------------------------------------------------------------------------------------------
# Portal: the registration form
# --------------------------------------------------------------------------------------------------


@frappe.whitelist()
def get_menu_state():
	"""Which Round 2 pages the menu shows."""
	hidden = {"registration": False, "books": False, "hall_tickets": False}
	if not frappe.db.exists("Portal User", {"user": frappe.session.user}):
		return hidden
	school = get_school()
	if get_window(school)["state"] == "off":
		return hidden
	status = frappe.db.get_value(REGISTRATION, get_registration_name(school), "status")
	submitted = status == "Submitted"
	return {
		"registration": bool(status or get_qualified_students(school)),
		"books": submitted and bool(get_book_offers(little_champ=school.is_lc)),
		"hall_tickets": submitted or bool(get_paid_by_students(school)),
	}


@frappe.whitelist()
def get_state():
	"""Everything the Round 2 form shows."""
	school = get_school()
	window = get_window(school)
	state = {
		"window": window,
		"school": {
			"name": school.customer_name,
			"code": (school.custom_school_code if school.is_lc else school.custom_ito_school_code) or school.name,
			"academic_year": school.academic_year,
		},
		"subjects": [],
		"students": [],
	}
	if window["state"] in ("off", "upcoming"):
		return state

	doc = get_registration(school)
	subjects = get_subjects(little_champ=school.is_lc)
	saved = defaultdict(dict)
	names = {}
	for row in doc.students if doc else []:
		saved[row.result][row.abbr] = cint(row.fee_covered)
		names[row.result] = row.student_name

	students = get_school_students(school, doc, subjects)
	for student in students:
		taken = saved.get(student["result"], {})
		# Everyone is ticked until the school saves its own choice.
		student["selected"] = [a for a in taken if a in student["qualified"]] if doc else list(student["qualified"])
		student["locked"] = [abbr for abbr in student["selected"] if taken.get(abbr)]
		student["student_name"] = names.get(student["result"], student["student_name"])

	state.update(
		{
			"subjects": subjects,
			"students": students,
			"saved": bool(doc),
			"status": doc.status if doc else None,
			"submitted_on": str(doc.submitted_on) if doc and doc.submitted_on else None,
			"contact": {
				"name": doc.contact_name or "",
				"mobile": doc.contact_mobile or "",
				"email": doc.contact_email or "",
			}
			if doc
			else get_default_contact(school.name),
			"fee": get_fee_summary(school, doc),
		}
	)
	return state


def apply_selection(doc, school, selection):
	"""Set the rows of the registration to `selection`: {result: [abbr, ...]}.

	Anything the student did not qualify for is refused, and entries already paid for are kept.
	"""
	selection = frappe.parse_json(selection) or {}
	if not isinstance(selection, dict):
		frappe.throw(_("The selected students could not be read."))

	subject_of = {subject["abbr"]: subject["name"] for subject in get_subjects(little_champ=school.is_lc)}
	students = {student["result"]: student for student in get_school_students(school, doc)}
	existing = {(row.result, row.abbr): row for row in doc.students}
	names = {row.result: row.student_name for row in doc.students}

	unknown = set(selection) - set(students)
	if unknown:
		frappe.throw(_("{0} of the selected students are not in your qualified list. Reload the page.").format(len(unknown)))

	wanted = set()
	for result, abbrs in selection.items():
		for abbr in abbrs or []:
			if abbr in students[result]["by_student"]:
				continue  # The student paid for it on the link while this page was open.
			if abbr not in students[result]["qualified"]:
				frappe.throw(
					_("{0} did not qualify in {1}.").format(students[result]["student_name"], frappe.bold(abbr))
				)
			wanted.add((result, abbr))

	kept, orphaned = [], []
	for (result, abbr), row in existing.items():
		if not row.fee_covered or (result, abbr) in wanted:
			continue
		# Paid for, but the Result was corrected since: the form no longer shows it, ITO decides.
		gone = result not in students or abbr not in students[result]["qualified"]
		(orphaned if gone else kept).append(row)
	if kept:
		frappe.throw(
			_("{0} is already paid for in {1} and cannot be removed. Contact the ITO team for a correction.").format(
				kept[0].student_name, kept[0].abbr
			)
		)
	if not wanted:
		frappe.throw(_("Select at least one student."))

	doc.set("students", [])
	for result, student in students.items():
		for abbr, subject in subject_of.items():
			if (result, abbr) not in wanted:
				continue
			old = existing.get((result, abbr))
			doc.append(
				"students",
				{
					"result": result,
					"student_name": names.get(result, student["student_name"]),
					"roll_no": student["roll_no"],
					"class": student["class"],
					"subject": subject,
					"abbr": abbr,
					"round_1_score": student["qualified"][abbr],
					"fee_covered": old.fee_covered if old else 0,
				},
			)
	for row in orphaned:
		doc.append("students", row)


@frappe.whitelist(methods=["POST"])
def save_selection(selection: str | dict, contact: str | dict | None = None):
	"""Save which qualified students take part, and in which subjects."""
	school = get_school()
	require_window(school, "open")
	doc = get_registration(school, create=True)
	before = {(row.result, row.abbr) for row in doc.students}
	if contact:
		set_contact(doc, contact)
	apply_selection(doc, school, selection)
	# A changed list has to be submitted again, like the Round 1 list.
	if doc.status == "Submitted" and before != {(row.result, row.abbr) for row in doc.students}:
		doc.status = "Draft"
	doc.save(ignore_permissions=True)
	return get_state()


@frappe.whitelist(methods=["POST"])
def save_contact(contact: str | dict):
	school = get_school()
	require_window(school, "open", "review")
	doc = get_registration(school)
	if not doc:
		frappe.throw(_("Your school did not register for Round 2."))
	set_contact(doc, contact)
	doc.save(ignore_permissions=True)
	return get_state()


@frappe.whitelist(methods=["POST"])
def update_student_name(result: str, student_name: str):
	"""Correct a name for the Round 2 hall ticket in the review window. The change is kept in the version log."""
	school = get_school()
	require_window(school, "review")
	doc = get_registration(school)
	rows = [row for row in doc.students if row.result == result] if doc else []
	if not rows:
		frappe.throw(_("This student is not in your Round 2 list."), frappe.PermissionError)
	name = " ".join(str(student_name or "").split()).upper()
	if not name:
		frappe.throw(_("Student name is required."))
	if len(name) > 100:
		frappe.throw(_("Student name is longer than 100 characters."))
	for row in rows:
		row.student_name = name
	doc.save(ignore_permissions=True)
	return {"result": result, "student_name": rows[0].student_name}


@frappe.whitelist(methods=["POST"])
def submit_registration(payment: str | dict | None = None):
	"""Final step. Offline payments are recorded here; an online payment must already be complete."""
	school = get_school()
	require_window(school, "open")
	doc = get_registration(school)
	if not doc or not doc.students:
		frappe.throw(_("Select and save your students first."))
	if not doc.contact_name:
		frappe.throw(_("Enter the contact person for Round 2 first."))

	# Totals from the invoices as they are now, not from the last save.
	doc.set_totals()
	if doc.due_entries:
		payment = frappe.parse_json(payment) or {}
		if payment.get("mode") == "razorpay":
			frappe.throw(_("Complete the online payment before submitting."))
		report_offline_payment(school, doc, payment)
	doc.status = "Submitted"
	doc.submitted_on = now_datetime()
	doc.save(ignore_permissions=True)
	return get_state()


@frappe.whitelist(methods=["POST"])
def initiate_payment():
	"""Start a Razorpay checkout for the entries still to pay."""
	school = get_school()
	require_window(school, "open")
	doc = get_registration(school)
	if not doc or not doc.students:
		frappe.throw(_("Select and save your students first."))
	return start_payment(school, doc)


def start_payment(school, doc):
	"""The Razorpay checkout for what is due on a registration, of a school or of one student."""
	from multi_company_razorpay.api import (
		create_payment_for_sales_invoice,
		get_checkout_context,
		get_settings_for_page,
	)

	doc.set_totals()
	if not doc.due_entries:
		doc.save(ignore_permissions=True)
		return {"already_paid": True}
	if get_currency(school) != "INR":
		frappe.throw(_("Online payment is available in rupees only. Please choose another payment mode."))

	rate = get_fee_rate("INR", school.is_lc)
	company = get_settings_for_page(get_payment_page(school.is_lc)).company
	unpaid = next(
		(i for i in get_invoices(doc.name) if i.custom_payment_mode == ONLINE_MODE and not i.paid), None
	)
	with billing_access(school.name, company, [get_fee_item(school.is_lc)]):
		if unpaid and unpaid.docstatus == 1:
			if unpaid.entries != doc.due_entries or flt(unpaid.outstanding_amount) != flt(unpaid.grand_total):
				frappe.throw(
					_("Invoice {0} is still open. Please contact the ITO team before paying again.").format(unpaid.name)
				)
			invoice = frappe.get_doc("Sales Invoice", unpaid.name)
		else:
			invoice = frappe.get_doc("Sales Invoice", unpaid.name) if unpaid else frappe.new_doc("Sales Invoice")
			build_invoice(invoice, school, doc, company, doc.due_entries, rate, "INR")
			invoice.custom_payment_mode = ONLINE_MODE
			invoice.custom_date = nowdate()
			invoice.custom_amount = flt(doc.due_entries * rate, 2)
			invoice.save(ignore_permissions=True)
		result = create_payment_for_sales_invoice(
			sales_invoice=invoice.name, amount=flt(invoice.outstanding_amount), page=get_payment_page(school.is_lc)
		)

	token = parse_qs(urlparse(result["checkout_url"]).query).get("token", [None])[0]
	if not token:
		frappe.throw(_("Unable to start the online payment. Please try again."))
	context = get_checkout_context(token)
	context["sales_invoice"] = invoice.name
	return context


@frappe.whitelist(methods=["POST"])
def confirm_payment(
	integration_request: str, razorpay_payment_id: str, razorpay_order_id: str, razorpay_signature: str
):
	"""Verify the Razorpay payment, then return the form as it now stands."""
	from multi_company_razorpay.api import get_settings_for_page

	from ito_customization.ito_customization.registration_payment import confirm_registration_fee_payment

	school = get_school()
	settings = get_settings_for_page(get_payment_page(school.is_lc))
	with billing_access(school.name, settings.company, [get_fee_item(school.is_lc)], [settings.payment_account]):
		result = confirm_registration_fee_payment(
			integration_request, razorpay_payment_id, razorpay_order_id, razorpay_signature
		)
	refresh_registration(get_registration_name(school))
	return {"paid": result["paid"], "state": get_state()}


# --------------------------------------------------------------------------------------------------
# Portal: Excel download and upload
# --------------------------------------------------------------------------------------------------


@frappe.whitelist()
def download_list():
	"""The qualified students as Excel: Yes or No under each subject, "-" where the student did not qualify."""
	from openpyxl import Workbook
	from openpyxl.styles import Alignment, Font, PatternFill
	from openpyxl.utils import get_column_letter
	from openpyxl.worksheet.datavalidation import DataValidation

	state = get_state()
	if not state["students"]:
		frappe.throw(_("There are no qualified students to download."))

	abbrs = [subject["abbr"] for subject in state["subjects"]]
	workbook = Workbook()
	sheet = workbook.active
	sheet.title = "Round 2 Students"
	sheet.append(["Roll No", "Student Name", "Class", *abbrs])
	for student in state["students"]:
		if not student["qualified"]:
			continue  # Registered by the student in every subject.
		sheet.append(
			[
				student["roll_no"],
				student["student_name"],
				student["class"],
				*(
					NOT_QUALIFIED if abbr not in student["qualified"] else "Yes" if abbr in student["selected"] else "No"
					for abbr in abbrs
				),
			]
		)
		for cell in sheet[sheet.max_row]:
			# Names are text, never formulas.
			cell.data_type = "s"

	for cell in sheet[1]:
		cell.font = Font(bold=True, color="FFFFFF")
		cell.fill = PatternFill("solid", fgColor="EA580C")
		cell.alignment = Alignment(horizontal="center")
	for index, width in enumerate([18, 34, 8] + [10] * len(abbrs), start=1):
		sheet.column_dimensions[get_column_letter(index)].width = width
	for row in sheet.iter_rows(min_row=2, min_col=4):
		for cell in row:
			cell.alignment = Alignment(horizontal="center")
			if cell.value == NOT_QUALIFIED:
				cell.fill = PatternFill("solid", fgColor="E7E5E4")
	sheet.freeze_panes = "D2"
	choices = DataValidation(type="list", formula1='"Yes,No,-"', allow_blank=True)
	sheet.add_data_validation(choices)
	choices.add(f"D2:{get_column_letter(3 + len(abbrs))}{sheet.max_row}")

	help_sheet = workbook.create_sheet("How to fill")
	for line in (
		"1. Every student here has qualified for Round 2.",
		"2. If a student will not take a subject, change Yes to No.",
		"3. If a student will not take part at all, delete the row or put No under every subject.",
		"4. A dash (-) means the student did not qualify in that subject. Leave it as it is.",
		"5. Do not change the Roll No column. Save the file and upload it on the same page.",
	):
		help_sheet.append([line])
	help_sheet.column_dimensions["A"].width = 95

	output = io.BytesIO()
	workbook.save(output)
	return {
		"filename": f"Round_2_Students_{state['school']['code']}.xlsx",
		"content": base64.b64encode(output.getvalue()).decode(),
	}


@frappe.whitelist(methods=["POST"])
def check_upload(filedata: str, filename: str):
	"""Read an edited list and return the selection it makes. Nothing is saved; the form shows it first."""
	school = get_school()
	require_window(school, "open")
	return parse_upload(ssl.read_sheet(filedata, filename), get_state())


def parse_upload(rows, state):
	report = {"errors": [], "warnings": [], "selection": {}, "students": 0, "entries": 0, "left_out": []}
	header_index = next((i for i, row in enumerate(rows) if any(row)), None)
	if header_index is None:
		report["errors"].append({"row": None, "message": _("The file has no rows.")})
		return report

	abbr_of = {}
	for subject in state["subjects"]:
		abbr_of[ssl._normalise_header(subject["abbr"])] = subject["abbr"]
		abbr_of[ssl._normalise_header(subject["name"])] = subject["abbr"]

	roll_column, subject_columns = None, {}
	for index, title in enumerate(rows[header_index]):
		key = ssl._normalise_header(title)
		if key in ROLL_HEADERS and roll_column is None:
			roll_column = index
		elif key in abbr_of and abbr_of[key] not in subject_columns.values():
			subject_columns[index] = abbr_of[key]

	missing = [s["abbr"] for s in state["subjects"] if s["abbr"] not in subject_columns.values()]
	if roll_column is None:
		missing.insert(0, _("Roll No"))
	if missing:
		report["errors"].append(
			{
				"row": None,
				"message": _("Column missing: {0}. Download the list again and edit that file.").format(", ".join(missing)),
			}
		)
		return report

	students = {student["roll_no"].strip().lower(): student for student in state["students"]}
	seen = {}
	for number, row in enumerate(rows[header_index + 1 :], start=header_index + 2):

		def cell(index, row=row):
			return row[index].strip() if index < len(row) else ""

		if not any(row):
			continue
		roll_no = cell(roll_column)
		if not roll_no:
			report["errors"].append({"row": number, "message": _("Roll No is missing.")})
			continue
		student = students.get(roll_no.lower())
		if not student:
			report["errors"].append(
				{"row": number, "message": _("{0} is not in your list of qualified students.").format(roll_no)}
			)
			continue
		if roll_no.lower() in seen:
			report["errors"].append(
				{"row": number, "message": _("{0} is also in row {1}.").format(roll_no, seen[roll_no.lower()])}
			)
			continue
		seen[roll_no.lower()] = number

		taken = []
		for index, abbr in subject_columns.items():
			mark = cell(index).lower()
			if mark in ssl.YES_VALUES:
				if abbr in student["qualified"]:
					taken.append(abbr)
				elif abbr in student.get("by_student", ()):
					continue
				else:
					report["errors"].append(
						{"row": number, "message": _("{0} did not qualify in {1}.").format(student["student_name"], abbr)}
					)
			elif mark not in ssl.NO_VALUES:
				report["errors"].append(
					{"row": number, "message": _("{0}: use Yes or No (found '{1}').").format(abbr, cell(index))}
				)
		report["selection"][student["result"]] = taken

	if not seen and not report["errors"]:
		report["errors"].append({"row": None, "message": _("The file has no student rows.")})

	for student in state["students"]:
		taken = report["selection"].setdefault(student["result"], [])
		locked = [abbr for abbr in student["locked"] if abbr not in taken]
		if locked:
			taken.extend(locked)
			report["warnings"].append(
				_("{0} is already paid for in {1}, so it stays selected.").format(
					student["student_name"], ", ".join(locked)
				)
			)
		if taken:
			report["students"] += 1
			report["entries"] += len(taken)
		elif student["qualified"]:
			report["left_out"].append(student["student_name"])
	if not report["errors"] and not report["students"]:
		report["errors"].append({"row": None, "message": _("No student is marked Yes in this file.")})
	return report


# --------------------------------------------------------------------------------------------------
# Books
# --------------------------------------------------------------------------------------------------


def get_book_offers(settings=None, little_champ=False):
	"""{book field: how it is offered} for the books Round 2 offers."""
	settings = settings or frappe.get_cached_doc(SETTINGS)
	offers = {field: settings.get(BOOK_TYPES[field][1]) for field in get_book_fields(little_champ)}
	return {field: offer for field, offer in offers.items() if offer in (SAME_BOOK, OWN_BOOK)}


def get_item_prices(items):
	"""Selling prices in INR of the items that can be sold. Items without a price are left out."""
	if not items:
		return {}
	active = frappe.get_all("Item", filters={"name": ["in", items], "disabled": 0}, pluck="name")
	prices = frappe.get_all(
		"Item Price",
		filters={"item_code": ["in", active], "selling": 1, "currency": "INR"},
		fields=["item_code", "price_list_rate"],
		order_by="modified asc",
	)
	return {row.item_code: flt(row.price_list_rate) for row in prices if flt(row.price_list_rate) > 0}


def get_books(settings=None, little_champ=False):
	"""The books schools can order for Round 2: per subject, each book type with its classes, items and prices.

	"Same Book as Round 1" reads the books of the School Subject. "Separate Round 2 Book" reads only the rows
	of the settings, so a missing Round 2 book is never replaced by the Round 1 one.
	"""
	settings = settings or frappe.get_cached_doc(SETTINGS)
	offers = get_book_offers(settings, little_champ)
	books = {
		subject["name"]: {field: [] for field in get_book_fields(little_champ)}
		for subject in get_subjects(settings, little_champ)
	}
	rows = []

	same = [field for field, offer in offers.items() if offer == SAME_BOOK]
	if same and books:
		for row in frappe.get_all(
			"School Subject CT",
			filters={"parenttype": "School Subject", "parent": ["in", list(books)], "parentfield": ["in", same]},
			fields=["parent", "parentfield", "class", "item", "item_price"],
			order_by="idx asc",
		):
			rows.append((row.parent, row.parentfield, row.get("class"), row.item, flt(row.item_price)))

	fields = {label: field for field, (label, _setting) in BOOK_TYPES.items()}
	for row in settings.books:
		field = fields.get(row.book_type)
		if row.subject in books and offers.get(field) == OWN_BOOK:
			rows.append((row.subject, field, row.get("class"), row.item, None))

	prices = get_item_prices(list({row[3] for row in rows if row[3]}))
	for subject, field, class_name, item, round_1_price in rows:
		if class_name and item in prices:
			books[subject][field].append(
				{"class": class_name, "item": item, "item_price": round_1_price or prices[item]}
			)
	return [{"subject": subject, **book_fields} for subject, book_fields in books.items()]


def check_book_items(items, customer):
	"""An order may only hold books that Round 2 offers the school, at the price the school was shown."""
	little_champ = ssl.is_little_champ_school(customer)
	prices = {
		book["item"]: book["item_price"]
		for subject in get_books(little_champ=little_champ)
		for field in get_book_fields(little_champ)
		for book in subject[field]
	}
	for row in items or []:
		if row.get("item") and flt(row.get("qty")) > 0 and prices.get(row["item"]) != flt(row.get("rate")):
			frappe.throw(
				_("{0} is no longer offered for Round 2, or its price has changed. Refresh the page and choose the books again.").format(
					frappe.db.get_value("Item", row["item"], "item_name") or row["item"]
				)
			)


def keep_offered_books(selection, customer):
	"""The saved quantities without the books that Round 2 does not offer the school."""
	little_champ = ssl.is_little_champ_school(customer)
	offered = {
		(subject["subject"], book["class"], field)
		for subject in get_books(little_champ=little_champ)
		for field in get_book_fields(little_champ)
		for book in subject[field]
	}
	kept = []
	for row in selection or []:
		row = dict(row)
		for field in BOOK_TYPES:
			if (row.get("subject"), str(row.get("class_grade") or ""), field) not in offered:
				row[field] = 0
		if any(cint(row.get(field)) for field in BOOK_TYPES):
			kept.append(row)
	return kept


@frappe.whitelist()
def get_books_preview():
	"""For Round 2 Settings: the classes that have each book, per subject, as saved."""
	frappe.has_permission(SETTINGS, "read", throw=True)
	preview = get_program_preview(False)
	preview["little_champ"] = get_program_preview(True)
	return preview


def get_program_preview(little_champ):
	fields = get_book_fields(little_champ)
	offers = get_book_offers(little_champ=little_champ)
	return {
		"types": [{"label": BOOK_TYPES[field][0], "offer": offers.get(field)} for field in fields],
		"subjects": [
			{
				"subject": subject["subject"],
				"classes": [
					sorted({book["class"] for book in subject[field]}, key=ssl.class_sort_key) for field in fields
				],
			}
			for subject in get_books(little_champ=little_champ)
		],
	}


def get_variant_books():
	"""Book items made from an Item Template, as {name, subject code, class, kinds, little_champ}. The kinds are
	the values of the other attributes, such as "Pyqp - 2" or "Work Book"."""
	active = frappe.get_all("Item", filters={"variant_of": ["is", "set"], "disabled": 0}, pluck="name")
	if not active:
		return []
	attributes = defaultdict(dict)
	for row in frappe.get_all(
		"Item Variant Attribute",
		filters={"parenttype": "Item", "parent": ["in", active], "attribute_value": ["is", "set"]},
		fields=["parent", "attribute", "attribute_value"],
	):
		attributes[row.parent][row.attribute] = row.attribute_value
	abbrs = {row.name.lower(): row.abbr for row in frappe.get_all("School Subject", fields=["name", "abbr"])}
	books = []
	for name in sorted(attributes):
		values = attributes[name]
		for subject_attribute, class_attribute, little_champ in BOOK_ATTRIBUTES:
			subject, class_name = values.get(subject_attribute), values.get(class_attribute)
			if subject and class_name:
				books.append(
					frappe._dict(
						name=name,
						code=subject_code(subject, abbrs.get(subject.lower())),
						class_name=class_name,
						kinds={v for k, v in values.items() if k not in (subject_attribute, class_attribute)},
						little_champ=little_champ,
					)
				)
	return books


@frappe.whitelist()
def get_book_kinds():
	"""The kinds of book items to fill from, with how many items each has."""
	frappe.has_permission(SETTINGS, "write", throw=True)
	counts = defaultdict(int)
	for book in get_variant_books():
		for kind in book.kinds:
			counts[(kind, book.little_champ)] += 1
	return [
		{"kind": kind, "items": counts[(kind, little_champ)], "little_champ": little_champ}
		for kind, little_champ in sorted(counts)
	]


@frappe.whitelist()
def find_books(kind: str, subjects: str | list):
	"""The items of one kind for the given subjects, one per class, to fill the Round 2 Books table."""
	frappe.has_permission(SETTINGS, "write", throw=True)
	subjects = frappe.parse_json(subjects)
	abbrs = dict(
		frappe.get_all("School Subject", filters={"name": ["in", subjects]}, fields=["name", "abbr"], as_list=True)
	)
	names = {subject_code(name, abbr): name for name, abbr in abbrs.items()}
	# Item attributes and lists differ in capitals, such as "Junior Kg" and "Junior KG".
	classes = {name.lower(): name for name in frappe.get_all("Class", pluck="name")}
	found = {}
	for book in get_variant_books():
		if kind in book.kinds and book.code in names and book.class_name.lower() in classes:
			found.setdefault((names[book.code], classes[book.class_name.lower()]), book.name)
	prices = get_item_prices(list(found.values()))
	books = [
		{"subject": subject, "class": class_name, "item": item, "item_price": prices.get(item, 0)}
		for (subject, class_name), item in found.items()
	]
	books.sort(key=lambda row: (subjects.index(row["subject"]), ssl.class_sort_key(row["class"])))
	with_books = {row["subject"] for row in books}
	return {"books": books, "missing": [subject for subject in subjects if subject not in with_books]}


def require_submitted_registration(customer):
	"""Round 2 books are ordered for registered students, so the registration comes first."""
	if customer != ssl.get_session_school().name:
		frappe.throw(_("This order does not belong to your school."), frappe.PermissionError)
	school = frappe._dict(
		name=customer,
		academic_year=ssl.resolve_academic_year(
			frappe.db.get_value("Customer", customer, "custom_current_academic_year")
		),
	)
	if frappe.db.get_value(REGISTRATION, get_registration_name(school), "status") != "Submitted":
		frappe.throw(_("Submit your Round 2 registration before ordering Round 2 books."))


@frappe.whitelist()
def get_books_state():
	"""The Round 2 book order: whether it can be placed, what is saved and how many students there are."""
	school = get_school()
	doc = get_registration(school)
	counts = defaultdict(int)
	for row in doc.students if doc else []:
		counts[(row.subject, str(row.get("class") or ""))] += 1

	order = frappe.get_all(
		"Study Material Order",
		filters={"customer": school.name, "round": ROUND_2},
		fields=["name", "is_submitted"],
		order_by="creation desc",
		limit=1,
	)
	books = (
		frappe.get_all(
			"Books Selection CT",
			filters={"parent": order[0].name, "parenttype": "Study Material Order"},
			fields=["subject", "class_grade", *BOOK_TYPES],
			order_by="idx asc",
		)
		if order
		else []
	)
	submitted = bool(order and order[0].is_submitted)
	return {
		"can_order": bool(doc and doc.status == "Submitted"),
		"book_types": list(get_book_offers(little_champ=school.is_lc)),
		"counts": [
			{"subject": subject, "class": class_name, "students": count}
			for (subject, class_name), count in counts.items()
		],
		# An open order follows the books offered now. A submitted one stays as it was ordered.
		"books_selection": books if submitted else keep_offered_books(books, school.name),
		"submitted": submitted,
	}


# --------------------------------------------------------------------------------------------------
# Hall tickets
# --------------------------------------------------------------------------------------------------


def get_ticket_registrations(school, result=None):
	"""The registrations that give hall tickets: the school's submitted one, and those of its students."""
	docs = [get_registration(school)]
	docs += [frappe.get_doc(REGISTRATION, name) for name in get_student_registrations(school, result)]
	return [doc for doc in docs if doc and doc.status == "Submitted"]


def get_tickets(docs, class_name=None, results=None):
	"""One ticket per student over the registrations of one school, shaped like the Registered Students record
	the design reads. A student registered partly by the school and partly alone gets one ticket with it all."""
	doc = docs[0]
	little_champ = ssl.is_little_champ_school(doc.customer)
	dates = {
		subject["abbr"]: getdate(subject["exam_date"]) if subject["exam_date"] else None
		for subject in get_subjects(little_champ=little_champ)
	}
	code_field = "custom_school_code" if little_champ else "custom_ito_school_code"
	school_code = frappe.db.get_value("Customer", doc.customer, code_field) or doc.customer
	tickets = {}
	for row in (row for registration in docs for row in get_ticket_rows(registration)):
		if class_name and str(row.get("class")) != str(class_name):
			continue
		if results is not None and row.result not in results:
			continue
		ticket = tickets.setdefault(
			row.result,
			frappe._dict(
				name=row.result,
				school=doc.customer,
				full_name=doc.customer_name,
				ito_school_code=school_code,
				student_name=row.student_name,
				roll_no=row.roll_no,
				academic_year=doc.academic_year,
				round_2_exams={},
				round_2_subjects={},
				subjects_registered=[],
				**{"class": row.get("class")},
			),
		)
		ticket.round_2_exams[row.abbr] = dates.get(row.abbr)
		ticket.round_2_subjects[row.abbr] = row.subject
		# The Little Champ design lists the exams from here.
		ticket.subjects_registered.append(frappe._dict(subject=row.subject, abbr=row.abbr))
	return sorted(
		tickets.values(), key=lambda t: [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", (t.roll_no or t.name).lower())]
	)


def get_ticket_rows(doc):
	"""A student's own registration counts only the subjects that are paid for."""
	return [row for row in doc.students if row.fee_covered or not doc.student_result]


@frappe.whitelist()
def get_hall_ticket_students(selected_class: str | None = None):
	"""The Round 2 side of the Hall Tickets page, in the shape of its Round 1 call."""
	school = get_school()
	docs = get_ticket_registrations(school)
	classes = sorted(
		{str(row.get("class") or "") for doc in docs for row in get_ticket_rows(doc)} - {""}, key=ssl.class_sort_key
	)
	return {
		"success": True,
		"school": school.customer_name,
		"program": "little_champ" if school.is_lc else "ito",
		"classes": classes,
		"students": [
			{
				"name": ticket.name,
				"roll_no": ticket.roll_no,
				"student_name": ticket.student_name,
				"class": ticket["class"],
				"subjects": list(ticket.round_2_exams),
			}
			for ticket in (get_tickets(docs, selected_class) if docs and selected_class else [])
		],
		"exam_dates": [
			{
				"code": subject["abbr"],
				"label": subject["name"],
				"date": frappe.utils.formatdate(subject["exam_date"], "dd-mm-yyyy") if subject["exam_date"] else "",
			}
			for subject in get_subjects(little_champ=school.is_lc)
		],
	}


@frappe.whitelist()
def download_hall_tickets(
	names: str | list | None = None, selected_class: str | None = None, registration: str | None = None
):
	"""Round 2 tickets as one PDF. `registration` is for the desk; a school only ever gets its own."""
	if registration:
		doc = frappe.get_doc(REGISTRATION, registration)
		doc.check_permission("read")
		docs = [doc] if doc.status == "Submitted" else []
	else:
		docs = get_ticket_registrations(get_school())
	if not docs:
		frappe.throw(_("Submit the Round 2 registration before printing hall tickets."))

	results = json.loads(names) if isinstance(names, str) and names else names
	print_tickets(get_tickets(docs, selected_class, results or None))


def print_tickets(tickets):
	from ito_customization.ito_customization.doc_events.hall_ticket import (
		DEFAULT_FORMAT,
		LITTLE_CHAMP_FORMAT,
		render_tickets,
	)

	if not tickets:
		frappe.throw(_("No students selected."))
	design = LITTLE_CHAMP_FORMAT if ssl.is_little_champ_school(tickets[0].school) else DEFAULT_FORMAT
	render_tickets({design: tickets}, label=_("Round 2"), filename="round-2-hall-tickets.pdf")
