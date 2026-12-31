"""Scan a filled School Registration Form into a School Registration Scan, for a person to check.

The pages are recognised and straightened without AI (registration_form_reader), which also tells which
boxes have writing and which exam date is ticked. The School Registration AI Agent reads the numbers, the
names and the school and payment details. Boxes, written totals and amounts are then compared and
everything that does not fit is noted. Nothing is saved on the school here, see registration_approval.
Book order pages in the same file are read by the Book Order agent and kept for the order that is made
when the form is approved.
"""

import base64
import hashlib
import itertools
import re

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, nowdate, validate_email_address

from ito_customization.ito_customization import book_form_reader, book_order_scan
from ito_customization.ito_customization import registration_form_reader as form_reader
from ito_customization.ito_customization.book_order_scan import LOW_DPI, as_number, split_sheet
from ito_customization.ito_customization.bulk_registration_import import _mobile
from ito_customization.ito_customization.doctype.registered_students.student_import import (
	detect_rotation,
	ensure_db_connection,
	get_subject_master,
	resolve_class,
	resolve_printed_subject,
	rotate_image,
	subject_index,
	summarise_usage,
)
from ito_customization.ito_customization.omr_scan import (
	RUNNING,
	STATE_TTL,
	account_problem,
	ai_cost,
	as_dict,
	count_pages,
	get_scan_file,
	is_landscape,
	page_image,
)
from ito_customization.ito_customization.registration_agent_setup import PAYMENT_FIELDS, SCHOOL_FIELDS, SYSTEM_PROMPT
from ito_customization.ito_customization.school_lookup import clean_code, find_school, suggest_school

DOCTYPE = "School Registration Scan"
MAX_PAGES = 12             # with the book order form of the same school
SPREAD_SIDE = 3300         # long side of a page before it is recognised; an A3 sheet holds two pages
JOB = "ito_customization.ito_customization.registration_scan.scan_form"
JOB_TIMEOUT = 1800
UNUSUAL_STUDENTS = 400     # more students than this in one class are worth a second look
MAX_SECOND_LOOKS = 6       # tables of one page that are read again when they do not add up

PAGE_CONTENT = {
	"reg_details": "school details and teachers", "reg_exams_1": "ISO, IMO, EIO and GKIO",
	"reg_exams_2": "ICO, IDO, NESO, NSSO, NHO and NLRO", "reg_payment": "CIO, fee and payment",
}
PAGE_FIELDS = {"reg_details": SCHOOL_FIELDS, "reg_payment": PAYMENT_FIELDS}  # what can stand on which page
PAYMENT_MODES = {"DD": "Demand Draft (DD)", "NEFT": "NEFT/RTGS", "CASH": "Cash Deposit", "QR": "QR Code / UPI"}
BANKS = {"SBI": "SBI", "HDFC": "HDFC", "CANARA": "Canara Bank"}
OTHER_PRINTS = {"AO": [str(number) for number in range(1, 13)]}  # tables that only another print of the form has
ROLES = {"PRINCIPAL": "Principal", "OVERALL": "Overall Coordinator"}
DETAILS = {  # field of the AI reading: field of the scan
	"school_name": "form_school_name", "address": "form_address", "city": "form_city", "taluka": "form_taluka",
	"district": "form_district", "state": "form_state", "pincode": "form_pincode", "gstin": "form_gstin",
	"board_other": "form_board_other", "phone_2": "form_phone_2", "school_email": "form_email",
	"running_classes": "form_running_classes", "ito_coordinator": "ito_coordinator",
	"payment_reference": "payment_reference", "payment_bank": "payment_bank",
}
UNSURE = {
	**DETAILS, "school_code": "form_school_code", "board": "form_board", "phone_1": "form_phone",
	"student_strength": "form_student_strength", "grand_total": "written_registrations",
	"free_registrations": "free_registrations", "total_amount": "written_amount", "payment_mode": "payment_mode",
	"payment_date": "payment_date", "payment_amount": "payment_amount", "paid_to_bank": "paid_to_bank",
}


