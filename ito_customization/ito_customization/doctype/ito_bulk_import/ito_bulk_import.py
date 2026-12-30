# Copyright (c) 2026, FinByz Tech Pvt Ltd and contributors
# For license information, please see license.txt

import json

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint
from frappe.utils.background_jobs import get_job

from ito_customization.ito_customization import bulk_registration_import as importer

RUNNING = ("Queued", "In Progress")
# Queue states of a job that died. Retry Job is offered for these, whatever status the import shows.
DEAD_JOB_STATES = ("failed", "stopped", "canceled")
JOB_METHODS = ("run_import", "run_revert")
FILTERS = ("All", "Ready", "Warnings", "Errors", "Failed", "New", "Updates", "Imported", "Reverted")
PAGE_LENGTH = 50
# Form buttons run through run_action, so the browser never sends the rows back.
ACTIONS = (
	"validate_file",
	"save_corrections",
	"apply_all_fixes",
	"create_subject",
	"add_subject_to_schedule",
	"start_import",
	"start_revert",
	"retry_job",
	"can_retry_job",
	"mark_dead_job",
)
# These do not need the rows, so the import is opened without them.
LIGHT_ACTIONS = ("start_import", "start_revert", "retry_job", "can_retry_job", "mark_dead_job")


class ITOBulkImport(Document):
	def onload(self):
		# A big sheet gives thousands of rows with long details (41 MB for 3,714 rows), more than a
		# request may carry. The form gets only the counts and loads the rows a page at a time.
		self.set_onload("row_stats", _row_stats(self.rows))
		self.set("rows", [])

	def validate(self):
		if self.flags.from_import_job or self.is_new():
			return
		# The form never holds the rows (see onload), so the saved ones are kept as they are.
		before = self.get_doc_before_save()
		saved_rows = [r.as_dict() for r in before.rows] if before else []
		if self.has_value_changed("import_file") or self.has_value_changed("exam_detail"):
			if self.status in RUNNING:
				frappe.throw(_("The import is running. Wait for it to finish before changing the file."))
			if any(r.status == "Imported" for r in saved_rows):
				frappe.throw(
					_("Schools were already imported from this file. Start a new import for another file.")
				)
			self.status = "Draft"
			self.summary = None
			self.file_notes = None
			self.set("rows", [])
		else:
			self.set("rows", saved_rows)

	def _not_running(self):
		self.check_permission("write")
		if self.status in RUNNING:
			frappe.throw(_("The import is already running."))

	def _recheck(self):
		importer.validate_import(self)
		self.flags.from_import_job = True
		self.save()

	@frappe.whitelist()
	def validate_file(self):
		self._not_running()
		self._recheck()

	@frappe.whitelist()
	def save_corrections(self, row_no, corrections):
		"""Store the values corrected for one sheet row, then check the file again."""
		self._not_running()
		if isinstance(corrections, str):
			corrections = json.loads(corrections or "{}")
		row = next((r for r in self.rows if cint(r.row_no) == cint(row_no)), None)
		if not row:
			frappe.throw(_("Row {0} is not in this import.").format(row_no))
		if row.status == "Imported":
			frappe.throw(_("Row {0} is already imported.").format(row_no))
		current = json.loads(row.corrections or "{}")
		current.update(corrections or {})
		row.corrections = json.dumps(current)
		self._recheck()

	@frappe.whitelist()
	def apply_all_fixes(self):
		"""Apply every suggested fix of the rows not imported yet, then check the file again."""
		self._not_running()
		applied = 0
		for row in self.rows:
			if row.status == "Imported":
				continue
			issues = json.loads(row.details or "{}").get("issues", [])
			fixes = {i["path"]: i["fix"] for i in issues if i.get("fix") and i.get("path")}
			if fixes:
				current = json.loads(row.corrections or "{}")
				current.update(fixes)
				row.corrections = json.dumps(current)
				applied += len(fixes)
		if not applied:
			frappe.throw(_("There are no suggested fixes to apply."))
		self._recheck()
		return applied

	@frappe.whitelist()
	def create_subject(self, subject_name, abbr, add_to_schedule=1):
		self._not_running()
		importer.create_subject(subject_name, abbr, self.exam_detail if cint(add_to_schedule) else None)
		self._recheck()

	@frappe.whitelist()
	def add_subject_to_schedule(self, subject):
		self._not_running()
		importer.add_to_schedule(self.exam_detail, subject)
		self._recheck()

	@frappe.whitelist()
	def start_import(self):
		self._not_running()
		if self.status == "Draft":
			frappe.throw(_("Validate the file first."))
		importer.clear_results(self.name)
		self.enqueue_job("run_import")

	@frappe.whitelist()
	def start_revert(self):
		self._not_running()
		if not frappe.db.exists(
			"ITO Bulk Import Log", {"parent": self.name, "status": "Imported", "undo_data": ("is", "set")}
		):
			frappe.throw(_("There is nothing to revert."))
		self.enqueue_job("run_revert")

	@frappe.whitelist()
	def can_retry_job(self):
		"""True when the background job of this import died: its queue record says failed, stopped or
		canceled. The import's own status is not used, a killed job leaves it on In Progress."""
		self.check_permission("write")
		return bool(self._retry_method())

	@frappe.whitelist()
	def mark_dead_job(self):
		"""An import whose job died stays on Queued or In Progress and keeps saying it is running.
		Say what happened instead: Stopped for an import, Partially Reverted for a revert, with how many
		schools are done and left. Retry Job goes on from either status. Returns True when the status
		was changed."""
		self.check_permission("write")
		if self.status not in RUNNING:
			return False
		method = self._retry_method()
		if not method:
			return False
		self.db_set(importer.stopped_values(self.name, method))
		return True

	@frappe.whitelist()
	def retry_job(self):
		"""Go on with the job of this import after it stopped: rows that already have a result are not
		done again. Whatever the import's status is, only the job's state in the queue decides: a job
		that is queued or running is not started twice."""
		self.check_permission("write")
		method = self._retry_method()
		if not method:
			frappe.throw(_("There is no failed background job to retry for this import."))
		self.enqueue_job(method)
		return method

	def _job_id(self):
		"""The last job of this import. The first part of a run has the plain id, see enqueue_job."""
		return self.get("job_id") or f"ito_bulk_import::{self.name}"

	def _retry_method(self):
		"""The job method (run_import or run_revert) to run again, or None when the last job did not
		fail. When the queue has no record (the system cleans failed jobs after a few days), the
		import's own status and rows tell which job it was."""
		job = get_job(self._job_id())
		if not job:
			return self._lost_job_method()
		state = str(getattr(job.get_status(refresh=False), "value", job.get_status(refresh=False)))
		if state not in DEAD_JOB_STATES:
			return None
		# frappe.enqueue runs every job through execute_job, the real method is in its kwargs
		method = str((job.kwargs or {}).get("method") or job.func_name or "").rsplit(".", 1)[-1]
		return method if method in JOB_METHODS else None

	def _lost_job_method(self):
		"""The job to run again when the queue has no record of it. A running job always has a record,
		so an import still on Queued or In Progress without one is dead, once it is not brand new.
		For an import that ran before the method was kept: if any row is Reverted the job was a revert,
		otherwise it was an import."""
		if self.status == "Partially Reverted":
			return "run_revert"
		if self.status in ("Failed", "Stopped"):
			return "run_import"
		if self.status not in RUNNING:
			return None
		if (frappe.utils.now_datetime() - frappe.utils.get_datetime(self.modified)).total_seconds() < 120:
			return None  # just queued, the job may not be in the queue yet
		if self.get("job_method") in JOB_METHODS:
			return self.job_method
		reverting = frappe.db.exists("ITO Bulk Import Log", {"parent": self.name, "status": "Reverted"})
		return "run_revert" if reverting else "run_import"

	def enqueue_job(self, method, part=1, **kwargs):
		"""Queue the job, or the next part of a running one. A running job cannot queue its own id
		again, so each part has its own."""
		job_id = f"ito_bulk_import::{self.name}" + (f"::{part}" if part > 1 else "")
		frappe.enqueue(
			f"ito_customization.ito_customization.bulk_registration_import.{method}",
			queue="long",
			timeout=importer.JOB_TIMEOUT,
			import_name=self.name,
			part=part,
			job_id=job_id,
			deduplicate=True,
			enqueue_after_commit=True,
			**kwargs,
		)
		self.db_set(
			{
				"status": "Queued",
				"summary": _("Waiting in the background queue."),
				"job_id": job_id,
				"job_method": method,
			}
		)


