"""Scan one PDF with the forms of many schools: answer sheets go to the OMR of their school, book order
forms each become a Study Material Order, registration forms each a School Registration Scan to approve,
together with the book order form of the same school.

Every page is its own background job that queues the next one. What was read is kept on the page row,
so stopping, resuming and choosing a school by hand never cost a second AI call. An answer sheet is
saved as soon as it is read. Book order and registration forms are put together after the last page,
because only the page with the school details tells which school the pages around it belong to.
"""

import json
from collections import Counter

import frappe
from frappe import _
from frappe.utils import cint, flt

from ito_customization.ito_customization import book_form_reader, book_order_scan, omr_scan, registration_scan
from ito_customization.ito_customization.doctype.registered_students.student_import import (
	ensure_db_connection,
	summarise_usage,
)
from ito_customization.ito_customization.registration_approval import default_schedule
from ito_customization.ito_customization.school_lookup import find_school, name_likeness, suggest_school

MAX_PAGES = 300
PAGE_TIMEOUT = 600
FINISH_TIMEOUT = 1800
FAILURES_IN_A_ROW = 3     # then something is wrong with the connection, not with the pages
OTHER_SCHOOL = 0.5        # below this likeness the written name is another school than the code says
TYPICAL_TOKENS = {  # of one form page, for the estimate; book pages also have their totals and doubtful tables read
	"OMR": {"input_tokens": 5400, "output_tokens": 1000}, "Book Order": {"input_tokens": 7500, "output_tokens": 1800},
	"School Registration": {"input_tokens": 9000, "output_tokens": 1500},
}
METHOD = "ito_customization.ito_customization.bulk_scan"
SHEET, ORDER, REGISTRATION = "OMR Sheet", "Study Material Order", registration_scan.DOCTYPE
REVIEW = {  # scan type: what it saves, and the field and value of those that a person still has to check
	"OMR": (SHEET, "status", "Needs Review"), "Book Order": (ORDER, "scan_status", "Needs Review"),
	"School Registration": (REGISTRATION, "status", "To Review"),
}
DETAILS = "reg_details"


# ---------------------------------------------------------------- called from the form

@frappe.whitelist(methods=["POST"])
def set_file(bulk: str, file_name: str) -> dict:
	"""Check the uploaded PDF and put it on the scan; nothing is read yet."""
	doc = get_bulk(bulk)
	if doc.status != "Draft":
		frappe.throw(_("This scan was already started. Use a new Bulk Scan for another file."))
	file_doc = omr_scan.get_scan_file(file_name)
	if not (file_doc.file_name or "").lower().endswith(".pdf"):
		frappe.throw(_("Upload one PDF with all scanned pages."))
	doc.pages = omr_scan.count_pages(file_doc, MAX_PAGES)
	doc.scan_file, doc.file_label = file_doc.name, file_doc.file_name
	doc.save()
	return get_estimate(bulk)


@frappe.whitelist()
def get_estimate(bulk: str) -> dict:
	"""What the user should know before starting: pages, about what it costs, and earlier scans of the file."""
	doc = get_bulk(bulk, "read")
	forms = doc.pages
	if doc.scan_type != "OMR":
		import fitz

		# An A3 scan holds two pages. Of the 4 pages of a book order form 3 are read, one is the cover.
		part = 0.75 if doc.scan_type == "Book Order" else 1
		with fitz.open(frappe.get_doc("File", doc.scan_file).get_full_path()) as pdf:
			forms = sum(2 * part if page.rect.width > page.rect.height else part for page in pdf)
	content_hash = frappe.db.get_value("File", doc.scan_file, "content_hash")
	same_files = frappe.get_all("File", {"content_hash": content_hash, "name": ["!=", doc.scan_file]}, pluck="name") if content_hash else []
	used = frappe.get_all("Bulk Scan", {"scan_file": ["in", same_files], "status": ["!=", "Draft"], "name": ["!=", bulk]}, pluck="name") if same_files else []
	return {"pages": doc.pages, "cost": round(omr_scan.ai_cost(TYPICAL_TOKENS[doc.scan_type]) * forms, 2), "used_in": used}