@frappe.whitelist(methods=["POST"])
def start_scan(file_name: str, customer: str | None = None, scan: str | None = None) -> dict:
	"""Read an uploaded form in the background, into a new record or once more into the given one."""
	get_agent_name()
	file_doc = get_scan_file(file_name)
	pages = count_pages(file_doc, MAX_PAGES)
	if scan:
		doc = frappe.get_doc(DOCTYPE, scan)
		doc.check_permission("write")
		if doc.status == "Approved":
			frappe.throw(_("This form is already approved. Scan the new form separately."))
		if is_running(scan):
			frappe.throw(_("A scan is already running for this form. Wait until it is finished."))
	else:
		if customer:
			frappe.get_doc("Customer", customer).check_permission("read")
		doc = frappe.get_doc({"doctype": DOCTYPE, "customer": customer or None}).insert()
	if not file_doc.attached_to_name:
		file_doc.update({"attached_to_doctype": DOCTYPE, "attached_to_name": doc.name})
		file_doc.save()
	save_state(doc.name, {"status": "queued", "page": 0, "pages": pages, "warnings": [], "cost": 0})
	frappe.enqueue(
		JOB, queue="long", timeout=JOB_TIMEOUT, enqueue_after_commit=True, job_id=job_id(doc.name),
		scan=doc.name, file_name=file_doc.name,
	)
	return {"scan": doc.name, **load_state(doc.name)}


@frappe.whitelist()
def get_scan_status(scan: str) -> dict:
	frappe.get_doc(DOCTYPE, scan).check_permission("read")
	return load_state(scan) or {"status": "none"}


def scan_form(scan: str, file_name: str) -> None:
	"""Background job: read all pages, then save the record once."""
	from langchain_core.callbacks import UsageMetadataCallbackHandler

	state, usage = load_state(scan) or {"warnings": [], "pages": 0}, UsageMetadataCallbackHandler()
	state["status"] = "processing"
	stop = None
	try:
		units = read_file(file_name, usage, state, lambda: save_state(scan, state))
		ensure_db_connection()
		# Only now: reading takes long enough for the database connection to be renewed.
		frappe.db.savepoint("registration_scan")
		try:
			state.update(save_scan(scan, file_name, units, state["warnings"]))
		except Exception:
			frappe.db.rollback(save_point="registration_scan")
			raise
	except Exception as exc:
		ensure_db_connection()
		if not isinstance(exc, frappe.ValidationError):
			frappe.log_error(frappe.get_traceback(), "School Registration AI Scan")
		stop = account_problem(exc)
		if stop:
			stop += " " + _("Then scan the form again.")
		elif isinstance(exc, frappe.ValidationError):
			stop = str(exc)
		else:
			stop = _("The form could not be saved ({0}).").format(type(exc).__name__)
	state["cost"] = add_cost(scan, summarise_usage(usage.usage_metadata))
	state.update(status="failed", message=stop) if stop else state.update(status="completed")
	save_state(scan, state)


def add_cost(scan: str, tokens: dict) -> float:
	"""Also after a failed scan: a reply that could not be used is charged all the same."""
	if not tokens:
		return 0
	cost = ai_cost(tokens)
	saved = frappe.db.get_value(DOCTYPE, scan, ["input_tokens", "output_tokens", "ai_cost"], as_dict=True)
	frappe.db.set_value(DOCTYPE, scan, {
		"ai_model": frappe.db.get_value("AI Agent", get_agent_name(), "llm"),
		"input_tokens": cint(saved.input_tokens) + cint(tokens.get("input_tokens")),
		"output_tokens": cint(saved.output_tokens) + cint(tokens.get("output_tokens")),
		"ai_cost": flt(saved.ai_cost) + cost,
	})
	return cost


# ---------------------------------------------------------------- reading the pages

def read_file(file_name: str, usage, state: dict, progress) -> list[dict]:
	"""[{page, page_type, boxes, ticks, dpi, reading}], one per form page. Unreadable pages become warnings."""
	from finbyzai.ai.agent.agent_service import AgentService

	service, file_doc = AgentService(get_agent_name()), get_scan_file(file_name)
	units = []
	for page_no in range(1, count_pages(file_doc, MAX_PAGES) + 1):
		state["page"] = page_no
		progress()
		try:
			units += read_scan_page(service, usage, page_image(file_doc, page_no, SPREAD_SIDE), page_no)
		except Exception as exc:
			if account_problem(exc):
				raise
			ensure_db_connection()
			frappe.log_error(frappe.get_traceback(), "School Registration AI Scan")
			state["warnings"].append(_("Page {0} could not be read ({1}). Scan the form again, pages already read are not charged again.").format(page_no, type(exc).__name__))
		if sum(unit["page_type"] == "reg_details" for unit in units) > 1:
			frappe.throw(_("Page {0} is a second School details page. For the forms of several schools use a Bulk Scan with the scan type School Registration, pages already read are not charged again.").format(page_no))
	return units


