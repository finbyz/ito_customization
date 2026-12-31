"""Scan a school's book order form into its Study Material Order.

The pages are recognised and straightened without AI (book_form_reader), which also tells which boxes
have writing; covers are not sent to the AI. The Book Order AI Agent reads the numbers and the school
and payment details. Boxes, written totals, prices and the school are then compared, and everything
that does not fit is noted on the order for a person to check.
"""

import base64
import hashlib
import io
import itertools
import json
import re

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, nowdate

from ito_customization.ito_customization import book_form_reader, registration_form_reader
from ito_customization.ito_customization.book_order_agent_setup import SYSTEM_PROMPT
from ito_customization.ito_customization.book_order_billing import draft_billing
from ito_customization.ito_customization.doctype.registered_students.student_import import (
	detect_rotation,
	ensure_db_connection,
	get_class_master,
	get_subject_master,
	resolve_class,
	resolve_printed_subject,
	rotate_image,
	subject_index,
	summarise_usage,
)
from ito_customization.ito_customization.doctype.study_material_order.study_material_order import (
	BOOK_FIELDS,
	get_book_prices,
)
from ito_customization.ito_customization.omr_scan import (
	RUNNING,
	STATE_TTL,
	account_problem,
	ai_cost,
	as_dict,
	copy_pages,
	count_pages,
	get_scan_file,
	is_landscape,
	page_image,
)
from ito_customization.ito_customization.school_lookup import clean_code, name_likeness, school_codes

MAX_PAGES = 12
SPREAD_SIDE = 3300        # long side of a page before it is recognised; an A3 sheet holds two pages
JOB = "ito_customization.ito_customization.book_order_scan.scan_form"
JOB_TIMEOUT = 1800
UNUSUAL_COPIES = 500      # more copies than this in one box are worth a second look
MAX_SECOND_LOOKS = 6      # tables of one page that are read again when they do not add up
HALF_SIDE = 2200          # long side of a page that is not a known print; small pictures are enlarged
LOW_DPI = 110             # below this the handwriting is only a few dots high

SCHOOL_BOOKS = {"WB": "practice_workbook_110", "SG": "student_guide_220", "PYP": "prev_year_paper_160"}
LC_BOOKS = {"TB": "text_book", "WB": "work_book"}
PAYMENT_MODES = {"DD": "DD", "NEFT": "NEFT/RTGS/Transfer", "CASH": "Cash Deposit", "QR": "QR Code/UPI"}
BANKS = {"SBI": "SBI", "HDFC": "HDFC Bank", "CANARA": "Canara Bank"}
DETAILS = {  # field of the AI reading: field of the order
	"school_name": "form_school_name", "school_code": "form_school_code", "gstin": "form_gstin",
	"phone": "form_phone", "whatsapp_no": "form_whatsapp_no", "school_email": "form_email",
	"address": "form_address", "city": "form_city", "taluka": "form_taluka", "district": "form_district",
	"state": "form_state", "pincode": "form_pincode", "contact_person": "contact_person",
	"contact_mobile": "contact_mobile", "contact_email": "contact_email", "principal_name": "principal_name",
	"principal_mobile": "principal_mobile", "principal_email": "principal_email",
	"ito_coordinator": "ito_coordinator", "payment_reference": "payment_reference", "payment_bank": "payment_bank",
}
# Pages that belong together: a missing one means a part of the order is missing.
FORM_PAGES = {
	"school": {
		"school_details": "school details and payment",
		"school_books_1": "ISO, IMO and EIO",
		"school_books_2": "GKIO, CIO, ICO, NSSO, IDO, NESO, NHO and NLRO",
	},
	"lc": {"lc_order": "order summary", "lc_payment": "payment"},
}


@frappe.whitelist(methods=["POST"])
def start_scan(order: str, file_name: str, replace: int = 0) -> dict:
	"""Check the order and the file, then read the form in the background."""
	doc = frappe.get_doc("Study Material Order", order)
	doc.check_permission("write")
	if doc.is_submitted:
		frappe.throw(_("This order is already submitted. Scan the form on a new Study Material Order."))
	if doc.select_books and not cint(replace):
		frappe.throw(_("This order already has books. Confirm that the scanned form replaces them."))
	get_agent_name()
	if is_running(order):
		frappe.throw(_("A scan is already running for this order. Wait until it is finished."))
	file_doc = get_scan_file(file_name)
	pages = count_pages(file_doc, MAX_PAGES)
	save_state(order, {"status": "queued", "page": 0, "pages": pages, "warnings": [], "cost": 0})
	frappe.enqueue(
		JOB, queue="long", timeout=JOB_TIMEOUT, enqueue_after_commit=True, job_id=job_id(order),
		order=order, file_name=file_doc.name,
	)
	return get_scan_status(order)


