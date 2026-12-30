"""Scan answer sheets uploaded on an OMR record: one page, one background job, one OMR Sheet.

Every page is read by the OMR Sheet AI Agent and, separately, by omr_sheet_reader, which measures the
darkened circles. The two readings are compared and everything that differs is left for a person.
Each page is its own job that queues the next one, so finished sheets stay saved when a later page
fails, and scanning the same file again continues with the pages that are still missing.
"""

import base64
import io
import re
from pathlib import Path

import frappe
from frappe import _
from frappe.utils import cint, flt

from ito_customization.ito_customization import omr_sheet_reader
from ito_customization.ito_customization.doctype.registered_students.student_import import (
	CONFIG_ERRORS,
	IMAGE_EXTENSIONS,
	detect_rotation,
	ensure_db_connection,
	get_class_master,
	get_subject_master,
	is_provider_budget_error,
	provider_message,
	resolve_class,
	resolve_printed_subject,
	rotate_image,
	subject_index,
	summarise_usage,
)
from ito_customization.ito_customization.school_lookup import school_codes

MAX_PAGES = 200
IMAGE_SIDE = 2200     # long side in pixels; enough for handwriting, small enough to stay cheap
PAGE_TIMEOUT = 600
STATE_TTL = 24 * 60 * 60
RUNNING = ("queued", "processing")
JOB = "ito_customization.ito_customization.omr_scan.scan_page"


@frappe.whitelist(methods=["POST"])
def start_scan(omr: str, file_name: str) -> dict:
	"""Check the OMR record and the file, then queue the first page."""
	omr_doc = frappe.get_doc("OMR", omr)
	omr_doc.check_permission("write")
	if not frappe.has_permission("OMR Sheet", "create"):
		frappe.throw(_("You cannot create OMR Sheets."), frappe.PermissionError)
	missing = [_(omr_doc.meta.get_label(field)) for field in ("school", "round", "academic_year") if not omr_doc.get(field)]
	if missing:
		frappe.throw(_("Set {0} on the OMR before scanning.").format(", ".join(missing)))
	get_agent_name()
	if is_running(omr):
		frappe.throw(_("A scan is already running for this OMR. Wait until it is finished."))

	file_doc = get_scan_file(file_name)
	pages = count_pages(file_doc)
	if omr_doc.status != "OMR Recieved":
		omr_doc.status = "OMR Recieved"
		omr_doc.save()
	save_state(omr, {
		"status": "queued", "page": 0, "pages": pages, "created": 0, "to_review": 0, "skipped": 0,
		"warnings": [], "usage": {}, "cost": 0, "file_name": file_doc.name,
	})
	queue_page(omr, file_doc.name, 1)
	return get_scan_status(omr)


@frappe.whitelist()
def get_scan_status(omr: str) -> dict:
	frappe.get_doc("OMR", omr).check_permission("read")
	return load_state(omr) or {"status": "none"}


def queue_page(omr: str, file_name: str, page_no: int) -> None:
	frappe.enqueue(
		JOB, queue="long", timeout=PAGE_TIMEOUT, enqueue_after_commit=True,
		job_id=page_job_id(omr, page_no), omr=omr, file_name=file_name, page_no=page_no,
	)


def scan_page(omr: str, file_name: str, page_no: int) -> None:
	"""Background job for one page. A page that cannot be read becomes a warning; a problem with the
	AI account or settings stops the scan, because every following page would fail as well."""
	state = load_state(omr) or {}
	state.update(status="processing", page=page_no)
	save_state(omr, state)
	from langchain_core.callbacks import UsageMetadataCallbackHandler

	stop, usage = None, UsageMetadataCallbackHandler()
	try:
		outcome = read_page(omr, file_name, page_no, usage)
		for field in ("created", "to_review", "skipped"):
			state[field] = state.get(field, 0) + outcome.get(field, 0)
		if outcome.get("warning"):
			state["warnings"].append(_("Page {0}: {1}").format(page_no, outcome["warning"]))
	except Exception as exc:
		ensure_db_connection()
		if not isinstance(exc, frappe.ValidationError):
			frappe.log_error(frappe.get_traceback(), "OMR Sheet AI Scan")
		stop = account_problem(exc)
		if stop:
			stop += " " + _("Then scan the same file again; pages already read are skipped.")
		else:
			reason = str(exc) if isinstance(exc, frappe.ValidationError) else type(exc).__name__
			state["warnings"].append(_("Page {0} could not be read: {1}. Scan the same file again to retry only the missing pages.").format(page_no, reason))

	# Also after a failed page: a reply that could not be used is charged all the same.
	add_scan_cost(omr, state, summarise_usage(usage.usage_metadata))
	if stop:
		state.update(status="failed", message=stop)
	elif page_no >= state["pages"]:
		state["status"] = "completed"
	save_state(omr, state)
	if state["status"] == "processing":
		queue_page(omr, file_name, page_no + 1)


