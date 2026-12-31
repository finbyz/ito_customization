"""Compare a scanned School Registration Form with ERP and, after a person approved it, update the school.

A school that ERP does not have is created when the form is scanned, with its address. Everything else waits
for the approval. Address, principal and teachers are saved with the functions of the school portal and the bulk import, so
that all three ways give the same records. The state of an existing school is never changed, because the
school code follows the state. The invoices and the Sales Order are drafts and no payment is ever booked here.
"""

import re

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, now_datetime, nowdate, strip_html, validate_email_address

from ito_customization.ito_customization import api, book_order_scan
from ito_customization.ito_customization import registration_form_reader as form_reader
from ito_customization.ito_customization import registration_payment as payment
from ito_customization.ito_customization.bulk_registration_import import (
	SLOT_FIELDS,
	SLOT_LETTERS,
	STATE_ALIASES,
	_exams_summary_doc,
	_merge_staff,
	_mobile,
	_own_row,
)
from ito_customization.ito_customization.doc_events.customer import STATE_NAME_TO_CODE
from ito_customization.ito_customization.doctype.registered_students.student_import import PRINTED_CODES
from ito_customization.ito_customization.manual_registration_invoice import (
	PAYMENT_MODES,
	_find_manual_invoice,
	_get_receivable_account,
	_set_payment_fields,
)
from ito_customization.ito_customization.portal_billing import billing_access
from ito_customization.ito_customization.registration_scan import DOCTYPE, is_gstin, is_running
from ito_customization.ito_customization.school_lookup import CODE_FIELDS, name_likeness, school_codes
from ito_customization.ito_customization.school_student_list import get_fee_basis

CODES_AHEAD = 100  # a new code further above the last one of its state is more likely read wrong

# Detail of the school: field on the Customer or its Address, field of the form.
CHANGES = {
	"Customer.customer_name": ("School Name", "form_school_name"),
	"Customer.custom_board": ("Board", "form_board"),
	"Customer.custom_student_strength": ("Total Student Strength", "form_student_strength"),
	"Customer.custom_district": ("District", "form_district"),
	"Customer.custom_taluka": ("Taluka", "form_taluka"),
	"Customer.gstin": ("GST No.", "form_gstin"),
	"Address.address_line1": ("Address", "form_address"),
	"Address.city": ("City / Town", "form_city"),
	"Address.pincode": ("Pin Code", "form_pincode"),
	"Address.phone": ("School Phone", "form_phone"),
	"Address.email_id": ("School E-mail", "form_email"),
}


# ---------------------------------------------------------------- comparing

def compare_with_erp(doc) -> None:
	"""Fill what ERP has now beside the form. Runs on every save, so it follows the chosen school."""
	school = frappe.get_doc("Customer", doc.customer) if doc.customer else None
	doc.exam_schedule = doc.exam_schedule or default_schedule(doc.customer)
	doc.academic_year = frappe.db.get_value("Yearly Exam Date", doc.exam_schedule, "academic_year") if doc.exam_schedule else None
	notes = []
	compare_details(doc, school)
	compare_teachers(doc, school)
	compare_exams(doc, notes)
	if school:
		check_school(doc, school, notes)
	else:
		check_new_school(doc, notes)
	if doc.customer and doc.create_book_order and doc.book_reading and (order := book_order_scan.open_order(doc.customer)):
		notes.append(_("The school already has the open book order {0}. Untick Create Study Material Order if this is the same order").format(order))
	invoice = fee_invoice(doc.customer) if doc.customer else None
	if invoice:
		notes.append(_("The school already has a registration invoice: {0}. No second one can be made here").format(invoice))
	points = [line for line in (doc.review_notes or "").splitlines() if line.strip()]
	doc.open_points = len(points) + len(dict.fromkeys(notes))
	if not invoice:
		check_fee(doc, notes)  # the same for every form and only about the invoice, so not a point to check
	doc.erp_notes = "\n".join(dict.fromkeys(notes))


