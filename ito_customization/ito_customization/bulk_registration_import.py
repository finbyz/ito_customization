"""Bulk import of ITO and Little Champ school registrations from the registration sheet.

The exam schedule chosen on the import decides the program: an ITO schedule imports ITO schools,
a Little Champ schedule (Yearly Exam Date.is_little_champ) imports Little Champ schools. The flow,
checks and log are the same; only these differ (see ctx.is_lc):
- subjects: the Little Champ School Subjects of the schedule, never the ITO ones,
- classes: Nursery, Junior KG and Senior KG instead of 1 to 12,
- school code: LC + state code (LCKA0001), kept in custom_school_code; the Customer is flagged
  custom_is_little_champ and an existing school must be a Little Champ school,
- slots: the Little Champ schedule has its own dates per subject and the Customer has no Little
  Champ slot fields, so a slot only sets the date of that subject's exam rows,
- the Exams Summary is the school's Little Champ one (is_little_champ, rows "Little Champ"),
- billing uses the Little Champ registration fee.

WOF and Chitrakala schools come in the ITO sheet: 1 in the WOF or CHITRAKALA column (a school can have
both) ticks the Customer and saves the row the way the portal form of that program does:
- WOF: the exam counts go to the school's WOF Exams Summary (is_wof) and the WOF Olympiad fee is billed
  instead of the ITO one,
- Chitrakala: the CHITRAKALA ENTRIES columns (competition, Group A to E) go to the Competition Entry
  Matrix and the school's Exams Summary (rows "WOF Registration"), and the Chitrakala fee is billed,
  less the retention of the school.
An empty cell keeps the tick the Customer already has. A school code that starts with CK (Chitrakala) or
WF (WOF) marks the school too.

The office's own Chitrakala register is read as well (sheet WOF-CHITRAKALA, .xlsb or .xlsx): two header
rows, its own column names, and competitions with their groups. See _register_columns.

One sheet row is one school. A row creates or updates:
- the Customer (matched by school code), its Address,
- the Principal contact and the staff as Teachers on the school,
- the Exams Summary of the chosen exam schedule (class-wise student counts and slot dates),
- the subject slots (A/B/C) on the Customer,
- the open (not submitted) Study Material Order of the school, with the book counts of the sheet.

Book counts go to the 5 book fields of Study Material Order. The sheet's column group says the book type:
	WORKBOOK ...                 -> Practice Workbook (ITO) or Work Book (Little Champ)
	... STUDENT GUIDE ... / OSG  -> Student Guide
	PREVIOUS YEAR ... / PYQP     -> Previous Year Paper
	TEXT BOOK ...                -> Text Book (Little Champ)
A count is saved only when the School Subject has a book item for that class in the matching table.
For a workbook the ITO table is tried first, then the Little Champ one.

Payment and dispatch columns are not imported.

Checks give errors and warnings. An error skips the school. A warning only drops the one value (a
bad email, a book with no item ...) and the school is still imported. Each issue names its cell
(for example "AF7 Principal Email") and, where it can, suggests a fix that the user can apply.
Values the user corrects on the import form are kept per sheet row ("corrections") and used
instead of the sheet value, so the Excel file does not have to be uploaded again.

Masters (State, School Subject, Class, book items) are never created by the import itself. A
School Subject can be created, or added to the exam schedule, from the import form by a user who
may create School Subjects.

Each imported row keeps what it created and the values it replaced, so an import can be reverted.

The background job saves the result of a school on its row in the same commit as the school itself, so a
job that stops loses nothing: Retry Job goes on with the rows that have no result yet. A big file is
worked on in parts, each its own job (see PART_SECONDS), so it never reaches the job time limit.

The sheet has a three-row header (group / sub-group / leaf, with merged cells), the same layout as
the downloaded template. Columns are read by their header text, not by position.
"""

import datetime
import difflib
import io
import json
import re
import time

import frappe
from frappe import _
from dateutil import parser as date_parser
from frappe.query_builder.functions import Count
from frappe.utils import add_days, cint, flt, get_datetime, getdate, now_datetime, strip_html, validate_email_address
from rq.timeouts import JobTimeoutException

from ito_customization.ito_customization.chitrakala_student_list import GROUPS, get_group_list, is_colouring
from ito_customization.ito_customization.doc_events.chitrakala_hall_ticket import competition_key
from ito_customization.ito_customization.doc_events.customer import LC_CUSTOMER_TYPE, STATE_NAME_TO_CODE
from ito_customization.ito_customization.school_student_list import LC_CLASSES

CLASSES = [str(n) for n in range(1, 13)]
LC_PREFIX = "LC"  # Little Champ school codes: LC + state code + number
LC_FEE_FORM = "Little Champ Registration"  # registration fee item and Razorpay page of Little Champ
SLOT_LETTERS = {"A": 1, "B": 2, "C": 3}  # slot letter -> Yearly Exam Date CT tg_date_<n>
# School code prefix of the other programs, before the state code (CKMP0001) -> the program column.
PROGRAM_PREFIXES = {"CK": "is_chitrakala", "WF": "is_wof"}
ART_TEACHER = "Art Teacher / Coordinator"  # School Subject of the Chitrakala art teacher
WOF_FEE_FORM = "WOF Olympiad"  # fee item and Razorpay page of WOF schools
CHITRAKALA_FORM = "WOF Registration"  # the Chitrakala form: fee item, Razorpay page and exam row form type
CHITRAKALA_GROUP = "CHITRAKALA ENTRIES"  # template group header of the competition counts
GROUP_LABELS = {g: g.replace("_", " ").title() for g in GROUPS}  # group_a -> Group A
SEP = "|"  # separator in cell paths, e.g. "staff|PRINCIPAL|email"

# Header words -> subject key. More specific words first ("SOCIAL" before "SCIENCE").
SUBJECT_KEYWORDS = [
	("GENERAL KNOWLEDGE", "GKIO"),
	("LOGICAL", "NLRO"),
	("REASONING", "NLRO"),
	("MATHEMATICS", "IMO"),
	("MATHS", "IMO"),
	("SOCIAL", "NSSO"),
	("SCIENCE", "ISO"),
	("ENGLISH", "EIO"),
	("GK", "GKIO"),
	("COMPUTER", "ICO"),
	("DRAWING", "IDO"),
	("ART", "IDO"),
	("ESSAY", "NESO"),
	("EASSY", "NESO"),
	("HINDI", "NHO"),
	("COMMERCE", "CIO"),
	("ABACUS", "ABACUS"),
	("ASTRONOMY", "ASTRONOMY"),
	("EVS", "EVS"),
]

# Subject key -> Customer slot field (existing custom fields).
SLOT_FIELDS = {
	"ISO": "custom_science_slot",
	"IMO": "custom_mathematic_slot",
	"EIO": "custom_english_slot",
	"GKIO": "custom_gk_slot",
	"ICO": "custom_computer_slot",
	"IDO": "custom_drawing_slot",
	"NESO": "custom_essay_slot",
	"NSSO": "custom_social_slot",
	"NHO": "custom_hindi_slot",
	"NLRO": "custom_reasoning_slot",
	"CIO": "custom_commerce_slot",
	"ABACUS": "custom_abacus_slot",
	"ASTRONOMY": "custom_astronomy_slot",
}

TOP_FIELDS = {
	"REGISTRATION DATE": "registration_date",
	"SCHOOL CODE": "school_code",
	"SCHOOL NAME": "school_name",
	"MOBILE": "mobile",
	"EMAIL": "email",
}

# Book column groups: (words in the group header, book type). Checked in this order.
BOOK_GROUPS = [
	(("STUDENT GUIDE", "OSG"), "sg"),
	(("PREVIOUS YEAR", "PYQP"), "yp"),
	(("TEXT BOOK", "TEXTBOOK"), "tb"),
	(("WORKBOOK", "WORK BOOK"), "wb"),
]

# Book type -> Books Selection CT / School Subject book table fields, in the order they are tried.
BOOK_FIELDS = {
	"wb": ("practice_workbook_110", "work_book"),
	"sg": ("student_guide_220",),
	"yp": ("prev_year_paper_160",),
	"tb": ("text_book",),
}
BOOK_LABELS = {"wb": "Workbook", "sg": "Student Guide", "yp": "Previous Year Paper", "tb": "Text Book"}
BOOK_QTY_FIELDS = ("practice_workbook_110", "student_guide_220", "prev_year_paper_160", "text_book", "work_book")
BOOK_FIELD_LABELS = {
	"practice_workbook_110": "Practice Workbook",
	"student_guide_220": "Student Guide",
	"prev_year_paper_160": "Previous Year Paper",
	"text_book": "Text Book",
	"work_book": "Work Book",
}

# Template group header per book type.
BOOK_TEMPLATE_GROUPS = {
	"wb": "WORKBOOK ORDER COUNT",
	"yp": "PREVIOUS YEAR QUESTION PAPER ORDER COUNT",
	"sg": "OLYMPIAD STUDENT GUIDE ORDER COUNT",
	"tb": "TEXT BOOK ORDER COUNT",
}
BOOK_TEMPLATE_SUFFIX = {"wb": "WB", "yp": "PYQP", "sg": "OSG", "tb": "TB"}

CLASS_ALIASES = {
	"LKG": "Junior KG", "JR KG": "Junior KG", "JR. KG": "Junior KG", "JKG": "Junior KG",
	"UKG": "Senior KG", "SR KG": "Senior KG", "SR. KG": "Senior KG", "SKG": "Senior KG",
}

ADDRESS_FIELDS = {
	"ADDRESS": "address",
	"CITY": "city",
	"TALUKA": "taluka",
	"DISTRICT": "district",
	"DISTICT": "district",
	"STATE": "state",
	"PIN CODE": "pincode",
	"PINCODE": "pincode",
}

SCHOOL_LABELS = {
	"registration_date": "Registration Date",
	"school_code": "School Code",
	"school_name": "School Name",
	"mobile": "School Mobile",
	"email": "School Email",
	"address": "Address",
	"city": "City",
	"taluka": "Taluka",
	"district": "District",
	"state": "State",
	"pincode": "PIN Code",
	"is_wof": "WOF (1)",
	"is_chitrakala": "Chitrakala (1)",
}
# The two program columns -> the Customer's checkbox.
PROGRAM_FIELDS = {"is_wof": "custom_is_wof", "is_chitrakala": "is_chitrakala"}
PROGRAM_LABELS = {"is_wof": "WOF", "is_chitrakala": "CHITRAKALA"}

# Customer fields shown in the preview: (customer field, label, clean value key)
CUSTOMER_PREVIEW = [
	("customer_name", "School Name", "school_name"),
	("custom_state", "State", "state"),
	("custom_district", "District", "district"),
	("custom_taluka", "Taluka", "taluka"),
	("mobile_no", "Mobile", "mobile"),
	("email_id", "Email", "email"),
	("custom_registration_date", "Registration Date", "registration_date"),
]

EMAIL_DOMAINS = ("gmail", "yahoo", "hotmail", "outlook", "rediffmail", "ymail", "icloud", "live")

ISSUE_CATEGORIES = {
	"email": "email",
	"mobile": "mobile number",
	"state": "state",
	"code": "school code",
	"subject": "subject",
	"schedule": "exam schedule",
	"class": "class",
	"count": "count",
	"duplicate": "duplicate",
	"address": "address",
	"date": "date",
	"slot": "slot",
	"book": "book",
	"staff": "staff",
	"customer": "existing customer",
	"program": "WOF / Chitrakala",
	"fee": "registration fee",
	"payment": "payment",
	"missing": "missing value",
}


# --------------------------------------------------------------------------------------------------
# Reading the sheet
# --------------------------------------------------------------------------------------------------


# Payment columns of the sheet (group TRANSACTION DETAILS), by header text with only letters kept.
PAYMENT_COLUMNS = {
	"MODEOFPAYMENT": "mode",
	"BANK": "bank",
	"DDUTRNO": "reference",
	"AMOUNT": "amount",
	"PAYMENTSTATUS": "status",
	"PAYMENTDATE": "date",
}
# Payment mode of the sheet -> key of manual_registration_invoice.PAYMENT_MODES.
SHEET_PAYMENT_MODES = {"UPI": "upi", "QR": "upi", "UTR": "neft", "NEFT": "neft", "RTGS": "neft", "CD": "cash", "CASH": "cash", "DD": "dd"}
# Modes the office writes for a bank transfer, all kept as NEFT.
TRANSFER_WORDS = ("IMPS", "TRANSFER", "NET BANKING", "ONLINE", "IFT", "WITHIN")
STATE_ALIASES = {"new delhi": "Delhi", "chattisgarh": "Chhattisgarh", "chattisagarh": "Chhattisgarh", "orissa": "Odisha", "pondicherry": "Puducherry"}
DEPOSIT_BANKS = {"SBI": "SBI", "HDFC": "HDFC", "CANARA": "Canara Bank", "CANARA BANK": "Canara Bank"}


LOG = "ITO Bulk Import Log"
# A job hands over to a new one after this many seconds, well before its own limit (JOB_TIMEOUT). A new
# job also starts with fresh memory.
PART_SECONDS = 15 * 60
JOB_TIMEOUT = 3600
HAND_OVER_RETRY_SECONDS = 2 * 60  # when the queue is full, go on and try to hand over again after this
# Saving a school queues jobs (its contacts, notifications ...). When the queue is full nothing can be saved,
# so the import waits for it instead of failing every school that is left.
QUEUE_WAIT_SECONDS = 15
QUEUE_WAITS = 40  # 10 minutes for one school, then the import stops and says why
# Productivity Next queues this for every Contact that is saved, which fills the queue during an import.
CONTACT_JOB = "productivity_next.productivity_next.doc_events.contact.update_contacts"
CONTACTS_PER_JOB = 100
SAVE_ATTEMPTS = 3  # a school is tried again when another job had its records locked
ROW_SAVEPOINT = "ito_bulk_import_row"


def _text(value) -> str:
	"""A cell as clean text: numbers without '.0', spaces collapsed."""
	if value is None:
		return ""
	if isinstance(value, float) and value.is_integer():
		value = int(value)
	if isinstance(value, datetime.datetime):
		value = value.date()
	return re.sub(r"\s+", " ", str(value)).strip()


def _header(value) -> str:
	return _text(value).upper()


def subject_key(header: str) -> str | None:
	"""The subject key ('ISO', 'ABACUS' ...) a column header refers to, or None."""
	header = _header(header)
	paren = re.search(r"\(([A-Z]+)\)", header)
	if paren:
		return paren.group(1)
	for word, key in SUBJECT_KEYWORDS:
		if re.search(rf"\b{word}\b", header):
			return key
	return None


def class_from_header(header: str, classes=()) -> str | None:
	"""'1ST' -> '1'; 'NURSERY' / 'LKG' / 'JUNIOR KG' -> the Class name (matched without case)."""
	header = _header(header)
	match = re.search(r"\d+", header)
	if match:
		return str(int(match.group()))
	header = CLASS_ALIASES.get(header, header)
	return next((c for c in classes if c.upper() == header.upper()), header or None)


def _program_field(header) -> str | None:
	"""'WOF', 'IS WOF' or 'WOF CUSTOMER' -> is_wof; the same for CHITRAKALA. None for other headers."""
	if "%" in _header(header):
		return None  # WOF(80%) in the Chitrakala register is an amount
	words = [w for w in re.findall(r"[A-Z]+", _header(header)) if w not in ("IS", "CUSTOMER", "SCHOOL")]
	name = "".join(words)
	if name == "WOF":
		return "is_wof"
	return "is_chitrakala" if re.fullmatch(r"CHITRA?KALA", name) else None


def _group_key(header) -> str | None:
	"""'GROUP A' or 'A (NURSERY - UKG)' -> group_a."""
	match = re.match(r"(?:GROUP\W*)?([A-E])\b", _header(header))
	return f"group_{match.group(1).lower()}" if match else None


def _column_spec(group, sub, leaf):
	if not group:
		return None
	if not sub and not leaf and _program_field(group):
		return ("school", _program_field(group))
	if group in TOP_FIELDS and not sub:
		return ("school", TOP_FIELDS[group])
	if "ADDRESS" in group and sub in ADDRESS_FIELDS:
		return ("school", ADDRESS_FIELDS[sub])
	if "STAFF" in group and sub and leaf in ("NAME", "MOBILE", "EMAIL"):
		return ("staff", sub, leaf.lower())
	for words, book_type in BOOK_GROUPS:
		if any(word in group for word in words):
			return ("book", book_type, sub, leaf) if sub and leaf else None
	if "CHITRAKALA" in group:
		return ("competition", sub, leaf) if sub and leaf else None
	# "EXAM ENROLLMENT" in the template, "OLYMPIAD EXAM" in the Little Champ admin sheet.
	if ("ENROL" in group or re.search(r"\bEXAMS?$", group)) and sub and leaf:
		return ("enrollment", sub, leaf)
	if group.startswith("SLOT") and sub:
		return ("slot", sub)
	if "TRANSACTION" in group and sub:
		field = PAYMENT_COLUMNS.get(re.sub(r"[^A-Z]", "", sub))
		return ("payment", field) if field else None
	return None


def spec_path(spec) -> str:
	return SEP.join(str(part) for part in spec)


