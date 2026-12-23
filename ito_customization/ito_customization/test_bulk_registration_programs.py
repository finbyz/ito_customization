"""WOF and CHITRAKALA columns of the bulk import: reading the headers and checking a row. Nothing is saved."""

import frappe
from frappe.tests import UnitTestCase

from ito_customization.ito_customization import bulk_registration_import as importer


def context(is_lc=False):
	schedule = {
		"General Knowledge International Olympiad": {1: "2026-09-28", 2: "2026-11-18", 3: None},
		"WOF Global GK Olympiad": {1: "2026-11-02", 2: "2027-01-12", 3: None},
	}
	return frappe._dict(
		exam_detail="TEST-ED",
		is_lc=is_lc,
		subject_by_key={"GKIO": "General Knowledge International Olympiad"},
		subject_words={name: importer._name_words(name) for name in schedule},
		schedule=schedule,
		competitions=["Colouring Competition", "Handwriting Competition"],
	)


class TestBulkRegistrationPrograms(UnitTestCase):
	def check(self, is_lc=False, competition=None, **school):
		record = importer._empty_record(4)
		record["school"].update(school)
		record["competition"] = competition or {}
		clean, issues = frappe._dict(existing=None, school_code=school.get("school_code")), importer.Issues(record)
		importer._check_programs(record["school"], context(is_lc), clean, issues)
		importer._check_competitions(record, context(is_lc), clean, issues)
		return clean, issues

	def test_program_columns_are_found_anywhere(self):
		rows = [
			["REGISTRATION DATE", "SCHOOL CODE", "SLOT", None, "WOF", None, "PROGRAM", None, "CHITRAKALA"],
			[None, None, "SCIENCE", None, None, None, "Is Chitrakala", None, None],
			[None] * 9,
		]
		_at, columns = importer._header_layout(rows)
		self.assertEqual(columns[4], ("school", "is_wof"))
		self.assertIsNone(columns[5])  # the blank column after WOF is not WOF again
		self.assertEqual(columns[6], ("school", "is_chitrakala"))
		self.assertEqual(columns[8], ("school", "is_chitrakala"))

	def test_wof_exam_header_is_not_the_program_column(self):
		self.assertIsNone(importer._program_field("WOF GLOBAL GK OLYMPIAD"))
		self.assertIsNone(importer._program_field("WOF(80%)"))  # an amount in the register
		self.assertEqual(
			importer._column_spec("CHITRAKALA ENTRIES", "COLOURING COMPETITION", "GROUP A"),
			("competition", "COLOURING COMPETITION", "GROUP A"),
		)

	def test_one_marks_the_school(self):
		clean, issues = self.check(is_wof=1, is_chitrakala="0")
		self.assertEqual((clean.is_wof, clean.is_chitrakala, clean.program_marks), (True, False, ["is_wof"]))
		self.assertFalse(issues.errors)

	def test_yes_and_program_codes_mark_the_school(self):
		self.assertTrue(self.check(is_chitrakala="yes")[0].is_chitrakala)
		self.assertTrue(self.check(school_code="CKMP0001")[0].is_chitrakala)
		self.assertTrue(self.check(school_code="WFBR0001")[0].is_wof)
		self.assertFalse(self.check(school_code="KA0001")[0].is_chitrakala)

	def test_chitrakala_register_layout(self):
		rows = [
			["REG REC DATE", "REG  PAYMENT DATE", "AMOUNT", "SCHOOL CODE", "SCHOOL NAME", "ADDRESS", "ART TEACHER/CO-ORDINATOR NAME",
				"ADDRESS", "COLOURING COMPETITION", None, "HANDWRITING COMPETITION", None, "STUDENT COUNT", "CHITRAKALA"],
			[None] * 8 + ["GROUP A(PRIMARY)", "GROUP B (1-2)", "GROUP B (1-2) & GROUP C (3-5)", "GROUP D (6-8) & GROUP E (9-12)"],
		]
		first, columns = importer._register_layout(rows)
		self.assertEqual(first, 2)
		self.assertEqual(columns[1], ("payment", "date"))
		self.assertEqual(columns[5], ("school", "address"))
		self.assertIsNone(columns[7])  # the teacher's address
		self.assertEqual([importer._group_key(c[2]) for c in columns[8:12]], ["group_a", "group_b", "group_b", "group_d"])
		self.assertEqual(columns[12:], [("payment", "student_count"), ("school", "is_chitrakala")])

	def test_register_values_with_history(self):
		self.assertEqual(importer._register_value(("payment", "date"), "11.07.2026/20.07/13.08"), "11.07.2026")
		self.assertEqual(importer._register_value(("payment", "mode"), "NEFT/UPI"), "NEFT")
		self.assertEqual(importer._register_value(("payment", "mode"), "QKT(WITHIN SBI)"), "NEFT")

	def test_other_values_and_little_champ_are_errors(self):
		self.assertEqual(len(self.check(is_wof="x")[1].errors), 1)
		self.assertEqual(len(self.check(is_lc=True, is_wof=1)[1].errors), 1)

	def test_competition_counts_follow_the_entry_matrix_rules(self):
		clean, issues = self.check(
			is_chitrakala=1,
			competition={
				"COLOURING COMPETITION": {"GROUP A": 10},
				"HANDWRITING": {"GROUP A": 2, "GROUP B": 3, "GROUP C": 4, "GROUP E": 5},
			},
		)
		self.assertFalse(issues.errors)
		self.assertEqual(len(issues.warnings), 1)  # Group A of handwriting
		self.assertEqual(clean.competitions["Colouring Competition"]["group_a"], 10)
		self.assertEqual(
			clean.competitions["Handwriting Competition"],
			{"group_a": 0, "group_b": 7, "group_c": 0, "group_d": 5, "group_e": 0},
		)
		self.assertEqual(importer._competition_entries(clean), 22)

	def test_counts_without_the_mark_are_an_error(self):
		self.assertEqual(len(self.check(competition={"COLOURING": {"GROUP A": 10}})[1].errors), 1)

	def test_wof_subject_is_not_taken_for_the_ito_one(self):
		ctx = context()
		self.assertEqual(importer.subject_for("WOF GLOBAL GK OLYMPIAD", ctx), "WOF Global GK Olympiad")
		self.assertEqual(importer.subject_for("GK", ctx), "General Knowledge International Olympiad")
