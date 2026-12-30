from unittest.mock import MagicMock, patch

from frappe.tests import UnitTestCase
from ito_customization.ito_customization.doctype.registered_students import student_import
from ito_customization.ito_customization.doctype.registered_students.student_subject_grid import place_rows


class UnitTestStudentImport(UnitTestCase):
	def test_extract_students_enqueues_user_scoped_background_job(self):
		cache = MagicMock()
		cache.get_value.return_value = None

		with (
			patch.object(student_import, "check_import_access"),
			patch.object(student_import, "get_private_file"),
			patch.object(student_import.frappe, "generate_hash", return_value="a" * 32),
			patch.object(student_import.frappe, "cache", return_value=cache),
			patch.object(student_import.frappe, "enqueue") as enqueue,
			patch.object(student_import.frappe, "session", student_import.frappe._dict(user="teacher@example.com")),
		):
			result = student_import.extract_students(
				"private-file", "Test School", "2026-2027"
			)

		self.assertEqual(result, {"job_id": "a" * 32})
		cache.set_value.assert_called_once_with(
			"registered_students_extraction::teacher@example.com::" + "a" * 32,
			{
				"status": "queued",
				"current_page": 0,
				"queue_job_id": "registered-student-extraction::" + "a" * 32,
			},
			expires_in_sec=student_import.EXTRACTION_RESULT_TTL,
		)
		enqueue.assert_called_once()
		self.assertEqual(enqueue.call_args.kwargs["queue"], "long")
		self.assertEqual(enqueue.call_args.kwargs["timeout"], 1800)

	def test_extraction_status_is_scoped_to_current_user(self):
		cache = MagicMock()
		cache.get_value.return_value = {"status": "processing"}

		with (
			patch.object(student_import.frappe, "cache", return_value=cache),
			patch.object(student_import.frappe, "session", student_import.frappe._dict(user="teacher@example.com")),
		):
			result = student_import.get_student_extraction_status("b" * 32)

		self.assertEqual(result, {"status": "processing"})
		cache.get_value.assert_called_once_with(
			"registered_students_extraction::teacher@example.com::" + "b" * 32
		)


SUBJECTS = [
	{"name": "International Science Olympiad (ISO)", "abbr": "ISO"},
	{"name": "International Maths Olympiad (IMO)", "abbr": "IMO"},
]