@frappe.whitelist()
def get_scan_status(order: str) -> dict:
	frappe.get_doc("Study Material Order", order).check_permission("read")
	return load_state(order) or {"status": "none"}


@frappe.whitelist(methods=["POST"])
def set_reviewed(order: str, reviewed: int = 1) -> None:
	doc = frappe.get_doc("Study Material Order", order)
	doc.check_permission("write")
	if doc.scan_status:
		doc.scan_status = "Reviewed" if cint(reviewed) else "Needs Review"
		if cint(reviewed):  # the books may have been corrected
			for note in draft_billing(doc):
				frappe.msgprint(note)
		doc.save()


def scan_form(order: str, file_name: str) -> None:
	"""Background job: read all pages, then save the order once."""
	from langchain_core.callbacks import UsageMetadataCallbackHandler

	state, usage = load_state(order) or {"warnings": [], "pages": 0}, UsageMetadataCallbackHandler()
	state["status"] = "processing"
	stop = None
	try:
		units = read_file(file_name, usage, state, lambda: save_state(order, state))
		ensure_db_connection()
		# Only now: reading takes long enough for the database connection to be renewed.
		frappe.db.savepoint("book_order_scan")
		try:
			state.update(save_order(order, file_name, units, state["warnings"]))
		except Exception:
			frappe.db.rollback(save_point="book_order_scan")
			raise
	except Exception as exc:
		ensure_db_connection()
		if not isinstance(exc, frappe.ValidationError):
			frappe.log_error(frappe.get_traceback(), "Book Order AI Scan")
		stop = account_problem(exc)
		if stop:
			stop += " " + _("Then scan the form again. The order was not changed.")
		elif isinstance(exc, frappe.ValidationError):
			stop = str(exc)
		else:
			stop = _("The form could not be saved ({0}). The order was not changed.").format(type(exc).__name__)
	state["cost"] = add_cost(order, summarise_usage(usage.usage_metadata))
	state.update(status="failed", message=stop) if stop else state.update(status="completed")
	save_state(order, state)


def add_cost(order: str, tokens: dict) -> float:
	"""Also after a failed scan: a reply that could not be used is charged all the same."""
	if not tokens:
		return 0
	cost = ai_cost(tokens)
	saved = frappe.db.get_value("Study Material Order", order, ["input_tokens", "output_tokens", "ai_cost"], as_dict=True)
	frappe.db.set_value("Study Material Order", order, {
		"ai_model": frappe.db.get_value("AI Agent", get_agent_name(), "llm"),
		"input_tokens": cint(saved.input_tokens) + cint(tokens.get("input_tokens")),
		"output_tokens": cint(saved.output_tokens) + cint(tokens.get("output_tokens")),
		"ai_cost": flt(saved.ai_cost) + cost,
	})
	return cost


# ---------------------------------------------------------------- reading the pages

def read_file(file_name: str, usage, state: dict, progress) -> list[dict]:
	"""The form pages of the whole file, see read_scan_page. Unreadable pages become warnings."""
	from finbyzai.ai.agent.agent_service import AgentService

	service, file_doc = AgentService(get_agent_name()), get_scan_file(file_name)
	units = []
	for page_no in range(1, count_pages(file_doc, MAX_PAGES) + 1):
		state["page"] = page_no
		progress()
		try:
			found = read_scan_page(service, file_doc, page_no, usage)
			units += found
			if not found:
				state["warnings"].append(_("Page {0} belongs to a registration form. Scan it as a School Registration Scan").format(page_no))
		except Exception as exc:
			if account_problem(exc):
				raise
			ensure_db_connection()
			frappe.log_error(frappe.get_traceback(), "Book Order AI Scan")
			state["warnings"].append(_("Page {0} could not be read ({1}). Scan the form again, pages already read are not charged again.").format(page_no, type(exc).__name__))
	return units