@frappe.whitelist(methods=["POST"])
def start(bulk: str) -> None:
	"""Start, or go on after a stop: pages that could not be read are tried again."""
	doc = get_bulk(bulk)
	if not doc.scan_file:
		frappe.throw(_("Upload the PDF first."))
	if doc.status in ("Completed", "Needs School"):
		frappe.throw(_("This scan is already finished."))
	if is_running(bulk):
		frappe.throw(_("This scan is already running."))
	check_permissions(doc)
	agent_name(doc.scan_type)
	if doc.scan_type == "School Registration" and not default_schedule(None, doc.academic_year):
		frappe.throw(_("There is no submitted exam schedule for {0}.").format(doc.academic_year))
	frappe.db.delete("Bulk Scan Page", {"parent": bulk, "status": "Not Read"})
	frappe.db.set_value("Bulk Scan", bulk, {"status": "Running", "message": None})
	queue_next(bulk, 0)


@frappe.whitelist(methods=["POST"])
def finish_without_failed_pages(bulk: str) -> None:
	doc = get_bulk(bulk)
	if doc.status != "Stopped" or is_running(bulk) or next_page(bulk, doc.pages, 0):
		frappe.throw(_("Read all pages first."))
	check_permissions(doc)
	frappe.db.set_value("Bulk Scan", bulk, {"status": "Running", "message": None})
	queue_finish(bulk)


@frappe.whitelist(methods=["POST"])
def assign_school(bulk: str, form_no: int, school: str) -> dict:
	"""Save a form for the school a person chose. Uses the stored reading, there is no AI call."""
	doc = get_bulk(bulk)
	check_permissions(doc)
	if is_running(bulk):
		frappe.throw(_("Wait until the scan is finished."))
	if not frappe.db.exists("Customer", school):
		frappe.throw(_("Choose a school."))
	rows = get_rows(bulk, form_no)
	if not rows or any(row.status == "Saved" for row in rows) or not any(row.status == "Needs School" for row in rows):
		frappe.throw(_("This form is not waiting for a school."))
	if doc.scan_type == "OMR":
		file_sheet(doc, rows, school)
	else:
		first = next(row for row in rows if row.status == "Needs School")
		save = file_order if doc.scan_type == "Book Order" else file_registration
		save(doc, rows, school, doubts=(first.message or "").split("\n")[1:])
	update_summary(bulk)
	saved = next((row for row in get_rows(bulk, form_no) if row.reference_name), None)
	if not saved:
		frappe.throw(_("The form could not be saved: {0}").format(get_rows(bulk, form_no)[0].message))
	return {"doctype": saved.reference_doctype, "name": saved.reference_name}


@frappe.whitelist()
def get_progress(bulk: str) -> dict:
	doc = get_bulk(bulk, "read")
	return {
		"status": doc.status, "active": doc.status == "Running" and is_running(bulk), "pages": doc.pages,
		"pages_done": doc.pages_done, "documents_created": doc.documents_created, "message": doc.message,
	}


@frappe.whitelist()
def get_documents_to_review(bulk: str) -> dict:
	doc = get_bulk(bulk, "read")
	doctype, field, value = REVIEW[doc.scan_type]
	names = saved_documents(bulk)
	return {"doctype": doctype, "names": frappe.get_list(doctype, {"name": ["in", names], field: value}, pluck="name", limit=0) if names else []}


# ---------------------------------------------------------------- background jobs