def _details(row) -> dict:
	try:
		return json.loads(row.details or "{}")
	except ValueError:
		return {}


def _matches(name: str, status: str, details: dict) -> bool:
	preview = details.get("preview")
	if name == "Ready":
		return status == "Valid"
	if name == "Warnings":
		return any(i.get("level") == "warning" for i in details.get("issues") or [])
	if name == "Errors":
		return status in ("Error", "Failed")
	if name == "New":
		return bool(preview and preview.get("is_new"))
	if name == "Updates":
		return bool(preview) and not preview.get("is_new")
	if name in ("Failed", "Imported", "Reverted"):
		return status == name
	return True


def _row_stats(rows) -> dict:
	counts = dict.fromkeys(FILTERS, 0)
	fixes = 0
	for row in rows:
		details = _details(row)
		for name in FILTERS:
			if _matches(name, row.status, details):
				counts[name] += 1
		if row.status != "Imported":
			fixes += sum(1 for i in details.get("issues") or [] if i.get("fix"))
	return {"counts": counts, "fixes": fixes}


@frappe.whitelist()
def get_rows(name: str, filter: str = "All", start: int = 0, page_length: int = PAGE_LENGTH) -> dict:
	"""One page of the school rows of an import, for the form."""
	doc = frappe.get_doc("ITO Bulk Import", name)
	doc.check_permission("read")
	if filter not in FILTERS:
		filter = "All"
	start = max(cint(start), 0)
	page_length = min(max(cint(page_length), 1), 200)

	matched = []
	for row in doc.rows:
		details = _details(row)
		if _matches(filter, row.status, details):
			matched.append((row, details))

	return {
		"total": len(matched),
		"rows": [
			{
				"row_no": row.row_no,
				"school_code": row.school_code,
				"school_name": row.school_name,
				"status": row.status,
				"customer": row.customer,
				"exams_summary": row.exams_summary,
				"books_selection": row.books_selection,
				"message": row.message,
				"corrections": bool(row.corrections and row.corrections != "{}"),
				"d": details,
			}
			for row, details in matched[start : start + page_length]
		],
	}


@frappe.whitelist()
def get_progress(name: str) -> dict:
	"""How far the job of this import is, for the form. Reads no row details, so it can be asked often."""
	doc = frappe.get_lazy_doc("ITO Bulk Import", name)
	doc.check_permission("read")
	method = doc.job_method or ("run_revert" if doc.status in ("Reverted", "Partially Reverted") else "run_import")
	finished = doc.status in ("Completed", "Partially Completed", "Failed") and method == "run_import"
	running = doc.status in RUNNING
	return {
		"status": doc.status,
		"method": method,
		"running": running,
		"stopped": running and bool(doc._retry_method()),
		**importer.get_counts(name, method, finished),
	}


@frappe.whitelist(methods=["POST"])
def run_action(name: str, action: str, args=None):
	"""Run a form button by the record name, so the browser does not send the rows."""
	if action not in ACTIONS:
		frappe.throw(_("Unknown action {0}.").format(action))
	doc = (frappe.get_lazy_doc if action in LIGHT_ACTIONS else frappe.get_doc)("ITO Bulk Import", name)
	args = frappe.parse_json(args) or {}
	result = getattr(doc, action)(**args)
	return result if isinstance(result, int | str) else None