def read_scan_page(service, file_doc, page_no: int, usage) -> list[dict]:
	"""[{page, page_type, boxes, reading}], one per form page on this scan; an A3 scan has two. page_type
	is None for a page that is not one of the known prints; the AI still reads it, but nothing can
	confirm the numbers. Covers have no reading, pages of a registration form are left out."""
	image = page_image(file_doc, page_no, SPREAD_SIDE)
	found = book_form_reader.find_pages(image)
	if not found and registration_form_reader.find_pages(image):
		return []  # schools often send both forms in one file
	if not found:
		turn = detect_rotation(service, usage, image) if is_landscape(image) else 0
		halves = split_sheet(rotate_image(image, turn, "JPEG") if turn else image)
		found = [{"page_type": None, "boxes": None, "image": half} for half in halves]
	return read_pages(service, usage, found, page_no)


def read_pages(service, usage, found: list[dict], page_no: int) -> list[dict]:
	"""The AI reading of the form pages that were found on one scan."""
	units = []
	for page in found:
		reading = None
		if page["page_type"] not in book_form_reader.COVERS:
			reading = read_image(service, usage, page["image"])
			if page.get("totals"):
				reading = check_reading(service, usage, page, reading)
		units.append({"page": page_no, "page_type": page["page_type"], "boxes": page["boxes"], "dpi": page.get("dpi"), "reading": reading})
	return units


def split_sheet(image: bytes) -> list[bytes]:
	"""An upright page as it is, an A3 sheet as its two pages, enlarged when the picture is small."""
	from PIL import Image

	with Image.open(io.BytesIO(image)) as source:
		sheet = source.convert("RGB")
	middle = sheet.width // 2
	areas = [(0, 0, middle, sheet.height), (middle, 0, sheet.width, sheet.height)] if sheet.width > sheet.height else [(0, 0, *sheet.size)]
	pages = []
	for area in areas:
		page = sheet.crop(area)
		zoom = HALF_SIDE / max(page.size)
		buffer = io.BytesIO()
		page.resize((round(page.width * zoom), round(page.height * zoom)), Image.LANCZOS).save(buffer, format="JPEG", quality=88)
		pages.append(buffer.getvalue())
	return pages


def check_reading(service, usage, page: dict, reading: dict) -> dict:
	"""Add the totals written on the form to the tables, from an image of their own so that they are a real
	check. Tables that do not add up, or do not fit the boxes with ink, are read once more from an enlarged
	cut-out. The reading with fewer doubts is kept, so a table that was right is never made worse."""
	tables = {}
	for index, table in enumerate(reading.get("tables") or []):
		key = table_key(table) or index
		if key in tables:  # one table returned in two parts
			table = {**tables[key], "copies": [*(tables[key].get("copies") or []), *(table.get("copies") or [])]}
		tables[key] = table
	inked = {key[:2] for key, state in page["boxes"].items() if state != "empty"}
	totals = read_totals(service, usage, page, [key for key in inked if key not in tables or not is_not_ordered(tables[key])])
	tables = {key: {**table, **totals.get(key, {})} for key, table in tables.items()}
	for key in inked & page["total_lines"]:
		# Writing without a number, and dashes instead of totals: the table is crossed out.
		if totals and key not in totals and not (tables.get(key) or {}).get("copies"):
			tables[key] = {**table_of(key), "copies": [], "total_copies": "NA", "total_amount": ""}
	doubts = {}
	for key in dict.fromkeys(key[:2] for key, state in page["boxes"].items() if state == "ink"):
		notes = read_table(tables[key], key, page["boxes"])[1] if key in tables else unread_table(key, page["boxes"])
		if notes:
			doubts[key] = notes
	# A table with numbers matters more than one where nothing was read.
	for key in sorted(doubts, key=lambda key: key not in tables)[:MAX_SECOND_LOOKS]:
		try:
			found = read_image(service, usage, page["cut"](*key)).get("tables") or []
		except Exception as exc:
			if account_problem(exc):
				raise
			frappe.log_error(frappe.get_traceback(), "Book Order AI Scan")
			continue  # the first reading and its notes stay
		if len(found) == 1:
			table = {**found[0], **table_of(key), **totals.get(key, {})}
			choices = [table, *([both] if key in tables and (both := combine(tables[key], table, key)) else [])]
			# A combined table has its own note and still beats one that does not add up.
			doubt = lambda table: len(read_table(table, key, page["boxes"])[1]) - (0.5 if table.get("chosen") else 0)
			best = min(choices, key=doubt)
			if doubt(best) < len(doubts[key]):
				tables[key] = best
	return {**reading, "tables": list(tables.values())}


