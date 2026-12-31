# Copyright (c) 2026, FinByz Tech Pvt Ltd and Contributors
# See license.txt

from unittest.mock import patch

import cv2
import frappe
import numpy as np
from frappe.tests import UnitTestCase

from ito_customization.ito_customization import book_form_reader, book_order_scan
from ito_customization.ito_customization import registration_approval as approval
from ito_customization.ito_customization import registration_form_reader as reader
from ito_customization.ito_customization import registration_scan as scan


def exam(subject, numbers, total="", **more):
	rows = [{"c": c, "teacher": "", "mobile": "", "n": n} for c, n in numbers.items()]
	return {"subject": subject, "rows": rows, "total": total, "selected_date": "", **more}


def boxes(subject, inked):
	return {(subject, name): "ink" if name in inked else "empty" for name in reader.subject_classes(subject)}


def students(rows):
	return {name: row["students"] for name, row in rows.items()}


class UnitTestRegistrationReader(UnitTestCase):
	def test_every_box_and_tick_is_found_when_the_lines_are_a_little_off(self):
		size = (round(reader.PAGE[1] * reader.SCALE), round(reader.PAGE[0] * reader.SCALE), 3)
		for page_type, tables in reader.student_boxes().items():
			for shift in ((0, 0), (2, -2)):
				with self.subTest(page_type=page_type, shift=shift):
					page = np.full(size, (235, 225, 215), np.uint8)
					at = lambda x, y: (round((x + shift[1]) * reader.SCALE), round((y + shift[0]) * reader.SCALE))
					want, ticked = set(), {}
					for number, (table, block) in enumerate(zip(tables, reader.BLOCKS[page_type], strict=True)):
						for index, (key, (x0, y0, x1, y1)) in enumerate(table.items()):
							cv2.rectangle(page, at(x0, y0), at(x1, y1), (60, 60, 60), 1)
							if index % 3 == 0:
								want.add(key)
								cv2.putText(page, "27", at(x0 + 10, y1 - 3), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (150, 60, 30), 2)
						dates = len(reader.PRINTED_DATES[block[0]])
						for position in range(dates):
							x, y = block[9] + position * reader.TICK_STEP, block[8]
							cv2.rectangle(page, at(x, y), at(x + reader.TICK_SIDE, y + reader.TICK_SIDE), (40, 40, 40), 1)
						ticked[block[0]] = [number % dates]
						x = block[9] + (number % dates) * reader.TICK_STEP
						cv2.line(page, at(x + 1, block[8] + 4), at(x + 7, block[8] + 7), (150, 60, 30), 3)
					states = reader._read_students(page, page_type)
					self.assertEqual({key for key, state in states.items() if state == "ink"}, want)
					self.assertEqual(reader._read_ticks(page, page_type), ticked)