def spec_label(spec) -> str:
	kind = spec[0]
	if kind == "school":
		return SCHOOL_LABELS.get(spec[1], spec[1].title())
	if kind == "staff":
		return f"{spec[1].title()} {spec[2].title()}"
	if kind == "enrollment":
		return f"{spec[1].title()}, class {spec[2]}"
	if kind == "competition":
		return f"Chitrakala {spec[1].title()}, {spec[2].title()}"
	if kind == "slot":
		return f"Slot {spec[1].title()}"
	if kind == "payment":
		return "Student Count" if spec[1] == "student_count" else f"Payment {spec[1]}"
	if kind == "book":
		return f"{BOOK_LABELS[spec[1]]} {spec[2].title()}, class {spec[3]}"
	return spec_path(spec)


def _pick_sheet(names) -> str:
	"""The sheet to import: the template's REGISTRATION sheet, else the Chitrakala register, else the first."""
	names = list(names)
	for word in ("REGISTRATION", "CHITRAKALA"):
		for name in names:
			if word in name.upper():
				return name
	return names[0]


def _sheet_rows(file_url: str) -> tuple[str, list[list]]:
	"""(sheet name, cell values of every row) of the sheet to import."""
	from openpyxl import load_workbook

	from ito_customization.ito_customization.xlsb_reader import XlsbWorkbook

	content = frappe.get_doc("File", {"file_url": file_url}).get_content()
	if file_url.lower().endswith(".xlsb"):
		workbook = XlsbWorkbook(content)
		name = _pick_sheet(workbook.sheets)
		return name, workbook.rows(name)
	# read_only streams the sheet, much faster for big files; it cannot edit, which is not needed here.
	workbook = load_workbook(io.BytesIO(content), data_only=True, read_only=True)
	try:
		name = _pick_sheet(workbook.sheetnames)
		return name, [list(row) for row in workbook[name].iter_rows(values_only=True)]
	finally:
		workbook.close()


def _register_layout(rows):
	"""(first data row index, columns) when the sheet is the Chitrakala register, else None."""
	for at, row in enumerate(rows[:10]):
		headers = [_header(v) for v in row]
		if "SCHOOL CODE" in headers and "SCHOOL NAME" in headers and any(competition_key(h) for h in headers):
			return at + 2, _register_columns(row, rows[at + 1] if at + 1 < len(rows) else [])
	return None


# Register header -> field. A header that comes twice (ADDRESS, EMAIL ID ...) counts the first time.
REGISTER_FIELDS = {
	"REG REC DATE": ("school", "registration_date"),
	"SCHOOL CODE": ("school", "school_code"),
	"SCHOOL NAME": ("school", "school_name"),
	"ADDRESS": ("school", "address"),
	"CITY": ("school", "city"),
	"TALUKA": ("school", "taluka"),
	"DISTRICT": ("school", "district"),
	"STATE": ("school", "state"),
	"PINCODE": ("school", "pincode"),
	"PIN CODE": ("school", "pincode"),
	"MOBILE NO": ("school", "mobile"),
	"EMAIL ID": ("school", "email"),
	"SCHOOL EMAIL ID": ("school", "email"),
	"PRINCIPAL": ("staff", "PRINCIPAL", "name"),
	"NUMBER-1": ("staff", "PRINCIPAL", "mobile"),
	"OMSOCN_NAME": ("staff", "OVERALL COORDINATOR", "name"),
	"OMSOCN_MOB": ("staff", "OVERALL COORDINATOR", "mobile"),
	"MOB NO": ("staff", ART_TEACHER.upper(), "mobile"),
	"REG PAYMENT DATE": ("payment", "date"),
	"PAYMENT MODE": ("payment", "mode"),
	"BANK NAME": ("payment", "bank"),
	"AMOUNT": ("payment", "amount"),
	"PAYMENT CONFIRMATION STATUS": ("payment", "status"),
	"STUDENT COUNT": ("payment", "student_count"),
	"TOTAL AMT": ("payment", "total"),
}


def _register_columns(top, second) -> list:
	"""The field of each column of the register: row 1 has the names, row 2 the groups of a competition."""
	columns, used, competition = [], set(), None
	for i in range(max(len(top), len(second))):
		header = _header(top[i] if i < len(top) else None)
		group = _header(second[i] if i < len(second) else None)
		spec = None
		if header:
			competition = header if competition_key(header) and group else None
		if competition and group:
			spec = ("competition", competition, group)
		elif _program_field(header):
			spec = ("school", _program_field(header))
		elif header.startswith("ART TEACHER"):
			spec = ("staff", ART_TEACHER.upper(), "name")
		elif header.startswith("CHEQ") and "REF" in header:
			spec = ("payment", "reference")
		elif header.startswith("RETENTION"):
			spec = ("payment", "retention")
		else:
			spec = REGISTER_FIELDS.get(header)
		if spec in used:
			spec = None
		used.add(spec)
		columns.append(spec)
	return columns


def _register_value(spec, value):
	"""The register keeps the history of a school in one cell ("11.07.2026/20.07/13.08", "NEFT/UPI").
	The first date and the first payment mode are used."""
	if spec in (("school", "registration_date"), ("payment", "date")):
		if isinstance(value, (int, float)):
			from openpyxl.utils.datetime import from_excel

			return from_excel(value)
		found = re.search(r"\d{1,2}\.\d{1,2}\.\d{2,4}", _text(value))
		return found.group() if found else value
	if spec == ("payment", "mode"):
		mode = _header(value)
		first = mode.split("/")[0].strip()
		if first not in SHEET_PAYMENT_MODES and any(word in mode for word in TRANSFER_WORDS):
			return "NEFT"
		return first
	if spec == ("school", "email"):
		return next((e for e in re.split(r"[/,;&\s]+", _text(value)) if validate_email_address(e)), value)
	return value


def _header_layout(rows):
	"""(first data row index, field of each column)."""
	header_at = next(
		(i for i, row in enumerate(rows[:10]) if row and _header(row[0]) == "REGISTRATION DATE"), None
	)
	if header_at is None or len(rows) < header_at + 3:
		frappe.throw(
			_("The first sheet must start with the 3 header rows of the template (cell A1: REGISTRATION DATE).")
		)
	groups, subs, leaves = rows[header_at], rows[header_at + 1], rows[header_at + 2]
	width = max(len(groups), len(subs), len(leaves))
	columns = []
	group = sub = None
	for i in range(width):
		g = _header(groups[i] if i < len(groups) else None)
		s = _header(subs[i] if i < len(subs) else None)
		leaf = _header(leaves[i] if i < len(leaves) else None)
		if g:
			group, sub = g, None
		if s:
			sub = s
		# The WOF and CHITRAKALA columns may sit alone or under a group, but only the column that has the
		# header itself counts: a blank column after it must not be read as the same field.
		program = _program_field(leaf or s or g)
		if program:
			columns.append(("school", program))
		elif not (g or s or leaf) and not sub and _program_field(group):
			columns.append(None)
		else:
			columns.append(_column_spec(group, sub, leaf))
	return header_at + 3, columns


def read_records(file_url: str) -> list[dict]:
	"""Parse the registration sheet into one record per school row."""
	from openpyxl.utils import get_column_letter

	_name, rows = _sheet_rows(file_url)
	register = _register_layout(rows)
	first_row, columns = register or _header_layout(rows)

	# Paths and labels are the same for every row, so they are worked out once per column.
	used = [
		(col, spec, spec_path(spec), spec_label(spec), get_column_letter(col + 1))
		for col, spec in enumerate(columns)
		if spec is not None
	]
	records = []
	for offset, row in enumerate(rows[first_row:]):
		row_no = first_row + 1 + offset
		record = _empty_record(row_no)
		record["is_register"] = bool(register)
		width = len(row)
		for col, spec, path, label, letter in used:
			record["cells"][path] = f"{letter}{row_no}"
			record["labels"][path] = label
			value = row[col] if col < width else None
			if value is None or _text(value) == "":
				continue
			_put_value(record, spec, _register_value(spec, value) if register else value)
		if record["school"].get("school_code") or record["school"].get("school_name"):
			records.append(record)
	return records


def _empty_record(row_no):
	return {
		"row_no": row_no,
		"school": {},
		"staff": {},
		"enrollment": {},
		"competition": {},
		"slots": {},
		"payment": {},
		"books": [],
		"cells": {},
		"labels": {},
	}


def _put_value(record, spec, value):
	kind = spec[0]
	if kind == "school":
		record["school"][spec[1]] = value
	elif kind == "payment":
		record["payment"][spec[1]] = value
	elif kind == "staff":
		record["staff"].setdefault(spec[1], {})[spec[2]] = value
	elif kind in ("enrollment", "competition"):
		record[kind].setdefault(spec[1], {})[spec[2]] = value
	elif kind == "slot":
		record["slots"][spec[1]] = value
	elif kind == "book":
		record["books"] = [
			b for b in record["books"] if not (b["path"] == spec_path(spec))
		]  # a correction replaces the sheet value
		record["books"].append(
			{"type": spec[1], "subject": spec[2], "class": spec[3], "value": value, "path": spec_path(spec)}
		)


def _drop_value(record, spec):
	kind = spec[0]
	if kind == "school":
		record["school"].pop(spec[1], None)
	elif kind == "payment":
		record["payment"].pop(spec[1], None)
	elif kind == "staff":
		record["staff"].get(spec[1], {}).pop(spec[2], None)
	elif kind in ("enrollment", "competition"):
		record[kind].get(spec[1], {}).pop(spec[2], None)
	elif kind == "slot":
		record["slots"].pop(spec[1], None)
	elif kind == "book":
		record["books"] = [b for b in record["books"] if b["path"] != spec_path(spec)]


def apply_corrections(record: dict, corrections: dict | None) -> None:
	"""Put the values corrected on the import form in place of the sheet values."""
	for path, value in (corrections or {}).items():
		spec = tuple(path.split(SEP))
		if not spec or spec[0] not in ("school", "staff", "enrollment", "competition", "slot", "book", "payment"):
			continue
		if value is None or _text(value) == "":
			_drop_value(record, spec)
		else:
			_put_value(record, spec, value)
		record["labels"].setdefault(path, spec_label(spec))


# --------------------------------------------------------------------------------------------------
# Checks
# --------------------------------------------------------------------------------------------------


def _subject_codes(name: str, abbr: str | None) -> set[str]:
	"""Keys a School Subject is known by: its abbreviation and the code in brackets in its name."""
	paren = re.search(r"\(([A-Za-z]+)\)\s*$", name)
	return {(abbr or "").upper(), paren.group(1).upper() if paren else ""} - {""}


# Words that do not tell subjects apart, ignored when a header is matched to a subject by name.
NAME_FILLER = {"NATIONAL", "INTERNATIONAL", "OLYMPIAD", "EXAM", "EXAMS", "TEACHER", "COORDINATOR", "THE", "OF", "AND"}


def _name_words(text: str) -> frozenset[str]:
	"""Words of a subject name or header, without the code in brackets and filler words."""
	text = re.sub(r"\([^)]*\)", " ", _header(text))
	return frozenset(re.findall(r"[A-Z]+", text)) - NAME_FILLER


def _is_wof_subject(name) -> bool:
	"""WOF's own olympiads, by name. The Customer has no slot field for them."""
	return "WOF" in _name_words(name or "")


def subject_for(header: str, ctx) -> str | None:
	"""The School Subject a column header means: by key (code or keyword), else by name.

	By name, every word of the subject's name must be in the header. Subjects of the exam
	schedule are tried first, and the longest name wins ("WOF Indian Heritage Olympiad").

	A WOF header takes the WOF subject first: "WOF Global GK Olympiad" also has the word GK, which
	would otherwise find the ITO General Knowledge subject."""
	if _is_wof_subject(header):
		words = _name_words(header)
		for names in (ctx.schedule, ctx.subject_words):
			found = [n for n in names if _is_wof_subject(n) and ctx.subject_words.get(n, {""}) <= words]
			if found:
				return max(found, key=lambda n: len(ctx.subject_words[n]))
	subject = ctx.subject_by_key.get(subject_key(header) or "")
	if subject:
		return subject
	words = _name_words(header)
	if not words:
		return None
	for names in (ctx.schedule, ctx.subject_words):
		found = [n for n in names if ctx.subject_words.get(n) and ctx.subject_words[n] <= words]
		if found:
			return max(found, key=lambda n: len(ctx.subject_words[n]))
	return None


def build_context(exam_detail: str) -> frappe._dict:
	ed = frappe.get_doc("Yearly Exam Date", exam_detail)
	if ed.docstatus != 1:
		frappe.throw(_("Choose a submitted exam schedule."))
	is_lc = bool(ed.is_little_champ)

	# Only subjects of the schedule's own program: a Little Champ schedule never offers ITO subjects.
	schedule = {}
	competitions = []  # Chitrakala competitions of the schedule (For Chitrakala)
	for row in ed.target_dates:
		if row.subject and row.for_chitrakala and not is_lc and row.subject not in competitions:
			competitions.append(row.subject)
		if row.subject and not row.for_chitrakala and (is_lc or not row.is_little_champ):
			schedule[row.subject] = {n: row.get(f"tg_date_{n}") for n in (1, 2, 3)}

	subjects = frappe.get_all(
		"School Subject", filters={"little_champ": int(is_lc)}, fields=["name", "abbr"], order_by="name asc"
	)
	by_key = {}
	for row in subjects:
		for key in _subject_codes(row.name, row.abbr):
			by_key.setdefault(key, row.name)
	# A subject of this schedule wins over another School Subject with the same key, so a sheet
	# column finds the subject the schedule uses even when the names differ a little
	# ("Essay Olympiad (NESO)" in the sheet, "National Essay Olympiad" in the schedule).
	# Its own codes (abbreviation, code in brackets) first, then the key read from its name.
	scheduled = [row for row in subjects if row.name in schedule]
	for row in scheduled:
		for key in _subject_codes(row.name, row.abbr):
			by_key[key] = row.name
	named = {}
	for row in scheduled:
		key = subject_key(row.name)
		if key and not any(key in _subject_codes(r.name, r.abbr) for r in scheduled):
			named.setdefault(key, row.name)
	by_key.update(named)

	# Book items per School Subject: {subject: {field: {class}}}, Little Champ subjects included.
	book_classes = {}
	for row in frappe.get_all(
		"School Subject CT",
		filters={"parenttype": "School Subject", "parentfield": ("in", BOOK_QTY_FIELDS), "item": ("is", "set")},
		fields=["parent", "parentfield", "class"],
	):
		book_classes.setdefault(row.parent, {}).setdefault(row.parentfield, set()).add(str(row.get("class")))

	# An ITO school may also order the Little Champ books, so ITO matches books of every subject.
	# A Little Champ school orders only Little Champ books.
	book_filters = {"little_champ": 1} if is_lc else {}
	return frappe._dict(
		exam_detail=ed.name,
		academic_year=ed.academic_year,
		is_lc=is_lc,
		program=_("Little Champ") if is_lc else _("ITO"),
		exam_classes=list(LC_CLASSES) if is_lc else CLASSES,
		subject_by_key=by_key,
		subject_words={row.name: _name_words(row.name) for row in subjects},
		schedule=schedule,
		competitions=competitions,
		fees={},  # program -> company, item and rate of its registration fee, or the error text
		book_classes=book_classes,
		book_subjects={
			row.name: (row.abbr or "").upper()
			for row in frappe.get_all("School Subject", filters=book_filters, fields=["name", "abbr"])
		},
		all_subjects=set(frappe.get_all("School Subject", pluck="name")),
		little_champ_subjects=set(frappe.get_all("School Subject", {"little_champ": 1}, pluck="name")),
		classes=set(frappe.get_all("Class", pluck="name")),
		states={**STATE_ALIASES, **{name.lower(): name for name in STATE_NAME_TO_CODE}},
		codes_seen=set(),
		book_matches={},  # (book type, column header, class) -> (subject, field) or None
		slot_use={},  # (subject, letter) -> number of schools, for the schedule gap check
	)


class Issues:
	"""Errors and warnings of one row, each tied to a sheet cell where possible."""

	def __init__(self, record):
		self.record = record
		self.items = []

	def add(self, level, category, text, path=None, fix=None, action=None):
		self.items.append(
			{
				"level": level,
				"category": category,
				"text": text,
				"path": path,
				"cell": self.record["cells"].get(path) if path else None,
				"label": self.record["labels"].get(path) if path else None,
				"fix": fix,
				"action": action,
			}
		)

	def error(self, *args, **kwargs):
		self.add("error", *args, **kwargs)

	def warning(self, *args, **kwargs):
		self.add("warning", *args, **kwargs)

	@property
	def errors(self):
		return [i for i in self.items if i["level"] == "error"]

	@property
	def warnings(self):
		return [i for i in self.items if i["level"] == "warning"]


def issue_text(issue) -> str:
	where = " ".join(p for p in (issue.get("cell"), issue.get("label")) if p)
	text = f"{where}: {issue['text']}" if where else issue["text"]
	if issue.get("fix"):
		text += " " + _("(suggested: {0})").format(issue["fix"])
	return text


