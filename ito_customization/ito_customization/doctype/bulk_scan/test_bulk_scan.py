# Copyright (c) 2026, FinByz Tech Pvt Ltd and Contributors
# See license.txt

import json
from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from ito_customization.ito_customization import bulk_scan
from ito_customization.ito_customization.school_lookup import name_likeness


def pages(*scans):
	"""Rows as saved while scanning: one entry per scan with its page types; "det:CODE" has a school code."""
	names = {"cov": "school_cover", "det": "school_details", "b1": "school_books_1", "b2": "school_books_2", "lc": "lc_order", "pay": "lc_payment"}
	rows = []
	for page_no, scan in enumerate(scans, 1):
		for kind in scan.split("+"):
			kind, _colon, code = kind.partition(":")
			rows.append(frappe._dict(
				page_no=page_no, status="Not Read" if kind == "fail" else "Read", page_type=names.get(kind, ""),
				reading=None if kind == "fail" else json.dumps({"page_type": names.get(kind), "reading": {"school_code": code}}),
			))
	return rows


def grouped(*scans):
	return [sorted({row.page_no for row in form}) for form in bulk_scan.group_pages(pages(*scans))]


def registrations(*scans):
	"""([[page numbers of a form]], doubts) of a pile of registration forms."""
	names = {"det": "reg_details", "e1": "reg_exams_1", "e2": "reg_exams_2", "pay": "reg_payment", "b1": "school_books_1", "b2": "school_books_2", "bd": "school_details"}
	rows = [
		frappe._dict(page_no=page_no, status="Not Read" if kind == "fail" else "Read", page_type=names.get(kind, "unknown"), reading=None)
		for page_no, scan in enumerate(scans, 1) for kind in scan.split("+")
	]
	forms, doubts = bulk_scan.group_registrations(rows)
	return [sorted({row.page_no for row in form}) for form in forms], doubts


class UnitTestBulkRegistration(UnitTestCase):
	def test_a_details_page_starts_the_form_of_the_next_school(self):
		self.assertEqual(registrations("det", "e1", "e2", "pay", "det", "e2", "pay", "det", "pay"), ([[1, 2, 3, 4], [5, 6, 7], [8, 9]], [[], [], []]))
		self.assertEqual(registrations("pay+det", "e1+e2", "pay+det", "e1+e2")[0], [[1, 2], [3, 4]])
		self.assertEqual(registrations("det", "pay", "e1", "e2", "det", "pay", "e1", "e2")[0], [[1, 2, 3, 4], [5, 6, 7, 8]])

	def test_a_pile_with_the_details_page_last(self):
		self.assertEqual(registrations("e1+e2", "pay+det", "e1+e2", "pay+det"), ([[1, 2], [3, 4]], [[], []]))
		self.assertEqual(registrations("pay", "e2", "det", "pay", "e2", "e1", "det")[0], [[1, 2, 3], [4, 5, 6, 7]])

	def test_pages_without_their_details_page_do_not_go_to_the_school_before(self):
		self.assertEqual(registrations("det", "e1", "e2", "pay", "e1", "e2", "pay", "det", "e2", "pay")[0], [[1, 2, 3, 4], [5, 6, 7], [8, 9, 10]])
		self.assertEqual(registrations("det", "e2", "pay", "e1", "pay", "det", "e2", "pay")[0], [[1, 2, 3], [4, 5], [6, 7, 8]])
		self.assertEqual(registrations("pay+det", "e1+e2", "e1+e2", "pay+det", "e1+e2")[0], [[1, 2], [3], [4, 5]])

	def test_covers_and_unread_pages(self):
		self.assertEqual(registrations("other", "det", "e2", "other", "det", "pay")[0], [[1, 2, 3, 4], [5, 6]])
		forms, doubts = registrations("det", "e2", "fail", "det", "pay", "det", "pay", "det")
		self.assertEqual((forms, [len(texts) for texts in doubts]), ([[1, 2, 3], [4, 5], [6, 7], [8]], [1, 1, 0, 0]))

	def test_book_pages_stay_with_the_school_of_their_registration(self):
		self.assertEqual(registrations("det", "e2", "pay", "other", "b2", "det", "e1", "pay", "b1", "b2")[0], [[1, 2, 3, 4, 5], [6, 7, 8, 9, 10]])
		self.assertEqual(registrations("b1", "b2", "det", "pay", "b2", "det", "pay")[0], [[1, 2, 3, 4], [5, 6, 7]])
		self.assertEqual(registrations("det", "pay", "b1", "b2", "bd", "other", "det", "pay")[0], [[1, 2, 3, 4, 5, 6], [7, 8]])

	def test_the_school_details_of_a_book_order_are_not_a_registration_page(self):
		reading = json.dumps({"reading": {"school_name": "TEST SCHOOL", "address": "LAKE ROAD"}})
		self.assertIsNone(bulk_scan.registration_kind(frappe._dict(page_no=1, page_type="school_details", reading=reading)))
		self.assertEqual(registrations("e1+e2", "pay+det", "b1+b2", "e1+e2", "pay+det", "b2")[0], [[1, 2, 3], [4, 5, 6]])

	def test_books_of_a_school_that_did_not_register_are_a_form_of_their_own(self):
		self.assertEqual(registrations("det", "pay", "b1", "b2", "b1", "b2", "det", "pay")[0], [[1, 2, 3, 4], [5, 6], [7, 8]])

	def test_a_pile_in_no_known_order_is_marked(self):
		forms, doubts = registrations("pay", "det", "e1", "pay", "det", "e1")
		self.assertEqual((forms, [len(texts) for texts in doubts]), ([[1, 2, 3], [4, 5, 6]], [1, 1]))

	def test_the_kind_of_a_page_of_an_unknown_print(self):
		for reading, kind in (
			({"school_name": "TEST SCHOOL", "address": "LAKE ROAD"}, "reg_details"), ({"school_name": "STAMP", "grand_total": "4"}, "reg_payment"),
			({"exams": [{"subject": "IMO", "rows": [{"c": "1", "n": "4"}]}]}, "reg_exams_1"), ({"page_type": "other", "school_name": "X", "address": "Y"}, None), ({}, None),
		):
			row = frappe._dict(page_no=1, page_type="unknown", reading=json.dumps({"reading": reading}))
			self.assertEqual(bulk_scan.registration_kind(row), kind)

	def test_stored_ticks_and_boxes_come_back(self):
		unit = {"page_type": "reg_exams_2", "reading": {}, "dpi": 200, "boxes": {("IDO", "3"): "ink"}, "ticks": {"IDO": [2], "ICO": []}, "circles": None}
		self.assertEqual(bulk_scan.unpack(frappe._dict(page_no=4, reading=bulk_scan.pack(unit))), {**unit, "page": 4})

	def test_a_page_of_another_form_is_kept_as_skipped(self):
		doc, saved = frappe._dict(name="none", scan_type="Book Order"), []
		with patch.object(bulk_scan.frappe, "get_doc", lambda values: saved.append(values) or frappe._dict(insert=lambda **_options: None)):
			bulk_scan.add_rows(doc, 5, [{"page_type": "registration", "skipped": "Registration form"}], {})
		self.assertEqual([(row["page_no"], row["status"], row["message"], row["reading"]) for row in saved], [(5, "Skipped", "Registration form", None)])