def account_problem(exc) -> str | None:
	"""What to do when the AI account or settings are the problem: every other page would fail as well."""
	if is_provider_budget_error(exc):
		return _("The AI provider account has no credit left. Add credit.")
	if type(exc).__name__ in CONFIG_ERRORS:
		return _("The AI request was rejected ({0}). Check the LLM and LLM Provider of the agent in ITO AI Settings.").format(provider_message(exc))
	return None


def add_scan_cost(omr: str, state: dict, tokens: dict) -> None:
	if not tokens:
		return
	for field, value in tokens.items():
		state["usage"][field] = state["usage"].get(field, 0) + value
	cost = ai_cost(tokens)
	state["cost"] = state.get("cost", 0) + cost
	if cost:
		frappe.db.set_value("OMR", omr, "total_ai_cost", flt(frappe.db.get_value("OMR", omr, "total_ai_cost")) + cost)


def ai_cost(tokens: dict) -> float:
	"""Estimated rupees for these tokens, from the prices in ITO AI Settings."""
	price = lambda field: flt(frappe.db.get_single_value("ITO AI Settings", field))
	dollars = (
		cint(tokens.get("input_tokens")) * price("ai_input_price")
		+ cint(tokens.get("output_tokens")) * price("ai_output_price")
	) / 1_000_000
	return dollars * price("usd_to_inr")


def read_page(omr: str, file_name: str, page_no: int, usage) -> dict:
	"""Read one page and save it. Returns the counts for the progress state; `usage` collects the tokens."""
	from finbyzai.ai.agent.agent_service import AgentService

	file_doc = get_scan_file(file_name)
	on_this_file = {"omr": omr, "scan_file": file_doc.file_url}
	if frappe.db.exists("OMR Sheet", {**on_this_file, "page_no": page_no}) or frappe.db.exists(
		"OMR Sheet", {**on_this_file, "back_page_no": page_no}
	):
		return {"skipped": 1}

	service = AgentService(get_agent_name())
	reading, circles = read_sheet_page(service, file_doc, page_no, usage)
	tokens = {**summarise_usage(usage.usage_metadata), "ai_model": service.agent_doc.llm}
	# Only now: the AI call can take long enough for the database connection to be renewed.
	frappe.db.savepoint("omr_page")
	try:
		return save_page(omr, file_doc, page_no, reading, circles, tokens)
	except Exception:
		frappe.db.rollback(save_point="omr_page")
		raise


def read_sheet_page(service, file_doc, page_no: int, usage) -> tuple[dict, dict | None]:
	"""(AI reading, measured circles) of one page."""
	image = page_image(file_doc, page_no)
	circles = omr_sheet_reader.read_sheet(image)
	if circles:
		turn = circles["turn"]
	else:
		# The back of a sheet has no timing marks. Only a page lying on its side is worth an extra AI call.
		turn = detect_rotation(service, usage, image) if is_landscape(image) else 0
	if turn:
		image = rotate_image(image, turn, "JPEG")
	reading = as_dict(service.invoke(callbacks=[usage], sheet_image=base64.b64encode(image).decode("ascii")))
	ensure_db_connection()
	return reading, circles


def save_page(omr: str, file_doc, page_no: int, reading: dict, circles: dict | None, tokens: dict) -> dict:
	if circles or reading.get("page_type") == "front":
		sheet = build_sheet(frappe.get_doc("OMR", omr), reading, circles)
		sheet.update({"scan_file": file_doc.file_url, "page_no": page_no})
		add_sheet_cost(sheet, tokens)
		sheet.insert()
		return {"created": 1, "to_review": int(sheet.status == "Needs Review")}
	if reading.get("page_type") == "back":
		front = frappe.db.get_value("OMR Sheet", {"omr": omr, "scan_file": file_doc.file_url, "page_no": page_no - 1})
		if not front:
			return {"warning": _("this is the back of a sheet, but the page before it is not a front page; it was not saved")}
		sheet = frappe.get_doc("OMR Sheet", front)
		before = sheet.status
		add_sheet_cost(sheet, tokens)
		add_back_page(sheet, reading, page_no)
		return {"to_review": int(before != sheet.status)}
	return {"warning": _("no answer sheet was found on this page")}