class UnitTestStudentExtractionLogic(UnitTestCase):
	def test_marked_subjects_accepts_current_and_legacy_agent_schema(self):
		lookup = student_import.subject_index(SUBJECTS)
		current = {"marked_subjects": ["ISO"]}
		legacy = {"subject_cells": [
			{"abbr": "IMO", "status": "marked"},
			{"abbr": "ISO", "status": "blank"},
		]}
		self.assertEqual(student_import.provisional_subjects(current, lookup), ["ISO"])
		self.assertEqual(student_import.provisional_subjects(legacy, lookup), ["IMO"])

	def test_a_code_of_two_subjects_goes_to_the_one_in_the_exam_schedule(self):
		new, old = {"name": "International Drawing Olympiad", "abbr": "IDO"}, {"name": "Drawing Olympiad (IDO)", "abbr": "Ido"}
		for scheduled, expected in (({new["name"]}, new), (set(), None), ({new["name"], old["name"]}, None)):
			with patch.object(student_import, "scheduled_subjects", return_value=scheduled):
				lookup = student_import.subject_index([*SUBJECTS, old, new])
			self.assertEqual(student_import.resolve_subject("IDO", lookup), expected)
			self.assertEqual(student_import.resolve_subject(old["name"], lookup), old)
			self.assertEqual(student_import.resolve_subject("ISO", lookup), SUBJECTS[0])

	def test_a_subject_that_is_not_matched_is_reported(self):
		data = {
			"subject_columns": ["ISO", "XYZ", "QQQ"],
			"students": [{"student_name": "A", "marked_subjects": ["ISO", "XYZ"]}, {"student_name": "B", "marked_subjects": ["XYZ"]}],
		}
		warnings = student_import.subject_warnings(data, SUBJECTS, 3)
		self.assertEqual(len(warnings), 2)
		self.assertIn("XYZ", warnings[0])
		self.assertIn("2 student", warnings[0])
		self.assertIn("QQQ", warnings[1])
		student_import.verify_subject_grid(data, b"", SUBJECTS)
		self.assertEqual([row["subjects"] for row in data["students"]], [["ISO"], []])
		for row in data["students"]:
			self.assertTrue([issue for issue in row["uncertain_fields"] if "XYZ" in issue])
		self.assertEqual(student_import.subject_warnings({"subject_columns": ["ISO"], "students": [{"marked_subjects": ["ISO"]}]}, SUBJECTS, 1), [])

	def test_the_ai_gets_only_subjects_with_a_code_of_their_own(self):
		old = {"name": "Science Olympiad (ISO)", "abbr": "ISO"}
		with patch.object(student_import, "scheduled_subjects", return_value={SUBJECTS[0]["name"]}):
			given = student_import.prompt_subjects([old, *SUBJECTS, {"name": "Principal", "abbr": ""}])
		self.assertEqual(given, SUBJECTS)

	def test_only_a_subject_seen_by_both_readings_is_kept(self):
		for measured, read, expected in (
			(["GKIO"], ["IMO", "GKIO"], (["GKIO"], ["IMO"])), (["ISO", "IMO"], ["ISO"], (["ISO"], ["IMO"])),
			(["ISO", "IMO"], ["IMO", "ISO"], (["ISO", "IMO"], [])), (["EIO"], ["IMO"], (["EIO"], ["EIO", "IMO"])),
			([], ["IMO"], (["IMO"], ["IMO"])), ([], [], ([], [])),
		):
			with self.subTest(measured=measured, read=read):
				self.assertEqual(student_import.agreed_subjects(measured, read), expected)

	def test_a_missed_tick_is_found_by_the_gap_between_the_rows(self):
		rows = [[{"ry": height}] for height in (100, 130, 190, 221)]
		self.assertEqual([bool(row) for row in place_rows(rows, 30, 5)], [True, True, False, True, True])
		self.assertIsNone(place_rows(rows, 30, 6))  # one more is missing somewhere
		self.assertIsNone(place_rows(rows, 30, 3))
		self.assertIsNone(place_rows([[{"ry": height}] for height in (100, 145)], 30, 3))

	def test_the_printed_code_of_abacus_is_found_on_every_site(self):
		abacus = {"name": "Abacus Olympiad", "abbr": "Abacus"}
		for others in ([abacus, {"name": "Astronomy Olympiad", "abbr": "AO"}], [{**abacus, "abbr": "AO"}]):
			lookup = student_import.subject_index(others)
			for code in ("AO", "ABACUS"):
				self.assertEqual(student_import.resolve_printed_subject(code, lookup)["name"], "Abacus Olympiad")

	def test_review_rows_flags_numeric_names_duplicates_and_reused_serials(self):
		rows = [
			{"student_name": "ANIKA\nCHAVHAN", "class": "1", "serial_no": "1", "subjects": ["ISO"]},
			{"student_name": "anika chavhan", "class": "1", "serial_no": "2", "subjects": ["ISO"]},
			{"student_name": "9558979262", "class": "1", "serial_no": "3", "subjects": ["ISO"]},
			{"student_name": "RAVI", "class": "1", "serial_no": "1", "subjects": ["ISO"]},
		]
		with patch.object(student_import.frappe, "db") as db:
			db.exists.return_value = False
			reviewed = student_import.review_rows(rows, "School", "AY", SUBJECTS, ["1"])
		self.assertEqual(reviewed[0]["student_name"], "ANIKA CHAVHAN")  # wrapped name is one record
		self.assertEqual(len(reviewed), 4)  # nothing is silently dropped
		self.assertIn("Possible duplicate of row 1", reviewed[1]["issues"])
		self.assertIn("looks like a number", reviewed[2]["issues"])
		self.assertIn("Serial 1 is used by another student", reviewed[3]["issues"])

	def test_invoke_page_retries_a_response_cut_off_before_all_rows(self):
		service = MagicMock()
		service.invoke.side_effect = [
			{"rows_counted": 3, "students": [{"student_name": "A"}]},
			{"rows_counted": 3, "students": [{"student_name": "A"}, {"student_name": "B"}, {"student_name": "C"}]},
		]
		warnings = []
		data = student_import.invoke_page(service, MagicMock(), 1, warnings)
		self.assertEqual(len(data["students"]), 3)
		self.assertEqual(warnings, [])

	def test_invoke_page_fails_loudly_instead_of_returning_an_empty_page(self):
		service = MagicMock()
		service.invoke.return_value = None
		with self.assertRaises(student_import.frappe.ValidationError):
			student_import.invoke_page(service, MagicMock(), 2, [])
		self.assertEqual(service.invoke.call_count, student_import.AGENT_ATTEMPTS)

	def test_invoke_page_warns_when_the_ai_count_still_disagrees(self):
		service = MagicMock()
		service.invoke.return_value = {"rows_counted": 5, "students": [{"student_name": "A"}]}
		warnings = []
		student_import.invoke_page(service, MagicMock(), 1, warnings)
		self.assertEqual(len(warnings), 1)
		self.assertIn("counted 5", warnings[0])

	def test_rotate_image_turns_a_sideways_page_upright(self):
		import io

		from PIL import Image

		buffer = io.BytesIO()
		Image.new("RGB", (40, 10), "white").save(buffer, format="PNG")
		rotated = student_import.rotate_image(buffer.getvalue(), 90, "PNG")
		with Image.open(io.BytesIO(rotated)) as image:
			self.assertEqual(image.size, (10, 40))

	def test_extraction_job_stores_result_for_the_uploaded_file(self):
		cache, stored = MagicMock(), {}
		cache.get_value.return_value = {"status": "queued"}
		cache.set_value.side_effect = lambda key, value, **kwargs: stored.update(value)
		file_doc = MagicMock(name="File", file_name="list.pdf", file_url="/private/files/list.pdf")
		file_doc.name = "abc123"
		file_doc.get_full_path.return_value = "/tmp/list.pdf"
		outcome = {"students": [{"student_name": "A", "class": "1", "serial_no": "1", "subjects": ["ISO"]}],
			"warnings": ["note"], "pages": [{"page": 1, "students": 1, "printed_totals": []}], "usage": {}}
		with (
			patch.object(student_import.frappe, "cache", return_value=cache),
			patch.object(student_import.frappe, "session", student_import.frappe._dict(user="teacher@example.com")),
			patch.object(student_import, "_", side_effect=lambda text: text),  # translation also uses the mocked cache
			patch.object(student_import, "ensure_db_connection"),
			patch.object(student_import, "check_import_access"),
			patch.object(student_import, "get_private_file", return_value=file_doc),
			patch.object(student_import, "run_extraction", return_value=outcome),
			patch.object(student_import, "get_subject_master", return_value=SUBJECTS),
			patch.object(student_import, "get_class_master", return_value=["1"]),
			patch.object(student_import.frappe, "db") as db,
		):
			db.exists.return_value = False
			student_import.run_extraction_job("c" * 32, "abc123", "School", "AY")
		self.assertEqual(stored["status"], "completed")
		self.assertEqual(stored["result"]["file_name"], "abc123")
		self.assertEqual(len(stored["result"]["rows"]), 1)
		self.assertEqual(stored["result"]["warnings"], ["note"])

	def test_detect_rotation_picks_the_tile_the_model_names(self):
		import io

		from PIL import Image

		buffer = io.BytesIO()
		Image.new("RGB", (300, 200), "white").save(buffer, format="JPEG")
		service = MagicMock()
		service.get_llm.return_value.invoke.return_value.content = "3"
		self.assertEqual(student_import.detect_rotation(service, MagicMock(), buffer.getvalue()), 180)
		service.get_llm.return_value.invoke.return_value.content = [{"type": "text", "text": "Tile 2"}]
		self.assertEqual(student_import.detect_rotation(service, MagicMock(), buffer.getvalue()), 90)

	def test_detect_rotation_never_blocks_extraction(self):
		service = MagicMock()
		service.get_llm.side_effect = RuntimeError("provider down")
		with patch.object(student_import.frappe, "log_error"):
			self.assertEqual(student_import.detect_rotation(service, MagicMock(), b"not an image"), 0)

	def test_invoke_page_stops_at_once_on_a_rejected_model_and_explains_why(self):
		class BadRequestError(Exception):
			pass

		service = MagicMock()
		service.invoke.side_effect = BadRequestError("LLM Provider NOT provided. You passed model=Qwen3-VL-Plus\nmore")
		with patch.object(student_import.frappe, "log_error"), patch.object(student_import.time, "sleep") as sleep:
			with self.assertRaises(student_import.frappe.ValidationError) as caught:
				student_import.invoke_page(service, MagicMock(), 1, [])
		self.assertEqual(service.invoke.call_count, 1)
		sleep.assert_not_called()
		self.assertIn("LLM Provider NOT provided", str(caught.exception))
		self.assertIn("LLM Provider", str(caught.exception))

	def test_provider_message_hides_keys(self):
		text = student_import.provider_message(Exception("Incorrect API key provided: sk-abc123def456ghi789"))
		self.assertNotIn("abc123", text)