def table_of(key: tuple) -> dict:
	return {"subject": key[0], "book": next(code for code, field in SCHOOL_BOOKS.items() if field == key[1])}


def combine(first: dict, second: dict, key: tuple) -> dict | None:
	"""Two readings that differ in a few boxes: the only choice between them that gives the written total."""
	rows = [{str(row.get("c")): re.sub(r"\D", "", str(row.get("n") or "")) for row in table.get("copies") or []} for table in (first, second)]
	if set(rows[0]) != set(rows[1]) or not all([*rows[0].values(), *rows[1].values()]):
		return None
	differ = [name for name in rows[0] if int(rows[0][name]) != int(rows[1][name])]
	if not 2 <= len(differ) <= 5:
		return None
	fitting = []
	for picks in itertools.product((0, 1), repeat=len(differ)):
		numbers = {**rows[0], **{name: rows[pick][name] for name, pick in zip(differ, picks, strict=True)}}
		table = {**first, "copies": [{"c": name, "n": number} for name, number in numbers.items()]}
		if is_confirmed(table, key, sum(int(number) for number in numbers.values())):
			fitting.append(table)
	if len(fitting) != 1:
		return None
	return {**fitting[0], "chosen": ", ".join(differ)}


def is_confirmed(table: dict, key: tuple, copies: int) -> bool:
	"""The written total or amount gives this number of copies, and the other one does not deny it."""
	total, amount = as_number(table.get("total_copies")), as_number(table.get("total_amount"))
	price = book_form_reader.PRINTED_PRICES.get(key[1])
	if price and amount is not None:
		return amount == copies * price and (copies > 0 or not total)
	return total is not None and total == copies


def read_totals(service, usage, page: dict, keys: list) -> dict:
	"""{(subject code, book field): {total_copies, total_amount}} as far as they are written."""
	if not keys:
		return {}
	try:
		found = read_image(service, usage, page["totals"](keys)).get("tables") or []
	except Exception as exc:
		if account_problem(exc):
			raise
		frappe.log_error(frappe.get_traceback(), "Book Order AI Scan")
		return {}  # the numbers are then noted as not confirmed
	fields = ("total_copies", "total_amount")
	return {
		table_key(table): {field: table.get(field) or "" for field in fields}
		for table in found if table_key(table) in keys and any(as_number(table.get(field)) is not None for field in fields)
	}


def read_image(service, usage, image: bytes) -> dict:
	"""The AI reading of one page, kept for a day so that a repeated scan of the same file is free."""
	digest = hashlib.sha256(image + SYSTEM_PROMPT.encode() + str(service.agent_doc.llm).encode()).hexdigest()
	key = f"book_order_reading::{digest}"
	reading = frappe.cache().get_value(key)
	if not reading:
		reading = as_dict(service.invoke(callbacks=[usage], form_image=base64.b64encode(image).decode("ascii")))
		frappe.cache().set_value(key, reading, expires_in_sec=STATE_TTL)
	return reading


# ---------------------------------------------------------------- comparing

def merge_units(units: list[dict]) -> dict:
	"""{"books": {(subject code, book field, class): copies}, "details": {...}, "form": ..., "notes": [...]}"""
	books, details, notes = {}, {}, []
	types = {unit["page_type"] for unit in units if unit["page_type"]}
	for unit in units:
		reading = unit["reading"]
		if not reading or (unit["page_type"] is None and str(reading.get("page_type")).lower() == "other"):
			continue
		for field, value in reading.items():
			if isinstance(value, str) and value.strip() and field != "page_type":
				details.setdefault(field, value.strip())
		details.setdefault("uncertain", []).extend(reading.get("uncertain_fields") or [])
		page_books, page_notes = read_tables(unit)
		if page_notes and 0 < cint(unit.get("dpi")) < LOW_DPI:
			notes.append(_("Page {0} is a small picture of about {1} dpi. Scan at 200 dpi or more for a safer reading").format(unit["page"], unit["dpi"]))
		notes += page_notes
		for key, copies in page_books.items():
			if books.get(key, copies) != copies:
				notes.append(_("{0}: read as {1} and as {2} on two pages, {1} was kept").format(box_label(key), books[key], copies))
			books.setdefault(key, copies)

	little_champ = any(name.startswith("lc_") for name in types) or any(key[0].startswith("LC") for key in books)
	if types - set(book_form_reader.COVERS):
		expected = FORM_PAGES["lc" if little_champ else "school"]
		for page_type, content in expected.items():
			if page_type not in types:
				notes.append(_("The page with {0} was not found in the scan").format(_(content)))
	return {"books": books, "details": details, "form": "Little Champ" if little_champ else "School", "notes": notes}