def add_sheet_cost(sheet, tokens: dict) -> None:
	"""Added up, because the back page belongs to the same sheet."""
	sheet.ai_model = tokens.get("ai_model")
	for field in ("input_tokens", "output_tokens"):
		sheet.set(field, cint(sheet.get(field)) + cint(tokens.get(field)))
	sheet.ai_cost = flt(sheet.ai_cost) + ai_cost(tokens)


def build_sheet(omr_doc, reading: dict, circles: dict | None):
	"""A new OMR Sheet with the merged reading, the matched student and the review notes."""
	values, answers, notes, flagged = merge_readings(reading, circles)
	subjects, classes = subject_index(get_subject_master()), get_class_master()

	def note(text):
		notes.append(text)

	student_class = resolve_class(values["class"], classes)
	if values["class"] and not student_class:
		note(_("Class {0} is not in the Class master").format(values["class"]))
	subject = resolve_printed_subject(values["subject"], subjects)
	if not subject:
		note(_("Subject is missing or was not recognised"))
	sheet = frappe.new_doc("OMR Sheet")
	sheet.update({
		"omr": omr_doc.name, "school": omr_doc.school, "round": omr_doc.round, "academic_year": omr_doc.academic_year,
		"sheet_no": values["sheet_no"], "subject": subject["name"] if subject else None,
		"school_code": values["school_code"], "class": student_class, "serial_no": values["serial_no"],
		"student_name": values["printed_name"], "corrected_name": values["corrected_name"],
		"parent_name": values["parent_name"], "gender": values["gender"], "mobile_no": values["mobile_no"],
		"percentage": cint(values["percentage"]), "grade": values["grade"], "stream": values["stream"],
		"layout": circles["layout"] if circles else None, "circles_checked": 1 if circles else 0,
	})
	for question, answer in answers.items():
		sheet.set(f"q{question}", "Multiple" if len(answer) > 1 else answer)
	sheet.set_roll_no()

	codes = school_codes(omr_doc.school) if omr_doc.school else set()
	if not sheet.roll_no:
		note(_("Roll number is incomplete"))
	elif codes and values["school_code"] not in codes:
		note(_("Sheet belongs to school code {0}, this OMR is for {1}").format(values["school_code"], omr_doc.school))
	if values["round"] and values["round"] != str(omr_doc.round):
		note(_("Sheet is for Round {0}, this OMR is for Round {1}").format(values["round"], omr_doc.round))
	if not (values["printed_name"] or values["corrected_name"]):
		note(_("Student name is missing"))
	duplicate = find_duplicate(sheet)
	if duplicate:
		note(_("The same sheet or the same student and subject is already saved as {0}").format(duplicate))

	if sheet.roll_no:
		sheet.registered_student = frappe.db.get_value("Registered Students", {
			"school": sheet.school, "roll_no": sheet.roll_no, "academic_year": sheet.academic_year,
		})
	sheet.review_notes = "\n".join(notes)
	sheet.flagged_questions = ",".join(str(question) for question in flagged)
	sheet.status = "Needs Review" if notes else "Read"
	return sheet