def suggest_email(value) -> str | None:
	"""A likely intended email for a mistyped one, or None."""
	email = _text(value).lower().replace(" ", "").replace(",", ".").replace("..", ".")
	email = email.strip(".")
	if "@" not in email:
		match = re.match(rf"^(.+?)({'|'.join(EMAIL_DOMAINS)})\.?(com|in|co\.in)?$", email)
		if not match or match.group(1).endswith("."):
			return None
		email = f"{match.group(1)}@{match.group(2)}.{match.group(3) or 'com'}"
	local, _sep, domain = email.partition("@")
	for name in EMAIL_DOMAINS:
		if re.fullmatch(rf"{name}\.?(com|in|co\.?in)?", domain):
			tld = re.sub(rf"^{name}\.?", "", domain) or "com"
			tld = "co.in" if tld in ("coin", "co.in") else tld
			domain = f"{name}.{tld}"
			break
	else:
		domain = re.sub(r"(?<=[a-z0-9])(com|in|org|net|edu)$", r".\1", domain) if "." not in domain else domain
	email = f"{local}@{domain}"
	if email != _text(value).lower() and validate_email_address(email):
		return email
	return None


def suggest_state(value, ctx) -> str | None:
	text = _text(value).lower().replace("&", "and")
	match = difflib.get_close_matches(text, list(ctx.states), n=1, cutoff=0.75)
	return ctx.states[match[0]] if match else None


def _ten_digits(text):
	digits = re.sub(r"\D", "", text)
	if len(digits) == 12 and digits.startswith("91"):
		digits = digits[2:]
	elif len(digits) == 11 and digits.startswith("0"):
		digits = digits[1:]
	return digits if len(digits) == 10 else None


def _mobile(value):
	"""(normalized mobile, error text) for a mobile cell.

	+91 is added to every number. A cell with several numbers (9876543210/9123456789) keeps the
	first valid one, and a cell with only zeros, dashes or dots (0, -) counts as empty."""
	text = _text(value)
	if not re.sub(r"[\s0.\-]", "", text):
		return None, None
	digits = _ten_digits(text) or next(
		(d for d in map(_ten_digits, re.split(r"[/,;&|]|\s{2,}|\bor\b", text, flags=re.I)) if d), None
	)
	if not digits:
		return None, _("{0} is not a 10-digit mobile number").format(text)
	return f"+91 {digits}", None  # Phone fields need the country code, stored as the portal does


def _date(value):
	if isinstance(value, datetime.datetime):
		return value.date()
	if isinstance(value, datetime.date):
		return value
	text = _text(value)
	if not text:
		return None
	# dateutil directly: frappe's getdate shows an "Invalid Date" pop-up for each bad cell,
	# while here a bad date is only a warning on its row.
	try:
		return date_parser.parse(text, dayfirst=True).date()
	except (ValueError, OverflowError):
		return None


def _whole_number(value):
	count = value if isinstance(value, (int, float)) else _text(value)
	if isinstance(count, str) and count.isdigit():
		count = int(count)
	if not isinstance(count, (int, float)) or count < 0 or int(count) != count:
		return None
	return int(count)


def _program_prefix(code) -> str:
	"""CK or WF of a Chitrakala or WOF school code (CKMP0001), else an empty string."""
	return code[:2] if re.match(r"(?:CK|WF)[A-Z]{2,}\d", code or "") else ""


def _code_field(ctx) -> str:
	"""The Customer field that holds the school code: custom_school_code for Little Champ."""
	return "custom_school_code" if ctx.is_lc else "custom_ito_school_code"


def check_record(record: dict, ctx) -> frappe._dict:
	"""Validate a record and build the clean values to import. Adds 'issues', 'errors', 'warnings'."""
	issues = Issues(record)
	src = record["school"]
	clean = frappe._dict(row_no=record["row_no"])
	sp = lambda field: spec_path(("school", field))  # noqa: E731

	clean.school_code = _text(src.get("school_code")).upper()
	if ctx.is_lc and clean.school_code and not clean.school_code.startswith(LC_PREFIX):
		# Same as the Customer naming: a Little Champ code always starts with LC (KA0001 -> LCKA0001).
		clean.school_code = LC_PREFIX + clean.school_code
	clean.school_name = _text(src.get("school_name"))
	if not clean.school_code:
		issues.error("missing", _("School Code is missing"), sp("school_code"))
	if not clean.school_name:
		issues.error("missing", _("School Name is missing"), sp("school_name"))

	if clean.school_code:
		if clean.school_code in ctx.codes_seen:
			issues.error("duplicate", _("this School Code appears more than once in the file"), sp("school_code"))
		ctx.codes_seen.add(clean.school_code)

	# State is a master: it must be one of the known states, and the school code must use its prefix.
	clean.state = None
	if src.get("state"):
		clean.state = ctx.states.get(_text(src["state"]).lower().replace("&", "and"))
		if not clean.state:
			issues.error(
				"state",
				_("{0} is not a known state").format(_text(src["state"])),
				sp("state"),
				fix=suggest_state(src["state"], ctx),
			)
	elif clean.school_code:
		issues.error("state", _("State is missing"), sp("state"))
	clean.existing = None
	if clean.school_code:
		clean.existing = frappe.db.exists("Customer", clean.school_code) or frappe.db.get_value(
			"Customer", {_code_field(ctx): clean.school_code}, "name"
		)
	program_prefix = _program_prefix(clean.school_code) if not ctx.is_lc else ""
	# A new school's code must fit its state. An existing school keeps its code, so only warn.
	code_issue = issues.warning if clean.existing else issues.error
	if clean.state and clean.school_code:
		prefix = (LC_PREFIX if ctx.is_lc else program_prefix) + STATE_NAME_TO_CODE[clean.state]
		match = re.match(r"^([A-Z]+)\d+$", clean.school_code)
		if not match:
			code_issue("code", _("must be letters followed by digits"), sp("school_code"))
		elif match.group(1) != prefix:
			code_issue(
				"code",
				_("{0} does not start with {1}, the code for {2}").format(clean.school_code, prefix, clean.state),
				sp("school_code"),
			)

	for field in ("city", "taluka", "district", "address"):
		clean[field] = _text(src.get(field)) or None
	if clean.district:
		clean.district = clean.district.title()

	clean.pincode = _text(src.get("pincode")) or None
	if clean.pincode and not re.fullmatch(r"\d{6}", clean.pincode):
		digits = re.sub(r"\D", "", clean.pincode)
		issues.warning(
			"address",
			_("{0} is not a 6-digit PIN code, it is not saved").format(clean.pincode),
			sp("pincode"),
			fix=digits if len(digits) == 6 else None,
		)
		clean.pincode = None
	if any(clean.get(f) for f in ("address", "city", "pincode")) and not (clean.address and clean.city):
		missing = "city" if clean.address else "address"
		issues.warning("address", _("Address and City are both needed, the address is not saved"), sp(missing))
		clean.address = None

	clean.mobile = clean.email = None
	if src.get("mobile"):
		clean.mobile, error = _mobile(src["mobile"])
		if error:
			issues.warning("mobile", _("{0}, it is not saved").format(error), sp("mobile"))
	if src.get("email"):
		email = _text(src["email"]).lower()
		if validate_email_address(email):
			clean.email = email
		else:
			issues.warning(
				"email", _("{0} is not a valid email, it is not saved").format(email), sp("email"),
				fix=suggest_email(email),
			)

	clean.registration_date = None
	if src.get("registration_date"):
		clean.registration_date = _date(src["registration_date"])
		if not clean.registration_date:
			issues.warning(
				"date", _("{0} is not a date, it is not saved").format(_text(src["registration_date"])),
				sp("registration_date"),
			)

	_check_programs(src, ctx, clean, issues)
	_check_staff(record, ctx, clean, issues)
	slot_by_subject_key = _check_slots(record, ctx, clean, issues)
	_check_enrollment(record, ctx, clean, issues, slot_by_subject_key)
	_check_competitions(record, ctx, clean, issues)
	_check_program_fees(ctx, clean, issues)
	clean.books = _check_books(record["books"], ctx, issues)
	clean.payment = _read_payment(record["payment"])
	if record.get("is_register"):
		_check_register(record, clean, issues)

	if clean.existing:
		category, is_lc = frappe.db.get_value(
			"Customer", clean.existing, ["custom_customer_category", "custom_is_little_champ"]
		)
		if category and category != "School Customer" or bool(is_lc) != ctx.is_lc:
			issues.error(
				"customer",
				_("Customer {0} exists but is not an {1} school").format(clean.existing, ctx.program),
				sp("school_code"),
			)

	clean.issues = issues.items
	clean.errors = issues.errors
	clean.warnings = issues.warnings
	clean.fields = _editable_fields(record, ctx)
	return clean


def _check_programs(src, ctx, clean, issues):
	"""The WOF and CHITRAKALA columns: 1 means the school is in that program."""
	stored = {}
	if clean.existing:
		stored = frappe.db.get_value("Customer", clean.existing, list(PROGRAM_FIELDS.values()), as_dict=True) or {}
	clean.program_marks = []  # programs with 1 or yes in this row, to tick on the Customer
	by_code = PROGRAM_PREFIXES.get(_program_prefix(clean.school_code)) if not ctx.is_lc else None
	for field, customer_field in PROGRAM_FIELDS.items():
		value = _text(src.get(field)).upper()
		path = spec_path(("school", field))
		clean[field] = not ctx.is_lc and bool(cint(stored.get(customer_field)))
		if not value and field == by_code:
			value = "1"
		if value in ("", "0", "NO", "N", "FALSE"):
			continue
		if value not in ("1", "YES", "Y", "TRUE"):
			issues.error("program", _("must be 1, Yes or empty, not {0}").format(value), path)
		elif ctx.is_lc:
			issues.error("program", _("a Little Champ schedule cannot import WOF or Chitrakala schools"), path)
		else:
			clean[field] = True
			clean.program_marks.append(field)
	if "is_wof" in clean.program_marks and clean.existing and not cint(stored.get("custom_is_wof")):
		summary = _exams_summary_name(clean.existing, ctx)
		if summary and any(_own_row(row, ctx) for row in frappe.get_doc("Exams Summary", summary).exam_summary):
			issues.warning(
				"program",
				_("this school already has ITO exam rows in {0}, they are kept and the WOF exams are added").format(summary),
				spec_path(("school", "is_wof")),
			)


def _check_competitions(record, ctx, clean, issues):
	"""Chitrakala counts per competition and group, with the rules of the portal's Entry Matrix: Group A
	only for colouring; handwriting counts Groups B and C under B, and D and E under D."""
	matrix = {}
	entered = False
	for header, by_group in record["competition"].items():
		key = competition_key(header)
		subject = next(
			(c for c in ctx.competitions if _header(c) == _header(header) or (key and competition_key(c) == key)), None
		)
		for leaf, value in by_group.items():
			path = spec_path(("competition", header, leaf))
			count = _whole_number(value)
			if count is None:
				issues.error("count", _("{0} is not a whole number").format(_text(value)), path)
				continue
			if not count:
				continue
			entered = True
			if not clean.is_chitrakala:
				issues.error("program", _("has a count, but CHITRAKALA is not 1 or Yes for this school"), path)
				break
			if not subject:
				issues.error(
					"schedule",
					_("{0} is not a Chitrakala competition of exam schedule {1}").format(header.title(), ctx.exam_detail),
					path,
				)
				break
			group = _group_key(leaf)
			if not group:
				issues.error("class", _("{0} is not Group A to E").format(leaf), path)
				continue
			if group == "group_a" and not is_colouring(subject):
				issues.warning("count", _("Group A can only take colouring, {0} not saved").format(count), path)
				continue
			if key == "handwriting":
				group = {"group_c": "group_b", "group_e": "group_d"}.get(group, group)
			row = matrix.setdefault(subject, dict.fromkeys(GROUPS, 0))
			row[group] += count
	clean.competitions = matrix
	if "is_chitrakala" in clean.program_marks and not entered:
		issues.warning(
			"program", _("no Chitrakala counts in this row, the school is only marked as Chitrakala"),
			spec_path(("school", "is_chitrakala")),
		)


def _check_register(record, clean, issues):
	"""What only the Chitrakala register has: the retention, a student total and cancelled schools."""
	src = record["payment"]
	clean.payment.as_paid = True  # the amount is the registration payment alone, so it is used as it is
	if _text(src.get("status")).upper().startswith("CANCEL"):
		issues.error("payment", _("the registration is cancelled, the school is not imported"), spec_path(("payment", "status")))
	total, retention = _whole_number(src.get("total")), src.get("retention")
	if total and isinstance(retention, (int, float)) and 0 < retention < total:
		clean.retention = flt(retention / total * 100, 2)
	count, entries = _whole_number(src.get("student_count")), _competition_entries(clean)
	if count and count != entries:
		issues.warning(
			"count",
			_("STUDENT COUNT is {0} but the groups add up to {1}, the groups are saved and billed").format(count, entries),
			spec_path(("payment", "student_count")),
		)


def _competition_entries(clean) -> int:
	return sum(sum(groups.values()) for groups in clean.competitions.values())


def _check_program_fees(ctx, clean, issues):
	"""A WOF or Chitrakala row needs its own fee in ERP. Only those rows stop, not the whole file."""
	for program, field, billed in (("WOF", "is_wof", clean.enrollment), ("Chitrakala", "is_chitrakala", clean.competitions)):
		if clean[field] and billed:
			error = _program_fee(ctx, program).get("error")
			if error:
				issues.error("fee", error, spec_path(("school", field)))


def _check_staff(record, ctx, clean, issues):
	"""Each staff role must map to a School Subject (Principal and Overall Coordinator included)."""
	clean.staff = {}
	clean.principal = None
	for role, person in record["staff"].items():
		if not any(_text(v) for v in person.values()):
			continue
		path = lambda leaf: spec_path(("staff", role, leaf))  # noqa: E731
		if "PRINCIPAL" in role:
			subject = "Principal"
		elif "OVERALL" in role or role.startswith("COORDINATOR"):
			subject = "Overall Coordinator"
		elif role == ART_TEACHER.upper() and ART_TEACHER in ctx.all_subjects:
			subject = ART_TEACHER
		else:
			subject = subject_for(role, ctx)
		if not subject or subject not in ctx.all_subjects:
			issues.warning(
				"staff", _("no School Subject matches this role, the teacher is not saved"), path("name"),
				action={"type": "create_subject", "header": role, "key": subject_key(role) or ""},
			)
			continue
		name = _text(person.get("name")).title()
		if not name:
			issues.warning("staff", _("name is missing, this person is not saved"), path("name"))
			continue
		entry = {"name": name, "role": subject, "mobile": None, "email": None}
		if person.get("mobile"):
			entry["mobile"], error = _mobile(person["mobile"])
			if error:
				issues.warning("mobile", _("{0}, it is not saved").format(error), path("mobile"))
		if person.get("email"):
			email = _text(person["email"]).lower()
			if validate_email_address(email):
				entry["email"] = email
			else:
				issues.warning(
					"email", _("{0} is not a valid email, it is not saved").format(email), path("email"),
					fix=suggest_email(email),
				)
		if subject == "Principal":
			clean.principal = entry
		clean.staff[subject] = entry


def _check_slots(record, ctx, clean, issues):
	"""Slots: letters A/B/C, stored on the Customer and used for the slot date of the exam rows.

	ITO slots are keyed by subject key. The Customer has no Little Champ slot fields, so a Little
	Champ slot is keyed by School Subject and only gives the date of that subject's exam rows."""
	clean.slots = {}
	slot_by_subject_key = {}
	for header, value in record["slots"].items():
		letter = _text(value).upper()
		if ctx.is_lc:
			subject = subject_for(header, ctx)
			if not subject:
				continue
			if letter not in SLOT_LETTERS:
				issues.error("slot", _("must be A, B or C, not {0}").format(letter), spec_path(("slot", header)))
				continue
			slot_by_subject_key[subject] = letter
			continue
		if _is_wof_subject(header):
			subject = subject_for(header, ctx)
			if letter not in SLOT_LETTERS:
				issues.error("slot", _("must be A, B or C, not {0}").format(letter), spec_path(("slot", header)))
			elif subject:
				slot_by_subject_key[subject] = letter
			continue
		key = subject_key(header)
		if key not in SLOT_FIELDS:
			continue  # e.g. EVS: no exam and no slot field on the school
		if letter not in SLOT_LETTERS:
			issues.error("slot", _("must be A, B or C, not {0}").format(letter), spec_path(("slot", header)))
			continue
		clean.slots[SLOT_FIELDS[key]] = letter
		slot_by_subject_key[key] = letter
	return slot_by_subject_key


def _check_enrollment(record, ctx, clean, issues, slot_by_subject_key):
	"""Subject must exist and be in the exam schedule; counts are whole numbers."""
	clean.enrollment = []
	clean.slot_gaps = []
	for header, by_class in record["enrollment"].items():
		key = subject_key(header)
		subject = subject_for(header, ctx)
		first_path = spec_path(("enrollment", header, next(iter(by_class), "")))
		if not subject:
			issues.error(
				"subject", _("{0} has no matching School Subject").format(header.title()), first_path,
				action={"type": "create_subject", "header": header, "key": key or ""},
			)
			continue
		if subject not in ctx.schedule:
			issues.error(
				"schedule", _("{0} is not in exam schedule {1}").format(subject, ctx.exam_detail), first_path,
				action={"type": "add_to_schedule", "subject": subject},
			)
			continue
		letter = slot_by_subject_key.get(subject if ctx.is_lc or _is_wof_subject(subject) else key)
		slot_date = ctx.schedule[subject].get(SLOT_LETTERS[letter]) if letter else None
		added = False
		for class_header, value in by_class.items():
			path = spec_path(("enrollment", header, class_header))
			class_name = class_from_header(class_header, ctx.classes)
			if class_name not in ctx.classes:
				issues.error("class", _("{0} is not a known Class").format(class_header), path)
				continue
			if ctx.is_lc and class_name not in LC_CLASSES:
				issues.error(
					"class", _("{0} is not a Little Champ class (Nursery, Junior KG, Senior KG)").format(class_header), path
				)
				continue
			count = _whole_number(value)
			if count is None:
				issues.error("count", _("{0} is not a whole number").format(_text(value)), path)
				continue
			if count:
				added = True
				clean.enrollment.append(
					{"subject": subject, "class": class_name, "no_of_students": count, "slot_date": slot_date}
				)
		if added and letter and not slot_date:
			clean.slot_gaps.append((subject, letter))