def read_tables(unit: dict) -> tuple[dict, list[str]]:
	"""Copies per box of one page, compared with the boxes that have ink and with the written totals."""
	books, notes, seen, unconfirmed = {}, [], set(), []
	boxes, tables = unit["boxes"], unit["reading"].get("tables") or []
	if tables and boxes is None:
		notes.append(_("Page {0} could not be checked without AI, compare all its numbers with the form").format(unit["page"]))
	for table in tables:
		key = table_key(table)
		if not key:
			if table.get("copies"):
				notes.append(_("A table was read as {0} {1}, which is not on the form. Its numbers were left out").format(table.get("subject") or "?", table.get("book") or "?"))
			continue
		seen.add(key)
		written, table_notes = read_table(table, key, boxes)
		notes += table_notes
		books.update({box: copies for box, copies in written.items() if copies})
		if any(written.values()) and as_number(table.get("total_copies")) is None and as_number(table.get("total_amount")) is None:
			unconfirmed.append(table_label(*key))
	if unconfirmed and boxes and unit["page_type"] in book_form_reader.TABLES:
		notes.append(_("No total was found on the form for {0}, compare the numbers with the form").format(", ".join(unconfirmed)))
	for key in dict.fromkeys(box[:2] for box in boxes or {}):
		if key not in seen:
			notes += unread_table(key, boxes)
	return books, notes


def table_key(table: dict) -> tuple | None:
	"""(subject code, book field) of a table of the AI reading, None when the forms have no such table."""
	subject = str(table.get("subject") or "").strip().upper()
	book = (LC_BOOKS if subject.startswith("LC") else SCHOOL_BOOKS).get(str(table.get("book") or "").strip().upper())
	return (subject, book) if any(box[:2] == (subject, book) for box in book_form_reader.all_boxes()) else None


def read_table(table: dict, key: tuple, boxes: dict | None) -> tuple[dict, list[str]]:
	"""({box: copies, None when unreadable}, what does not fit) of one table."""
	written, notes = {}, []
	classes = [box[2] for box in book_form_reader.all_boxes() if box[:2] == key]
	for row in table.get("copies") or []:
		class_name = resolve_class(row.get("c"), classes)
		if not class_name:
			notes.append(_("{0}: a number for class {1} was left out, the form has no such box").format(table_label(*key), row.get("c") or "?"))
			continue
		number = re.sub(r"[^\d?]", "", str(row.get("n") or ""))
		written[(*key, class_name)] = int(number) if number.isdigit() else None
	if not any(copies != 0 for copies in written.values()) and is_not_ordered(table):
		return {}, notes  # NA across the table: that writing is no number

	own = {box: state for box, state in (boxes or {}).items() if box[:2] == key}
	if own and "unknown" not in own.values():
		if not any(box in written for box, state in own.items() if state == "ink") and not any(written.values()):
			notes += unread_table(key, own)
		else:
			unread = [box for box, state in own.items() if state == "ink" and box not in written]
			slipped = any(copies and own.get(box) == "empty" for box, copies in written.items())
			if unread and not slipped and is_confirmed(table, key, sum(number or 0 for number in written.values())) and None not in written.values():
				written.update(dict.fromkeys(unread, 0))  # the total leaves nothing for them: a dash
			written = match_boxes(written, own, notes)
	elif own and any(written.values()):
		notes.append(_("{0}: could not be checked without AI, compare its numbers with the form").format(table_label(*key)))
	for box, copies in written.items():
		if copies is None:
			notes.append(_("{0}: something is written but it could not be read").format(box_label(box)))
		elif copies > UNUSUAL_COPIES:
			notes.append(_("{0}: {1} copies is unusually high").format(box_label(box), copies))
	check_table_total(key, table, written, notes)
	if table.get("chosen"):
		notes.append(_("{0}: class {1} was hard to read, the numbers that fit the written total were taken").format(table_label(*key), table["chosen"]))
	return written, notes