def merge_readings(reading: dict, circles: dict | None) -> tuple[dict, dict, list, list]:
	"""Combine the AI reading with the measured circles: (values, answers, notes, flagged questions).

	Circles win for everything that is darkened, because they are measured. The machine printed roll
	number wins over both, because ITO printed it and the student only copied it."""
	notes, flagged = [], []
	text = {key: str(value or "").strip() for key, value in reading.items() if not isinstance(value, list)}
	get = lambda key: text.get(key, "")
	code = lambda value: re.sub(r"[^A-Z0-9]", "", value.upper())
	digits = lambda value: re.sub(r"\D", "", value)
	circle = lambda key: (circles or {}).get(key) or ""

	values = {key: get(key) for key in ("printed_name", "corrected_name", "parent_name")}
	values["sheet_no"] = get("sheet_no").upper()
	values["round"] = digits(get("round"))[-1:]

	def settle(field, label, readings, length=0):
		"""First non-empty reading is saved; a different one adds a note."""
		found = [(source, value) for source, value in readings if value]
		values[field] = found[0][1] if found else ""
		different = [(source, value) for source, value in found[1:] if value != values[field]]
		if different:
			notes.append(_("{0}: {1}").format(label, ", ".join(f"{source} {value}" for source, value in [found[0], *different])))
		elif found and length and len(values[field]) != length:
			notes.append(_("{0} {1} does not have {2} characters").format(label, values[field], length))

	printed, dark, written = _("printed"), _("circles"), _("written")
	for field, label, clean, length in (
		("school_code", _("School code"), code, 0),
		("class", _("Class"), lambda value: digits(value).zfill(2) if digits(value) else "", 0),
		("serial_no", _("Serial number"), lambda value: digits(value).zfill(3) if digits(value) else "", 3),
	):
		settle(field, label, [
			(printed, clean(get(f"printed_{field}"))),
			(dark, complete(circle(field), clean(get(field)))),
			(written, clean(get(field))),
		], length)
	mobile = digits(get("mobile_no"))
	settle("mobile_no", _("Mobile number"), [(dark, complete(circle("mobile_no"), mobile)), (written, mobile)], 10)
	percentage = digits(get("percentage"))
	settle("percentage", _("Percentage"), [
		(dark, as_number(complete(circle("percentage"), percentage.zfill(3) if percentage else ""))),
		(written, as_number(percentage)),
	])
	if cint(values["percentage"]) > 100:
		notes.append(_("Percentage {0} is more than 100").format(values["percentage"]))
	settle("grade", _("Grade"), [(dark, circle("grade")), (written, get("grade").upper())])
	settle("subject", _("Subject"), [
		(dark, circle("subject")), (written, get("subject").upper()),
		(printed, values["sheet_no"].split("-")[0] if "-" in values["sheet_no"] else ""),
	])
	settle("gender", _("Gender"), [(dark, circle("gender")), (written, get("gender").title())])
	settle("stream", _("Stream"), [(dark, circle("stream")), (written, get("stream").title())])
	if values["gender"] not in ("", "Male", "Female"):
		values["gender"] = ""
	if values["stream"] not in ("", "Mathematics", "Biology"):
		values["stream"] = ""

	ai_answers = {}
	for item in reading.get("answers") or []:
		if isinstance(item, dict) and cint(item.get("q")) in omr_sheet_reader.ANSWERS:
			ai_answers[cint(item["q"])] = "".join(sorted(set(re.sub(r"[^A-D]", "", str(item.get("a") or "").upper()))))
	answers = {}
	shown = lambda answer: answer or _("blank")
	for question in omr_sheet_reader.ANSWERS:
		ai = ai_answers.get(question)
		answers[question] = circles["answers"][question] if circles else (ai or "")
		problem = None
		if len(answers[question]) > 1:
			problem = _("circles {0} are all darkened").format(" + ".join(answers[question]))
		elif circles and question in circles["unclear_answers"]:
			problem = _("a circle is partly filled or erased, saved as {0}").format(shown(answers[question]))
		elif circles and ai is not None and ai != answers[question]:
			problem = _("circles show {0}, AI read {1}").format(shown(answers[question]), shown(ai))
		if problem:
			flagged.append(question)
			notes.append(f"Q{question}: {problem}")

	if not circles:
		notes.insert(0, _("The black marks on the sides were not found, so the circles could not be checked. Compare all answers with the page."))
	elif len(ai_answers) < len(answers):
		notes.append(_("AI returned {0} of {1} answers; the measured circles were saved").format(len(ai_answers), len(answers)))
	labels = {
		"corrected_name": _("Name written by student"), "parent_name": _("Parent name"), "printed_name": _("Student name"),
		"sheet_no": _("Sheet number"), "mobile_no": _("Mobile number"), "school_code": _("School code"), "class": _("Class"),
		"serial_no": _("Serial number"), "percentage": _("Percentage"), "grade": _("Grade"), "subject": _("Subject"),
		"gender": _("Gender"), "stream": _("Stream"),
	}
	unsure = [name for name in reading.get("uncertain_fields") or [] if name in labels]
	unsure += [name for name in (circles or {}).get("unclear_fields", []) if name in labels and name not in unsure]
	if unsure:
		notes.append(_("Hard to read: {0}").format(", ".join(labels[name] for name in unsure)))
	return values, answers, notes, flagged


def complete(circles: str, written: str) -> str:
	"""Fill circles the student forgot ("?97") from the written boxes, if the rest agrees."""
	if "?" not in circles:
		return circles
	if len(circles) == len(written) and all(a in ("?", b) for a, b in zip(circles, written)):
		return written
	return ""


def as_number(value: str) -> str:
	return str(int(value)) if value.isdigit() else ""


def find_duplicate(sheet) -> str | None:
	same_exam = {"round": sheet.round, "academic_year": sheet.academic_year}
	if sheet.sheet_no:
		found = frappe.db.get_value("OMR Sheet", {**same_exam, "sheet_no": sheet.sheet_no})
		if found:
			return found
	if sheet.roll_no and sheet.subject:
		return frappe.db.get_value("OMR Sheet", {**same_exam, "roll_no": sheet.roll_no, "subject": sheet.subject})
	return None