def scan_page(bulk: str, page_no: int) -> None:
	from finbyzai.ai.agent.agent_service import AgentService
	from langchain_core.callbacks import UsageMetadataCallbackHandler

	if not frappe.db.exists("Bulk Scan", bulk):
		return
	doc, usage = frappe.get_doc("Bulk Scan", bulk), UsageMetadataCallbackHandler()
	if doc.status != "Running" or frappe.db.exists("Bulk Scan Page", {"parent": bulk, "page_no": page_no}):
		return
	stop, units = None, []
	try:
		service, file_doc = AgentService(agent_name(doc.scan_type)), frappe.get_doc("File", doc.scan_file)
		if doc.scan_type == "OMR":
			reading, circles = omr_scan.read_sheet_page(service, file_doc, page_no, usage)
			page_type = "front" if circles else reading.get("page_type")
			units = [{"page_type": page_type if page_type in ("front", "back") else "other", "reading": reading, "circles": circles}]
		elif doc.scan_type == "Book Order":
			units = book_order_scan.read_scan_page(service, file_doc, page_no, usage) or [
				{"page_type": "registration", "skipped": _("Registration form, scan it with the scan type School Registration")}]
		else:
			image = omr_scan.page_image(file_doc, page_no, registration_scan.SPREAD_SIDE)
			units = registration_scan.read_scan_page(service, usage, image, page_no)
	except Exception as exc:
		ensure_db_connection()
		stop = omr_scan.account_problem(exc)
		frappe.log_error(frappe.get_traceback(), "Bulk Scan")
		if not stop:
			units = [{"error": _("This page could not be read ({0})").format(type(exc).__name__)}]
	ensure_db_connection()

	tokens = summarise_usage(usage.usage_metadata)
	add_rows(doc, page_no, units, tokens)
	frappe.db.set_value("Bulk Scan", bulk, "ai_cost", flt(doc.ai_cost) + omr_scan.ai_cost(tokens))
	if doc.scan_type == "OMR" and units and "error" not in units[0]:
		file_sheet(doc, get_rows(bulk, page_no=page_no))
		if units[0]["page_type"] == "front":
			file_waiting_back(doc, page_no)
	update_summary(bulk)
	latest = frappe.get_all("Bulk Scan Page", {"parent": bulk}, pluck="status", order_by="page_no desc", limit=FAILURES_IN_A_ROW)
	if not stop and latest == ["Not Read"] * FAILURES_IN_A_ROW:
		stop = _("{0} pages one after another could not be read. Check the connection to the AI provider.").format(FAILURES_IN_A_ROW)
	if stop:
		frappe.db.set_value("Bulk Scan", bulk, {"status": "Stopped", "message": stop + " " + _("Then click Resume, pages already read are kept.")})
	else:
		queue_next(bulk, page_no)


def finish(bulk: str) -> None:
	"""After the last page."""
	doc = frappe.get_doc("Bulk Scan", bulk)
	if doc.scan_type == "OMR":
		set_rows([row for row in get_rows(bulk) if row.status == "Read"], status="Skipped", reading=None, message=_("The front page of this sheet could not be read"))
	else:
		try:
			create_documents(doc)
		except Exception:
			ensure_db_connection()
			frappe.log_error(frappe.get_traceback(), "Bulk Scan")
			frappe.db.set_value("Bulk Scan", bulk, {"status": "Stopped", "message": _("The documents could not be created. Click Resume to try again, there is no new AI cost.")})
			return
	for number, row in enumerate(get_rows(bulk), 1):
		set_rows([row], idx=number)
	update_summary(bulk)
	waiting = frappe.db.count("Bulk Scan Page", {"parent": bulk, "status": "Needs School"})
	frappe.db.set_value("Bulk Scan", bulk, "status", "Needs School" if waiting else "Completed")


def queue_next(bulk: str, page_no: int) -> None:
	doc = frappe.get_doc("Bulk Scan", bulk)
	page = next_page(bulk, doc.pages, page_no)
	if page:
		frappe.enqueue(
			f"{METHOD}.scan_page", queue="long", timeout=PAGE_TIMEOUT, enqueue_after_commit=True,
			job_id=job_id(bulk, page), bulk=bulk, page_no=page,
		)
		return
	failed = frappe.get_all("Bulk Scan Page", {"parent": bulk, "status": "Not Read"}, pluck="page_no", order_by="page_no")
	if failed:
		# A missing page could put books on the wrong school, so a person decides first.
		frappe.db.set_value("Bulk Scan", bulk, {
			"status": "Stopped",
			"message": _("Page {0} could not be read. Click Resume to try again.").format(", ".join(map(str, failed))),
		})
		return
	queue_finish(bulk)


def queue_finish(bulk: str) -> None:
	frappe.enqueue(
		f"{METHOD}.finish", queue="long", timeout=FINISH_TIMEOUT, enqueue_after_commit=True,
		job_id=job_id(bulk, "finish"), bulk=bulk,
	)


def next_page(bulk: str, pages: int, after: int) -> int | None:
	"""The first page that was not tried yet, looking forward first."""
	done = set(frappe.get_all("Bulk Scan Page", {"parent": bulk}, pluck="page_no"))
	return next((page for page in [*range(after + 1, pages + 1), *range(1, after + 1)] if page not in done), None)


def job_id(bulk: str, step) -> str:
	return f"bulk-scan::{bulk}::{step}"


def is_running(bulk: str) -> bool:
	from frappe.utils.background_jobs import is_job_enqueued

	status, pages = frappe.db.get_value("Bulk Scan", bulk, ["status", "pages"]) or (None, 0)
	if status != "Running":
		return False
	# Only a page that is not done yet, or the last step, can be waiting.
	page = next_page(bulk, cint(pages), 0)
	last = frappe.db.get_value("Bulk Scan Page", {"parent": bulk}, "page_no", order_by="page_no desc")
	steps = {"finish", page, cint(last), next_page(bulk, cint(pages), cint(last))}
	return any(is_job_enqueued(job_id(bulk, step)) for step in steps if step)