class UnitTestBulkScan(UnitTestCase):
	def test_forms_are_split_in_every_scan_order(self):
		self.assertEqual(grouped("cov+det:A", "b1+b2", "cov+det:B", "b1+b2"), [[1, 2], [3, 4]])
		self.assertEqual(grouped("b1+b2", "cov+det:A", "b1+b2", "cov+det:B"), [[1, 2], [3, 4]])
		self.assertEqual(grouped("cov", "b1", "b2", "det:A", "cov", "b1", "b2", "det:B"), [[1, 2, 3, 4], [5, 6, 7, 8]])
		self.assertEqual(grouped("lc:A", "pay", "lc:B", "pay"), [[1, 2], [3, 4]])

	def test_little_champ_and_school_forms_do_not_mix(self):
		self.assertEqual(grouped("det:A", "b1+b2", "lc:B", "pay", "det:C", "b1+b2"), [[1, 2], [3, 4], [5, 6]])

	def test_missing_page_does_not_join_two_schools_with_details_first(self):
		self.assertEqual(grouped("det:A", "det:B", "b1+b2"), [[1], [2, 3]])

	def test_possible_shift_is_marked_on_the_forms_before_an_incomplete_one(self):
		# The details page of the first school is missing: every school now has the books of the one before.
		forms = bulk_scan.group_pages(pages("b1+b2", "det:B", "b1+b2", "det:C", "b1+b2"))
		self.assertEqual(bulk_scan.find_doubts(forms), [[bulk_scan.shift_text()], [bulk_scan.shift_text()], []])

	def test_complete_pile_has_no_doubts(self):
		forms = bulk_scan.group_pages(pages("det:A", "b1+b2", "det:B", "b1+b2"))
		self.assertEqual(bulk_scan.find_doubts(forms), [[], []])

	def test_form_in_another_page_order_and_unread_page_are_marked(self):
		forms = bulk_scan.group_pages(pages("det:A", "b1+b2", "det:B", "b1+b2", "b1+b2", "det:C"))
		self.assertEqual([len(texts) for texts in bulk_scan.find_doubts(forms)], [0, 0, 1])
		forms = bulk_scan.group_pages(pages("det:A", "b1+b2", "det:B", "fail", "det:C", "b1+b2"))
		self.assertTrue(all("4" in texts[0] for texts in bulk_scan.find_doubts(forms)))

	def test_unknown_page_is_marked_but_a_blank_page_is_not(self):
		rows = pages("det:A", "b1+b2")
		for page_type, texts in (("form", 1), ("other", 0)):
			extra = frappe._dict(page_no=3, status="Read", page_type="unknown", reading=json.dumps({"reading": {"page_type": page_type}}))
			self.assertEqual(len(bulk_scan.find_doubts(bulk_scan.group_pages([*rows, extra]))[0]), texts)

	def test_stored_reading_is_the_same_after_reading_it_back(self):
		unit = {
			"page_type": "school_books_1", "reading": {"page_type": "form"}, "dpi": 62, "boxes": {("ISO", "student_guide_220", "3"): "ink"},
			"circles": {"turn": 0, "answers": {1: "A", 44: "BD"}},
		}
		back = bulk_scan.unpack(frappe._dict(page_no=7, reading=bulk_scan.pack(unit)))
		self.assertEqual(back, {**unit, "page": 7})

	def test_school_names(self):
		self.assertGreater(name_likeness("Jubilee English Medium Sch.", "JUBILEE ENGLISH MEDIUM SCHOOL"), 0.7)
		self.assertLess(name_likeness("St Joseph Academy", "JUBILEE ENGLISH MEDIUM SCHOOL"), bulk_scan.OTHER_SCHOOL)
