import os
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from openpyxl import Workbook

from ito_customization.ito_customization import school_student_list as ssl
from ito_customization.ito_customization.doctype.result import result as result_import

MATHS = "International Maths Olympiad"
SCIENCE = "International Science Olympiad"
ENGLISH = "English International Olympiad"


class TestResultImport(IntegrationTestCase):
	def setUp(self):
		commit = patch.object(frappe.db, "commit")
		commit.start()
		self.addCleanup(commit.stop)
		self.addCleanup(frappe.db.rollback)
		self.year = ssl.resolve_academic_year(None)
		self.roll_no = f"RI{frappe.generate_hash(length=8)}".upper()
		self.school = frappe.get_all("Customer", limit=1, pluck="name")[0]
		self.class_name = frappe.get_all("Class", limit=1, pluck="name")[0]

	def read(self, *rows):
		"""The rows as the importer reads them from a real Excel file."""
		sheet_rows = [
			{
				"school_code": self.school,
				"student_name": "Asha",
				"roll_no": self.roll_no,
				"std_id": self.class_name,
				"academic_year": self.year,
				**row,
			}
			for row in rows
		]
		headers = list(dict.fromkeys(key for row in sheet_rows for key in row))
		workbook = Workbook()
		workbook.active.append(headers)
		for row in sheet_rows:
			workbook.active.append([row.get(header) for header in headers])
		path = os.path.join(frappe.get_site_path("private", "files"), f"{self.roll_no}.xlsx")
		workbook.save(path)
		try:
			return result_import.read_result_file(path)
		finally:
			os.remove(path)

	def upload(self, *rows):
		summary = result_import.import_results(self.read(*rows))
		self.assertEqual(summary["errors"], [])
		return self.result()

	def result(self):
		return frappe.get_doc("Result", {"roll_no": self.roll_no})

	def ticks(self):
		return {row.subject: row.qualified_round_two for row in self.result().round_1}

	def round_1(self, *qualified):
		return [
			{"subject_name": subject, "round_1_score": 40, "qualified_round_two": value}
			for subject, value in zip((MATHS, SCIENCE, ENGLISH), qualified)
		]

	def test_file_ticks_each_subject_and_round_2_stays_empty(self):
		doc = self.upload(*self.round_1(1, 0, None))
		self.assertEqual(self.ticks(), {MATHS: 1, SCIENCE: 0, ENGLISH: 0})
		self.assertFalse(doc.round_2)

	def test_later_file_corrects_a_tick_and_blank_keeps_it(self):
		self.upload(*self.round_1(1, 0, 1))
		self.upload(*self.round_1(0, 1, None))
		self.assertEqual(self.ticks(), {MATHS: 0, SCIENCE: 1, ENGLISH: 1})

	def test_round_2_row_comes_with_the_round_2_marks(self):
		self.upload(*self.round_1(1, 1))
		doc = self.upload({"subject_name": MATHS, "round_2_score": 48, "round_2_rank": 2})
		self.assertEqual([(r.subject_2, r.score_2, r.rank_2) for r in doc.round_2], [(MATHS, "48", "2")])
		self.assertEqual(float(doc.round_2[0].round_1_score), 40)
		self.assertEqual(self.ticks(), {MATHS: 1, SCIENCE: 1})

	def test_yes_and_no_are_understood_and_other_words_refused(self):
		self.upload(*self.round_1("Yes", "no", True))
		self.assertEqual(self.ticks(), {MATHS: 1, SCIENCE: 0, ENGLISH: 1})
		rows = self.read(*self.round_1("maybe"))
		self.assertIn("must be 1 or 0", result_import.import_results(rows)["errors"][0])
		self.assertEqual(self.ticks()[MATHS], 1)

	def test_check_before_import_counts_qualified_subjects(self):
		report = result_import.check_results(result_import.group_results(self.read(*self.round_1(1, 0, 1))))
		self.assertEqual((report["qualified"], report["errors"]), (2, []))
		report = result_import.check_results(result_import.group_results(self.read(*self.round_1("maybe"))))
		self.assertIn("must be 1 or 0", report["errors"][0])