# ---------------------------------------------------------------- page rows

def add_rows(doc, page_no: int, units: list[dict], tokens: dict) -> None:
	previous = frappe.db.get_value("Bulk Scan Page", {"parent": doc.name, "page_no": page_no - 1}, ["page_type", "form_no"], as_dict=True)
	last_form = max([0, *frappe.get_all("Bulk Scan Page", {"parent": doc.name}, pluck="form_no")])
	for position, unit in enumerate(units):
		form_no = 0
		if doc.scan_type == "OMR" and unit.get("page_type") == "front":
			form_no = last_form + 1
		elif doc.scan_type == "OMR" and unit.get("page_type") == "back" and previous and previous.page_type == "front":
			form_no = previous.form_no
		frappe.get_doc({
			"doctype": "Bulk Scan Page", "parenttype": "Bulk Scan", "parentfield": "results", "parent": doc.name,
			"idx": page_no * 2 + position, "page_no": page_no, "form_no": form_no,
			"page_type": unit.get("page_type") or ("" if "error" in unit else "unknown"),
			"status": "Not Read" if "error" in unit else "Skipped" if "skipped" in unit else "Read",
			"message": unit.get("error") or unit.get("skipped"),
			"input_tokens": cint(tokens.get("input_tokens")) if not position else 0,
			"output_tokens": cint(tokens.get("output_tokens")) if not position else 0,
			"reading": None if "error" in unit or "skipped" in unit else pack(unit),
		}).insert(ignore_permissions=True)


def get_rows(bulk: str, form_no: int | None = None, page_no: int | None = None) -> list:
	filters = {"parent": bulk}
	if form_no is not None:
		filters["form_no"] = cint(form_no)
	if page_no is not None:
		filters["page_no"] = page_no
	return frappe.get_all("Bulk Scan Page", filters, ["*"], order_by="page_no, idx", limit=0)


def set_rows(rows: list, **values) -> None:
	for row in rows:
		frappe.db.set_value("Bulk Scan Page", row.name, values)
		row.update(values)


def pack(unit: dict) -> str:
	"""A reading as JSON; box positions and question numbers are keys that JSON would lose."""
	data = {"page_type": unit.get("page_type"), "reading": unit.get("reading"), "dpi": unit.get("dpi")}
	if unit.get("boxes") is not None:
		data["boxes"] = [[*key, state] for key, state in unit["boxes"].items()]
	if unit.get("ticks") is not None:
		data["ticks"] = unit["ticks"]
	if unit.get("circles"):
		data["circles"] = {**unit["circles"], "answers": list(unit["circles"]["answers"].items())}
	return json.dumps(data, default=int)


def unpack(row) -> dict:
	data = json.loads(row.reading or "{}")
	boxes, circles = data.get("boxes"), data.get("circles")
	if circles:
		circles["answers"] = {cint(question): answer for question, answer in circles["answers"]}
	return {
		"page": row.page_no, "page_type": data.get("page_type"), "reading": data.get("reading"), "dpi": data.get("dpi"), "circles": circles,
		"boxes": None if boxes is None else {tuple(key): state for *key, state in boxes},
		**({"ticks": data["ticks"]} if "ticks" in data else {}),
	}


def saved_documents(bulk: str) -> list[str]:
	return list(dict.fromkeys(frappe.get_all("Bulk Scan Page", {"parent": bulk, "reference_name": ["is", "set"]}, pluck="reference_name", limit=0)))


def update_summary(bulk: str) -> None:
	rows = frappe.get_all("Bulk Scan Page", {"parent": bulk}, ["page_no", "status", "form_no"], limit=0)
	waiting = {row.form_no for row in rows if row.status == "Needs School"}
	values = {
		"pages_done": len({row.page_no for row in rows if row.status != "Not Read"}),
		"documents_created": len(saved_documents(bulk)), "needs_school": len(waiting),
	}
	if not waiting and frappe.db.get_value("Bulk Scan", bulk, "status") == "Needs School":
		values["status"] = "Completed"
	frappe.db.set_value("Bulk Scan", bulk, values)


# ---------------------------------------------------------------- answer sheets