class UnitTestRegistrationReading(UnitTestCase):
	def test_numbers_that_fit_boxes_and_total_need_no_check(self):
		rows, notes = scan.read_exam(exam("ISO", {"1": "07", "3": "12"}, "19"), boxes("ISO", ["1", "3"]))
		self.assertEqual((students(rows), notes), ({"1": 7, "3": 12}, []))

	def test_a_slipped_line_moves_with_its_teacher(self):
		read = exam("ISO", {"1": "7", "2": "12"}, "19")
		read["rows"][1]["teacher"] = "Asha"
		rows, notes = scan.read_exam(read, boxes("ISO", ["1", "3"]))
		self.assertEqual(students(rows), {"1": 7, "3": 12})
		self.assertEqual(rows["3"]["teacher"], "Asha")
		self.assertEqual(len(notes), 1)

	def test_doubtful_lines_are_noted(self):
		cases = (
			(exam("ISO", {"1": "7"}, "9"), ["1"]),                # total differs
			(exam("ISO", {"1": "?"}), ["1"]),                      # unreadable
			(exam("ISO", {"1": "7"}, "19"), ["1", "3"]),           # a line was missed
			(exam("ISO", {"1": "7", "2": "5"}, "12"), ["1"]),      # a number in an empty box
			(exam("ISO", {"1": "4000"}), ["1"]),
			(exam("GKIO", {"11": "5"}), []),                       # the form has no such line
		)
		for read, inked in cases:
			with self.subTest(read=read["rows"]):
				self.assertTrue(scan.read_exam(read, boxes(read["subject"], inked))[1])

	def test_an_unread_box_is_a_dash_when_the_total_is_complete(self):
		rows, notes = scan.read_exam(exam("ISO", {"1": "7"}, "7"), boxes("ISO", ["1", "3"]))
		self.assertEqual((students(rows), notes), ({"1": 7, "3": 0}, []))

	def test_two_readings_are_combined_only_when_one_choice_fits(self):
		first, second = exam("ISO", {"1": "7", "2": "12", "3": "30"}, "43"), exam("ISO", {"1": "1", "2": "12", "3": "36"}, "43")
		self.assertEqual(students(scan.read_exam(scan.combine(first, second), None)[0]), {"1": 1, "2": 12, "3": 30})
		self.assertIsNone(scan.combine({**first, "total": "99"}, second))
		self.assertIsNone(scan.combine({**first, "total": ""}, second))

	def test_slot_from_tick_then_written_date_then_last(self):
		self.assertEqual(scan.read_slot("ISO", [1], ""), ("B", []))
		self.assertEqual(scan.read_slot("ISO", [], "9th Oct 2026"), ("A", []))
		self.assertEqual(scan.read_slot("ISO", [], "02.12.2026"), ("B", []))
		self.assertEqual(scan.read_slot("CIO", [0], "")[0], "B")
		for ticks, written, slot in (([], "", "C"), ([0, 1], "", None), ([], "5 March", None), ([0], "2/12", "A")):
			with self.subTest(ticks=ticks, written=written):
				found, notes = scan.read_slot("ISO", ticks, written)
				self.assertEqual((found, len(notes)), (slot, 1))

	def test_a_page_gives_only_what_is_printed_on_it(self):
		reading = {"page_type": "form", "exams": [], "teachers": [], "school_name": "Wrong", "grand_total": "50", "uncertain_fields": ["school_name"]}
		merged = scan.merge_units([{"page": 1, "page_type": "reg_payment", "boxes": None, "ticks": {}, "dpi": 200, "reading": reading}])
		self.assertNotIn("school_name", merged["details"])
		self.assertEqual(merged["details"]["grand_total"], "50")
		self.assertEqual(sum("was not found in the scan" in note for note in merged["notes"]), 3)

	def test_an_exam_page_without_students_may_be_missing(self):
		page = {"page": 1, "page_type": "reg_exams_2", "boxes": boxes("IDO", ["1"]), "ticks": {"IDO": [2]}, "dpi": 200}
		pay = {"page": 2, "page_type": "reg_payment", "boxes": None, "ticks": {}, "dpi": 200}
		for total, missing in (("7", 1), ("9", 2)):  # the details page is always needed
			units = [{**page, "reading": {"exams": [exam("IDO", {"1": "7"}, "7")]}}, {**pay, "reading": {"grand_total": total}}]
			self.assertEqual(sum("was not found in the scan" in note for note in scan.merge_units(units)["notes"]), missing)

	def test_an_abacus_table_of_another_print_is_kept_with_a_note(self):
		reading = {"exams": [exam("AO", {"4": "6"}, "6")]}
		merged = scan.merge_units([{"page": 1, "page_type": "reg_exams_1", "boxes": boxes("ISO", []), "ticks": {"ISO": []}, "dpi": 200, "reading": reading}])
		self.assertEqual(students(merged["exams"]["AO"]["rows"]), {"4": 6})
		self.assertTrue([note for note in merged["notes"] if "not on the known print" in note])

	def test_a_second_level_form_is_known_by_its_title_or_file_name(self):
		page = lambda kind, page_type=None: {"page_type": page_type, "reading": {"page_type": kind}}
		self.assertTrue(scan.is_second_level([page("second_level")], "scan.pdf"))
		for name in ("XX0001 2ND LEVEL REGISTRATION FORM.pdf", "second_level.pdf", "Level-2.jpg"):
			self.assertTrue(scan.is_second_level([page("form")], name), name)
			self.assertFalse(scan.is_second_level([page("form", "reg_details")], name), name)
		for name in ("form.pdf", "Level 21.pdf", None):
			self.assertFalse(scan.is_second_level([page("form"), {"page_type": None, "reading": None}], name), name)

	def test_the_school_code_in_a_file_name(self):
		names = {"MH0001_ITO_OB.pdf": "MH0001", "mh0001.jpg": "MH0001", "IMG20261229.jpg": None, "form.pdf": None, "scan MH0001.pdf": None}
		self.assertEqual({name: scan.code_in_name(name) for name in names}, names)

	def test_an_open_order_without_a_round_counts_as_the_first_round(self):
		orders = [frappe._dict(name="X-2", round="Round 2"), frappe._dict(name="X-1", round=None)]
		with patch.object(book_order_scan.frappe, "get_all", return_value=orders):
			self.assertEqual(book_order_scan.open_order("X", "Round 1"), "X-1")
			self.assertEqual(book_order_scan.open_order("X", "Round 2"), "X-2")
			self.assertIsNone(book_order_scan.open_order("X", None, "X-1"))

	def test_book_pages_are_kept_for_the_order(self):
		page = {"page": 5, "page_type": "school_books_2", "dpi": 200, "boxes": {box: "empty" for box in book_form_reader.all_boxes() if box[:2] == ("IDO", "practice_workbook_110")}}
		page["boxes"][("IDO", "practice_workbook_110", "3")] = "ink"
		table = {"subject": "IDO", "book": "WB", "copies": [{"c": "3", "n": "04"}], "total_copies": "4", "total_amount": "440"}
		units = [{**page, "reading": {"page_type": "form", "tables": [table]}}]
		self.assertEqual(book_order_scan.load_units(book_order_scan.dump_units(units)), units)
		self.assertEqual(book_order_scan.order_lines(units), (4, "IDO Workbook, class 3: 4"))
		self.assertTrue(book_order_scan.has_order(units))
		empty = [{**page, "boxes": dict.fromkeys(page["boxes"], "empty"), "reading": {"page_type": "form", "tables": []}}]
		self.assertFalse(book_order_scan.has_order(empty))
		self.assertFalse(book_order_scan.has_order([{"page": 1, "page_type": "school_cover", "boxes": None, "dpi": 200, "reading": None}]))

	def test_a_table_is_read_again_only_when_it_does_not_add_up(self):
		page = {"boxes": boxes("ISO", ["1", "2"]), "ticks": {"ISO": [0]}, "totals": lambda _subjects: b"totals", "cut": lambda _subject: b"cut"}
		for first, reads in (("12", [b"totals"]), ("17", [b"totals", b"cut"])):
			seen = []

			def ask(_service, _usage, image, seen=seen):
				seen.append(image)
				return [exam("ISO", {}, "19")] if image == b"totals" else [exam("ISO", {"1": "7", "2": "12"})]

			with self.subTest(first=first), patch.object(scan, "ask", ask):
				reading = scan.check_reading(None, None, page, {"exams": [exam("ISO", {"1": "7", "2": first})]})
				self.assertEqual(seen, reads)
				self.assertEqual(students(scan.read_exam(reading["exams"][0], page["boxes"])[0]), {"1": 7, "2": 12})