def default_schedule(customer: str | None, academic_year: str | None = None) -> str | None:
	"""The schedule the school already uses, else the newest one, as on the school portal."""
	year = {"academic_year": academic_year} if academic_year else {}
	used = frappe.get_all("Exams Summary", {"customer": customer, "is_little_champ": 0, "is_wof": 0}, pluck="exam_detail") if customer else []
	if year:
		used = [name for name in used if name and frappe.db.get_value("Yearly Exam Date", name, "academic_year") == academic_year]
	return next(filter(None, used), None) or frappe.db.get_value(
		"Yearly Exam Date", {"docstatus": 1, "is_little_champ": 0, **year}, "name", order_by="creation desc")


def plain(value) -> str:
	return re.sub(r"[^a-z0-9@]", "", str(value or "").lower())


def compare_details(doc, school) -> None:
	"""The rows a person can tick. A tick stays as long as the value on the form stays."""
	chosen = {row.target: (row.on_form, row.in_erp, row.use_form) for row in doc.changes}
	doc.set("changes", [])
	if not school:
		return
	address = school_address(school.name)
	for target, (label, field) in CHANGES.items():
		doctype, fieldname = target.split(".")
		source = school if doctype == "Customer" else address
		on_form = str(doc.get(field) or "").strip()
		in_erp = str((source.get(fieldname) if source else None) or "").strip()
		if in_erp == "0":
			in_erp = ""
		if not on_form or on_form == "0" or plain(on_form) == plain(in_erp):
			continue
		if target == "Customer.gstin" and not is_gstin(on_form):
			continue
		before = chosen.get(target)
		use_form = before[2] if before and before[:2] == (on_form, in_erp) else int(not in_erp)
		doc.append("changes", {"target": target, "field_label": _(label), "in_erp": in_erp, "on_form": on_form, "use_form": use_form})


def school_address(customer: str):
	"""The address the portal updates for this school."""
	name = frappe.db.exists("Address", {"address_title": customer})
	return frappe.get_doc("Address", name) if name else None


def compare_teachers(doc, school) -> None:
	current = {}
	for row in school.custom_school_teacher_details if school else []:
		name = frappe.db.get_value("Teacher", row.name1, "name1") or row.name1
		current[row.subject] = ", ".join(filter(None, (name, row.phone_number, row.email_id)))
	for row in doc.teachers:
		row.in_erp = current.get(row.role)


def compare_exams(doc, notes: list[str]) -> None:
	summary = frappe.db.get_value("Exams Summary", summary_filters(doc)) if doc.customer else None
	existing = own_rows(frappe.get_doc("Exams Summary", summary)) if summary else []
	dates = schedule_dates(doc.exam_schedule)
	codes = {name: (abbr or "").upper() for name, abbr in frappe.get_all("School Subject", fields=["name", "abbr"], as_list=True)}
	doc.total_students = sum(cint(row.students) for row in doc.classes)
	listed = {row.subject for row in doc.subjects}
	for row in doc.classes:
		if row.subject not in listed:  # a line added by hand
			doc.append("subjects", {"subject": row.subject})
			listed.add(row.subject)
	other_dates = []
	for row in doc.subjects:
		row.students = sum(cint(line.students) for line in doc.classes if line.subject == row.subject)
		row.exam_date = (dates.get(row.subject) or {}).get(row.slot)
		saved = [line for line in existing if line.subject == row.subject]
		in_erp = sum(cint(line.no_of_students) for line in saved)
		row.in_erp = ", ".join(filter(None, (
			_("{0} students").format(in_erp),
			frappe.format(saved[0].slot_date, "Date") if saved[0].slot_date else None,
		))) if saved else None
		if in_erp and row.students and in_erp != row.students:
			notes.append(_("{0}: ERP has {1} students, the {2} on this form replace them").format(row.subject, in_erp, row.students))
		if doc.exam_schedule and row.subject not in dates:
			notes.append(_("{0} is not in exam schedule {1}").format(row.subject, doc.exam_schedule))
		if row.students and not row.slot:
			notes.append(_("{0}: choose the slot").format(row.subject))
		printed = printed_date(codes.get(row.subject), row.slot)
		if printed and row.exam_date and (getdate(row.exam_date).day, getdate(row.exam_date).month) != printed:
			other_dates.append(_("{0} form {1:02d}-{2:02d}, ERP {3}").format(codes[row.subject], *printed, getdate(row.exam_date).strftime("%d-%m")))
	if other_dates:
		notes.append(_("The printed exam date differs from the exam schedule, the date in ERP is used: {0}").format("; ".join(other_dates)))
	left = sorted({line.subject for line in existing} - listed)
	if left:
		notes.append(_("ERP also has students for {0}, which are not on this form. They stay").format(", ".join(left)))