def read_scan_page(service, usage, image: bytes, page_no: int) -> list[dict]:
	"""An A3 scan has two form pages. page_type is None when the print is not recognised; the AI still
	reads such a page, but nothing can confirm its numbers. Pages of a book order form are read as such."""
	from finbyzai.ai.agent.agent_service import AgentService

	found = form_reader.find_pages(image)
	if not found and (books := book_form_reader.find_pages(image)):
		return book_order_scan.read_pages(AgentService(book_order_scan.get_agent_name()), usage, books, page_no)
	if not found:
		turn = detect_rotation(service, usage, image) if is_landscape(image) else 0
		halves = split_sheet(rotate_image(image, turn, "JPEG") if turn else image)
		found = [{"page_type": None, "boxes": None, "ticks": {}, "image": half} for half in halves]
	units = []
	for page in found:
		reading = read_image(service, usage, page["image"])
		if page.get("totals"):
			reading = check_reading(service, usage, page, reading)
		units.append({"page": page_no, "reading": reading, **{field: page.get(field) for field in ("page_type", "boxes", "ticks", "dpi")}})
	return units


def check_reading(service, usage, page: dict, reading: dict) -> dict:
	"""Add the written totals, from an image of their own so that they are a real check. A table that does
	not add up, or does not fit the boxes with ink, is read once more from an enlarged cut-out. The reading
	with fewer doubts is kept, so a table that was right is never made worse."""
	exams = {subject: exam for exam in reading.get("exams") or [] if (subject := subject_code(exam))}
	inked = [subject for subject in page["ticks"] if "ink" in states_of(page["boxes"], subject).values()]
	if not inked:
		return {**reading, "exams": list(exams.values())}
	totals = {subject_code(exam): str(exam.get("total") or "") for exam in ask(service, usage, page["totals"](inked))}
	exams = {subject: {**exam, "total": totals.get(subject, "")} if subject in page["ticks"] else exam for subject, exam in exams.items()}
	doubts = {}
	for subject in inked:
		exam = exams.get(subject) or {"subject": subject, "rows": [], "total": totals.get(subject, "")}
		if notes := read_exam(exam, page["boxes"])[1]:
			doubts[subject] = len(notes)
	for subject in sorted(doubts, key=lambda subject: subject not in exams)[:MAX_SECOND_LOOKS]:
		found = [exam for exam in ask(service, usage, page["cut"](subject)) if exam.get("rows")]
		if len(found) != 1:
			continue
		first = exams.get(subject)
		second = {**found[0], "subject": subject, "total": totals.get(subject, "")}
		if first and not second.get("selected_date"):
			second["selected_date"] = first.get("selected_date")
		choices = [second, *([both] if first and (both := combine(first, second)) else [])]
		# A combined table has its own note and still beats one that does not add up.
		doubt = lambda exam: len(read_exam(exam, page["boxes"])[1]) - (0.5 if exam.get("chosen") else 0)
		best = min(choices, key=doubt)
		if doubt(best) < doubts[subject]:
			exams[subject] = best
	return {**reading, "exams": list(exams.values())}


def combine(first: dict, second: dict) -> dict | None:
	"""Two readings that differ in a few numbers: the only choice between them that gives the written total."""
	total = as_number(first.get("total"))
	numbers = [{str(row.get("c")): as_number(row.get("n")) for row in exam.get("rows") or [] if row.get("n")} for exam in (first, second)]
	if total is None or set(numbers[0]) != set(numbers[1]) or None in [*numbers[0].values(), *numbers[1].values()]:
		return None
	differ = [name for name in numbers[0] if numbers[0][name] != numbers[1][name]]
	if not 2 <= len(differ) <= 5:
		return None
	fitting = []
	for picks in itertools.product((0, 1), repeat=len(differ)):
		choice = {**numbers[0], **{name: numbers[pick][name] for name, pick in zip(differ, picks, strict=True)}}
		if sum(choice.values()) == total:
			fitting.append(choice)
	if len(fitting) != 1:
		return None
	rows = [{**row, "n": str(cint(fitting[0][str(row.get("c"))]))} if row.get("n") else row for row in first["rows"]]
	return {**first, "rows": rows, "chosen": ", ".join(differ)}