def file_waiting_back(doc, page_no: int) -> None:
	"""The front page was read after its back page, because it failed the first time."""
	back = [row for row in get_rows(doc.name, page_no=page_no + 1) if row.page_type == "back" and row.status == "Read"]
	if back:
		set_rows(back, form_no=get_rows(doc.name, page_no=page_no)[0].form_no)
		file_sheet(doc, back)


def file_sheet(doc, rows: list, school: str | None = None) -> None:
	"""Save the pages of one answer sheet on the OMR of its school."""
	for row in rows:
		unit = unpack(row)
		if row.page_type == "back" and not row.form_no and any(page.status == "Not Read" for page in get_rows(doc.name, page_no=row.page_no - 1)):
			set_rows([row], message=_("Waits for page {0}, which could not be read yet").format(row.page_no - 1))
			continue
		if row.page_type == "other" or not row.form_no:
			set_rows([row], status="Skipped", reading=None, message=_("No answer sheet was found on this page") if row.page_type == "other"
				else _("This is the back of a sheet, but the page before it is not a front page"))
			continue
		if row.page_type == "back":
			front = next((page for page in get_rows(doc.name, row.form_no) if page.page_type == "front"), None)
			if not front or front.status != "Saved":
				set_rows([row], status="Needs School", message=_("Waits for the school of page {0}").format(row.page_no - 1))
				continue
			omr, row_school = frappe.db.get_value(SHEET, front.reference_name, "omr"), front.school
		else:
			code = omr_scan.merge_readings(unit["reading"], unit["circles"])[0]["school_code"]
			row_school = school or find_school(code)
			if not row_school:
				set_rows([row], status="Needs School", message=_("No school has the code {0}").format(code) if code else _("The school code could not be read"))
				continue
			omr = get_omr(row_school, doc)
		frappe.db.savepoint("bulk_scan_sheet")
		try:
			tokens = {"input_tokens": row.input_tokens, "output_tokens": row.output_tokens, "ai_model": frappe.db.get_value("AI Agent", agent_name("OMR"), "llm")}
			omr_scan.save_page(omr, frappe.get_doc("File", doc.scan_file), row.page_no, unit["reading"], unit["circles"], tokens)
			sheet = front.reference_name if row.page_type == "back" else frappe.db.get_value(SHEET, {
				"omr": omr, "scan_file": frappe.db.get_value("File", doc.scan_file, "file_url"), "page_no": row.page_no})
			frappe.db.set_value("OMR", omr, "total_ai_cost", flt(frappe.db.get_value("OMR", omr, "total_ai_cost")) + omr_scan.ai_cost(tokens))
			set_rows([row], status="Saved", school=row_school, reference_doctype=SHEET, reference_name=sheet, message=None, reading=None)
		except Exception as exc:
			frappe.db.rollback(save_point="bulk_scan_sheet")
			frappe.log_error(frappe.get_traceback(), "Bulk Scan")
			set_rows([row], status="Needs School", suggested_school=row_school, message=_("Could not be saved: {0}").format(exc))


def get_omr(school: str, doc) -> str:
	"""The OMR of this school, round and year; made when the school has none yet."""
	exam = {"school": school, "round": doc.round}
	name = frappe.db.get_value("OMR", {**exam, "academic_year": doc.academic_year}, order_by="creation") or frappe.db.get_value(
		"OMR", {**exam, "academic_year": ["is", "not set"]}, order_by="creation")
	omr = frappe.get_doc("OMR", name) if name else frappe.new_doc("OMR")
	if not name or omr.status != "OMR Recieved" or not omr.academic_year:
		omr.update({**exam, "academic_year": doc.academic_year, "status": "OMR Recieved"})
		omr.save(ignore_permissions=True)  # the permission of the user was checked when the scan was started
	return omr.name


# ---------------------------------------------------------------- forms of several pages

def create_documents(doc) -> None:
	rows = [row for row in get_rows(doc.name) if row.status in ("Read", "Not Read")]
	if doc.scan_type == "Book Order":
		save, forms = file_order, group_pages(rows)
		doubts = find_doubts(forms)
	else:
		save, (forms, doubts) = file_registration, group_registrations(rows)
	last_form = max([0, *(row.form_no for row in get_rows(doc.name))])
	for number, form in enumerate(forms, last_form + 1):
		set_rows(form, form_no=number)
	for form, doubt in zip(forms, doubts, strict=True):
		save(doc, form, doubts=doubt)