def printed_date(code: str | None, slot: str | None) -> tuple[int, int] | None:
	printed = form_reader.PRINTED_DATES.get(code)
	letters = "ABC"[-len(printed):] if printed else ""
	return printed[letters.index(slot)] if slot and slot in letters else None


def schedule_dates(exam_schedule: str | None) -> dict:
	"""{School Subject: {slot letter: date}} of the ITO exams."""
	if not exam_schedule:
		return {}
	return {
		row.subject: {letter: row.get(f"tg_date_{number}") for letter, number in SLOT_LETTERS.items()}
		for row in frappe.get_doc("Yearly Exam Date", exam_schedule).target_dates
		if row.subject and not row.for_chitrakala and not row.is_little_champ
	}


def summary_filters(doc) -> dict:
	return {"customer": doc.customer, "exam_detail": doc.exam_schedule, "is_wof": 0, "is_little_champ": 0}


def own_rows(summary) -> list:
	return [row for row in summary.exam_summary if _own_row(row, frappe._dict(is_lc=False))]


def check_school(doc, school, notes: list[str]) -> None:
	if problem := wrong_program(school):
		notes.append(problem)
	if doc.form_school_code and doc.form_school_code not in school_codes(school.name):
		notes.append(_("The form is from school code {0}, the chosen school is {1}").format(doc.form_school_code, school.name))
	if doc.form_school_name and name_likeness(doc.form_school_name, school.customer_name) < 0.7:
		notes.append(_("The school name on the form, {0}, differs from {1}").format(doc.form_school_name, school.customer_name))
	state = known_state(doc.form_state)
	if doc.form_state and state != school.custom_state:
		notes.append(_("State on the form: {0}, in ERP: {1}. It is not changed, because the school code follows the state").format(doc.form_state, school.custom_state or _("empty")))
	for row in doc.teachers:
		if row.save_teacher and row.in_erp and plain(row.teacher_name) != plain(row.in_erp.split(", ")[0]):
			notes.append(_("{0}: {1} replaces {2}").format(row.role, row.teacher_name, row.in_erp.split(", ")[0]))
	if get_fee_basis(school.name)["has_list"]:
		notes.append(_("This school has a student list in ERP. Its numbers of students and its fee come from that list, not from this form"))
	others = frappe.get_all(DOCTYPE, {"customer": school.name, "name": ["!=", doc.name], "status": ["!=", "Draft"]}, pluck="name")
	if others:
		notes.append(_("Another registration form was scanned for this school: {0}").format(", ".join(others)))


def wrong_program(school) -> str | None:
	if school.custom_is_little_champ or school.custom_is_wof:
		return _("{0} is a {1} school, this form is for ITO schools").format(school.name, _("Little Champ") if school.custom_is_little_champ else _("WOF"))
	if school.custom_customer_category and school.custom_customer_category != "School Customer":
		return _("{0} is not a school").format(school.name)