def ask(service, usage, image: bytes) -> list[dict]:
	"""The exam tables of a part of a page. When this fails the first reading and its notes stay."""
	try:
		return read_image(service, usage, image).get("exams") or []
	except Exception as exc:
		if account_problem(exc):
			raise
		frappe.log_error(frappe.get_traceback(), "School Registration AI Scan")
		return []


def read_image(service, usage, image: bytes) -> dict:
	"""The AI reading of one page, kept for a day so that a repeated scan of the same file is free."""
	digest = hashlib.sha256(image + SYSTEM_PROMPT.encode() + str(service.agent_doc.llm).encode()).hexdigest()
	key = f"registration_reading::{digest}"
	reading = frappe.cache().get_value(key)
	if not reading:
		reading = as_dict(service.invoke(callbacks=[usage], form_image=base64.b64encode(image).decode("ascii")))
		frappe.cache().set_value(key, reading, expires_in_sec=STATE_TTL)
	return reading


# ---------------------------------------------------------------- comparing

def merge_units(units: list[dict]) -> dict:
	"""{"exams": {code: {rows, total, slot, note}}, "details": {...}, "teachers": [...], "notes": [...]}"""
	exams, details, teachers, notes, unconfirmed = {}, {}, [], [], []
	types = {unit["page_type"] for unit in units if unit["page_type"]}
	for unit in units:
		reading, page_type = unit["reading"], unit["page_type"]
		if page_type is None and str(reading.get("page_type")).lower() == "other":
			continue
		allowed = PAGE_FIELDS.get(page_type, () if page_type else (*SCHOOL_FIELDS, *PAYMENT_FIELDS))
		for field in allowed:
			if str(reading.get(field) or "").strip():
				details.setdefault(field, str(reading[field]).strip())
		if page_type in (None, "reg_details"):
			teachers += reading.get("teachers") or []
		details.setdefault("uncertain", []).extend(field for field in reading.get("uncertain_fields") or [] if field in allowed)
		page_notes = []
		if unit["boxes"] is None and reading.get("exams"):
			page_notes.append(_("Page {0} could not be checked without AI, compare all its numbers with the form").format(unit["page"]))
		found = {subject: exam for exam in reading.get("exams") or [] if (subject := subject_code(exam))}
		for subject in unit["ticks"] or {}:
			found.setdefault(subject, {"subject": subject, "rows": []})  # its boxes and ticks still count
		for subject, exam in found.items():
			rows, exam_notes = read_exam(exam, unit["boxes"])
			page_notes += exam_notes
			if not rows:
				continue
			if unit["boxes"] and subject not in unit["ticks"]:
				page_notes.append(_("{0}: this table is not on the known print of the form, compare its numbers with the form").format(subject))
			if subject in exams:
				page_notes.append(_("{0} was found on two pages, the first one was kept").format(subject))
				continue
			total = as_number(exam.get("total"))
			if total is None and any(row["students"] for row in rows.values()):
				unconfirmed.append(subject)
			slot, slot_notes = read_slot(subject, (unit["ticks"] or {}).get(subject) or [], exam.get("selected_date"))
			page_notes += slot_notes
			exams[subject] = {"rows": rows, "total": cint(total) if total is not None else None, "slot": slot}
		if page_notes and 0 < cint(unit["dpi"]) < LOW_DPI:
			notes.append(_("Page {0} is a small picture of about {1} dpi. Scan at 200 dpi or more for a safer reading").format(unit["page"], unit["dpi"]))
		notes += page_notes
	if unconfirmed:
		notes.append(_("No total was found on the form for {0}, compare the numbers with the form").format(", ".join(unconfirmed)))
	students = sum(row["students"] or 0 for exam in exams.values() for row in exam["rows"].values())
	# Schools leave out an exam page without students: the grand total then fits without it.
	complete = students and students == as_number(details.get("grand_total") or details.get("total_registrations"))
	for page_type, content in PAGE_CONTENT.items():
		if types and page_type not in types and not (complete and page_type.startswith("reg_exams")):
			notes.append(_("The page with {0} was not found in the scan").format(_(content)))
	return {"exams": exams, "details": details, "teachers": teachers, "notes": notes}


def subject_code(exam: dict) -> str | None:
	code = str(exam.get("subject") or "").strip().upper()
	return code if code in form_reader.PRINTED_DATES or code in OTHER_PRINTS else None


def states_of(boxes: dict | None, subject: str) -> dict:
	return {key[1]: state for key, state in (boxes or {}).items() if key[0] == subject}