def unread_near(forms: list[list], number: int) -> list[str]:
	"""A note when a page of this form or of the one before or after it could not be read."""
	failed = sorted({row.page_no for near in forms[max(0, number - 1):number + 2] for row in near if row.status == "Not Read"})
	return [_("Page {0} of the bulk scan could not be read and may belong to this form").format(", ".join(map(str, failed)))] if failed else []


# ---------------------------------------------------------------- book order forms


def group_pages(rows: list) -> list[list]:
	"""Pages of one school's form, in scan order. A new form starts when a kind of page comes again, or
	when the kind of form changes. The two halves of an A3 scan always stay together."""
	scans = {}
	for row in rows:
		scans.setdefault(row.page_no, []).append(row)
	forms, types, code = [], set(), None
	for scan in scans.values():
		new_types = {row.page_type for row in scan if row.page_type in book_form_reader.SPREADS}
		family = {name.split("_")[0] for name in types | new_types}
		new_code = next(filter(None, (((unpack(row)["reading"] or {}).get("school_code") or "").strip().upper() for row in scan if row.reading)), None)
		other_code = bool(code and new_code and code != new_code)
		if not forms or types & new_types or len(family) > 1 or other_code:
			forms.append([])
			types, code = set(), None
		forms[-1] += scan
		types |= new_types
		code = code or new_code
	return forms


def find_doubts(forms: list[list]) -> list[list[str]]:
	"""Per form, why its pages may belong to different schools. Only the details page of the School form
	shows the school, so one page missing in the pile can shift all books to the next school."""
	needed = set(book_order_scan.FORM_PAGES["school"])
	kinds = [[row.page_type for row in form if row.page_type in needed] for form in forms]
	orders = Counter(tuple(kind) for kind in kinds if set(kind) == needed)
	usual = orders.most_common(1)[0] if orders else (None, 0)
	incomplete = [bool(kind) and set(kind) != needed for kind in kinds]
	doubts = []
	for number, (form, kind) in enumerate(zip(forms, kinds, strict=True)):
		texts = []
		unknown = sorted({row.page_no for row in form if row.page_type == "unknown" and str((unpack(row)["reading"] or {}).get("page_type")).lower() != "other"})
		if unknown:
			texts.append(_("Page {0} of the bulk scan is not a known form page, check that it belongs to this school").format(", ".join(map(str, unknown))))
		texts += unread_near(forms, number)
		if set(kind) == needed and (tuple(kind) != usual[0] or usual[1] * 2 <= sum(orders.values()) and len(orders) > 1):
			texts.append(_("The pages of this form are in another order than the other forms, check that they belong to one school"))
		# Pages can only have shifted before the place where a form turns out to be incomplete.
		elif set(kind) == needed and any(incomplete[number + 1:]):
			texts.append(shift_text())
		doubts.append(texts)
	return doubts


def shift_text() -> str:
	return _("A later form in the bulk scan has a page missing, check that the books and the school of this form belong together")


def file_order(doc, rows: list, school: str | None = None, doubts: list[str] | None = None) -> None:
	"""Make the Study Material Order of one form."""
	units = [unpack(row) for row in rows if row.status != "Not Read"]
	readable = [unit for unit in units if unit["reading"] and str(unit["reading"].get("page_type")).lower() != "other"]
	if not readable:
		set_rows([row for row in rows if row.status != "Not Read"], status="Skipped", reading=None, message=_("Cover or no book order form"))
		return
	details = book_order_scan.merge_units(units)["details"]
	written_name, code = details.get("school_name"), details.get("school_code")
	pages = [row for row in rows if row.status != "Not Read"]
	if not school:
		school = find_school(code)
		name = frappe.db.get_value("Customer", school, "customer_name") if school else None
		if not school or (written_name and name_likeness(written_name, name) < OTHER_SCHOOL):
			message = (
				_("Code {0} is {1}, but the form says {2}").format(code, name, written_name) if school
				else _("No school has the code {0}").format(code) if code else _("There is no school code on the form")
			)
			if written_name and not school:
				message += ". " + _("School name on the form: {0}").format(written_name)
			set_rows(pages, status="Needs School", message=message, suggested_school=suggest_school(written_name) or school)
			set_rows(pages[:1], message="\n".join([message, *(doubts or [])]))  # read again by assign_school
			return

	frappe.db.savepoint("bulk_scan_order")
	try:
		order = frappe.get_doc({
			"doctype": ORDER, "customer": school, "academic_year": doc.academic_year, "round": f"Round {doc.round or 1}",
			"customer_name": frappe.db.get_value("Customer", school, "customer_name"),
		}).insert(ignore_permissions=True)
		numbers = list(dict.fromkeys(row.page_no for row in pages))
		file_doc = copy_pages(doc, numbers, order)
		for unit in units:
			unit["page"] = numbers.index(unit["page"]) + 1  # the order has its own PDF with only these pages
		warnings = [text for text in doubts or [] if text != shift_text()]
		book_order_scan.save_order(order.name, file_doc.name, units, warnings)
		if shift_text() in (doubts or []):
			note_possible_shift(order.name)
		book_order_scan.add_cost(order.name, {field: sum(cint(row.get(field)) for row in pages) for field in ("input_tokens", "output_tokens")})
		set_rows(pages, status="Saved", school=school, reference_doctype=ORDER, reference_name=order.name, message=None, reading=None)
	except Exception as exc:
		frappe.db.rollback(save_point="bulk_scan_order")
		frappe.log_error(frappe.get_traceback(), "Bulk Scan")
		set_rows(pages, status="Needs School", suggested_school=school, message="\n".join([_("Could not be saved: {0}").format(exc).replace("\n", " "), *(doubts or [])]))