def check_new_school(doc, notes: list[str]) -> None:
	if doc.form_school_code:
		notes.append(_("No school has the code {0} on the form. Choose the school, or empty the School Code when it is a new school").format(doc.form_school_code))
	else:
		notes.append(_("The form has no school code. Approving creates a new school"))
	same = frappe.get_all(DOCTYPE, {
		"form_school_name": doc.form_school_name, "customer": ["is", "not set"], "status": "To Review", "name": ["!=", doc.name],
	}, pluck="name") if doc.form_school_name else []
	if same:
		notes.append(_("Another form with this school name is waiting: {0}. Approve only one of them as a new school").format(", ".join(same)))
	if not known_state(doc.form_state):
		notes.append(_("State {0} is not known. A new school needs its state, the school code is made from it").format(doc.form_state or ""))


def known_state(value) -> str | None:
	text = " ".join(str(value or "").replace("&", "and").split()).lower()
	return {**STATE_ALIASES, **{name.lower(): name for name in STATE_NAME_TO_CODE}}.get(text)


def check_fee(doc, notes: list[str]) -> None:
	rate = flt(payment._get_registration_fee_rate("INR", form_name=payment.PAGE))
	if rate and rate != form_reader.PRINTED_FEE and doc.total_students:
		paid = max(0, doc.total_students - cint(doc.free_registrations))
		notes.append(_("The form asks ₹{0} per registration, ERP charges ₹{1}. The invoice will be ₹{2} for {3} registrations, by the form it is ₹{4}").format(
			form_reader.PRINTED_FEE, cint(rate), cint(paid * rate), paid, paid * form_reader.PRINTED_FEE))


def fee_invoice(customer: str) -> str | None:
	"""A registration invoice that is not cancelled, also a draft."""
	company, item, _rate = fee_settings()
	found = frappe.get_all("Sales Invoice", [
		["customer", "=", customer], ["company", "=", company], ["docstatus", "<", 2], ["Sales Invoice Item", "item_code", "=", item],
	], pluck="name", limit=1)
	return found[0] if found else None


def fee_settings() -> tuple[str, str, float]:
	"""Company, item and rate of the ITO registration fee, as on the school portal."""
	company = payment._get_razorpay_settings(form_name=payment.PAGE)[0].company
	item = payment._get_registration_fee_item(company=company, form_name=payment.PAGE)
	rate = flt(payment._get_registration_fee_rate("INR", form_name=payment.PAGE))
	if not item or rate <= 0:
		frappe.throw(_("The registration fee item or its rate is not set in ERP."))
	return company, item, rate


# ---------------------------------------------------------------- approving

@frappe.whitelist(methods=["POST"])
def approve(scan: str, create_school: int = 0) -> dict:
	"""Save the checked form on the school. Everything is saved, or nothing when one part fails; only a
	teacher that cannot be saved is left out, with a note."""
	doc = frappe.get_doc(DOCTYPE, scan, for_update=True)
	doc.check_permission("write")
	if doc.status != "To Review":
		frappe.throw(_("Only a scanned form that is waiting for review can be approved."))
	if is_running(scan):
		frappe.throw(_("The form is being read again. Wait until the scan is finished."))
	check_before_approval(doc, cint(create_school))

	new = not doc.customer
	if new:
		doc.customer = new_school(doc).name
	school = update_school(doc)
	notes = [_("School {0} was created").format(school.name)] if new else []
	save_address(doc, school, new, notes)
	save_teachers(doc, school.name, notes)
	save_exams(doc, school.name, notes)
	order = save_book_order(doc, notes) if doc.create_book_order and doc.book_reading else None

	doc.db_set({
		"study_material_order": order,
		"customer": school.name, "customer_name": frappe.db.get_value("Customer", school.name, "customer_name"),
		"status": "Approved", "approved_by": frappe.session.user, "approved_on": now_datetime(),
	})
	notes += draft_invoice(doc)
	doc.db_set("approval_notes", "\n".join(notes) or None)
	doc.add_comment("Info", _("approved this form"))
	return {"customer": school.name, "notes": notes}