def _book_subject_candidates(header: str, ctx) -> list[str]:
	"""School Subjects a book column header may mean: by abbreviation or by name."""
	key = subject_key(header) or ""
	header_up = _header(header)
	found = []
	if ctx.is_lc:
		# A short Little Champ header ("MATHS WB") names the subject the way exam columns do.
		subject = subject_for(header, ctx)
		if subject in ctx.book_subjects:
			found.append(subject)
	for name, abbr in ctx.book_subjects.items():
		paren = re.search(r"\(([A-Za-z]+)\)\s*$", name)
		keys = {abbr, paren.group(1).upper() if paren else ""} - {""}
		plain = re.sub(r"\s*\([^)]*\)\s*$", "", name).upper()
		if name not in found and (
			key in keys or (key and re.search(rf"\b{re.escape(key)}\b", name.upper())) or plain in header_up
		):
			found.append(name)
	return found


def _resolve_book(book_type, header, class_name, ctx):
	"""(subject, Study Material Order field) a book column refers to, or None when no item is set.

	Every school row has the same book columns, so each column is matched once per check."""
	key = (book_type, header, class_name)
	if key not in ctx.book_matches:
		ctx.book_matches[key] = next(
			(
				(subject, field)
				for subject in _book_subject_candidates(header, ctx)
				for field in BOOK_FIELDS[book_type]
				if class_name in ctx.book_classes.get(subject, {}).get(field, ())
			),
			None,
		)
	return ctx.book_matches[key]


def _check_books(cells: list[dict], ctx, issues) -> list[dict]:
	"""Book counts as Books Selection CT rows, one per subject and class.

	Each count goes to the first book field whose School Subject table has an item for that class.
	A count with no book item is a warning: that count is not saved.
	"""
	rows = {}
	seen = set()
	for cell in cells:
		path = cell["path"]
		count = _whole_number(cell["value"])
		if count is None:
			issues.error("count", _("{0} is not a whole number").format(_text(cell["value"])), path)
			continue
		if not count:
			continue

		class_name = class_from_header(cell["class"], ctx.classes)
		if class_name not in ctx.classes:
			issues.error("class", _("{0} is not a known Class").format(cell["class"]), path)
			continue

		target = _resolve_book(cell["type"], cell["subject"], class_name, ctx)
		if not target:
			issues.warning("book", _("no book item is set for this subject and class, {0} not saved").format(count), path)
			continue

		if (target, class_name) in seen:
			issues.error("duplicate", _("the same book has more than one column in this row"), path)
			continue
		seen.add((target, class_name))

		subject, field = target
		row = rows.setdefault((subject, class_name), {"subject": subject, "class_grade": class_name})
		row[field] = int(count)
	return list(rows.values())


def _editable_fields(record, ctx) -> list[dict]:
	"""School and staff values of a row, for the "Edit values" dialog."""
	fields = []
	for field, label in SCHOOL_LABELS.items():
		if ctx.is_lc and field in PROGRAM_FIELDS:
			continue
		path = spec_path(("school", field))
		fields.append({"path": path, "label": label, "value": _text(record["school"].get(field))})
	for role, person in record["staff"].items():
		for leaf in ("name", "mobile", "email"):
			path = spec_path(("staff", role, leaf))
			fields.append({"path": path, "label": f"{role.title()} {leaf.title()}", "value": _text(person.get(leaf))})
	return fields


def _preview(clean, ctx) -> dict:
	"""What the row will change: field changes (old -> new), exam rows and books."""
	changes = []
	if clean.existing:
		old = frappe.db.get_value("Customer", clean.existing, [f for f, _l, _k in CUSTOMER_PREVIEW], as_dict=True) or {}
		for field, label, key in CUSTOMER_PREVIEW:
			new = clean.get(key)
			if new and _text(new) != _text(old.get(field)):
				changes.append({"label": label, "old": _text(old.get(field)), "new": _text(new)})
		old_slots = frappe.db.get_value("Customer", clean.existing, list(clean.slots), as_dict=True) or {} if clean.slots else {}
		for field, letter in clean.slots.items():
			if _text(old_slots.get(field)) != letter:
				label = next((k for k, v in SLOT_FIELDS.items() if v == field), field)
				changes.append({"label": f"Slot {label}", "old": _text(old_slots.get(field)), "new": letter})
		address = frappe.db.get_value(
			"Address", {"address_title": clean.existing}, ["address_line1", "city", "pincode"], as_dict=True
		) or {}
		for field, label, key in (("address_line1", "Address", "address"), ("city", "City", "city"), ("pincode", "PIN Code", "pincode")):
			if clean.address and clean.get(key) and _text(clean.get(key)) != _text(address.get(field)):
				changes.append({"label": label, "old": _text(address.get(field)), "new": _text(clean.get(key))})
	else:
		for _field, label, key in CUSTOMER_PREVIEW:
			if clean.get(key):
				changes.append({"label": label, "old": "", "new": _text(clean.get(key))})
	for field in clean.program_marks:
		if not (clean.existing and cint(frappe.db.get_value("Customer", clean.existing, PROGRAM_FIELDS[field]))):
			changes.append({"label": f"Is {PROGRAM_LABELS[field].title() if field != 'is_wof' else 'WOF'}", "old": _("No"), "new": _("Yes")})

	return {
		"is_new": not clean.existing,
		"changes": changes,
		"staff": [{"role": k, **v} for k, v in clean.staff.items()],
		"exams": clean.enrollment + _competition_rows(clean),
		"books": [
			{
				"subject": b["subject"],
				"class": b["class_grade"],
				"books": {BOOK_FIELD_LABELS[f]: b[f] for f in BOOK_QTY_FIELDS if f in b},
			}
			for b in clean.books
		],
	}


# --------------------------------------------------------------------------------------------------
# Import
# --------------------------------------------------------------------------------------------------


def import_record(clean, ctx) -> str:
	"""Create or update everything for one school. Returns the Customer name."""
	from ito_customization.ito_customization import api

	customer = frappe.get_doc("Customer", clean.existing) if clean.existing else frappe.new_doc("Customer")
	_step(clean, _("creating the school (Customer {0})") if customer.is_new() else _("updating the school (Customer {0})"), clean.existing or clean.school_code)
	if customer.is_new():
		# Little Champ schools are always "Littlechamp" (the Customer validate hook enforces it on every save,
		# but links are checked before that hook runs on insert, so it is set here too).
		customer.customer_type = LC_CUSTOMER_TYPE if ctx.is_lc else "Company"
		customer.custom_customer_category = "School Customer"
		customer.custom_is_little_champ = int(ctx.is_lc)
		customer.set(_code_field(ctx), clean.school_code)
		customer.custom_country = "India"

	# Only fill what the sheet has: an empty cell never clears stored data.
	for field, value in _customer_values(clean, ctx).items():
		if value:
			customer.set(field, value)
	if customer.is_new():
		customer.insert(ignore_permissions=True)
	else:
		customer.save(ignore_permissions=True)

	# The address, principal and teachers are side records: when one of them cannot be saved it is
	# rolled back, logged and noted on the row, and the school, its exams, books and billing still
	# import. The Exams Summary and Study Material Order stay required, since billing is built from them.
	clean.part_notes = []
	if clean.address and clean.city:
		_step(clean, _("saving the school address"))
		_save_part(clean, _("School address"), lambda: api.create_or_update_address(
			customer.name,
			{
				"school_address": clean.address,
				"city": clean.city,
				"state": clean.state,
				"pincode": clean.pincode,
				"taluka": clean.taluka,
				"district": clean.district,
			},
		))

	if clean.principal:
		_step(clean, _("saving the principal contact {0}"), clean.principal.get("name"))
		_save_part(clean, _("Principal contact"), lambda: api.create_or_update_principal(clean.principal, customer.name))

	# A teacher that cannot be saved (its email belongs to another school's teacher ...) is skipped
	# with a note on the row; the rest of the school still imports. Unchanged teachers are not saved.
	clean.teacher_notes = []
	if clean.staff:
		_step(clean, _("saving the teachers (Teacher records and the school's Teachers Details table)"))
		_save_part(clean, _("Teachers"), lambda: api.create_or_update_teachers(
			_merge_staff(customer.name, clean.staff), customer.name, skipped=clean.teacher_notes
		))

	if clean.enrollment:
		_step(clean, _("saving the Exams Summary (exam rows)"))
		_update_exams_summary(customer.name, clean, ctx)

	if clean.competitions:
		_step(clean, _("saving the Chitrakala entries (Exams Summary and Competition Entry Matrix)"))
		_update_competitions(customer.name, clean, ctx)

	if clean.books:
		_step(clean, _("saving the Study Material Order (book counts)"))
		_update_books_selection(customer, clean, ctx)

	return customer.name


def _save_part(clean, label, save):
	"""Run one side save; on an error undo only it, log it and note it on the row."""
	frappe.db.savepoint("ito_bulk_import_part")
	try:
		save()
		frappe.db.release_savepoint("ito_bulk_import_part")
	except Exception as e:
		if is_server_error(e):
			raise  # not a problem of this record: the school is tried again, or the job stops
		frappe.db.rollback(save_point="ito_bulk_import_part")
		log = frappe.log_error(
			title=f"ITO Bulk Import row {clean.row_no}: {label} not saved",
			message=f"School {clean.school_code}, failed while {clean.get('step')}\n\n{frappe.get_traceback()}",
			reference_doctype="Customer",
			reference_name=clean.get("school_code"),
		)
		failure = _failure(e, clean, log.name if log else None)
		frappe.local.message_log = []
		clean.part_notes.append(
			_("{0} not saved: {1}").format(label, failure["text"])
			+ (f" ({_('Error Log')} {failure['log']})" if failure["log"] else "")
		)


def _step(clean, text, *args):
	"""Remember what a row is doing, so a failure says where it stopped."""
	clean.step = text.format(*args) if args else text


def _failure(e, clean, log_name) -> dict:
	"""What a failed row shows: the step, the error with any messages Frappe collected, and the Error Log."""
	text = strip_html(str(e) or "").strip()
	if text in ("''", '""', "None"):
		text = ""  # KeyError("") and the like print only quotes
	messages = []
	for raw in frappe.local.message_log or []:
		try:
			message = json.loads(raw).get("message") if isinstance(raw, str) else raw.get("message")
		except (ValueError, AttributeError):
			message = raw
		message = strip_html(str(message or "")).strip()
		if message and message not in text and message not in messages:
			messages.append(message)
	text = "\n".join([text] + messages if text else messages) or _("no message, see the Error Log")
	return {
		"step": clean.get("step") or _("checking the row"),
		"type": type(e).__name__,
		"text": text,
		"hint": _failure_hint(e, text),
		"log": log_name,
	}


def _failure_hint(e, text) -> str | None:
	"""A plain reading of the errors that come up most."""
	if "Too many queued background jobs" in text:
		return _("The background queue was full at that moment. Click Check Again and Start Import later: only rows not imported yet are tried.")
	if isinstance(e, frappe.LinkValidationError) and "Row #" in text:
		return _("A table row links to a record that does not exist (for example a teacher renamed or deleted). The row number is the table row, the name after it is the missing record.")
	if isinstance(e, frappe.LinkValidationError):
		return _("A field links to a record that does not exist on this site. Create that record or change the value.")
	if isinstance(e, frappe.MandatoryError):
		return _("A required field is empty. The text shows the document and the field.")
	if isinstance(e, frappe.DuplicateEntryError):
		return _("A record with the same name already exists.")
	return None


def _customer_values(clean, ctx) -> dict:
	marks = {PROGRAM_FIELDS[field]: 1 for field in clean.program_marks}
	if clean.get("retention"):
		marks["custom_retention"] = clean.retention
	if clean.is_wof:
		marks["custom_wof_registration_date"] = clean.registration_date
	return {
		"customer_name": clean.school_name,
		"custom_state": clean.state,
		"custom_district": clean.district,
		"custom_taluka": clean.taluka,
		"mobile_no": clean.mobile,
		"email_id": clean.email,
		"custom_registration_date": clean.registration_date,
		"custom_current_academic_year": ctx.academic_year,
		**clean.slots,
		**marks,
	}


def _merge_staff(customer: str, sheet_staff: dict) -> dict:
	"""create_or_update_teachers replaces the school's whole teacher list, so keep the teachers already
	stored for roles the sheet does not fill."""
	coordinators = {}
	for row in frappe.get_all(
		"Teachers Details",
		filters={"parent": customer, "parenttype": "Customer", "parentfield": "custom_school_teacher_details"},
		fields=["name1", "phone_number", "email_id", "subject"],
	):
		if not row.name1 or row.subject in sheet_staff:
			continue
		coordinators[f"existing-{row.name1}"] = {
			"name": frappe.db.get_value("Teacher", row.name1, "name1") or row.name1,
			"mobile": row.phone_number,
			"email": row.email_id,
			"role": row.subject or "",
		}
	for subject, person in sheet_staff.items():
		coordinators[subject] = dict(person)
	return coordinators


# Exam Summary CT form type of the rows the import writes, per program.
FORM_TYPES = {False: "ITO Registration", True: "Little Champ"}


def _form_type(ctx) -> str:
	return FORM_TYPES[bool(ctx.is_lc)]


def _own_row(row, ctx, is_wof=False) -> bool:
	"""An exam row of the registration itself, not of a book order or another form. The portal leaves
	the form type empty on the rows it writes, and every row of a WOF Exams Summary has none."""
	if is_wof:
		return not row.form_type
	return (row.form_type or _form_type(ctx)) == _form_type(ctx)


def _exams_summary_name(customer, ctx, is_wof=False):
	return frappe.db.get_value(
		"Exams Summary",
		{
			"customer": customer,
			"exam_detail": ctx.exam_detail,
			"is_wof": int(is_wof),
			"is_little_champ": int(ctx.is_lc),
		},
	)


def _exams_summary_doc(customer, ctx, is_wof=False):
	name = _exams_summary_name(customer, ctx, is_wof)
	if name:
		return frappe.get_doc("Exams Summary", name)
	doc = frappe.new_doc("Exams Summary")
	doc.update(
		{
			"customer": customer,
			"exam_detail": ctx.exam_detail,
			"is_wof": int(is_wof),
			"is_little_champ": int(ctx.is_lc),
		}
	)
	return doc


def _competition_rows(clean) -> list[dict]:
	"""The Chitrakala counts as exam rows: one per competition and group, the group in the class field."""
	return [
		{"subject": subject, "class": GROUP_LABELS[group], "no_of_students": count}
		for subject, groups in clean.competitions.items()
		for group, count in groups.items()
		if count
	]


def _entry_matrix_name(customer):
	"""The school's latest Competition Entry Matrix, the one the portal shows."""
	return frappe.db.get_value("Competition Entry Matrix", {"customer": customer}, "name", order_by="creation desc")


def _update_competitions(customer: str, clean, ctx) -> None:
	"""Save the Chitrakala counts where the portal form saves them. The Exams Summary (never the WOF one)
	may also hold the school's ITO rows, which are kept."""
	doc = _exams_summary_doc(customer, ctx)
	kept = [row.as_dict(no_default_fields=True) for row in doc.exam_summary if row.form_type != CHITRAKALA_FORM]
	doc.set("exam_summary", [])
	for row in kept + [{**row, "form_type": CHITRAKALA_FORM} for row in _competition_rows(clean)]:
		doc.append("exam_summary", row)
	doc.save(ignore_permissions=True)

	name = _entry_matrix_name(customer)
	matrix = frappe.get_doc("Competition Entry Matrix", name) if name else frappe.new_doc("Competition Entry Matrix")
	matrix.customer = customer
	matrix.is_submitted = 1
	matrix.set("entry_matrix", [{"subject": subject, **groups} for subject, groups in clean.competitions.items()])
	matrix.save(ignore_permissions=True)


def _update_exams_summary(customer: str, clean, ctx) -> None:
	doc = _exams_summary_doc(customer, ctx, clean.is_wof)

	# Keep rows of other forms (book orders ...) and the teacher details already typed on exam rows.
	kept, previous = [], {}
	for row in doc.exam_summary:
		if _own_row(row, ctx, clean.is_wof):
			previous[(str(row.get("class")), row.subject)] = row
		else:
			kept.append(row)

	doc.set("exam_summary", [])
	for row in kept:
		doc.append("exam_summary", row.as_dict(no_default_fields=True))

	for entry in clean.enrollment:
		old = previous.get((entry["class"], entry["subject"]))
		teacher = clean.staff.get(entry["subject"]) or {}
		doc.append(
			"exam_summary",
			{
				"form_type": None if clean.is_wof else _form_type(ctx),
				"subject": entry["subject"],
				"class": entry["class"],
				"no_of_students": entry["no_of_students"],
				"teacher_name": (old and old.teacher_name) or teacher.get("name"),
				"whatsapp_no": (old and old.whatsapp_no) or teacher.get("mobile"),
				"slot_date": entry["slot_date"] or (old and old.slot_date) or None,
			},
		)

	if doc.is_new():
		doc.insert(ignore_permissions=True)
	else:
		doc.save(ignore_permissions=True)