def note_possible_shift(order: str) -> None:
	"""A total written on the details page that fits the books proves that the pages belong together."""
	doc = frappe.get_doc(ORDER, order)
	if doc.written_amount and doc.written_amount == doc.total_amount:
		return
	doc.review_notes = "\n".join(filter(None, [shift_text(), doc.review_notes]))
	doc.scan_status = "Needs Review"
	doc.save(ignore_permissions=True)


def copy_pages(doc, pages: list[int], target_doc):
	"""Only the pages of this form, so that no school's form shows up on another school."""
	return omr_scan.copy_pages(frappe.get_doc("File", doc.scan_file), pages, target_doc, doc.name)


# ---------------------------------------------------------------- registration forms

def registration_kind(row) -> str | None:
	"""Which page of the registration form this is; of an unknown print, as far as its content tells."""
	if row.page_type in registration_scan.PAGE_CONTENT:
		return row.page_type
	if book_order_scan.is_book_page(row.page_type):
		return None  # its page with the school details looks like the one of the registration form
	reading = (unpack(row)["reading"] or {}) if row.reading else {}
	if str(reading.get("page_type")).lower() == "other":
		return None
	if reading.get("school_name") and (reading.get("address") or reading.get("principal_name")):
		return DETAILS
	exams = {registration_scan.subject_code(exam) for exam in reading.get("exams") or [] if exam.get("rows")} - {None}
	if exams - {"CIO"}:
		return "reg_exams_1" if exams & {"ISO", "IMO", "EIO", "GKIO"} else "reg_exams_2"
	return "reg_payment" if exams or reading.get("grand_total") or reading.get("total_registrations") else None


def group_registrations(rows: list) -> tuple[list[list], list[list[str]]]:
	"""(pages of each school's form in scan order, per form why its pages may belong to different schools).

	A pile starts every form with the School details page, or ends every form with it. A kind of page that
	comes again, or an exam page after the payment page when the pile has them the other way round, shows
	that a details page is missing: those pages become a form of their own that waits for a school.
	Book order pages belong to the registration pages before them, or after them when the pile starts so."""
	scans = {}
	for row in rows:
		scans.setdefault(row.page_no, []).append(row)
	kinds = {page: [kind for row in scan if (kind := registration_kind(row))] for page, scan in scans.items()}
	known = [found for found in kinds.values() if found]
	starts = bool(known) and DETAILS in known[0]
	ends = bool(known) and not starts and DETAILS in known[-1]
	payment_last = starts and exams_before_payment(known)

	books = {page: {row.page_type for row in scan if book_order_scan.is_book_page(row.page_type)} for page, scan in scans.items()}
	first = next((page for page in scans if kinds[page] or books[page]), None)
	books_first = first is not None and not kinds[first]

	forms, types, closed, own_books = [], [], False, set()
	for page, scan in scans.items():
		new = kinds[page]
		if books[page] and not new and forms:
			if own_books & books[page] or (books_first and types):
				forms.append([])
				types, closed, own_books = [], False, set()
			forms[-1] += scan
			own_books |= books[page]
			continue
		if not new and forms:  # a cover or a page that could not be read
			forms[-1] += scan
			continue
		back = payment_last and "reg_payment" in types and any(kind.startswith("reg_exams") for kind in new)
		only_books = own_books and not types and not books_first  # of a school that did not register
		if not forms or closed or only_books or set(types) & set(new) or (starts and types and DETAILS in new) or back:
			forms.append([])
			types, closed, own_books = [], False, set()
		forms[-1] += scan
		types += new
		own_books |= books[page]
		closed = ends and DETAILS in new
	doubts = [unread_near(forms, number) for number in range(len(forms))]
	if known and not starts and not ends:
		for texts in doubts:
			texts.append(_("The bulk scan does not start with a School details page, check that all pages of this form belong to one school"))
	return forms, doubts