def read_exam(exam: dict, boxes: dict | None) -> tuple[dict, list[str]]:
	"""({class: {students, teacher, mobile}}, what does not fit). students is None when unreadable."""
	subject, notes, rows = subject_code(exam), [], {}
	classes, states = OTHER_PRINTS.get(subject) or form_reader.subject_classes(subject), states_of(boxes, subject)
	for row in exam.get("rows") or []:
		class_name = resolve_class(row.get("c"), classes)
		if not class_name:
			notes.append(_("{0}: a line for class {1} was left out, the form has no such line").format(subject, row.get("c") or "?"))
			continue
		text = str(row.get("n") or "").strip()
		number = re.sub(r"[^\d?]", "", text) or ("0" if text else "")
		rows[class_name] = {
			"students": None if not number.isdigit() else int(number), "written": bool(number),
			"teacher": str(row.get("teacher") or "").strip(), "mobile": str(row.get("mobile") or "").strip(),
		}
	total = as_number(exam.get("total"))
	if "unknown" in states.values():
		if any(row["students"] for row in rows.values()):
			notes.append(_("{0}: could not be checked without AI, compare its numbers with the form").format(subject))
	elif states:
		rows = match_lines(subject, rows, states, total, notes)
	for class_name, row in rows.items():
		if row["students"] is None and row["written"]:
			notes.append(_("{0}, class {1}: something is written but it could not be read").format(subject, class_name))
		elif row["students"] is None:
			notes.append(_("{0}, class {1}: a teacher is written but no number of students").format(subject, class_name))
		elif row["students"] > UNUSUAL_STUDENTS:
			notes.append(_("{0}, class {1}: {2} students is unusually high").format(subject, class_name, row["students"]))
	students = sum(row["students"] or 0 for row in rows.values())
	if total is not None and total != students:
		notes.append(_("{0}: the form says {1} students in total, the lines add up to {2}").format(subject, cint(total), students))
	if exam.get("chosen"):
		notes.append(_("{0}: class {1} was hard to read, the numbers that fit the written total were taken").format(subject, exam["chosen"]))
	return dict(sorted(rows.items(), key=lambda item: int(item[0]))), notes


def match_lines(subject: str, rows: dict, states: dict, total, notes: list[str]) -> dict:
	"""Put the numbers on the lines that have ink. The AI reads digits well but can slip a line."""
	inked = [name for name, state in states.items() if state == "ink"]
	filled = [name for name, row in rows.items() if row["written"] and (row["students"] != 0 or states[name] == "ink")]
	wrong = [name for name in filled if states[name] == "empty"]
	unread = [name for name in inked if not (rows.get(name) or {}).get("written")]
	if wrong and len(filled) == len(inked) and "unsure" not in states.values():
		notes.append(_("{0}: the numbers were moved to the lines that have writing, check class {1}").format(subject, ", ".join(sorted({*wrong, *unread}, key=int))))
		moved = dict(zip(inked, (rows[name] for name in sorted(filled, key=int)), strict=True))
		return {**{name: row for name, row in rows.items() if name not in filled and name not in moved}, **moved}
	for name in wrong:
		notes.append(_("{0}, class {1}: AI read {2}, but the box looks empty").format(subject, name, rows[name]["students"]))
	fits = total is not None and total == sum(row["students"] or 0 for row in rows.values())
	for name in unread:  # when the total leaves nothing for it, it is a dash
		rows[name] = {"teacher": "", "mobile": "", **rows.get(name, {}), "written": True, "students": 0 if fits else None}
	return rows


def read_slot(subject: str, ticks: list[int], written) -> tuple[str | None, list[str]]:
	"""Slot A, B or C from the ticked date, else from the date written in the box below, else the last one."""
	printed = form_reader.PRINTED_DATES.get(subject)
	if not printed:
		return None, [_("{0}: choose the slot, the form says {1}").format(subject, written or "-")]
	letters = "ABC"[-len(printed):]  # Commerce has only the second and the third slot
	date = written_date(written)
	from_text = printed.index(date) if date in printed else None
	if len(ticks) == 1:
		if from_text is not None and from_text != ticks[0]:
			return letters[ticks[0]], [_("{0}: the ticked date {1} and the written date {2} differ").format(subject, day(printed[ticks[0]]), day(date))]
		return letters[ticks[0]], []
	if from_text is not None:
		return letters[from_text], []
	if len(ticks) > 1:
		return None, [_("{0}: more than one exam date is ticked, choose the slot").format(subject)]
	if str(written or "").strip():
		return None, [_("{0}: the written exam date {1} is not one of the printed dates, choose the slot").format(subject, written)]
	return letters[-1], [_("{0}: no exam date is chosen, the last date was taken as the form says").format(subject)]