@frappe.whitelist(methods=["POST"])
def approve_if_clear(scan: str) -> dict:
	"""For approving many forms at once: {"customer"}, or {"left": why} when a person has to look at the form."""
	doc = frappe.get_doc(DOCTYPE, scan, for_update=True)
	doc.check_permission("write")
	if doc.status != "To Review" or is_running(scan):
		return {"left": _("It is not waiting for review")}
	doc.save()  # compares with what ERP has now
	if not doc.customer:
		return {"left": _("It is a new school")}
	if doc.open_points:
		return {"left": _("It has {0} point(s) to check").format(doc.open_points)}
	frappe.db.savepoint("approve_if_clear")
	try:
		return approve(scan)
	except frappe.ValidationError as exc:
		frappe.db.rollback(save_point="approve_if_clear")
		frappe.clear_last_message()
		return {"left": strip_html(str(exc))}


def check_before_approval(doc, create_school: int) -> None:
	if doc.customer:
		school = frappe.get_doc("Customer", doc.customer)
		school.check_permission("write")
		if problem := wrong_program(school):
			frappe.throw(problem)
	else:
		frappe.has_permission("Customer", "create", throw=True)
		if not create_school:
			frappe.throw(_("Choose the school, or confirm that a new one is created."))
		if doc.form_school_code:
			frappe.throw(_("No school has the code {0}. Choose the school, or empty the School Code when it is a new school.").format(doc.form_school_code))
		if not doc.form_school_name or not known_state(doc.form_state):
			frappe.throw(_("A new school needs a School Name and a State that ERP knows."))
	if not doc.exam_schedule:
		frappe.throw(_("Choose the Exam Schedule."))
	dates = schedule_dates(doc.exam_schedule)
	for row in doc.subjects:
		if row.students and (not row.slot or row.subject not in dates):
			frappe.throw(_("{0}: choose a slot, and make sure that the subject is in exam schedule {1}.").format(row.subject, doc.exam_schedule))
	if cint(doc.written_registrations) > 0 and not any(cint(row.students) for row in doc.classes):
		frappe.throw(_("The form shows {0} registrations, but no students were read. Fill in Students per Class, or scan the form again. If the form really has no students, set Total Registrations Written to 0.").format(doc.written_registrations))
	lines = [(row.subject, row.get("class")) for row in doc.classes]
	double = next((line for line in lines if lines.count(line) > 1), None)
	if double:
		frappe.throw(_("{0}, class {1} stands in the table twice.").format(*double))


def create_school_on_scan(doc, code: str | None, notes: list[str]) -> str | None:
	"""The school of a form that ERP does not have yet. None, with a note, when it may be a school ERP does
	have: a code with one digit read wrong would give a second record of the same school."""
	if not frappe.has_permission("Customer", "create"):
		return None
	if problem := new_school_problem(doc, code):
		notes.append(problem)
		return None
	school = new_school(doc, code)
	save_address(doc, school, True, notes)
	notes.append(_("New school {0} was created from this form. Compare its code, name and state with the form").format(school.name))
	return school.name