def exams_before_payment(scans: list[list[str]]) -> bool:
	"""Whether this pile, form by form, has the payment page after the exam pages."""
	before = after = 0
	form = []
	for scan in [*scans, [DETAILS]]:
		if DETAILS in scan:
			exams = [place for place, kind in enumerate(form) if kind.startswith("reg_exams")]
			if exams and "reg_payment" in form:
				payment = form.index("reg_payment")
				before += payment > max(exams)
				after += payment < min(exams)
			form = []
		form += scan
	return before > after


def file_registration(doc, rows: list, school: str | None = None, doubts: list[str] | None = None) -> None:
	"""Make the School Registration Scan of one form. Nothing is saved on the school before a person approves it."""
	pages = [row for row in rows if row.status != "Not Read"]
	units = [unpack(row) for row in pages]
	if not any(unit["reading"] and str(unit["reading"].get("page_type")).lower() != "other" for unit in units):
		set_rows(pages, status="Skipped", reading=None, message=_("Cover or no registration form"))
		return
	if registration_scan.is_second_level(units, None):
		set_rows(pages, status="Skipped", reading=None, message=_("2nd Level registration form, it cannot be scanned. Enter it by hand"))
		return
	kinds = [registration_kind(row) for row in pages]
	if not any(kinds) and any(book_order_scan.is_book_page(row.page_type) for row in pages):
		return file_order(doc, rows, school, doubts)  # a school that only ordered books
	if not school and DETAILS not in kinds:
		message = _("The page with the school details is missing")
		set_rows(pages, status="Needs School", message=message)
		set_rows(pages[:1], message="\n".join([message, *(doubts or [])]))  # read again by assign_school
		return

	frappe.db.savepoint("bulk_scan_registration")
	try:
		scan = frappe.get_doc({"doctype": REGISTRATION, "customer": school}).insert(ignore_permissions=True)
		numbers = list(dict.fromkeys(row.page_no for row in pages))
		file_doc = copy_pages(doc, numbers, scan)
		for unit in units:
			unit["page"] = numbers.index(unit["page"]) + 1  # the record has its own PDF with only these pages
		registration_scan.save_scan(scan.name, file_doc.name, units, doubts or [], doc.academic_year)
		registration_scan.add_cost(scan.name, {field: sum(cint(row.get(field)) for row in pages) for field in ("input_tokens", "output_tokens")})
		set_rows(
			pages, status="Saved", school=frappe.db.get_value(REGISTRATION, scan.name, "customer"),
			reference_doctype=REGISTRATION, reference_name=scan.name, message=None, reading=None,
		)
	except Exception as exc:
		frappe.db.rollback(save_point="bulk_scan_registration")
		frappe.log_error(frappe.get_traceback(), "Bulk Scan")
		set_rows(pages, status="Needs School", suggested_school=school, message="\n".join([_("Could not be saved: {0}").format(exc).replace("\n", " "), *(doubts or [])]))


# ---------------------------------------------------------------- checks

def get_bulk(bulk: str, permission: str = "write"):
	doc = frappe.get_doc("Bulk Scan", bulk)
	doc.check_permission(permission)
	return doc


def check_permissions(doc) -> None:
	for doctype in ("OMR", SHEET) if doc.scan_type == "OMR" else (REVIEW[doc.scan_type][0],):
		if not (frappe.has_permission(doctype, "create") and frappe.has_permission(doctype, "write")):
			frappe.throw(_("You cannot create {0} records.").format(_(doctype)), frappe.PermissionError)


def agent_name(scan_type: str) -> str:
	return {"OMR": omr_scan, "Book Order": book_order_scan, "School Registration": registration_scan}[scan_type].get_agent_name()