def is_not_ordered(table: dict) -> bool:
	return bool(re.match(r"N\W?A", str(table.get("total_copies") or "").strip().upper()))


def unread_table(key: tuple, boxes: dict) -> list[str]:
	classes = [box[2] for box, state in boxes.items() if box[:2] == key and state == "ink"]
	return [_("{0}: writing was found at class {1} but no number was read, check that nothing is ordered").format(table_label(*key), ", ".join(classes))] if classes else []


def match_boxes(written: dict, boxes: dict, notes: list[str]) -> dict:
	"""Put the numbers in the boxes that have ink. The AI reads digits well but can slip a line."""
	inked = [key for key, state in boxes.items() if state == "ink"]
	numbers = [copies for key, copies in written.items() if copies != 0 or boxes.get(key) == "ink"]
	wrong = [key for key, copies in written.items() if copies and boxes.get(key) == "empty"]
	unread = [key for key in inked if key not in written]
	if wrong and len(numbers) == len(inked) and "unsure" not in boxes.values():
		for key in sorted({*wrong, *unread}, key=list(boxes).index):
			notes.append(_("{0}: the number was moved to the line that has writing, check it").format(box_label(key)))
		return dict(zip(inked, numbers, strict=True))
	for key in wrong:
		notes.append(_("{0}: AI read {1}, but the box looks empty").format(box_label(key), written[key]))
	return {**written, **{key: None for key in unread}}


def check_table_total(key: tuple, table: dict, written: dict, notes: list[str]) -> None:
	total, amount = as_number(table.get("total_copies")), as_number(table.get("total_amount"))
	copies, price = sum(number or 0 for number in written.values()), book_form_reader.PRINTED_PRICES.get(key[1])
	if is_confirmed(table, key, copies):
		return  # also when the total beside a fitting amount is wrong
	amount = amount if price else None
	if total is not None and total != copies:
		notes.append(_("{0}: the form says {1} copies in total, the boxes add up to {2}").format(table_label(*key), cint(total), copies))
	elif amount is not None:
		notes.append(_("{0}: the form says ₹{1} for this table, the boxes come to ₹{2}").format(table_label(*key), cint(amount), copies * price))


def as_number(value) -> float | None:
	text = re.sub(r"[^\d.]", "", re.sub(r"/-?\s*$|=$", "", str(value or "").strip())).strip(".")
	return flt(text) if re.fullmatch(r"\d+(\.\d+)?", text) else None


def table_label(subject: str, book: str) -> str:
	return f"{subject} {_(BOOK_FIELDS[book])}"


def box_label(key: tuple) -> str:
	return _("{0}, class {1}").format(table_label(key[0], key[1]), key[2])


# ---------------------------------------------------------------- the order

def is_book_page(page_type) -> bool:
	return page_type in book_form_reader.SPREADS


def has_order(units: list[dict]) -> bool:
	"""Whether books are ordered on these pages, or something is written that a person has to look at."""
	return any(any(read_tables(unit)) for unit in units if unit["reading"])


def order_lines(units: list[dict]) -> tuple[int, str]:
	"""(copies, one line per subject and book) to show what was read before there is an order."""
	books = merge_units(units)["books"]
	tables = {}
	for (subject, book, class_name), copies in books.items():
		tables.setdefault((subject, book), []).append(_("class {0}: {1}").format(class_name, copies))
	return sum(books.values()), "\n".join(f"{table_label(*key)}, {', '.join(numbers)}" for key, numbers in tables.items())


def dump_units(units: list[dict]) -> str:
	"""Pages as JSON, to make the order from them later; box positions are keys that JSON would lose."""
	fields = ("page", "page_type", "dpi", "reading")
	return json.dumps([
		{**{field: unit.get(field) for field in fields}, "boxes": None if unit["boxes"] is None else [[*key, state] for key, state in unit["boxes"].items()]}
		for unit in units
	], default=int)


def load_units(text: str | None) -> list[dict]:
	return [
		{**unit, "boxes": None if unit["boxes"] is None else {tuple(key): state for *key, state in unit["boxes"]}}
		for unit in json.loads(text or "[]")
	]