def new_school_problem(doc, code: str | None) -> str | None:
	state = known_state(doc.form_state)
	if not doc.form_school_name or not state:
		return _("No school was created, the School Name or the State could not be read")
	prefix = STATE_NAME_TO_CODE[state]
	if code:
		number = re.fullmatch(rf"{prefix}(\d{{4}})", code)
		if not number:
			return _("No school was created, the code {0} does not fit the state {1}").format(code, state)
		if any(frappe.db.exists("Customer", {field: code}) for field in CODE_FIELDS):
			return _("No school was created, more than one school has the code {0}").format(code)
		used = [re.fullmatch(rf"{prefix}(\d{{4}})", name) for name in frappe.get_all("Customer", {"name": ["like", f"{prefix}%"]}, pluck="name")]
		last = max((int(found.group(1)) for found in used if found), default=0)
		if int(number.group(1)) > last + CODES_AHEAD:
			return _("No school was created, the code {0} is far above the last one, {1}{2:04d}. It may be read wrong").format(code, prefix, last)
	for row in frappe.get_all("Customer", {
		"custom_customer_category": "School Customer", "custom_is_little_champ": 0, "custom_is_wof": 0,
	}, ["name", "customer_name"], limit=0):
		likeness = name_likeness(doc.form_school_name, row.customer_name)
		# Schools of one group have like names, so with a code of its own only nearly the same name counts.
		nearly = code and likeness > 0.85 and len(row.name) == len(code) and sum(a != b for a, b in zip(row.name, code, strict=True)) <= 2
		if nearly or (not code and likeness > 0.7):
			return _("No school was created, {0} {1} may be the same school. Choose it as School if it is").format(row.name, row.customer_name)
	return None


def new_school(doc, code: str | None = None):
	school = frappe.new_doc("Customer")
	school.custom_ito_school_code = code
	school.update({
		"customer_name": doc.form_school_name,
		"customer_type": "School" if frappe.db.exists("Customer Type", "School") else "Company",
		"custom_customer_category": "School Customer",
		"custom_country": "India",
		"custom_state": known_state(doc.form_state),
		"custom_board": doc.form_board,
		"custom_student_strength": doc.form_student_strength,
		"custom_district": doc.form_district,
		"custom_taluka": doc.form_taluka,
	})
	if doc.form_gstin and is_gstin(doc.form_gstin):
		set_gstin(school, doc.form_gstin)
	school.insert(ignore_permissions=True)  # the callers checked the right to create a school
	return school


def update_school(doc):
	school = frappe.get_doc("Customer", doc.customer)
	for target, value in ticked(doc, "Customer").items():
		if target == "gstin":
			set_gstin(school, value)
		else:
			school.set(target, value)
	set_registration(doc, school)
	school.save(ignore_permissions=True)
	return school


def ticked(doc, doctype: str) -> dict:
	return {row.target.split(".")[1]: row.on_form for row in doc.changes if row.use_form and row.target.startswith(f"{doctype}.")}


def set_gstin(school, gstin: str) -> None:
	school.gstin = gstin
	if school.gst_category in (None, "", "Unregistered"):
		school.gst_category = "Registered Regular"


def set_registration(doc, school) -> None:
	school.custom_registration_date = school.custom_registration_date or nowdate()
	school.custom_current_academic_year = doc.academic_year or school.custom_current_academic_year
	for row in doc.subjects:
		code = (frappe.db.get_value("School Subject", row.subject, "abbr") or "").upper()
		code = "ABACUS" if row.subject == PRINTED_CODES["ABACUS"] else code
		if row.students and code in SLOT_FIELDS:
			school.set(SLOT_FIELDS[code], row.slot)


def save_address(doc, school, new: bool, notes: list[str]) -> None:
	form = {target.split(".")[1]: doc.get(field) for target, (_label, field) in CHANGES.items() if target.startswith("Address.")}
	values = {field: value for field, value in form.items() if value} if new else ticked(doc, "Address")
	if values.get("email_id") and not validate_email_address(values["email_id"]):
		values.pop("email_id")
	if not re.fullmatch(r"\d{6}", values.get("pincode") or ""):
		values.pop("pincode", None)
	if not values:
		return
	address = school_address(school.name) or frappe._dict()
	merged = {field: values.get(field) or address.get(field) for field in form}
	if not merged["address_line1"] or not merged["city"]:
		notes.append(_("The address was not saved, address and city are both needed"))
		return
	api.create_or_update_address(school.name, {
		"school_address": merged["address_line1"], "city": merged["city"], "pincode": merged["pincode"],
		"state": address.get("state") or school.custom_state, "taluka": school.custom_taluka, "district": school.custom_district,
	})
	contact = {field: values[field] for field in ("phone", "email_id") if values.get(field)}
	if contact:
		address = school_address(school.name)
		address.update(contact)
		address.save(ignore_permissions=True)