def _open_books_selection(customer):
	return frappe.db.get_value("Study Material Order", {"customer": customer, "is_submitted": 0, "round": ["!=", "Round 2"]})


def _update_books_selection(customer, clean, ctx) -> None:
	"""Put the sheet's book counts on the school's open Study Material Order (the one the Book Order page
	edits), or a new one. Submitted selections are orders already placed and are never changed.

	A subject and class in the sheet gets the sheet's counts for the book types the sheet fills; its
	other book types and the rows the sheet does not mention are kept.
	"""
	name = _open_books_selection(customer.name)
	if name:
		doc = frappe.get_doc("Study Material Order", name)
	else:
		doc = frappe.new_doc("Study Material Order")
		doc.customer = customer.name
		doc.order_date = clean.registration_date or frappe.utils.nowdate()
	doc.customer_name = customer.customer_name
	doc.academic_year = ctx.academic_year

	existing = {(row.subject, str(row.class_grade)): row for row in doc.select_books}
	for entry in clean.books:
		row = existing.get((entry["subject"], entry["class_grade"]))
		if not row:
			row = doc.append("select_books", {"subject": entry["subject"], "class_grade": entry["class_grade"]})
		for field in BOOK_QTY_FIELDS:
			if field in entry:
				row.set(field, entry[field])

	if doc.is_new():
		doc.insert(ignore_permissions=True)
	else:
		doc.save(ignore_permissions=True)


# --------------------------------------------------------------------------------------------------
# Undo: what a row created and the values it replaced
# --------------------------------------------------------------------------------------------------


def _principal_contact(customer):
	rows = frappe.db.sql(
		"""SELECT c.name FROM `tabContact` c JOIN `tabDynamic Link` l ON l.parent = c.name
		WHERE c.designation = 'Principal' AND l.link_doctype = 'Customer' AND l.link_name = %s LIMIT 1""",
		(customer,),
	)
	return rows[0][0] if rows else None


def _child_rows(doc, field):
	return [row.as_dict(no_default_fields=True) for row in doc.get(field)]


def _snapshot(clean, ctx) -> dict:
	"""The state of what a row is going to touch, before it is imported."""
	snap = {"customer": None, "address": None, "contact": None, "exams_summary": None, "wof_summary": None, "entry_matrix": None, "books_selection": None}
	customer = clean.existing
	if not customer:
		return snap
	doc = frappe.get_doc("Customer", customer)
	fields = list(_customer_values(clean, ctx)) + list(SLOT_FIELDS.values())
	snap["customer"] = {
		"name": customer,
		"values": {f: doc.get(f) for f in fields},
		"teachers": _child_rows(doc, "custom_school_teacher_details"),
		"teacher_ids": frappe.get_all("Teacher", {"customer_reference": customer}, pluck="name"),
	}
	address = frappe.db.exists("Address", {"address_title": customer})
	if address:
		a = frappe.get_doc("Address", address)
		snap["address"] = {
			"name": address,
			"values": {f: a.get(f) for f in ("address_line1", "city", "state", "pincode", "custom_taluka", "custom_district")},
		}
	contact = _principal_contact(customer)
	if contact:
		c = frappe.get_doc("Contact", contact)
		snap["contact"] = {
			"name": contact,
			"values": {"first_name": c.first_name},
			"email_ids": _child_rows(c, "email_ids"),
			"phone_nos": _child_rows(c, "phone_nos"),
		}
	for key, is_wof in (("exams_summary", False), ("wof_summary", True)):
		es = _exams_summary_name(customer, ctx, is_wof)
		if es:
			snap[key] = {"name": es, "rows": _child_rows(frappe.get_doc("Exams Summary", es), "exam_summary")}
	matrix = _entry_matrix_name(customer)
	if matrix:
		m = frappe.get_doc("Competition Entry Matrix", matrix)
		snap["entry_matrix"] = {
			"name": matrix,
			"values": {"is_submitted": m.is_submitted},
			"rows": _child_rows(m, "entry_matrix"),
		}
	bs = _open_books_selection(customer)
	if bs:
		snap["books_selection"] = {"name": bs, "rows": _child_rows(frappe.get_doc("Study Material Order", bs), "select_books")}
	return snap


def _undo_record(snap, customer, ctx) -> dict:
	"""After import: what was created, what was updated (with old values) and each doc's modified time."""
	created, updated = [], []

	def add(doctype, name, before):
		if not name:
			return
		entry = {"doctype": doctype, "name": name, "modified": str(frappe.db.get_value(doctype, name, "modified"))}
		if before:
			entry["before"] = before
			updated.append(entry)
		else:
			created.append(entry)

	add("Customer", customer, snap["customer"])
	add("Address", frappe.db.exists("Address", {"address_title": customer}), snap["address"])
	add("Contact", _principal_contact(customer), snap["contact"])
	add("Exams Summary", _exams_summary_name(customer, ctx), snap["exams_summary"])
	add("Exams Summary", _exams_summary_name(customer, ctx, is_wof=True), snap["wof_summary"])
	add("Competition Entry Matrix", _entry_matrix_name(customer), snap["entry_matrix"])
	add("Study Material Order", _open_books_selection(customer), snap["books_selection"])
	old_teachers = set((snap["customer"] or {}).get("teacher_ids") or [])
	for teacher in frappe.get_all("Teacher", {"customer_reference": customer}, pluck="name"):
		if teacher not in old_teachers:
			add("Teacher", teacher, None)
	return {"created": created, "updated": updated}


def revert_row(undo: dict) -> list[str]:
	"""Put back what one imported row changed. Returns notes about what could not be reverted."""
	notes = []

	# Decide up front: restoring one document (the Customer) can touch others (its Contact).
	changed = set()
	for entry in undo.get("updated", []) + undo.get("created", []):
		current = frappe.db.get_value(entry["doctype"], entry["name"], "modified")
		if current and str(current) != entry["modified"]:
			changed.add((entry["doctype"], entry["name"]))

	def changed_since(entry):
		return (entry["doctype"], entry["name"]) in changed

	# Updated documents: restore the old values, unless someone changed them after the import.
	for entry in undo.get("updated", []):
		doctype, name, before = entry["doctype"], entry["name"], entry["before"]
		if not frappe.db.exists(doctype, name):
			continue
		if changed_since(entry):
			notes.append(_("{0} {1} was changed after the import and was left as it is").format(doctype, name))
			continue
		doc = frappe.get_doc(doctype, name)
		if doctype == "Study Material Order" and doc.is_submitted:
			notes.append(_("Study Material Order {0} is submitted and was left as it is").format(name))
			continue
		doc.update(before.get("values") or {})
		if doctype == "Customer":
			doc.set("custom_school_teacher_details", before.get("teachers") or [])
		elif doctype == "Contact":
			doc.set("email_ids", before.get("email_ids") or [])
			doc.set("phone_nos", before.get("phone_nos") or [])
		elif doctype == "Exams Summary":
			doc.set("exam_summary", before.get("rows") or [])
		elif doctype == "Competition Entry Matrix":
			doc.set("entry_matrix", before.get("rows") or [])
		elif doctype == "Study Material Order":
			doc.set("select_books", before.get("rows") or [])
		doc.flags.ignore_validate_update_after_submit = True
		doc.save(ignore_permissions=True)

	# Created documents: delete them. Teachers are linked from the Customer's teacher table, so a
	# new Customer's table is emptied first.
	created = {}
	for entry in undo.get("created", []):
		created.setdefault(entry["doctype"], []).append(entry)
	new_customer = (created.get("Customer") or [None])[0]
	if new_customer and frappe.db.exists("Customer", new_customer["name"]):
		frappe.db.delete("Teachers Details", {"parent": new_customer["name"], "parenttype": "Customer"})

	# The Customer links its primary Contact and Address, so it goes before them (ERPNext also
	# removes contacts and addresses linked only to a deleted Customer).
	for doctype in ("Study Material Order", "Exams Summary", "Competition Entry Matrix", "Teacher", "Customer", "Contact", "Address"):
		for entry in created.get(doctype, []):
			if not frappe.db.exists(doctype, entry["name"]):
				continue
			if doctype == "Study Material Order" and frappe.db.get_value(doctype, entry["name"], "is_submitted"):
				notes.append(_("Study Material Order {0} is submitted and was kept").format(entry["name"]))
				continue
			if doctype != "Teacher" and changed_since(entry):
				notes.append(_("{0} {1} was changed after the import and was kept").format(doctype, entry["name"]))
				continue
			try:
				frappe.delete_doc(doctype, entry["name"], ignore_permissions=True)
			except Exception as e:
				notes.append(
					_("{0} {1} could not be deleted: {2}").format(doctype, entry["name"], strip_html(str(e)))
				)
	return notes


# --------------------------------------------------------------------------------------------------
# Running the checks and the import
# --------------------------------------------------------------------------------------------------


# --------------------------------------------------------------------------------------------------
# Billing: Sales Invoice for the registration fee, book Sales Order and Sales Invoice, Payment Entries
# --------------------------------------------------------------------------------------------------


def _add_billing_context(ctx) -> None:
	"""Companies, the fee item and rate, and the book items with their ERP prices."""
	from ito_customization.ito_customization import registration_payment as rp
	from ito_customization.ito_customization.doc_events.web_page import littile_champ_book_order_api as lc

	# settings = rp._get_razorpay_settings(form_name=rp.PAGE)[0]
	# ctx.fee_company = settings.company
	# ctx.fee_item = rp._get_registration_fee_item(company=settings.company, form_name=rp.PAGE)
	# The Razorpay settings give the company. When none is found, the receiving account set in Accounts Settings
	# gives it (the company of the account), and the payment is received in that account.
	ctx.billing_fallback, ctx.receive_accounts = [], {}
	fee_form = LC_FEE_FORM if ctx.is_lc else rp.PAGE
	try:
		if ctx.is_lc:
			# Only the Little Champ page: _get_razorpay_settings falls back to other forms' companies.
			from multi_company_razorpay.api import get_settings_for_page

			ctx.fee_company = get_settings_for_page(fee_form).company
		else:
			ctx.fee_company = rp._get_razorpay_settings(form_name=rp.PAGE)[0].company
	except Exception:
		frappe.local.message_log = []
		ctx.fee_company = _fallback_account(ctx, "custom_ito_import_fee_account", _("Registration Fee Receiving Account"))
	ctx.fee_item = rp._get_registration_fee_item(company=ctx.fee_company, form_name=fee_form)
	ctx.fee_rate = flt(rp._get_registration_fee_rate("INR", form_name=fee_form))
	if not ctx.fee_item or ctx.fee_rate <= 0:
		frappe.throw(_("The {0} registration fee item or its rate is not set in ERP.").format(ctx.program))
	# ctx.book_company = lc._lc_get_razorpay_settings().company
	try:
		ctx.book_company = lc._lc_get_razorpay_settings().company
	except Exception:
		frappe.local.message_log = []
		ctx.book_company = _fallback_account(ctx, "custom_ito_import_book_account", _("Book Order Receiving Account"))

	ctx.book_prices = {}
	for row in frappe.get_all(
		"School Subject CT",
		filters={"parenttype": "School Subject", "parentfield": ("in", BOOK_QTY_FIELDS), "item": ("is", "set")},
		fields=["parent", "parentfield", "class", "item", "item_price"],
	):
		ctx.book_prices[(row.parent, row.parentfield, str(row.get("class")))] = (row.item, flt(row.item_price))
	items = sorted({item for item, _price in ctx.book_prices.values()})
	# ERPNext refuses an item whose stock unit has no row in the item's unit table.
	ctx.book_uom_missing = set(
		frappe.db.sql_list(
			"""SELECT i.name FROM `tabItem` i WHERE i.name IN %s AND NOT EXISTS
			(SELECT 1 FROM `tabUOM Conversion Detail` u WHERE u.parent = i.name AND u.uom = i.stock_uom)""",
			(items,),
		)
		if items
		else []
	)


def _program_fee(ctx, program) -> frappe._dict:
	"""Company, item and rate of the WOF or Chitrakala registration fee, as the portal forms charge it, or
	{"error": text}. Read once per file, and only when the file has such a school."""
	from ito_customization.ito_customization import api, wof_registration_payment as wof
	from ito_customization.ito_customization import registration_payment as rp

	if program in ctx.fees:
		return ctx.fees[program]
	# Same as the portal: without a WOF Olympiad fee item, WOF schools pay the WOF Registration fee.
	forms = (WOF_FEE_FORM, CHITRAKALA_FORM) if program == "WOF" else (CHITRAKALA_FORM,)
	item, rate = None, 0
	for form in forms:
		info = api.get_registration_fee(form_name=form) or {}
		if info.get("item_code") and flt(info.get("rate_inr")) > 0:
			item, rate = info["item_code"], flt(info["rate_inr"])
			break
	if not item:
		fee = frappe._dict(error=_("The {0} registration fee item or its rate is not set in ERP.").format(program))
	else:
		try:
			settings = rp._get_razorpay_settings(form_name=WOF_FEE_FORM)[0] if program == "WOF" else wof._get_razorpay_settings()
			company = settings.company
		except Exception:
			frappe.local.message_log = []
			company = _fallback_account(ctx, "custom_ito_import_fee_account", _("Registration Fee Receiving Account"))
		# The lookup tries several pages and leaves a message for each one without settings.
		frappe.local.message_log = []
		fee = frappe._dict(company=company, item=item, rate=rate)
	ctx.fees[program] = fee
	return fee


def _registration_fees(clean, customer, ctx) -> list[frappe._dict]:
	"""The registration fees one school owes: program, company, item, students and rate."""
	from ito_customization.ito_customization.wof_registration_payment import _get_retention_rate

	fees = []
	students = sum(e["no_of_students"] for e in clean.enrollment)
	if students and clean.is_wof:
		fees.append(frappe._dict(_program_fee(ctx, "WOF"), program="WOF", students=students))
	elif students:
		fees.append(
			frappe._dict(company=ctx.fee_company, item=ctx.fee_item, rate=ctx.fee_rate, program=ctx.program, students=students)
		)
	entries = _competition_entries(clean)
	if entries:
		fee = frappe._dict(_program_fee(ctx, "Chitrakala"), program="Chitrakala", students=entries)
		# The school keeps its retention, so it is billed the rest (as on the Chitrakala form).
		fee.rate = flt(entries * fee.rate * (1 - _get_retention_rate(customer, fee.item)), 2) / entries
		fees.append(fee)
	return fees


def _has_fee_invoice(customer, fee) -> bool:
	invoice, row = frappe.qb.DocType("Sales Invoice"), frappe.qb.DocType("Sales Invoice Item")
	return bool(
		frappe.qb.from_(invoice)
		.join(row)
		.on(row.parent == invoice.name)
		.select(invoice.name)
		.where(
			(invoice.customer == customer)
			& (invoice.company == fee.company)
			& (invoice.docstatus < 2)
			& (row.item_code == fee.item)
		)
		.limit(1)
		.run()
	)


def _fallback_account(ctx, fieldname, label) -> str:
	"""The company of the receiving account set in Accounts Settings, used when no Razorpay settings are found."""
	account = frappe.db.get_single_value("Accounts Settings", fieldname)
	if not account:
		frappe.throw(_("No enabled Razorpay settings are found and {0} is not set in Accounts Settings.").format(label))
	company, account_type, is_group, disabled = frappe.db.get_value(
		"Account", account, ["company", "account_type", "is_group", "disabled"]
	)
	if account_type not in ("Bank", "Cash") or is_group or disabled:
		frappe.throw(_("{0} {1} must be an enabled Bank or Cash account, not a group.").format(label, account))
	ctx.receive_accounts[company] = account
	note = _("{0} {1}").format(label, account)
	if note not in ctx.billing_fallback:
		ctx.billing_fallback.append(note)
	return company


def _read_payment(src) -> frappe._dict:
	"""The payment columns of one row: mode key, bank, UTR/DD number, sheet amount, status, date."""
	status = _text(src.get("status")).upper()
	amount = _text(src.get("amount")).replace(",", "")
	try:
		amount = float(amount) if amount else None
	except ValueError:
		amount = None
	return frappe._dict(
		mode=SHEET_PAYMENT_MODES.get(_text(src.get("mode")).upper()),
		bank=_text(src.get("bank")),
		reference=_text(src.get("reference")),
		amount=amount,
		confirmed=status.startswith("CONFI"),  # also the CONFIREMED typo of the sheet
		date=_date(src.get("date")) if _text(src.get("date")) else None,
	)