def create_order(customer: str, academic_year: str | None, file_doc, units: list[dict], label: str) -> str:
	"""A Study Material Order from pages that were read before, for example with a registration form."""
	order = frappe.get_doc({
		"doctype": "Study Material Order", "customer": customer, "academic_year": academic_year, "round": "Round 1",
		"customer_name": frappe.db.get_value("Customer", customer, "customer_name"),
	}).insert(ignore_permissions=True)
	pages = sorted({unit["page"] for unit in units})
	own_file = copy_pages(file_doc, pages, order, label)
	save_order(order.name, own_file.name, [{**unit, "page": pages.index(unit["page"]) + 1} for unit in units], [])
	return order.name


def save_order(order: str, file_name: str, units: list[dict], warnings: list[str]) -> dict:
	doc = frappe.get_doc("Study Material Order", order)
	if doc.is_submitted:
		frappe.throw(_("The order was submitted while the form was being read. It was not changed."))
	merged = merge_units(units)
	if not any(unit["reading"] and str(unit["reading"].get("page_type")).lower() != "other" for unit in units) and not merged["books"]:
		frappe.throw(_("No book order form was found in this file. The order was not changed.") + "".join(f" {text}" for text in warnings))

	notes = [*warnings, *merged["notes"]]
	fill_details(doc, merged, notes)
	fill_books(doc, merged["books"], notes)
	doc.order_date = doc.order_date or nowdate()
	doc.scan_file = frappe.db.get_value("File", file_name, "file_url")
	doc.set_order_totals()
	check_order(doc, merged["details"], notes)
	notes += draft_billing(doc)
	doc.review_notes = "\n".join(dict.fromkeys(notes))
	doc.scan_status = "Needs Review" if notes else "Read"
	doc.save(ignore_permissions=True)  # the permission of the user was checked when the scan was started
	return {"copies": doc.total_copies, "amount": doc.total_amount, "notes": len(dict.fromkeys(notes))}


def fill_details(doc, merged: dict, notes: list[str]) -> None:
	details = merged["details"]
	doc.form_type = merged["form"]
	for source, target in DETAILS.items():
		doc.set(target, details.get(source))
	doc.form_school_code = clean_code(details.get("school_code"))
	doc.payment_mode = PAYMENT_MODES.get((details.get("payment_mode") or "").upper())
	doc.paid_to_bank = BANKS.get((details.get("paid_to_bank") or "").upper())
	doc.payment_amount = as_number(details.get("payment_amount")) or 0
	doc.written_amount = as_number(details.get("grand_total")) or 0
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
	for field in ("contact_mobile", "principal_mobile", "form_whatsapp_no"):
		if doc.get(field):
			doc.set(field, re.sub(r"[^\d+/, ]", "", doc.get(field)).strip())
			if not re.fullmatch(r"(\+?91|0)?[6-9]\d{9}", re.sub(r"\D", "", doc.get(field))):
				notes.append(_("{0} {1} is not a 10 digit mobile number").format(_(doc.meta.get_label(field)), doc.get(field)))
	for field in ("form_email", "contact_email", "principal_email"):
		if doc.get(field):
			email = re.sub(r"\s", "", doc.get(field)).lower()
			valid = frappe.utils.validate_email_address(email)
			doc.set(field, valid or None)
			if not valid:
				notes.append(_("{0} {1} is not a valid address and was left out").format(_(doc.meta.get_label(field)), email))
	if doc.form_pincode and not re.fullmatch(r"\d{6}", doc.form_pincode):
		notes.append(_("Pin code {0} does not have 6 digits").format(doc.form_pincode))
	labels = {**DETAILS, "payment_amount": "payment_amount", "payment_date": "payment_date", "grand_total": "written_amount"}
	for field in dict.fromkeys(details.get("uncertain") or []):
		if field in labels and details.get(field):
			notes.append(_("{0} was hard to read").format(_(doc.meta.get_label(labels[field]))))


