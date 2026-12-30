"""The background job of ITO Bulk Import: a job that stops midway, retry, counts and revert.

Everything runs in one transaction that is rolled back. The job's own commits are switched off, and a
stopped job is a BaseException, which the job cannot catch, the same as a killed worker."""

import json
from contextlib import contextmanager
from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase
from rq.timeouts import JobTimeoutException

from ito_customization.ito_customization import bulk_registration_import as importer
from ito_customization.ito_customization.doctype.ito_bulk_import import ito_bulk_import as form

LOG = importer.LOG
CODES = [f"ZZ90{n}" for n in range(1, 6)]


class Killed(BaseException):
	pass


class TestBulkRegistrationJob(UnitTestCase):
	def setUp(self):
		frappe.db.savepoint("job_test")
		self.addCleanup(frappe.db.rollback, save_point="job_test")
		self.imported = []  # school codes in the order the job saved them
		self.die_at = self.fail_at = self.error_at = None
		self.queued = []
		self.name = self.make_import()

		real_rollback = frappe.db.rollback

		def rollback(*, save_point=None, chain=False):
			if save_point:  # a full rollback would undo the test's own import too
				real_rollback(save_point=save_point)

		for target, attribute, new in (
			(frappe.db, "commit", lambda **kw: None),
			(frappe.db, "rollback", rollback),
			(frappe, "enqueue", lambda method, **kw: self.queued.append((method.rsplit(".", 1)[-1], kw))),
			(importer, "_notify", lambda *a: None),
			(importer, "build_context", lambda e: frappe._dict(codes_seen=set(), is_lc=False)),
			(importer, "_add_billing_context", lambda ctx: None),
			(importer, "read_records", lambda url: [self.record(i) for i in range(1, 6)]),
			(importer, "check_record", self.check),
			(importer, "_import_school", self.import_school),
			(importer, "_log_row", self.log_row),
			(importer.time, "sleep", lambda s: None),
		):
			p = patch.object(target, attribute, new)
			p.start()
			self.addCleanup(p.stop)

	# ---------------------------------------------------------------- helpers

	def make_import(self):
		doc = frappe.new_doc("ITO Bulk Import")
		doc.update({"name": "TEST-IBI-JOB", "status": "Validated", "import_file": "/private/files/none.xlsx"})
		doc.db_insert()
		for i, code in enumerate(CODES, 1):
			importer._add_child(doc.name, "rows", LOG, {"row_no": i, "school_code": code, "status": "Valid"})
		return doc.name

	def record(self, i):
		record = importer._empty_record(i)
		record["school"].update({"school_code": CODES[i - 1], "school_name": f"Test School {i}"})
		return record

	def check(self, record, ctx):
		code = record["school"]["school_code"]
		errors = [{"text": "State is missing"}] if record["row_no"] == self.error_at else []
		existing = code if record["row_no"] == 2 else None
		return frappe._dict(row_no=record["row_no"], school_code=code, errors=errors, existing=existing)

	def log_row(self, record, clean, ctx, status, *args, failure=None, **kw):
		return {
			"row_no": clean.row_no,
			"status": status,
			"message": "State is missing" if clean.errors else "Plan",
			"details": json.dumps({"failure": failure}),
		}

	def import_school(self, import_name, record, clean, ctx, fixes):
		"""Stands in for the real save: a ToDo is the record made for the school."""
		if clean.row_no == self.die_at:
			raise Killed
		todo = frappe.get_doc({"doctype": "ToDo", "description": clean.school_code}).insert()
		if clean.row_no == self.fail_at:
			frappe.throw("Phone Number is not valid")
		self.imported.append(clean.school_code)
		undo = {"created": [{"doctype": "ToDo", "name": todo.name}], "updated": []}
		return {"status": "Imported", "message": "Created. Plan", "undo_data": json.dumps(undo)}

	def rows(self, *fields):
		return frappe.get_all(LOG, {"parent": self.name}, list(fields), order_by="idx", as_list=True)

	def made(self, code=None):
		return frappe.db.count("ToDo", {"description": code or ("in", CODES)})

	def value(self, field):
		return frappe.db.get_value("ITO Bulk Import", self.name, field)

	def run_until_killed(self, at):
		self.die_at = at
		with self.assertRaises(Killed):
			importer.run_import(self.name)
		# What the database does to the school that was being saved when the worker died
		frappe.db.rollback(save_point=importer.ROW_SAVEPOINT)
		self.die_at = None

	@contextmanager
	def dead_job(self):
		"""The queue says the job failed."""
		job = frappe._dict(get_status=lambda refresh: "failed", kwargs={"method": f"x.{self.value('job_method') or 'run_import'}"})
		with patch.object(form, "get_job", lambda job_id: job):
			yield

	# ---------------------------------------------------------------- tests

	def test_each_school_is_saved_when_it_is_done(self):
		self.run_until_killed(4)
		self.assertEqual(
			tuple((status, result or None) for status, result in self.rows("status", "result")),
			(("Imported", "Created"), ("Imported", "Updated"), ("Imported", "Created"), ("Valid", None), ("Valid", None)),
		)
		self.assertTrue(all(undo for (undo,) in self.rows("undo_data")[:3]))
		counts = importer.get_counts(self.name)
		self.assertEqual((counts.done, counts.total, counts.left, counts.percent), (3, 5, 2, 60))
		self.assertEqual((counts.created, counts.updated), (2, 1))

	def test_a_stopped_job_says_how_far_it_came_and_retry_does_the_rest(self):
		self.run_until_killed(4)
		self.assertEqual(self.value("status"), "In Progress")
		with self.dead_job():
			self.assertTrue(form.get_progress(self.name)["stopped"])
			self.assertTrue(form.run_action(self.name, "mark_dead_job"))
			self.assertEqual(self.value("status"), "Stopped")
			self.assertIn("3 of 5 schools are done", self.value("summary"))
			self.assertIn("2 are left", self.value("summary"))
			self.assertEqual(form.run_action(self.name, "retry_job"), "run_import")
		self.assertEqual(self.queued[-1][0], "run_import")

		importer.run_import(self.name)
		self.assertEqual(self.imported, CODES)  # each school once, in order
		self.assertEqual([self.made(code) for code in CODES], [1] * 5)
		self.assertEqual(self.value("status"), "Completed")
		self.assertIn("5 of 5 schools imported (4 created, 1 updated)", self.value("summary"))
		self.assertEqual(form.get_progress(self.name)["percent"], 100)

	def test_retry_does_not_try_failed_and_skipped_rows_again(self):
		self.fail_at, self.error_at = 1, 3
		self.run_until_killed(4)
		self.fail_at = None
		importer.run_import(self.name)
		self.assertEqual(self.imported, [CODES[1], CODES[3], CODES[4]])
		counts = importer.get_counts(self.name)
		self.assertEqual((counts.created, counts.updated, counts.skipped, counts.failed), (2, 1, 1, 1))
		self.assertEqual(self.value("status"), "Partially Completed")

	def test_bad_rows_show_their_reason_and_leave_nothing_behind(self):
		self.fail_at, self.error_at = 1, 3
		importer.run_import(self.name)
		messages = [m for (m,) in self.rows("message")]
		self.assertIn("Phone Number is not valid", messages[0])
		self.assertIn("State is missing", messages[2])
		self.assertEqual(self.made(CODES[0]), 0)
		self.assertEqual(self.made(), 3)
		self.assertIn("3 of 5 schools imported", self.value("summary"))

	def test_a_new_run_tries_the_failed_rows_again(self):
		self.fail_at = 1
		importer.run_import(self.name)
		self.fail_at = None
		form.run_action(self.name, "start_import")
		importer.run_import(self.name)
		self.assertEqual(self.imported, CODES[1:] + CODES[:1])
		self.assertEqual(self.value("status"), "Completed")

	def test_an_error_in_the_check_fails_only_that_row(self):
		def check(record, ctx):
			if record["row_no"] == 2:
				raise KeyError("odd cell")
			return self.check(record, ctx)

		with patch.object(importer, "check_record", check):
			importer.run_import(self.name)
		self.assertEqual(len(self.imported), 4)
		self.assertIn("odd cell", self.rows("message")[1][0])

	def test_a_locked_record_is_tried_again(self):
		calls = []

		def busy(*args):
			calls.append(1)
			if len(calls) == 1:
				raise frappe.QueryDeadlockError("Deadlock")
			return self.import_school(*args)

		with patch.object(importer, "_import_school", busy):
			importer.run_import(self.name)
		self.assertEqual(self.imported, CODES)
		self.assertEqual(self.value("status"), "Completed")

	def test_a_row_done_by_another_job_is_left_alone(self):
		row = frappe.get_all(LOG, {"parent": self.name, "row_no": 1}, ["name", "status", "result"])[0]
		frappe.db.set_value(LOG, row.name, {"status": "Imported", "result": "Created"})
		ctx = frappe._dict(codes_seen=set(), is_lc=False)
		importer._import_row(self.name, self.record(1), row, ctx, None)  # row still says Valid
		self.assertEqual(self.imported, [])

	def test_a_long_import_goes_on_in_a_new_job(self):
		with patch.object(importer, "PART_SECONDS", -1):
			importer.run_import(self.name)
		self.assertEqual(self.value("status"), "Queued")
		method, args = self.queued[-1]
		self.assertEqual((method, args["part"]), ("run_import", 2))
		self.assertEqual(args["job_id"], f"ito_bulk_import::{self.name}::2")
		self.assertEqual(self.value("job_id"), args["job_id"])
		importer.run_import(self.name, part=2)
		self.assertEqual(self.imported, CODES)

	def test_a_full_queue_does_not_stop_a_long_import(self):
		def full(*args, **kw):
			raise frappe.QueueOverloaded("Too many queued background jobs")

		with patch.object(importer, "PART_SECONDS", -1), patch.object(frappe, "enqueue", full):
			importer.run_import(self.name)
		self.assertEqual(self.value("status"), "Completed")

	def test_a_full_queue_is_waited_for_and_fails_no_school(self):
		calls = []

		def busy(*args):
			calls.append(1)
			if len(calls) in (2, 3, 4, 5, 6):
				raise frappe.QueueOverloaded("Too many queued background jobs")
			return self.import_school(*args)

		with patch.object(importer, "_import_school", busy):
			importer.run_import(self.name)
		self.assertEqual(self.imported, CODES)
		self.assertEqual(self.value("status"), "Completed")

	def test_a_queue_that_stays_full_stops_the_import_with_the_reason(self):
		def full(import_name, record, clean, ctx, fixes):
			if clean.row_no > 2:
				raise frappe.QueueOverloaded("Too many queued background jobs")
			return self.import_school(import_name, record, clean, ctx, fixes)

		with patch.object(importer, "_import_school", full), self.assertRaises(frappe.QueueOverloaded):
			importer.run_import(self.name)
		self.assertEqual(self.value("status"), "Stopped")
		self.assertIn("2 of 5 schools are done", self.value("summary"))
		self.assertIn("Too many queued background jobs", self.value("summary"))
		self.assertEqual(importer.get_counts(self.name).failed, 0)

	def import_with_contacts(self, import_name, record, clean, ctx, fixes):
		"""A school that saves its contact twice, which queues a job of Productivity Next each time."""

		def update_contacts():
			pass

		update_contacts.__module__, update_contacts.__qualname__ = importer.CONTACT_JOB.rsplit(".", 1)
		for _i in range(2):
			frappe.enqueue(update_contacts, contacts=f"Contact {clean.row_no}", phone_nos=[], links=[], queue="long")
		frappe.enqueue("some.other.job", queue="short")
		return self.import_school(import_name, record, clean, ctx, fixes)

	def test_contact_jobs_are_queued_together(self):
		enqueue = frappe.enqueue
		with (
			patch.object(importer, "_import_school", self.import_with_contacts),
			patch.object(importer, "CONTACTS_PER_JOB", 2),
		):
			importer.run_import(self.name)
		self.assertIs(frappe.enqueue, enqueue)
		together = [kw["contacts"] for method, kw in self.queued if method == "update_call_logs"]
		self.assertEqual(together, [["Contact 1", "Contact 2"], ["Contact 3", "Contact 4"], ["Contact 5"]])
		self.assertEqual([m for m, _kw in self.queued].count("job"), 5)  # other jobs are left alone
		self.assertNotIn("update_contacts", [m for m, _kw in self.queued])

	def test_contacts_are_not_lost_when_the_queue_is_full(self):
		def full(method, **kw):
			raise frappe.QueueOverloaded("Too many queued background jobs")

		done = []
		with patch.object(frappe, "enqueue", full), patch.object(importer, "update_call_logs", done.extend):
			with importer._ContactJobs() as contacts:
				frappe.enqueue(importer.CONTACT_JOB, contacts="Contact 1")
				contacts.queue()
				self.assertEqual(done, [])
		self.assertEqual(done, ["Contact 1"])

	def test_contacts_are_queued_when_the_import_stops(self):
		def stop(import_name, record, clean, ctx, fixes):
			if clean.row_no == 3:
				raise JobTimeoutException("late")
			return self.import_with_contacts(import_name, record, clean, ctx, fixes)

		with patch.object(importer, "_import_school", stop), self.assertRaises(JobTimeoutException):
			importer.run_import(self.name)
		self.assertEqual(self.queued[-1][1]["contacts"], ["Contact 1", "Contact 2"])

	def test_the_time_limit_stops_the_job_and_not_the_school(self):
		def late(import_name, record, clean, ctx, fixes):
			if clean.row_no == 3:
				raise JobTimeoutException("Task exceeded maximum timeout value (3600 seconds)")
			return self.import_school(import_name, record, clean, ctx, fixes)

		with patch.object(importer, "_import_school", late), self.assertRaises(JobTimeoutException):
			importer.run_import(self.name)
		self.assertEqual(self.value("status"), "Stopped")
		self.assertIn("2 of 5 schools are done", self.value("summary"))
		self.assertEqual(self.rows("status")[2][0], "Valid")

	def test_a_side_record_does_not_swallow_the_time_limit(self):
		def late():
			raise JobTimeoutException("late")

		with self.assertRaises(JobTimeoutException):
			importer._save_part(frappe._dict(row_no=1, part_notes=[]), "Teachers", late)

	def test_revert_after_a_stop(self):
		self.run_until_killed(4)
		self.assertEqual(self.made(), 3)
		with self.dead_job():
			form.run_action(self.name, "mark_dead_job")
		form.run_action(self.name, "start_revert")
		self.assertEqual(self.queued[-1][0], "run_revert")

		def revert(undo):
			for entry in undo["created"]:
				frappe.delete_doc(entry["doctype"], entry["name"])
			return []

		with patch.object(importer, "revert_row", revert):
			importer.run_revert(self.name)
		self.assertEqual(self.made(), 0)
		self.assertEqual(self.value("status"), "Reverted")
		self.assertIn("3 schools reverted", self.value("summary"))

	def test_a_stopped_revert_goes_on_with_the_rest(self):
		importer.run_import(self.name)
		calls = []

		def revert(undo):
			calls.append(undo["created"][0]["name"])
			if len(calls) == 3:
				raise Killed
			return []

		with patch.object(importer, "revert_row", revert):
			with self.assertRaises(Killed):
				importer.run_revert(self.name)
			frappe.db.rollback(save_point=importer.ROW_SAVEPOINT)
			self.assertEqual(importer.get_counts(self.name, "run_revert").percent, 40)
			importer.run_revert(self.name)
		self.assertEqual(len(calls), 6)  # the one that was stopped is done again, the first two are not
		self.assertEqual(self.value("status"), "Reverted")

	def test_an_old_finished_import_shows_as_done(self):
		for row_no, status in ((1, "Error"), (2, "Failed"), (3, "Imported"), (4, "Imported"), (5, "Imported")):
			frappe.db.set_value(LOG, {"parent": self.name, "row_no": row_no}, "status", status)
		counts = importer.get_counts(self.name, finished=True)
		self.assertEqual((counts.percent, counts.skipped, counts.failed, counts.imported), (100, 1, 1, 3))