def _bill_school(clean, customer, ctx, import_name) -> tuple[list, list]:
	"""Create the registration invoice, the book order and the payments of one school, from the
	students and book counts of the sheet and the prices in ERP. Returns (documents made, notes).
	The caller holds a savepoint, so an error leaves nothing behind."""
	from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

	from ito_customization.ito_customization.book_order_delivery_charge import (
		apply_delivery_charge,
		get_delivery_charge_rate,
	)
	from ito_customization.ito_customization.doc_events.web_page import littile_champ_book_order_api as lc
	from ito_customization.ito_customization.manual_registration_invoice import PAYMENT_MODES, _set_payment_fields

	made, notes = [], []
	pay = clean.payment
	today = getdate(frappe.utils.today())
	posting = min(pay.date, today) if pay.date else today
	tag = f"ITO Bulk Import {import_name}, sheet row {clean.row_no}"
	bank = DEPOSIT_BANKS.get(pay.bank.upper(), "SBI") if pay.mode == "cash" else pay.bank
	details = {
		"bank_name": bank,
		"dd_no": pay.reference,
		"utr_no": pay.reference,
		"transaction_id": pay.reference,
		"upi_ref": pay.reference,
		"date": posting,
		"amount": pay.amount,
	}
	has_fields = pay.mode in PAYMENT_MODES and bool(pay.reference)
	will_pay = pay.confirmed and has_fields and (pay.amount or 0) > 0
	if not will_pay:
		notes.append(_("No payment entry: the sheet's payment is not confirmed, or its mode, reference or amount is missing."))

	def pay_invoice(invoice, amount=None):
		_step(clean, _("creating the Payment Entry for Sales Invoice {0}"), invoice.name)
		entry = get_payment_entry("Sales Invoice", invoice.name)
		receive = ctx.get("receive_accounts", {}).get(invoice.company)
		if receive:  # no Razorpay settings: the payment goes to the account set in Accounts Settings
			entry.paid_to = receive
			entry.paid_to_account_currency = frappe.db.get_value("Account", receive, "account_currency")
		entry.posting_date = entry.reference_date = posting
		entry.reference_no = pay.reference
		if amount:
			# What the school paid: less than the invoice leaves the rest open, more stays unallocated.
			due = entry.references[0].allocated_amount
			entry.paid_amount = entry.received_amount = amount
			entry.references[0].allocated_amount = min(amount, due)
			if flt(amount - due, 2):
				notes.append(
					_("The sheet has {0} paid, the invoice is {1}: {2}.").format(
						amount, due, _("the rest stays open") if amount < due else _("the extra is kept as an advance")
					)
				)
		entry.insert(ignore_permissions=True)
		entry.submit()
		made.append({"doctype": entry.doctype, "name": entry.name})

	# Looked up before any invoice is made: WOF and Chitrakala may use the same fee item.
	fees = [(fee, _has_fee_invoice(customer, fee)) for fee in _registration_fees(clean, customer, ctx)]
	for fee, billed in fees:
		if billed:
			notes.append(_("{0} already has a {1} registration invoice, none is created.").format(customer, fee.program))
			continue
		_step(clean, _("creating the {0} registration fee Sales Invoice ({1} students)"), fee.program, fee.students)
		invoice = frappe.new_doc("Sales Invoice")
		invoice.update({"customer": customer, "company": fee.company, "currency": "INR", "remarks": tag})
		invoice.set_posting_time = 1
		invoice.posting_date = invoice.due_date = posting
		invoice.append("items", {"item_code": fee.item, "qty": fee.students, "rate": fee.rate})
		if has_fields:
			_set_payment_fields(invoice, pay.mode, details, pay.amount)
		invoice.insert(ignore_permissions=True)
		invoice.submit()
		made.append({"doctype": invoice.doctype, "name": invoice.name})
		if will_pay:
			pay_invoice(invoice, pay.amount if pay.as_paid else None)

	lines, skipped = [], set()
	for entry in clean.books:
		for field in BOOK_QTY_FIELDS:
			qty = entry.get(field)
			item, price = ctx.book_prices.get((entry["subject"], field, str(entry["class_grade"])), (None, 0))
			if not qty or not item:
				continue
			if not price or item in ctx.book_uom_missing:
				skipped.add(item)
				continue
			lines.append({"item_code": item, "qty": cint(qty), "rate": price})
	if skipped:
		notes.append(
			_("{0} book item(s) have no price in ERP or no stock unit row, not billed, for example {1}.").format(
				len(skipped), ", ".join(sorted(skipped)[:3])
			)
		)
	has_order = frappe.db.exists("Sales Order", {"customer": customer, "company": ctx.book_company, "docstatus": ("<", 2)})
	if lines and has_order:
		notes.append(_("{0} already has a book Sales Order, no book order is created.").format(customer))
	elif lines:
		_step(clean, _("creating the book Sales Order"))
		warehouse = lc._get_delivery_warehouse(ctx.book_company)
		delivery = add_days(today, 7)
		order = frappe.new_doc("Sales Order")
		order.update(
			{
				"customer": customer,
				"company": ctx.book_company,
				"currency": frappe.db.get_value("Customer", customer, "default_currency") or "INR",
				"transaction_date": posting,
				"delivery_date": delivery,
				"remarks": tag,
			}
		)
		for line in lines:
			line.update(
				{
					"uom": frappe.db.get_value("Item", line["item_code"], "stock_uom"),
					"warehouse": warehouse,
					"delivery_date": delivery,
				}
			)
			order.append("items", line)
		rate = get_delivery_charge_rate(customer, ctx.book_company)
		# Same as the portal: no GST on a book order, only the delivery charge a school has set.
		apply_delivery_charge(order, rate, clear_existing_taxes=True)
		order.insert(ignore_permissions=True)
		order.submit()
		made.append({"doctype": order.doctype, "name": order.name})
		_step(clean, _("creating the book Sales Invoice for Sales Order {0}"), order.name)
		invoice = lc._get_or_create_draft_lc_books_invoice(order, pay.mode if has_fields else None, details, rate)
		invoice.set_posting_time = 1
		invoice.posting_date = invoice.due_date = posting
		invoice.remarks = tag
		invoice.save(ignore_permissions=True)
		invoice.submit()
		made.append({"doctype": invoice.doctype, "name": invoice.name})
		if will_pay:
			pay_invoice(invoice)
	return made, notes


def _remove_billing(undo: dict) -> None:
	"""Cancel and delete the payments, invoices and order that the import made for a school, with their
	ledger rows. Done before the school itself is reverted, because the Customer cannot be deleted
	while they link to it."""
	made = [e for e in undo.get("billing", []) if frappe.db.exists(e["doctype"], e["name"])]
	rank = {"Payment Entry": 0, "Sales Invoice": 1, "Sales Order": 2}
	made.sort(key=lambda e: rank[e["doctype"]])
	for entry in made:
		doc = frappe.get_doc(entry["doctype"], entry["name"])
		if doc.docstatus == 1:
			doc.flags.ignore_permissions = True
			doc.cancel()
	for entry in made:
		frappe.delete_doc(entry["doctype"], entry["name"], force=1, ignore_permissions=True)
	names = [e["name"] for e in made]
	if names:
		frappe.db.delete("GL Entry", {"voucher_no": ("in", names)})
		frappe.db.delete("Payment Ledger Entry", {"voucher_no": ("in", names)})


def _corrections_by_row(doc) -> dict:
	out = {}
	for row in doc.get("rows") or []:
		if row.corrections:
			try:
				out[cint(row.row_no)] = json.loads(row.corrections)
			except ValueError:
				pass
	return out


def _school_filter(doc):
	"""School codes to keep when the import is for one school only."""
	if not doc.get("customer"):
		return None
	values = frappe.db.get_value("Customer", doc.customer, ["custom_ito_school_code", "custom_school_code", "name"])
	return {c.upper() for c in values if c}


def _imported_rows(doc) -> dict:
	"""Log rows already imported by this document. They are kept as they are (with their undo data)
	when the file is checked or imported again; only the other rows are worked on."""
	return {cint(r.row_no): r.as_dict(no_default_fields=True) for r in doc.get("rows") or [] if r.status == "Imported"}


def _sheet_records(doc, corrections):
	"""The sheet rows of this import, with the form's corrections applied."""
	only = _school_filter(doc)
	records = []
	for record in read_records(doc.import_file):
		apply_corrections(record, corrections.get(record["row_no"]))
		if only is None or _text(record["school"].get("school_code")).upper() in only:
			records.append(record)
	return records


def _seen(record, ctx) -> None:
	"""Remember the School Code of a row that is not checked again, so a later row with it is a duplicate."""
	code = _text(record["school"].get("school_code")).upper()
	if ctx.is_lc and code and not code.startswith(LC_PREFIX):
		code = LC_PREFIX + code
	ctx.codes_seen.add(code)


def _checked_rows(doc, skip=()):
	"""(record, clean) for every sheet row of this import, with the form's corrections applied."""
	ctx = build_context(doc.exam_detail)
	_add_billing_context(ctx)
	corrections = _corrections_by_row(doc)
	result = []
	for record in _sheet_records(doc, corrections):
		if record["row_no"] in skip:
			_seen(record, ctx)
			continue
		result.append((record, check_record(record, ctx)))
	return ctx, result, corrections


def _ordered(rows: list[dict]) -> list[dict]:
	return sorted(rows, key=lambda r: cint(r["row_no"]))


def _summary_counts(statuses_and_issues) -> str:
	"""'5 ready (2 with warnings), 2 need fixing: 1 email, 1 subject.'"""
	ready = sum(1 for status, _i in statuses_and_issues if status == "Valid")
	with_warnings = sum(
		1 for status, issues in statuses_and_issues if status == "Valid" and any(i["level"] == "warning" for i in issues)
	)
	failing = [issues for status, issues in statuses_and_issues if status == "Error"]
	text = _("{0} ready").format(ready)
	if with_warnings:
		text += " " + _("({0} with warnings)").format(with_warnings)
	if failing:
		cats = {}
		for issues in failing:
			for cat in {i["category"] for i in issues if i["level"] == "error"}:
				cats[cat] = cats.get(cat, 0) + 1
		detail = ", ".join(f"{n} {ISSUE_CATEGORIES.get(c, c)}" for c, n in sorted(cats.items(), key=lambda x: -x[1]))
		text += ", " + _("{0} need fixing: {1}").format(len(failing), detail)
	return text + "."


def _file_notes(doc, ctx, cleans) -> str:
	notes = []
	# Schedule gaps: a slot used in the file has no date in the exam schedule. Said once per subject.
	gaps = {}
	for clean in cleans:
		for subject, letter in clean.slot_gaps:
			gaps.setdefault((subject, letter), 0)
			gaps[(subject, letter)] += 1
	for (subject, letter), count in sorted(gaps.items()):
		notes.append(
			_("{0} has no slot {1} date in {2}; {3} school(s) use it, their exam rows get no date.").format(
				subject, letter, ctx.exam_detail, count
			)
		)
	if ctx.get("billing_fallback"):
		notes.append(
			_("No Razorpay settings found, billing uses Accounts Settings: {0}.").format(
				", ".join(ctx.billing_fallback)
			)
		)
	duplicate = _same_file_imports(doc)
	if duplicate:
		notes.append(
			_("This file was already imported in {0}.").format(
				", ".join(f"{d.name} ({frappe.utils.format_datetime(d.modified, 'dd MMM yyyy')})" for d in duplicate)
			)
		)
	return "\n".join(notes)


def _same_file_imports(doc):
	content_hash = frappe.db.get_value("File", {"file_url": doc.import_file}, "content_hash")
	if not content_hash:
		return []
	urls = frappe.get_all("File", {"content_hash": content_hash}, pluck="file_url")
	return frappe.get_all(
		"ITO Bulk Import",
		filters={
			"name": ("!=", doc.name),
			"import_file": ("in", urls),
			"status": ("in", ("Completed", "Partially Completed")),
		},
		fields=["name", "modified"],
	)


def _log_run(doc, action, summary):
	doc.append(
		"runs",
		{"run_on": now_datetime(), "action": action, "user": frappe.session.user, "file": doc.import_file, "summary": summary},
	)


def validate_import(doc) -> None:
	"""Check the file and fill the log. Nothing is saved except the import document."""
	kept = _imported_rows(doc)
	ctx, checked, corrections = _checked_rows(doc, skip=kept)
	if not checked and not kept:
		frappe.throw(_("No school rows were found under the header rows."))

	rows = list(kept.values())
	for record, clean in checked:
		status = "Error" if clean.errors else "Valid"
		rows.append(_log_row(record, clean, ctx, status, corrections.get(record["row_no"])))
	doc.set("rows", [])
	for row in _ordered(rows):
		doc.append("rows", row)
	doc.summary = _summary_counts(
		[(r.status, json.loads(r.details or "{}").get("issues", [])) for r in doc.rows if r.status != "Imported"]
	)
	if kept:
		doc.summary += " " + _("{0} already imported.").format(len(kept))
	doc.file_notes = _file_notes(doc, ctx, [c for _r, c in checked])
	doc.status = "Validated"
	_log_run(doc, "Validate", doc.summary)


def _log_row(record, clean, ctx, status, corrections=None, message=None, undo=None, customer=None, failure=None, notes=None):
	details = {"issues": clean.issues, "fields": clean.fields, "preview": _preview(clean, ctx)}
	if failure:
		details["failure"] = failure
	if notes:
		details["not_saved"] = notes
	text = message or _plan_text(clean)
	lines = [text] + [issue_text(i) for i in clean.errors] + [_("Warning: {0}").format(issue_text(i)) for i in clean.warnings]
	customer = customer or clean.existing
	return {
		"row_no": clean.row_no,
		"school_code": clean.school_code,
		"school_name": clean.school_name,
		"status": status,
		"customer": customer,
		"exams_summary": _main_summary(customer, clean, ctx) if customer and frappe.db.exists("Customer", customer) else None,
		"books_selection": _open_books_selection(customer) if customer and frappe.db.exists("Customer", customer) else None,
		"message": "\n".join(lines),
		"details": json.dumps(details, default=str),
		"corrections": json.dumps(corrections) if corrections else None,
		"undo_data": json.dumps(undo, default=str) if undo else None,
	}


def _main_summary(customer, clean, ctx):
	"""The Exams Summary linked on the row: the WOF one for a WOF school, when it has one."""
	return (clean.is_wof and _exams_summary_name(customer, ctx, is_wof=True)) or _exams_summary_name(customer, ctx)


def _plan_text(clean) -> str:
	what = _("Updates {0}").format(clean.existing) if clean.existing else _("New school")
	counts = sum(e["no_of_students"] for e in clean.enrollment)
	books = sum(row.get(f, 0) for row in clean.books for f in BOOK_QTY_FIELDS)
	programs = [label for label, on in (("WOF", clean.is_wof), ("Chitrakala", clean.is_chitrakala)) if on]
	if programs:
		what += f" ({', '.join(programs)})"
	text = _("{0}: {1} staff, {2} exam rows, {3} students, {4} books").format(
		what, len(clean.staff), len(clean.enrollment), counts, books
	)
	if clean.competitions:
		text += ", " + _("{0} Chitrakala entries").format(_competition_entries(clean))
	return text


# --------------------------------------------------------------------------------------------------
# Progress: worked out from the rows, so it is right after a reload and after a job that was killed
# --------------------------------------------------------------------------------------------------


def clear_results(import_name: str) -> None:
	"""A new import run tries every row that is not imported yet."""
	frappe.db.set_value(
		LOG, {"parent": import_name, "status": ("!=", "Imported")}, "result", None, update_modified=False
	)


def get_counts(import_name: str, method: str | None = "run_import", finished: bool = False) -> frappe._dict:
	"""How far the job is. An import row is done when it has a result or is imported; a row of an old
	import that finished before results were kept is done by its status. In a revert, the total is the
	schools that were imported."""
	log = frappe.qb.DocType(LOG)
	groups = (
		frappe.qb.from_(log)
		.select(log.status, log.result, Count(log.name).as_("n"))
		.where(log.parent == import_name)
		.groupby(log.status, log.result)
		.run(as_dict=True)
	)
	out = frappe._dict(total=0, done=0, imported=0, created=0, updated=0, skipped=0, failed=0, reverted=0)
	for g in groups:
		result = g.result or ({"Error": "Skipped", "Failed": "Failed"}.get(g.status) if finished else None)
		out.total += g.n
		out.imported += g.n if g.status == "Imported" else 0
		out.reverted += g.n if g.status == "Reverted" else 0
		out.done += g.n if result or g.status == "Imported" else 0
		if result:
			out[result.lower()] += g.n
	if method == "run_revert":
		out.total, out.done = out.imported + out.reverted, out.reverted
	out.left = out.total - out.done
	out.percent = out.done * 100 // out.total if out.total else 0
	return out


def stopped_values(import_name: str, method: str) -> dict:
	"""Status and summary of an import whose job stopped before it finished."""
	counts = get_counts(import_name, method)
	if method == "run_revert":
		return {
			"status": "Partially Reverted",
			"summary": _(
				"The revert stopped before it finished: {0} of {1} schools are reverted, {2} are left. Use Retry Job to continue with the rest."
			).format(counts.done, counts.total, counts.left),
		}
	return {
		"status": "Stopped",
		"summary": _(
			"The import stopped before it finished: {0} of {1} schools are done ({2} created, {3} updated, {4} skipped, {5} failed), {6} are left. Use Retry Job to continue with the rest. Schools already done are not imported again."
		).format(
			counts.done, counts.total, counts.created, counts.updated, counts.skipped, counts.failed, counts.left
		),
	}


# --------------------------------------------------------------------------------------------------
# The background jobs
# --------------------------------------------------------------------------------------------------


def run_import(import_name: str, part: int = 1) -> None:
	"""Background job: import every valid row on its own, so one bad school does not stop the rest."""
	_run_job("run_import", import_name, lambda doc, contacts: _import_rows(doc, part, contacts))