def save_teachers(doc, customer: str, notes: list[str]) -> None:
	staff, roles = {}, {}
	for row in doc.teachers:
		name = " ".join((row.teacher_name or "").split())
		if not row.save_teacher or not name:
			continue
		email = (row.email or "").strip().lower()
		person = (plain(name), email or plain(row.mobile))
		if person in roles:  # ERP keeps one role for each teacher
			notes.append(_("{0} is saved once, as {1}. The form also has this teacher for {2}").format(name.title(), roles[person], row.role))
			continue
		roles[person] = row.role
		staff[row.role] = {
			"name": name.title(), "role": row.role, "mobile": _mobile(row.mobile)[0],
			"email": email if email and validate_email_address(email) else None,
		}
	if not staff:
		return
	if staff.get("Principal"):
		api.create_or_update_principal(staff["Principal"], customer)
	skipped = []
	api.create_or_update_teachers(_merge_staff(customer, staff), customer, skipped=skipped)
	notes += [strip_html(text) for text in skipped]


def save_exams(doc, customer: str, notes: list[str]) -> None:
	"""The subjects of the form replace the same subjects in ERP. Other subjects and other forms stay."""
	lines = [row for row in doc.classes if row.students]
	if not lines:
		return
	if get_fee_basis(customer)["has_list"]:
		notes.append(_("The numbers of students were not changed, they come from the student list of the school"))
		return
	context = frappe._dict(exam_detail=doc.exam_schedule, is_lc=False)
	summary = _exams_summary_doc(customer, context)
	subjects = {row.subject: row for row in doc.subjects}
	replaced = {id(row) for row in own_rows(summary) if row.subject in subjects}
	kept = [row.as_dict(no_default_fields=True) for row in summary.exam_summary if id(row) not in replaced]
	summary.set("exam_summary", kept)
	for row in lines:
		summary.append("exam_summary", {
			"form_type": "ITO Registration", "subject": row.subject, "class": row.get("class"), "no_of_students": row.students,
			"teacher_name": row.teacher_name, "whatsapp_no": _mobile(row.mobile)[0], "slot_date": subjects[row.subject].exam_date,
		})
	summary.save(ignore_permissions=True)


# ---------------------------------------------------------------- books

def save_book_order(doc, notes: list[str]) -> str:
	"""The books on the form as an open Study Material Order, which has its own points to check."""
	file_doc = frappe.get_doc("File", frappe.db.get_value("File", {
		"file_url": doc.scan_file, "attached_to_doctype": DOCTYPE, "attached_to_name": doc.name,
	}) or {"file_url": doc.scan_file})
	order = book_order_scan.create_order(doc.customer, doc.academic_year, file_doc, book_order_scan.load_units(doc.book_reading), doc.name)
	saved = frappe.db.get_value("Study Material Order", order, ["total_copies", "scan_status", "sales_order", "sales_invoice"], as_dict=True)
	notes.append(_("Study Material Order {0} was created with {1} copies").format(order, saved.total_copies) + (
		", " + _("it has points to check") if saved.scan_status == "Needs Review" else ""))
	if saved.sales_order:
		notes.append(_("Draft Sales Order {0} and draft invoice {1} were created for the books").format(saved.sales_order, saved.sales_invoice))
	return order


@frappe.whitelist(methods=["POST"])
def create_book_order(scan: str) -> str:
	"""The book order of an approved form that was approved without it."""
	doc = frappe.get_doc(DOCTYPE, scan, for_update=True)
	doc.check_permission("write")
	if doc.status != "Approved" or not doc.book_reading:
		frappe.throw(_("Only an approved form with book order pages can give a Study Material Order."))
	if doc.study_material_order:
		frappe.throw(_("Study Material Order {0} was already created from this form.").format(doc.study_material_order))
	order = save_book_order(doc, [])
	doc.db_set("study_material_order", order)
	return order