def fill_books(doc, books: dict, notes: list[str]) -> None:
	"""The rows of the form replace the rows of the order, one row per subject and class."""
	if not books:
		notes.append(_("No copies were read from the form, the books of this order were not changed"))
		return
	subjects, classes = subject_index(get_subject_master()), get_class_master()
	rows, printed = {}, form_order()
	for (code, book, class_name), copies in sorted(books.items(), key=lambda item: printed[item[0][0], item[0][2]]):
		subject, order_class = resolve_printed_subject(code, subjects), resolve_class(class_name, classes)
		if not subject or not order_class:
			notes.append(_("{0}: {1} copies were left out, the subject or class is not in the master").format(box_label((code, book, class_name)), copies))
			continue
		rows.setdefault((subject["name"], order_class), {})[book] = copies
	doc.set("select_books", [{"subject": subject, "class_grade": class_name, **counts} for (subject, class_name), counts in rows.items()])
	prices = get_book_prices({subject for subject, _class in rows})
	for (subject, class_name), counts in rows.items():
		for book, copies in counts.items():
			if (subject, book, class_name) not in prices:
				notes.append(_("{0} {1}, class {2}: no price is set on the subject, {3} copies are not in the total").format(subject, _(BOOK_FIELDS[book]), class_name, copies))


def form_order() -> dict:
	"""{(subject code, class): position}: subjects as printed, classes from low to high, to compare with the form."""
	keys = book_form_reader.all_boxes()
	subjects, classes = list(dict.fromkeys(key[0] for key in keys)), list(dict.fromkeys(key[2] for key in keys))
	return {(key[0], key[2]): (subjects.index(key[0]), classes.index(key[2])) for key in keys}


def open_order(customer: str, round_name: str | None = None, leave_out: str | None = None) -> str | None:
	"""Another order of this round that is not submitted; most orders have no round, they count as the first."""
	orders = frappe.get_all("Study Material Order", {"customer": customer, "is_submitted": 0}, ["name", "round"], order_by="creation desc")
	return next((row.name for row in orders if row.name != leave_out and (row.round == "Round 2") == (round_name == "Round 2")), None)


def check_order(doc, details: dict, notes: list[str]) -> None:
	total_books = as_number(details.get("total_books"))
	if total_books is not None and total_books != doc.total_copies:
		notes.append(_("The form says {0} books in total, {1} were read").format(cint(total_books), doc.total_copies))
	if doc.select_books and doc.written_amount and doc.written_amount != doc.total_amount:
		notes.append(_("The form says ₹{0} in total, the books come to ₹{1}").format(frappe.format(doc.written_amount, "Float"), frappe.format(doc.total_amount, "Float")))
	if doc.select_books and doc.payment_amount and doc.payment_amount != (doc.written_amount or doc.total_amount):
		notes.append(_("The payment of ₹{0} is not the same as the order total").format(frappe.format(doc.payment_amount, "Float")))

	if doc.form_school_code and doc.form_school_code not in school_codes(doc.customer):
		notes.append(_("The form is from school code {0}, this order is for {1}").format(doc.form_school_code, doc.customer))
	name = frappe.db.get_value("Customer", doc.customer, "customer_name")
	if doc.form_school_name and name_likeness(doc.form_school_name, name) < 0.7:
		notes.append(_("The school name on the form, {0}, differs from {1}").format(doc.form_school_name, name))

	if other := open_order(doc.customer, doc.round, doc.name):
		notes.append(_("The school has another open order, {0}").format(other))
	if doc.payment_reference:
		used = frappe.db.get_value("Study Material Order", {"payment_reference": doc.payment_reference, "name": ["!=", doc.name]})
		if used:
			notes.append(_("The payment reference {0} is already on order {1}").format(doc.payment_reference, used))


# ---------------------------------------------------------------- settings and progress

def get_agent_name() -> str:
	agent = frappe.db.get_single_value("ITO AI Settings", "book_order_agent")
	if not agent or not frappe.db.exists("AI Agent", agent):
		frappe.throw(_("Set Book Order Agent in ITO AI Settings before scanning."))
	return agent


def load_state(order: str) -> dict | None:
	return frappe.cache().get_value(f"book_order_scan::{order}")


def save_state(order: str, state: dict) -> None:
	frappe.cache().set_value(f"book_order_scan::{order}", state, expires_in_sec=STATE_TTL)


def job_id(order: str) -> str:
	return f"book-order-scan::{order}"


def is_running(order: str) -> bool:
	from frappe.utils.background_jobs import is_job_enqueued

	return (load_state(order) or {}).get("status") in RUNNING and is_job_enqueued(job_id(order))