def run_revert(import_name: str, part: int = 1, after_idx: int = 0) -> None:
	"""Background job: put back what each imported row changed."""
	_run_job("run_revert", import_name, lambda doc, contacts: _revert_rows(doc, part, after_idx, contacts))


def _run_job(method, import_name, work) -> None:
	# The rows are never loaded together: 3,700 of them take about 130 MB.
	doc = frappe.get_lazy_doc("ITO Bulk Import", import_name)
	try:
		text = _("The revert is running.") if method == "run_revert" else _("The import is running.")
		doc.db_set({"status": "In Progress", "summary": text}, commit=True)
		with _ContactJobs() as contacts:
			work(doc, contacts)
	except Exception as e:
		# The schools done so far are saved. Say how far it came, then let the queue mark the job failed.
		frappe.db.rollback()
		values = stopped_values(import_name, method)
		values["summary"] += "\n" + _("Reason: {0}").format(strip_html(str(e)) or type(e).__name__)
		doc.db_set(values, commit=True)
		doc.notify_update()
		raise


class _ContactJobs:
	"""While an import runs, keeps the "Update Contacts" jobs of Productivity Next out of the queue and
	queues one job for many contacts instead. Every other job is queued as usual, and so are these when
	Productivity Next is not installed or renames its job."""

	def __enter__(self):
		self.names = {}  # a dict keeps the order and drops repeats
		self.enqueue = frappe.enqueue
		frappe.enqueue = self._enqueue
		return self

	def __exit__(self, *error):
		frappe.enqueue = self.enqueue
		if error[0] is None or issubclass(error[0], Exception):
			frappe.db.rollback()  # the schools done are committed, a half done one is not
			self.queue(last=True)

	def _enqueue(self, method, *args, **kwargs):
		path = method if isinstance(method, str) else f"{method.__module__}.{method.__qualname__}"
		if path != CONTACT_JOB or not kwargs.get("contacts"):
			return self.enqueue(method, *args, **kwargs)
		self.names[kwargs["contacts"]] = True

	def school_done(self) -> None:
		"""Called after the commit of a school, so the job finds its contacts."""
		if len(self.names) >= CONTACTS_PER_JOB:
			self.queue()

	def queue(self, last=False) -> None:
		if not self.names:
			return
		names = list(self.names)
		try:
			self.enqueue(
				"ito_customization.ito_customization.bulk_registration_import.update_call_logs",
				queue="long",
				contacts=names,
			)
		except frappe.QueueOverloaded:
			frappe.local.message_log = []
			if not last:
				return  # kept, and tried again after the next school
			update_call_logs(names)
			frappe.db.commit()
		self.names = {}


def update_call_logs(contacts: list) -> None:
	"""Background job: what Productivity Next does after a Contact is saved (link the call logs of its
	numbers to it), for many contacts. They are read again, so one that was not saved is left out."""
	update = frappe.get_attr(CONTACT_JOB)
	for name in contacts:
		if frappe.db.exists("Contact", name):
			contact = frappe.get_doc("Contact", name)
			update(contacts=name, phone_nos=contact.phone_nos, links=contact.links)


def is_server_error(e) -> bool:
	"""An error of the server at that moment (time limit, full queue, locked record), not of the data."""
	return isinstance(e, JobTimeoutException | frappe.QueueOverloaded) or _is_lock_error(e)


def _is_lock_error(e) -> bool:
	"""Another job had the same record: the school can simply be tried again."""
	return isinstance(e, frappe.QueryDeadlockError | frappe.QueryTimeoutError | frappe.TimestampMismatchError)


def _save_row(save, on_error) -> None:
	"""Run and commit the work of one row. An error undoes only this row and is noted on it by on_error."""
	attempt = waits = 0
	while True:
		attempt += 1
		try:
			frappe.db.savepoint(ROW_SAVEPOINT)
			save()
			frappe.db.release_savepoint(ROW_SAVEPOINT)
			frappe.db.commit()
			return
		except JobTimeoutException:
			raise
		except Exception as e:
			try:
				frappe.db.rollback(save_point=ROW_SAVEPOINT)
			except Exception:
				# A deadlock undoes the whole transaction, the savepoint with it. Earlier rows are committed.
				frappe.db.rollback()
			if isinstance(e, frappe.QueueOverloaded):
				frappe.db.rollback()
				if waits >= QUEUE_WAITS:
					raise
				waits += 1
				attempt -= 1
				time.sleep(QUEUE_WAIT_SECONDS)
				continue
			if attempt < SAVE_ATTEMPTS and _is_lock_error(e):
				frappe.db.rollback()
				time.sleep(attempt)
				continue
			on_error(e)
			frappe.db.commit()
			return
		finally:
			frappe.local.message_log = []


class _PartTimer:
	"""Says when to hand over to a new job, and hands over."""

	def __init__(self, doc, method, part):
		self.doc, self.method, self.part = doc, method, part
		self.next = time.monotonic() + PART_SECONDS

	def hand_over(self, **kwargs) -> bool:
		if time.monotonic() < self.next:
			return False
		try:
			self.doc.enqueue_job(self.method, part=self.part + 1, **kwargs)
			frappe.db.commit()
			return True
		except JobTimeoutException:
			raise
		except Exception:
			# For example a full queue. This job still has time, so it goes on and tries again later.
			frappe.db.rollback()
			frappe.local.message_log = []
			self.next = time.monotonic() + HAND_OVER_RETRY_SECONDS
			return False


def _import_rows(doc, part, contacts) -> None:
	rows = {
		cint(r.row_no): r
		for r in frappe.get_all(
			LOG, {"parent": doc.name}, ["name", "row_no", "status", "result", "corrections"], limit=0
		)
	}
	corrections = _corrections_by_row(frappe._dict(rows=list(rows.values())))
	try:
		ctx = build_context(doc.exam_detail)
		_add_billing_context(ctx)
		records = _sheet_records(doc, corrections)
	except JobTimeoutException:
		raise
	except Exception as e:
		frappe.db.rollback()
		doc.db_set({"status": "Failed", "summary": strip_html(str(e))}, commit=True)
		_notify(doc, _("ITO Bulk Import {0} failed").format(doc.name))
		doc.notify_update()
		return

	_prepare_rows(doc.name, rows, records)
	timer = _PartTimer(doc, "run_import", part)
	records.reverse()
	while records:
		record = records.pop()  # freed once it is done, the records of a big file take a lot of memory
		row = rows.get(record["row_no"])
		if row and (row.status == "Imported" or row.result):
			_seen(record, ctx)
			continue
		if timer.hand_over():
			return
		_import_row(doc.name, record, row, ctx, corrections.get(record["row_no"]))
		contacts.school_done()

	_finish_import(doc)


def _prepare_rows(import_name, rows, records) -> None:
	"""Drop the rows that are no longer in the sheet's selection (the school filter was changed), and note
	on rows imported before results were kept whether the school was created or updated."""
	in_sheet = {record["row_no"] for record in records}
	gone = [r.name for row_no, r in rows.items() if row_no not in in_sheet and r.status != "Imported"]
	if gone:
		frappe.db.delete(LOG, {"name": ("in", gone)})
	old = {"parent": import_name, "status": "Imported", "result": ("is", "not set")}
	frappe.db.set_value(LOG, {**old, "message": ("like", _("Created") + ".%")}, "result", "Created", update_modified=False)
	frappe.db.set_value(LOG, old, "result", "Updated", update_modified=False)
	frappe.db.commit()


def _import_row(import_name, record, row, ctx, fixes) -> None:
	"""Import one sheet row and keep its result on its log row, in one commit."""
	clean = frappe._dict(
		row_no=record["row_no"],
		school_code=_text(record["school"].get("school_code")).upper(),
		school_name=_text(record["school"].get("school_name")),
	)

	def save():
		if row:
			# Locked until the commit, so two jobs of the same import can never both do a school.
			now = frappe.db.get_value(LOG, row.name, ["status", "result"], as_dict=True, for_update=True)
			if not now or now.status == "Imported" or now.result:
				return
		if clean.get("errors") is None:
			clean.update(check_record(record, ctx))
		if clean.errors:
			_store_row(import_name, row, _log_row(record, clean, ctx, "Error", fixes), "Skipped")
			return
		values = _import_school(import_name, record, clean, ctx, fixes)
		_store_row(import_name, row, values, "Updated" if clean.existing else "Created")

	def on_error(e):
		step = clean.get("step") or _("checking the row")
		log = frappe.log_error(
			title=f"ITO Bulk Import {import_name} row {clean.row_no}",
			message=f"School {clean.school_code}, failed while {step}\n\n{frappe.get_traceback()}",
			reference_doctype="ITO Bulk Import",
			reference_name=import_name,
		)
		failure = _failure(e, clean, log.name if log else None)
		if clean.get("errors") is None:  # the check itself broke, there is nothing to preview
			values = {
				"row_no": clean.row_no,
				"school_code": clean.school_code,
				"school_name": clean.school_name,
				"status": "Failed",
				"message": "",
				"details": json.dumps({"failure": failure}, default=str),
			}
		else:
			values = _log_row(record, clean, ctx, "Failed", fixes, failure=failure)
		values["message"] = (
			_("Failed while {0}: {1}").format(failure["step"], failure["text"])
			+ (f"\n{failure['hint']}" if failure["hint"] else "")
			+ (f"\n{_('Error Log')}: {failure['log']}" if failure["log"] else "")
			+ "\n"
			+ values["message"]
		).strip()
		_store_row(import_name, row, values, "Failed")

	_save_row(save, on_error)


def _import_school(import_name, record, clean, ctx, fixes) -> dict:
	"""Create or update one school with its billing. Returns the values of its log row."""
	snap = _snapshot(clean, ctx)
	customer = import_record(clean, ctx)
	billed, bill_notes = _bill_school(clean, customer, ctx, import_name)
	undo = _undo_record(snap, customer, ctx)
	if billed:
		undo["billing"] = billed
	done = _("Updated") if clean.existing else _("Created")
	summary = f"{done}. {_plan_text(clean)}"
	summary += "\n" + _("Billing: {0} documents created.").format(len(billed))
	summary += "".join("\n" + n for n in bill_notes)
	if clean.get("teacher_notes"):
		summary += "\n" + "\n".join(f"Teacher skipped: {note}" for note in clean.teacher_notes)
	if clean.get("part_notes"):
		summary += "\n" + "\n".join(clean.part_notes)
	return _log_row(record, clean, ctx, "Imported", fixes, summary, undo, customer, notes=clean.get("part_notes"))


def _store_row(import_name, row, values, result) -> None:
	"""Write one log row only. Saving the import would write all its rows again (41 MB for 3,714 rows)."""
	values["result"] = result
	if row:
		frappe.db.set_value(LOG, row.name, values, update_modified=False)
	else:
		_add_child(import_name, "rows", LOG, values)


def _add_child(import_name, field, doctype, values) -> None:
	row = frappe.new_doc(doctype)
	row.update(values)
	row.update(
		{
			"parent": import_name,
			"parenttype": "ITO Bulk Import",
			"parentfield": field,
			"idx": frappe.db.count(doctype, {"parent": import_name}) + 1,
		}
	)
	row.db_insert()


def _finish_import(doc) -> None:
	counts = get_counts(doc.name)
	status = "Completed" if counts.imported == counts.total else ("Partially Completed" if counts.imported else "Failed")
	summary = _(
		"{0} of {1} schools imported ({2} created, {3} updated). {4} skipped with errors, {5} failed while saving."
	).format(counts.imported, counts.total, counts.created, counts.updated, counts.skipped, counts.failed)
	_finish(doc, "Import", status, summary)


def _finish(doc, action, status, summary) -> None:
	_add_child(
		doc.name,
		"runs",
		"ITO Bulk Import Run",
		{"run_on": now_datetime(), "action": action, "user": frappe.session.user, "file": doc.import_file, "summary": summary},
	)
	doc.db_set({"status": status, "summary": summary})
	frappe.db.commit()
	_notify(doc, _("ITO Bulk Import {0}: {1}").format(doc.name, summary))
	doc.notify_update()


def _revert_rows(doc, part, after_idx, contacts) -> None:
	timer = _PartTimer(doc, "run_revert", part)
	rows = frappe.get_all(
		LOG,
		{"parent": doc.name, "status": "Imported", "undo_data": ("is", "set"), "idx": (">", after_idx)},
		["name", "row_no", "idx"],
		order_by="idx asc",
		limit=0,
	)
	for row in rows:
		# A row that could not be reverted is not tried again by the next part, so it goes on after it.
		if timer.hand_over(after_idx=after_idx):
			return
		_revert_log_row(doc.name, row)
		contacts.school_done()
		after_idx = row.idx

	reverted = {"parent": doc.name, "status": "Reverted"}
	left = frappe.db.count(LOG, {"parent": doc.name, "status": "Imported"})
	summary = _("{0} schools reverted, {1} with parts kept (see each row). {2} could not be reverted.").format(
		frappe.db.count(LOG, reverted), frappe.db.count(LOG, {**reverted, "message": ("!=", _("Reverted."))}), left
	)
	_finish(doc, "Revert", "Reverted" if not left else "Partially Reverted", summary)


def _revert_log_row(import_name, row) -> None:
	def save():
		fields = ["status", "undo_data", "customer", "exams_summary", "books_selection"]
		now = frappe.db.get_value(LOG, row.name, fields, as_dict=True, for_update=True)
		if not now or now.status != "Imported":
			return
		# Rows imported before the rename were saved with the old doctype name
		undo = json.loads(now.undo_data.replace('"doctype": "Books Selection"', '"doctype": "Study Material Order"'))
		_remove_billing(undo)
		created = {(e["doctype"], e["name"]) for e in undo.get("created", [])}
		for field, doctype in (("customer", "Customer"), ("exams_summary", "Exams Summary"), ("books_selection", "Study Material Order")):
			if (doctype, now.get(field)) in created:
				frappe.db.set_value(LOG, row.name, field, None, update_modified=False)
		notes = revert_row(undo)
		frappe.db.set_value(
			LOG,
			row.name,
			{"status": "Reverted", "result": None, "message": "\n".join([_("Reverted.")] + notes)},
			update_modified=False,
		)

	def on_error(e):
		frappe.log_error(f"ITO Bulk Import {import_name} revert row {row.row_no}", frappe.get_traceback())
		message = frappe.db.get_value(LOG, row.name, "message") or ""
		text = _("Revert failed: {0}").format(strip_html(str(e))) + "\n" + message
		frappe.db.set_value(LOG, row.name, "message", text, update_modified=False)

	_save_row(save, on_error)


def _notify(doc, subject):
	"""Bell notification for the person who ran the import (and the owner of the import)."""
	from frappe.desk.doctype.notification_log.notification_log import enqueue_create_notification

	users = {u for u in (doc.owner, frappe.session.user) if u and u not in ("Guest",)}
	try:
		enqueue_create_notification(
			list(users),
			{
				"type": "Alert",
				"document_type": doc.doctype,
				"document_name": doc.name,
				"subject": subject,
				"from_user": frappe.session.user,
			},
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "ITO Bulk Import notification")


# --------------------------------------------------------------------------------------------------
# Masters from the import form
# --------------------------------------------------------------------------------------------------


def create_subject(subject_name: str, abbr: str, exam_detail: str | None = None) -> str:
	"""Create a School Subject and, when an exam schedule is given, add it there. The subject is a
	Little Champ one when the schedule is."""
	frappe.has_permission("School Subject", "create", throw=True)
	subject_name = _text(subject_name)
	abbr = _text(abbr).upper()
	if not subject_name or not abbr:
		frappe.throw(_("Subject name and abbreviation are both needed."))
	if not frappe.db.exists("School Subject", subject_name):
		doc = frappe.new_doc("School Subject")
		doc.name = subject_name
		doc.abbr = abbr
		doc.little_champ = cint(exam_detail and frappe.db.get_value("Yearly Exam Date", exam_detail, "is_little_champ"))
		doc.insert()
	if exam_detail:
		add_to_schedule(exam_detail, subject_name)
	return subject_name


def add_to_schedule(exam_detail: str, subject: str) -> None:
	"""Add a subject row (dates empty) to a submitted exam schedule."""
	frappe.has_permission("Yearly Exam Date", "write", exam_detail, throw=True)
	ed = frappe.get_doc("Yearly Exam Date", exam_detail)
	if any(r.subject == subject for r in ed.target_dates):
		return
	row = frappe.get_doc(
		{
			"doctype": "Yearly Exam Date CT",
			"parent": ed.name,
			"parenttype": "Yearly Exam Date",
			"parentfield": "target_dates",
			"idx": len(ed.target_dates) + 1,
			"docstatus": ed.docstatus,
			"subject": subject,
			"school_subject": frappe.db.get_value("School Subject", subject, "abbr"),
			"is_little_champ": frappe.db.get_value("School Subject", subject, "little_champ") or ed.is_little_champ or 0,
			"for_chitrakala": 0,
		}
	)
	row.db_insert()
	ed.add_comment("Info", _("Added {0} to the schedule from an ITO Bulk Import. Fill its slot dates.").format(subject))


# --------------------------------------------------------------------------------------------------
# Excel downloads: template, prefilled sheet, rows with errors
# --------------------------------------------------------------------------------------------------