def written_date(text) -> tuple[int, int] | None:
	"""(day, month) of a date written day first, with or without a year."""
	from dateutil import parser

	text = re.sub(r"(?<=\d)\s*(st|nd|rd|th)\b", "", str(text or "").strip(), flags=re.I)
	if not re.search(r"\d", text):
		return None
	try:
		found = parser.parse(re.sub(r"[.\-]", "/", text), dayfirst=True)
	except (ValueError, OverflowError):
		return None
	return found.day, found.month


def day(date: tuple[int, int]) -> str:
	return f"{date[0]:02d}-{date[1]:02d}"


# ---------------------------------------------------------------- the record

def save_scan(scan: str, file_name: str, units: list[dict], warnings: list[str], academic_year: str | None = None) -> dict:
	doc = frappe.get_doc(DOCTYPE, scan)
	if doc.status == "Approved":
		frappe.throw(_("The form was approved while it was being read again. It was not changed."))
	books = [unit for unit in units if book_order_scan.is_book_page(unit["page_type"])]
	units = [unit for unit in units if not book_order_scan.is_book_page(unit["page_type"])]
	if books and not units:
		frappe.throw(_("This file has only a book order form. Scan it on a Study Material Order."))
	if not any(unit["page_type"] or str(unit["reading"].get("page_type")).lower() != "other" for unit in units):
		frappe.throw(_("No School Registration Form was found in this file.") + "".join(f" {text}" for text in warnings))
	file = frappe.db.get_value("File", file_name, ["file_name", "file_url"], as_dict=True)
	if is_second_level(units, file.file_name):
		frappe.throw(_("This is a 2nd Level registration form. Only the first School Registration Form can be scanned here, nothing was saved. Enter the Round 2 registrations of the school by hand."))
	merged = merge_units(units)
	notes = [*warnings, *merged["notes"]]
	subjects = subject_index(get_subject_master())
	fill_school(doc, merged["details"], notes)
	fill_teachers(doc, merged, subjects, notes)
	fill_exams(doc, merged["exams"], subjects, notes)
	fill_payment(doc, merged["details"], notes)
	fill_books(doc, books)
	for field in dict.fromkeys(merged["details"].get("uncertain") or []):
		if field in UNSURE and merged["details"].get(field):
			notes.append(_("{0} was hard to read").format(_(doc.meta.get_label(UNSURE[field]))))
	doc.customer = doc.customer or find_school(doc.form_school_code)
	if not doc.customer and not doc.form_school_code and (code := code_in_name(file.file_name)):
		doc.customer = find_school(code)
		notes.append(
			_("The form has no school code. School {0} was taken from the file name, check that it is right").format(code) if doc.customer
			else _("The form has no school code. The file name has {0}, but ERP has no such school").format(code)
		)
	if not doc.customer:
		from ito_customization.ito_customization.registration_approval import create_school_on_scan

		doc.customer = create_school_on_scan(doc, doc.form_school_code or code_in_name(file.file_name), notes)
	if not doc.customer and (likely := suggest_school(doc.form_school_name)):
		notes.append(_("No school was found by its code. {0} has a similar name, choose it as School if it is the same").format(likely))
	if academic_year:
		from ito_customization.ito_customization.registration_approval import default_schedule

		doc.exam_schedule = default_schedule(doc.customer, academic_year)
	doc.scan_file = file.file_url
	doc.review_notes = "\n".join(dict.fromkeys(notes))
	doc.set("changes", [])
	doc.status = "To Review"
	doc.save(ignore_permissions=True)  # the permission of the user was checked when the scan was started
	return {"students": doc.total_students, "notes": len([line for text in (doc.review_notes, doc.erp_notes) for line in (text or "").splitlines()])}


def is_second_level(units: list[dict], file_name) -> bool:
	"""The 2nd Level form looks alike, but its tables mean something else. A page of the known print of
	the first form decides, whatever the file is called."""
	if any(unit["page_type"] in PAGE_CONTENT for unit in units):
		return False
	named = re.search(r"\b(2nd|second)[\s_-]*level\b|\blevel[\s_-]*(2|ii)\b", str(file_name or "").replace("_", " "), flags=re.I)
	return bool(named) or any(str((unit["reading"] or {}).get("page_type")).lower() == "second_level" for unit in units)