def add_back_page(sheet, reading: dict, page_no: int) -> None:
	fields = ("residence_address", "city", "state", "pin_code", "home_mobile_no", "email")
	sheet.update({field: str(reading.get(field) or "").strip() for field in fields})
	sheet.back_page_no = page_no
	unsure = [sheet.meta.get_label(name) for name in reading.get("uncertain_fields") or [] if name in fields]
	if unsure:
		sheet.review_notes = "\n".join(filter(None, [sheet.review_notes, _("Hard to read: {0}").format(", ".join(unsure))]))
		sheet.status = "Needs Review"
	sheet.save()


def as_dict(response) -> dict:
	data = response.model_dump(by_alias=True) if hasattr(response, "model_dump") else response
	if not isinstance(data, dict) or not data.get("page_type"):
		frappe.throw(_("the AI returned an empty or malformed response"))
	return data


def get_agent_name() -> str:
	agent = frappe.db.get_single_value("ITO AI Settings", "omr_sheet_agent")
	if not agent or not frappe.db.exists("AI Agent", agent):
		frappe.throw(_("Set OMR Sheet Agent in ITO AI Settings before scanning."))
	return agent


# ---------------------------------------------------------------- files and pages

def get_scan_file(file_name: str):
	if not isinstance(file_name, str) or not file_name:
		frappe.throw(_("Upload an image or PDF first."))
	file_doc = frappe.get_doc("File", file_name)
	file_doc.check_permission("read")
	if not file_doc.is_private:
		frappe.throw(_("Upload the file as a private attachment."))
	return file_doc


def count_pages(file_doc, limit: int = MAX_PAGES) -> int:
	extension = Path(file_doc.file_name or "").suffix.lower()
	if extension in IMAGE_EXTENSIONS:
		return 1
	if extension != ".pdf":
		frappe.throw(_("Upload a PDF, JPG, PNG, or WebP file."))
	import fitz

	with fitz.open(file_doc.get_full_path()) as pdf:
		if not 0 < len(pdf) <= limit:
			frappe.throw(_("PDFs must contain between 1 and {0} pages.").format(limit))
		return len(pdf)


def copy_pages(file_doc, pages: list[int], target_doc, label: str):
	"""A private PDF with only these pages, attached to the document that was made from them."""
	import fitz

	with fitz.open(file_doc.get_full_path()) as source, fitz.open() as target:
		for page in pages:
			target.insert_pdf(source, from_page=page - 1, to_page=page - 1)
		content = target.tobytes(garbage=3, deflate=True)
	return frappe.get_doc({
		"doctype": "File", "file_name": f"{target_doc.name}-{label}-page-{pages[0]}.pdf", "is_private": 1, "content": content,
		"attached_to_doctype": target_doc.doctype, "attached_to_name": target_doc.name,
	}).insert(ignore_permissions=True)


def page_image(file_doc, page_no: int, side: int = IMAGE_SIDE) -> bytes:
	from PIL import Image, ImageOps

	path = file_doc.get_full_path()
	if Path(file_doc.file_name or "").suffix.lower() in IMAGE_EXTENSIONS:
		with Image.open(path) as source:
			image = ImageOps.exif_transpose(source).convert("RGB")
	else:
		import fitz

		with fitz.open(path) as pdf:
			page = pdf[page_no - 1]
			zoom = side / max(page.rect.width, page.rect.height)
			pixmap = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
			image = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
	image.thumbnail((side, side))
	buffer = io.BytesIO()
	image.save(buffer, format="JPEG", quality=88)
	return buffer.getvalue()


def is_landscape(image: bytes) -> bool:
	from PIL import Image

	with Image.open(io.BytesIO(image)) as source:
		return source.width > source.height


# ---------------------------------------------------------------- progress

def state_key(omr: str) -> str:
	return f"omr_scan::{omr}"


def load_state(omr: str) -> dict | None:
	return frappe.cache().get_value(state_key(omr))


def save_state(omr: str, state: dict) -> None:
	frappe.cache().set_value(state_key(omr), state, expires_in_sec=STATE_TTL)


def page_job_id(omr: str, page_no: int) -> str:
	return f"omr-scan::{omr}::{page_no}"


def is_running(omr: str) -> bool:
	"""True while a page job of this OMR is waiting or running. A worker restart can leave the saved
	state on "processing"; the queue itself tells whether anything is still going to happen."""
	from frappe.utils.background_jobs import is_job_enqueued

	state = load_state(omr) or {}
	if state.get("status") not in RUNNING:
		return False
	page = cint(state.get("page"))
	return any(is_job_enqueued(page_job_id(omr, number)) for number in (page, page + 1))