# ---------------------------------------------------------------- invoice

@frappe.whitelist(methods=["POST"])
def create_invoice(scan: str) -> str:
	"""The draft registration invoice of an approved form. Accounts submits it and books the payment."""
	doc = frappe.get_doc(DOCTYPE, scan, for_update=True)
	doc.check_permission("read")
	frappe.has_permission("Sales Invoice", "create", throw=True)
	if doc.status != "Approved":
		frappe.throw(_("Approve the form first."))
	return make_invoice(doc)


def draft_invoice(doc) -> list[str]:
	"""The draft invoice made with the approval. A problem with it never stops the approval: the button
	Create Draft Invoice stays on the form."""
	if not sum(cint(row.students) for row in doc.classes):
		return []
	frappe.db.savepoint("draft_invoice")
	try:
		company, item, _rate = fee_settings()
		with billing_access(doc.customer, company, [item]):
			notes = [_("Draft registration invoice {0} was created").format(make_invoice(doc))]
		students, written = sum(cint(row.students) for row in doc.classes), cint(doc.written_registrations)
		if written and written != students:
			notes.append(_("The form says {0} registrations, {1} are saved. Compare the invoice with the form before it is submitted").format(written, students))
		return notes
	except Exception as exc:
		frappe.db.rollback(save_point="draft_invoice")
		frappe.clear_last_message()
		if not isinstance(exc, frappe.ValidationError):
			frappe.log_error(frappe.get_traceback(), "Registration Invoice")
		return [_("No registration invoice was created: {0}").format(strip_html(str(exc)))]


def make_invoice(doc) -> str:
	if invoice := fee_invoice(doc.customer):
		frappe.throw(_("The school already has a registration invoice: {0}.").format(invoice))
	company, item, rate = fee_settings()
	due = payment.list_fee_due(doc.customer, company, item)  # None when the school has no student list
	quantity = sum(cint(row.students) for row in doc.classes) - cint(doc.free_registrations) if due is None else due
	if quantity <= 0:
		frappe.throw(_("No registration fee is due."))

	defaults = frappe.db.get_value("Company", company, ["default_income_account", "default_expense_account", "cost_center"], as_dict=True)
	invoice = frappe.new_doc("Sales Invoice")
	invoice.update({
		"customer": doc.customer, "company": company, "currency": "INR", "selling_price_list": "Standard Selling",
		"due_date": nowdate(), "debit_to": _get_receivable_account(doc.customer, company),
		"remarks": _("School Registration Scan {0}").format(doc.name),
	})
	invoice.append("items", {
		"item_code": item, "qty": quantity, "rate": rate, "price_list_rate": rate, "cost_center": defaults.cost_center,
		"income_account": defaults.default_income_account, "expense_account": defaults.default_expense_account,
	})
	set_payment(doc, invoice, company, item)
	invoice.insert()
	doc.db_set("sales_invoice", invoice.name)
	return invoice.name


def set_payment(doc, invoice, company: str, item: str) -> None:
	"""The payment written on the form, for Accounts to compare with the bank."""
	mode = next((key for key, (label, *_fields) in PAYMENT_MODES.items() if label == doc.payment_mode), None)
	if not mode:
		return
	_label, input_field, _invoice_field = PAYMENT_MODES[mode]
	details = {
		"dd_no": "", "utr_no": "", "transaction_id": "", "upi_ref": "", input_field: doc.payment_reference or "",
		"bank_name": doc.paid_to_bank if mode == "cash" else doc.payment_bank, "date": doc.payment_date or nowdate(),
	}
	if doc.payment_reference:
		_find_manual_invoice(doc.customer, company, item, mode, details)  # stops when another invoice has this reference
	_set_payment_fields(invoice, mode, details, doc.payment_amount)
	if not doc.payment_date:
		invoice.custom_date = None