def code_in_name(file_name) -> str | None:
	"""Scans are often named by the school: MH0001_ITO.pdf."""
	found = re.match(r"([A-Z]{2,4}\d{4})(?![A-Z0-9])", str(file_name or "").upper())
	return found.group(1) if found else None


def fill_school(doc, details: dict, notes: list[str]) -> None:
	for source, target in DETAILS.items():
		doc.set(target, details.get(source))
	doc.form_school_code = clean_code(details.get("school_code"))
	board = (details.get("board") or "").upper()
	doc.form_board = board if board in ("CBSE", "ICSE", "STATE BOARD", "OTHER") else None
	doc.form_student_strength = cint(as_number(details.get("student_strength")))
	phone, std_code = details.get("phone_1"), details.get("std_code")
	# Many schools write a mobile number here, which has no STD code.
	is_mobile = len(re.sub(r"\D", "", phone or "")) >= 10
	doc.form_phone = phone if is_mobile else "-".join(filter(None, (std_code, phone)))
	doc.form_address = re.sub(r"\s*,\s*", ", ", doc.form_address or "") or None
	doc.form_email = read_email(details.get("school_email"), _("School E-mail"), notes)
	if doc.form_pincode:
		doc.form_pincode = re.sub(r"\D", "", doc.form_pincode)
		if len(doc.form_pincode) != 6:
			notes.append(_("Pin code {0} does not have 6 digits").format(doc.form_pincode))
	if doc.form_gstin:
		doc.form_gstin = clean_code(doc.form_gstin)
		if not is_gstin(doc.form_gstin):
			notes.append(_("GST No. {0} is not valid, compare it with the form").format(doc.form_gstin))


def is_gstin(value) -> bool:
	from india_compliance.gst_india.utils import validate_gstin

	try:
		return bool(validate_gstin(value))
	except frappe.ValidationError:
		frappe.clear_last_message()
		return False


def fill_teachers(doc, merged: dict, subjects: dict, notes: list[str]) -> None:
	details = merged["details"]
	people = [{"role": "PRINCIPAL", **{field: details.get(f"principal_{field}") for field in ("name", "mobile", "email")}}, *merged["teachers"]]
	doc.set("teachers", [])
	seen = set()
	for person in people:
		if not any(str(person.get(field) or "").strip() for field in ("name", "mobile", "email")):
			continue
		role = role_subject(person.get("role"), subjects)
		if not role:
			notes.append(_("{0}: no subject was found for {1}, this teacher was left out").format(person.get("role") or "?", person.get("name")))
			continue
		if role in seen:
			notes.append(_("{0} was read twice, the first one was kept").format(role))
			continue
		seen.add(role)
		name = " ".join(str(person.get("name") or "").split())
		if not name:
			notes.append(_("{0}: the name is missing").format(role))
		doc.append("teachers", {
			"role": role, "teacher_name": name, "mobile": read_mobile(person.get("mobile"), role, notes),
			"email": read_email(person.get("email"), role, notes), "save_teacher": int(bool(name)),
		})


def role_subject(role, subjects: dict) -> str | None:
	role = str(role or "").strip().upper()
	if role in ROLES:
		return ROLES[role]
	subject = resolve_printed_subject(role, subjects) if role in form_reader.PRINTED_DATES or role in OTHER_PRINTS else None
	return subject["name"] if subject else None


def fill_exams(doc, exams: dict, subjects: dict, notes: list[str]) -> None:
	doc.set("subjects", [])
	doc.set("classes", [])
	mobiles = {}  # one teacher stands on many lines
	for code in (*form_reader.PRINTED_DATES, *OTHER_PRINTS):
		if code not in exams:
			continue
		exam, subject = exams[code], resolve_printed_subject(code, subjects)
		if not subject:
			notes.append(_("{0}: {1} students were left out, the subject is not in ERP").format(code, sum(row["students"] or 0 for row in exam["rows"].values())))
			continue
		doc.append("subjects", {"subject": subject["name"], "slot": exam["slot"], "written_total": exam["total"]})
		for class_name, row in exam["rows"].items():
			if row["mobile"] not in mobiles:
				mobiles[row["mobile"]] = read_mobile(row["mobile"], _("{0}, class {1}").format(code, class_name), notes)
			doc.append("classes", {
				"subject": subject["name"], "class": class_name, "students": row["students"] or 0,
				"teacher_name": row["teacher"], "mobile": mobiles[row["mobile"]],
			})
	if not doc.classes:
		notes.append(_("No students were read from the form"))