def _template_headers(ctx) -> list[tuple]:
	"""(group, sub, leaf) of every template column."""
	subjects = list(ctx.schedule)
	headers = []
	for label in TOP_FIELDS:
		headers.append((label, None, None))
	if not ctx.is_lc:
		for label in PROGRAM_LABELS.values():
			headers.append((label, None, None))
	for label in ("ADDRESS", "CITY", "TALUKA", "DISTRICT", "STATE", "PIN CODE"):
		headers.append(("SCHOOL ADDRESS DETAILS", label, None))
	for role in ["PRINCIPAL", "OVERALL COORDINATOR"] + [f"{s.upper()} TEACHER" for s in subjects]:
		for leaf in ("NAME", "MOBILE", "EMAIL"):
			headers.append(("STAFF DETAILS", role, leaf))
	for subject in subjects:
		for class_name in ctx.exam_classes:
			headers.append(("EXAM ENROLLMENT", subject.upper(), class_name.upper()))
	for subject in ctx.competitions:
		for group, label in GROUP_LABELS.items():
			if group == "group_a" and not is_colouring(subject):
				continue
			if competition_key(subject) == "handwriting" and group in ("group_c", "group_e"):
				continue  # counted under Groups B and D
			headers.append((CHITRAKALA_GROUP, subject.upper(), label.upper()))
	for book_type in ("wb", "yp", "sg", "tb"):
		for subject, fields in sorted(ctx.book_classes.items()):
			classes = set()
			for field in BOOK_FIELDS[book_type]:
				classes |= fields.get(field, set())
			# Subjects of this exam schedule, and the Little Champ books (Text Book / Work Book).
			if not classes or not (subject in ctx.schedule or subject in ctx.little_champ_subjects):
				continue
			label = f"{subject.upper()} {BOOK_TEMPLATE_SUFFIX[book_type]}"
			for class_name in sorted(classes, key=_class_order):
				headers.append((BOOK_TEMPLATE_GROUPS[book_type], label, class_name))
	for subject in subjects:
		headers.append(("SLOT (A/B/C)", subject.upper(), None))
	return headers


def _class_order(class_name: str):
	order = {"Nursery": -3, "Junior KG": -2, "Senior KG": -1}
	if class_name in order:
		return (0, order[class_name])
	return (1, int(class_name)) if class_name.isdigit() else (2, class_name)


def _build_workbook(ctx, headers, data_rows: list[list], editable_rows: int):
	"""The registration sheet: 3 locked header rows, dropdowns for State and slots, an instructions tab."""
	from openpyxl import Workbook
	from openpyxl.styles import Alignment, Font, PatternFill, Protection
	from openpyxl.utils import get_column_letter
	from openpyxl.worksheet.datavalidation import DataValidation

	wb = Workbook()
	ws = wb.active
	ws.title = "REGISTRATION DETAILS"
	bold, fill = Font(bold=True), PatternFill("solid", fgColor="DDEBF7")
	center = Alignment(horizontal="center", vertical="center", wrap_text=True)

	for col, (group, sub, leaf) in enumerate(headers, start=1):
		for row, value in ((1, group), (2, sub), (3, leaf)):
			cell = ws.cell(row=row, column=col, value=value)
			cell.font, cell.fill, cell.alignment = bold, fill, center

	def merge_runs(row, key):
		start = 1
		for col in range(2, len(headers) + 2):
			if col > len(headers) or key(headers[col - 1]) != key(headers[start - 1]):
				if col - 1 > start and key(headers[start - 1])[-1]:
					ws.merge_cells(start_row=row, start_column=start, end_row=row, end_column=col - 1)
				start = col

	merge_runs(1, lambda h: (h[0],))
	merge_runs(2, lambda h: (h[0], h[1]))
	for col, (group, sub, leaf) in enumerate(headers, start=1):
		if not sub and not leaf:
			ws.merge_cells(start_row=1, start_column=col, end_row=3, end_column=col)
		elif not leaf:
			ws.merge_cells(start_row=2, start_column=col, end_row=3, end_column=col)
	ws.freeze_panes = "E4"
	for col in range(1, len(headers) + 1):
		ws.column_dimensions[get_column_letter(col)].width = 14

	for r, values in enumerate(data_rows, start=4):
		for c, value in enumerate(values, start=1):
			if value not in (None, ""):
				ws.cell(row=r, column=c, value=value)

	# Header rows locked, data rows open (sheet protection without a password).
	last_row = 3 + max(editable_rows, len(data_rows))
	unlocked = Protection(locked=False)
	for row in ws.iter_rows(min_row=4, max_row=last_row, max_col=len(headers)):
		for cell in row:
			cell.protection = unlocked
	ws.protection.sheet = True
	ws.protection.formatColumns = False
	ws.protection.formatCells = False
	ws.protection.insertRows = False
	ws.protection.deleteRows = False
	ws.protection.sort = False
	ws.protection.autoFilter = False

	# Dropdowns: State from a list sheet, slots A/B/C.
	lists = wb.create_sheet("LISTS")
	for i, state in enumerate(sorted(STATE_NAME_TO_CODE), start=1):
		lists.cell(row=i, column=1, value=state.upper())
	lists.sheet_state = "hidden"
	state_dv = DataValidation(type="list", formula1=f"=LISTS!$A$1:$A${len(STATE_NAME_TO_CODE)}", allow_blank=True)
	slot_dv = DataValidation(type="list", formula1='"A,B,C"', allow_blank=True)
	ws.add_data_validation(state_dv)
	ws.add_data_validation(slot_dv)
	mark_dv = DataValidation(type="list", formula1='"1,Yes"', allow_blank=True)
	if not ctx.is_lc:
		ws.add_data_validation(mark_dv)
	for col, (group, sub, _leaf) in enumerate(headers, start=1):
		letter = get_column_letter(col)
		if group == "SCHOOL ADDRESS DETAILS" and sub == "STATE":
			state_dv.add(f"{letter}4:{letter}{last_row}")
		elif group.startswith("SLOT"):
			slot_dv.add(f"{letter}4:{letter}{last_row}")
		elif group in PROGRAM_LABELS.values():
			mark_dv.add(f"{letter}4:{letter}{last_row}")

	_instructions_sheet(wb, ctx)
	return wb


def _instructions_sheet(wb, ctx):
	from openpyxl.styles import Font

	ws = wb.create_sheet("INSTRUCTIONS")
	code = f"{LC_PREFIX}KA1729" if ctx.is_lc else "KA1729"
	first_subject = next(iter(ctx.schedule), "").upper() if ctx.is_lc else "SCIENCE OLYMPIAD (ISO)"
	first_class = ctx.exam_classes[0].upper() if ctx.is_lc else "5"
	lines = [
		("How to fill this sheet", True),
		(f"{ctx.program} exam schedule: {ctx.exam_detail} ({ctx.academic_year}). One row per school, starting at row 4.", False),
		("Do not change the 3 header rows. Columns are read by their header text.", False),
		("", False),
		("Column groups", True),
		(
			"REGISTRATION DATE, SCHOOL CODE, SCHOOL NAME, MOBILE, EMAIL: the school. "
			+ (
				"School Code must start with LC and the state code (LCKA for Karnataka); LC is added when it is missing."
				if ctx.is_lc
				else "School Code must start with the state code (KA for Karnataka)."
			),
			False,
		),
		("SCHOOL ADDRESS DETAILS: address, city, taluka, district, state (pick from the list) and 6-digit PIN code. Address and City go together.", False),
		("STAFF DETAILS: name, 10-digit mobile and email for the principal, the overall coordinator and each subject teacher.", False),
		(
			"EXAM ENROLLMENT: number of students per subject and class (whole numbers)."
			+ (" Classes: Nursery, Junior KG, Senior KG." if ctx.is_lc else ""),
			False,
		),
		("ORDER COUNT groups: number of books per subject and class. Workbook, Previous Year Paper, Student Guide and Text Book.", False),
		("SLOT (A/B/C): the exam slot per subject. The slot dates come from the exam schedule.", False),
		("", False),
		("Example row", True),
		(f"SCHOOL CODE: {code}   SCHOOL NAME: Example Public School   STATE: KARNATAKA   PIN CODE: 572101", False),
		("PRINCIPAL NAME: A Kumar   MOBILE: 9876543210   EMAIL: principal@example.com", False),
		(f"EXAM ENROLLMENT, {first_subject}, class {first_class}: 30   SLOT, {first_subject}: A", False),
		("", False),
		("Empty cells never clear data already saved for a school. Re-importing the same school updates it.", False),
	]
	if not ctx.is_lc:
		at = next(i for i, (text, _h) in enumerate(lines) if text.startswith("SCHOOL ADDRESS DETAILS"))
		lines[at:at] = [
			("WOF, CHITRAKALA: put 1 or Yes when the school is in that program, both when it is in both. Leave empty for an ITO school.", False),
			("With 1 under WOF, the EXAM ENROLLMENT counts are saved as WOF exams and billed at the WOF fee, not as ITO.", False),
			(
				f"{CHITRAKALA_GROUP}: number of students per competition and group, for schools with 1 under CHITRAKALA. "
				+ "; ".join(f"{group['label']}: {group['classes']}" for group in get_group_list() if group["classes"])
				+ ". Group A is colouring only. Handwriting: Groups B and C under B, Groups D and E under D.",
				False,
			),
		]
	for i, (text, heading) in enumerate(lines, start=1):
		cell = ws.cell(row=i, column=1, value=text)
		if heading:
			cell.font = Font(bold=True, size=12)
	ws.column_dimensions["A"].width = 140


def _send_workbook(wb, filename):
	out = io.BytesIO()
	wb.save(out)
	frappe.response["filename"] = filename
	frappe.response["filecontent"] = out.getvalue()
	frappe.response["type"] = "binary"


@frappe.whitelist()
def download_template(exam_detail: str):
	"""An empty registration sheet with one column group per subject of the exam schedule."""
	frappe.has_permission("ITO Bulk Import", "create", throw=True)
	ctx = build_context(exam_detail)
	wb = _build_workbook(ctx, _template_headers(ctx), [], editable_rows=300)
	_send_workbook(wb, f"{ctx.program} Registration Import - {ctx.academic_year}.xlsx")


@frappe.whitelist()
def download_prefilled(exam_detail: str, customer: str | None = None):
	"""The template filled with the schools of this exam schedule (or one school), to edit and re-upload."""
	frappe.has_permission("ITO Bulk Import", "create", throw=True)
	ctx = build_context(exam_detail)
	headers = _template_headers(ctx)
	if customer:
		customers = [customer]
	else:
		customers = frappe.get_all(
			"Exams Summary",
			filters={"exam_detail": exam_detail, "is_little_champ": int(ctx.is_lc)},
			pluck="customer",
			distinct=True,
		)
	data = [_prefilled_row(c, ctx, headers) for c in sorted(set(filter(None, customers)))]
	wb = _build_workbook(ctx, headers, data, editable_rows=len(data) + 100)
	name = f"{ctx.program} Registrations {customer}" if customer else f"{ctx.program} Registrations - {ctx.academic_year}"
	_send_workbook(wb, f"{name}.xlsx")


def _prefilled_row(customer: str, ctx, headers) -> list:
	c = frappe.get_doc("Customer", customer)
	address = frappe.db.get_value(
		"Address",
		{"address_title": customer},
		["address_line1", "city", "custom_taluka", "custom_district", "state", "pincode"],
		as_dict=True,
	) or {}
	school = {
		"registration_date": c.get("custom_registration_date"),
		"school_code": c.get(_code_field(ctx)) or c.name,
		"school_name": c.customer_name,
		"mobile": _plain_mobile(c.get("mobile_no")),
		"email": c.get("email_id"),
		"address": address.get("address_line1"),
		"city": address.get("city"),
		"taluka": address.get("custom_taluka") or c.get("custom_taluka"),
		"district": address.get("custom_district") or c.get("custom_district"),
		"state": (c.get("custom_state") or address.get("state") or "").upper() or None,
		"pincode": address.get("pincode"),
		**{field: 1 if cint(c.get(customer_field)) else None for field, customer_field in PROGRAM_FIELDS.items()},
	}
	staff = {}
	for row in c.get("custom_school_teacher_details") or []:
		if row.subject and row.name1:
			staff[row.subject] = {
				"name": frappe.db.get_value("Teacher", row.name1, "name1") or row.name1,
				"mobile": _plain_mobile(row.phone_number),
				"email": row.email_id,
			}
	enrollment = {}
	is_wof = not ctx.is_lc and bool(school["is_wof"])
	es = _exams_summary_name(customer, ctx, is_wof)
	if es:
		for row in frappe.get_doc("Exams Summary", es).exam_summary:
			if _own_row(row, ctx, is_wof):
				enrollment[(row.subject, str(row.get("class")))] = row.no_of_students
				if (ctx.is_lc or _is_wof_subject(row.subject)) and row.slot_date:
					# Little Champ and WOF subject slots live only on the exam rows: the letter whose schedule date it is.
					dates = ctx.schedule.get(row.subject) or {}
					letter = next((k for k, n in SLOT_LETTERS.items() if dates.get(n) == row.slot_date), None)
					if letter:
						enrollment[("slot", row.subject)] = letter
	es = _exams_summary_name(customer, ctx) if school["is_chitrakala"] else None
	if es:
		for row in frappe.get_doc("Exams Summary", es).exam_summary:
			if row.form_type == CHITRAKALA_FORM:
				enrollment[("competition", competition_key(row.subject) or row.subject, _group_key(row.get("class")))] = row.no_of_students
	books = {}
	bs = _open_books_selection(customer)
	if bs:
		for row in frappe.get_doc("Study Material Order", bs).select_books:
			for field in BOOK_QTY_FIELDS:
				if row.get(field):
					books[(row.subject, str(row.class_grade), field)] = row.get(field)

	values = []
	for group, sub, leaf in headers:
		spec = _column_spec(_header(group), _header(sub), _header(leaf))
		values.append(_prefill_value(spec, c, ctx, school, staff, enrollment, books))
	return values


def _plain_mobile(value):
	digits = re.sub(r"\D", "", _text(value))
	return digits[-10:] if len(digits) >= 10 else (value or None)


def _prefill_value(spec, customer, ctx, school, staff, enrollment, books):
	if not spec:
		return None
	kind = spec[0]
	if kind == "school":
		return school.get(spec[1])
	if kind == "staff":
		role = spec[1]
		if "PRINCIPAL" in role:
			subject = "Principal"
		elif "OVERALL" in role:
			subject = "Overall Coordinator"
		else:
			subject = subject_for(role, ctx)
		return (staff.get(subject) or {}).get(spec[2])
	if kind == "enrollment":
		subject = subject_for(spec[1], ctx)
		return enrollment.get((subject, class_from_header(spec[2], ctx.classes)))
	if kind == "competition":
		subject = next((c for c in ctx.competitions if _header(c) == spec[1]), spec[1])
		return enrollment.get(("competition", competition_key(subject) or subject, _group_key(spec[2])))
	if kind == "slot":
		if ctx.is_lc or _is_wof_subject(spec[1]):
			return enrollment.get(("slot", subject_for(spec[1], ctx)))
		field = SLOT_FIELDS.get(subject_key(spec[1]) or "")
		return customer.get(field) if field else None
	if kind == "book":
		class_name = class_from_header(spec[3], ctx.classes)
		target = _resolve_book(spec[1], spec[2], class_name, ctx)
		return books.get((target[0], class_name, target[1])) if target else None
	return None


@frappe.whitelist()
def download_errors(import_name: str):
	"""The uploaded sheet with only the rows that were not imported, corrections filled in and an
	ERRORS column, to fix and upload again."""
	from openpyxl import Workbook, load_workbook
	from openpyxl.utils import column_index_from_string

	doc = frappe.get_doc("ITO Bulk Import", import_name)
	doc.check_permission("read")
	failing = {cint(r.row_no): r for r in doc.rows if r.status in ("Error", "Failed")}
	if not failing:
		frappe.throw(_("There are no rows with errors."))

	if doc.import_file.lower().endswith(".xlsb"):
		# openpyxl cannot edit .xlsb, so the values go to a new .xlsx.
		name, rows = _sheet_rows(doc.import_file)
		wb = Workbook()
		ws = wb.active
		ws.title = name
		for row in rows:
			ws.append(row)
	else:
		wb = load_workbook(io.BytesIO(frappe.get_doc("File", {"file_url": doc.import_file}).get_content()))
		ws = wb[_pick_sheet(wb.sheetnames)]
	if ws.protection.sheet:
		ws.protection.sheet = False

	records = {r["row_no"]: r for r in read_records(doc.import_file)}
	for row_no, log in failing.items():
		record = records.get(row_no)
		if not record or not log.corrections:
			continue
		for path, value in json.loads(log.corrections).items():
			cell = record["cells"].get(path)
			if cell:
				ws[cell] = value

	error_col = ws.max_column + 1
	ws.cell(row=1, column=error_col, value="ERRORS")
	for row_no, log in failing.items():
		ws.cell(row=row_no, column=error_col, value=log.message)

	header_end = min(records) - 1 if records else 3
	for row_no in range(ws.max_row, header_end, -1):
		if row_no not in failing:
			ws.delete_rows(row_no)

	out = io.BytesIO()
	wb.save(out)
	frappe.response["filename"] = f"{doc.name} - rows to fix.xlsx"
	frappe.response["filecontent"] = out.getvalue()
	frappe.response["type"] = "binary"