class UnitTestRegistrationApproval(UnitTestCase):
	def make(self, **details):
		return frappe.get_doc({"doctype": scan.DOCTYPE, "form_school_name": "SUNRISE SCHOOL", "form_city": "Pune", "form_board": "CBSE", **details})

	def compare(self, doc, city="Nashik"):
		school = frappe._dict(name="XX0001", customer_name="Sunrise School", custom_board=None)
		with patch.object(approval, "school_address", return_value=frappe._dict(city=city)):
			approval.compare_details(doc, school)
		return {row.target: row.use_form for row in doc.changes}

	def test_only_empty_details_are_ticked(self):
		self.assertEqual(self.compare(self.make()), {"Customer.custom_board": 1, "Address.city": 0})

	def test_a_tick_stays_until_a_value_changes(self):
		doc = self.make()
		self.compare(doc)
		for row in doc.changes:
			row.use_form = int(not row.use_form)
		self.assertEqual(self.compare(doc), {"Customer.custom_board": 0, "Address.city": 1})
		self.assertEqual(self.compare(doc, city="Mumbai")["Address.city"], 0)

	def test_the_state_is_never_offered_as_a_change(self):
		self.assertFalse([target for target in approval.CHANGES if "state" in target])

	def test_states_are_known_by_name(self):
		self.assertEqual(approval.known_state("  maharashtra "), "Maharashtra")
		self.assertIsNone(approval.known_state("Atlantis"))

	def test_a_form_with_registrations_but_no_students_is_not_approved(self):
		doc = self.make(customer="XX0001", exam_schedule="X", written_registrations=41)
		with (
			patch.object(approval.frappe, "get_doc"), patch.object(approval, "wrong_program", return_value=None),
			patch.object(approval, "schedule_dates", return_value={}),
		):
			with self.assertRaisesRegex(frappe.ValidationError, "41 registrations"):
				approval.check_before_approval(doc, 0)
			doc.written_registrations = 0
			approval.check_before_approval(doc, 0)

	def problem(self, code, name="SUNRISE SCHOOL", state="Rajasthan", taken=False):
		schools = [frappe._dict(name="RJ0101", customer_name="Sunrise School"), frappe._dict(name="RJ0150", customer_name="Hill Top")]
		found = lambda _doctype, _filters, fields=None, pluck=None, limit=None: [row.name for row in schools] if pluck else schools
		with patch.object(approval.frappe, "get_all", side_effect=found), patch.object(approval.frappe.db, "exists", return_value=taken):
			return approval.new_school_problem(self.make(form_school_name=name, form_state=state), code)

	def test_a_school_is_created_on_the_scan_only_when_it_is_surely_new(self):
		for code, details in (("RJ0151", {"name": "LAKE VIEW"}), (None, {"name": "LAKE VIEW"}), ("RJ0240", {})):  # the last: a branch
			with self.subTest(code=code):
				self.assertIsNone(self.problem(code, **details))
		for code, details, why in (
			("RJ0102", {}, "RJ0101"), (None, {}, "RJ0101"),        # one digit off, or no code: likely the same school
			("RJ0999", {"name": "LAKE VIEW"}, "far above"), ("MH0151", {"name": "LAKE VIEW"}, "does not fit"),
			("RJ0151", {"name": "LAKE VIEW", "state": "Atlantis"}, "State"), ("RJ0151", {"name": ""}, "School Name"),
			("RJ0151", {"name": "LAKE VIEW", "taken": True}, "more than one"),
		):
			with self.subTest(code=code, why=why):
				self.assertIn(why, self.problem(code, **details))

	def test_a_problem_with_the_invoice_does_not_stop_the_approval(self):
		doc = self.make(customer="XX0001", written_registrations=7, classes=[{"subject": "X", "class": "1", "students": 5}])
		with (
			patch.object(approval.frappe.db, "savepoint"), patch.object(approval.frappe.db, "rollback") as rollback,
			patch.object(approval, "fee_settings", return_value=("C", "I", 1)), patch.object(approval, "billing_access"),
			patch.object(approval, "make_invoice", return_value="SINV-1") as make,
		):
			notes = approval.draft_invoice(doc)
			self.assertIn("SINV-1", notes[0])
			self.assertIn("7 registrations, 5", notes[1])
			make.side_effect = frappe.ValidationError("no fee")
			self.assertIn("no fee", approval.draft_invoice(doc)[0])
			rollback.assert_called_once()
			doc.classes[0].students = 0
			self.assertEqual(approval.draft_invoice(doc), [])

	def test_little_champ_and_wof_schools_are_refused(self):
		school = {"name": "XX0001", "custom_customer_category": "School Customer"}
		self.assertIsNone(approval.wrong_program(frappe._dict(school)))
		for flag in ("custom_is_little_champ", "custom_is_wof"):
			self.assertTrue(approval.wrong_program(frappe._dict(school, **{flag: 1})))