def fill_payment(doc, details: dict, notes: list[str]) -> None:
	number = lambda field: cint(as_number(details.get(field)))
	doc.written_registrations = number("grand_total") or number("total_registrations")
	doc.free_registrations = number("free_registrations")
	doc.written_amount = as_number(details.get("total_amount")) or 0
	doc.payment_mode = PAYMENT_MODES.get((details.get("payment_mode") or "").upper())
	doc.paid_to_bank = BANKS.get((details.get("paid_to_bank") or "").upper())
	doc.payment_amount = as_number(details.get("payment_amount")) or 0
	doc.payment_date = None
	if details.get("payment_date"):
		try:
			date = getdate(details["payment_date"])
		except Exception:
			date = None
		if date and abs((date - getdate(nowdate())).days) <= 400:
			doc.payment_date = date
		else:
			notes.append(_("Payment date {0} does not look right").format(details["payment_date"]))
	if (details.get("currency") or "").upper() == "USD":
		notes.append(_("The form is filled in for a school outside India, in dollars. Create its invoice by hand"))
	students = sum(row.students for row in doc.classes)
	if number("grand_total") and number("total_registrations") and number("grand_total") != number("total_registrations"):
		notes.append(_("The form has two grand totals, {0} and {1}").format(number("grand_total"), number("total_registrations")))
	if doc.written_registrations and doc.written_registrations != students:
		notes.append(_("The form says {0} registrations in total, {1} were read").format(doc.written_registrations, students))
	paid = (doc.written_registrations or students) - doc.free_registrations
	if number("paid_registrations") and number("paid_registrations") != paid:
		notes.append(_("The form says {0} paid registrations, total less free gives {1}").format(number("paid_registrations"), paid))
	if doc.written_amount and doc.written_amount != paid * form_reader.PRINTED_FEE:
		notes.append(_("The form says ₹{0}, {1} registrations at the printed ₹{2} come to ₹{3}").format(cint(doc.written_amount), paid, form_reader.PRINTED_FEE, paid * form_reader.PRINTED_FEE))
	if doc.payment_amount and doc.written_amount and doc.payment_amount != doc.written_amount:
		notes.append(_("The payment of ₹{0} is not the same as the amount of ₹{1} on the form").format(cint(doc.payment_amount), cint(doc.written_amount)))


def fill_books(doc, units: list[dict]) -> None:
	ordered = book_order_scan.has_order(units)
	doc.book_reading = book_order_scan.dump_units(units) if ordered else None
	doc.book_copies, doc.book_lines = book_order_scan.order_lines(units) if ordered else (0, None)
	doc.create_book_order = int(ordered)


def read_mobile(value, label: str, notes: list[str]) -> str | None:
	mobile, error = _mobile(value)
	if error or (mobile and mobile[4] not in "6789"):
		notes.append(_("{0}: {1} is not a 10 digit mobile number, correct it or it is not saved").format(label, value))
		return str(value)
	return mobile


def read_email(value, label: str, notes: list[str]) -> str | None:
	email = re.sub(r"\s", "", str(value or "")).lower()
	if email and not validate_email_address(email):
		notes.append(_("{0}: {1} is not a valid address, correct it or it is not saved").format(label, email))
	return email or None


# ---------------------------------------------------------------- settings and progress

def get_agent_name() -> str:
	agent = frappe.db.get_single_value("ITO AI Settings", "registration_form_agent")
	if not agent or not frappe.db.exists("AI Agent", agent):
		frappe.throw(_("Set School Registration Agent in ITO AI Settings before scanning."))
	return agent


def load_state(scan: str) -> dict | None:
	return frappe.cache().get_value(f"registration_scan::{scan}")


def save_state(scan: str, state: dict) -> None:
	frappe.cache().set_value(f"registration_scan::{scan}", state, expires_in_sec=STATE_TTL)


def job_id(scan: str) -> str:
	return f"registration-scan::{scan}"


def is_running(scan: str) -> bool:
	from frappe.utils.background_jobs import is_job_enqueued

	return (load_state(scan) or {}).get("status") in RUNNING and is_job_enqueued(job_id(scan))
