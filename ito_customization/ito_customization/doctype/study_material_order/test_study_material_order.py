# Copyright (c) 2026, FinByz Tech Pvt Ltd and Contributors
# See license.txt

from unittest.mock import patch

import cv2
import frappe
import numpy as np
from frappe.tests import UnitTestCase

from ito_customization.ito_customization import book_form_reader as reader
from ito_customization.ito_customization import book_order_billing as billing
from ito_customization.ito_customization import book_order_scan as scan

WB, SG, PYP = "practice_workbook_110", "student_guide_220", "prev_year_paper_160"


def draw_page(page_type, numbers, shift=(0, 0), tables=None):
	"""A straightened page with only the ruled lines of its tables and the given numbers."""
	size = (round(reader.PAGE[1] * reader.SCALE), round(reader.PAGE[0] * reader.SCALE), 3)
	page = np.full(size, (250, 240, 215), np.uint8)
	at = lambda x, y: (round((x + shift[1]) * reader.SCALE), round((y + shift[0]) * reader.SCALE))
	for table in tables or reader.order_boxes()[page_type]:
		for key, (x0, y0, x1, y1) in table.items():
			cv2.rectangle(page, at(x0, y0), at(x1, y1), (60, 60, 60), 1)
			if numbers.get(key):
				cv2.putText(page, str(numbers[key]), at(x0 + 20, y1 - 2.5), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (150, 60, 30), 2)
	return page


def unit(tables, boxes=None, page_type="school_books_1", **details):
	return {"page": 1, "page_type": page_type, "boxes": boxes, "reading": {"page_type": "form", "tables": tables, "uncertain_fields": [], **details}}


def table(subject, book, copies, total=""):
	return {"subject": subject, "book": book, "copies": [{"c": c, "n": n} for c, n in copies.items()], "total_copies": total, "total_amount": ""}


def boxes(subject, book, inked, last=12):
	return {(subject, book, str(c)): "ink" if str(c) in inked else "empty" for c in range(1, last + 1)}


class UnitTestBookFormReader(UnitTestCase):
	def test_every_box_is_on_the_page_once(self):
		found = [key for tables in reader.order_boxes().values() for one in tables for key in one]
		self.assertEqual(len(found), len(set(found)))
		self.assertEqual(len(found), 96 + 112 + 30)

	def test_boxes_with_writing_are_found_when_the_lines_are_a_little_off(self):
		for page_type, tables in reader.order_boxes().items():
			keys = [key for one in tables for key in one]
			numbers = {key: 7 + i for i, key in enumerate(keys) if i % 3 == 0}
			for shift in ((0, 0), (3, -2), (-2.5, 2)):
				with self.subTest(page_type=page_type, shift=shift):
					states = reader._read_boxes(draw_page(page_type, numbers, shift), tables)
					self.assertEqual({key for key, state in states.items() if state == "ink"}, set(numbers))

	def test_the_earlier_print_is_told_by_its_lines(self):
		tables = reader.earlier_boxes()["school_books_1"]
		numbers = {("EIO", PYP, "4"): 7, ("AO", WB, "2"): 5, ("ISO", WB, "1"): 9}
		states = reader._find_boxes(draw_page("school_books_1", numbers, tables=tables), "school_books_1")[1]
		self.assertEqual({key for key, state in states.items() if state == "ink"}, set(numbers))
		states = reader._find_boxes(draw_page("school_books_1", {}), "school_books_1")[1]
		self.assertNotIn(("AO", WB, "2"), states)

	def test_totals_of_a_short_table_are_below_its_long_neighbour(self):
		tables = reader.order_boxes()["school_books_1"]
		self.assertEqual(reader._totals_area(tables[0], tables)[1::2], reader._totals_area(tables[1], tables)[1::2])

	def test_a_small_page_is_enlarged_and_a_sheet_is_split(self):
		from PIL import Image
		import io

		for size, pages in (((994, 717), 2), ((500, 717), 1)):
			images = scan.split_sheet(cv2.imencode(".jpg", np.full((size[1], size[0], 3), 255, np.uint8))[1].tobytes())
			self.assertEqual([max(Image.open(io.BytesIO(image)).size) for image in images], [scan.HALF_SIDE] * pages)

	def test_page_without_the_ruled_lines_is_not_checked(self):
		blank = np.full((round(reader.PAGE[1] * reader.SCALE), round(reader.PAGE[0] * reader.SCALE), 3), 255, np.uint8)
		self.assertIsNone(reader._read_boxes(blank, reader.order_boxes()["lc_order"]))

	def test_other_images_are_no_form(self):
		self.assertEqual(reader.find_pages(cv2.imencode(".jpg", np.full((1600, 1200, 3), 255, np.uint8))[1].tobytes()), [])
		self.assertEqual(reader.find_pages(b"not an image"), [])


class UnitTestBookOrderCheck(UnitTestCase):
	def test_agreeing_readings_need_no_check(self):
		books, notes = scan.read_tables(unit([table("ISO", "WB", {"3": "12", "7": "5"}, "17")], boxes("ISO", WB, {"3", "7"})))
		self.assertEqual((books, notes), ({("ISO", WB, "3"): 12, ("ISO", WB, "7"): 5}, []))

	def test_slipped_line_is_moved_to_the_boxes_with_ink_and_noted(self):
		books, notes = scan.read_tables(unit([table("ISO", "WB", {"1": "12", "2": "5"}, "17")], boxes("ISO", WB, {"3", "7"})))
		self.assertEqual(books, {("ISO", WB, "3"): 12, ("ISO", WB, "7"): 5})
		self.assertEqual(len(notes), 4)

	def test_number_in_an_empty_box_and_unread_box_are_noted(self):
		books, notes = scan.read_tables(unit([table("ISO", "WB", {"1": "12"}, "12")], boxes("ISO", WB, {"3", "7"})))
		self.assertEqual(books, {("ISO", WB, "1"): 12})
		self.assertEqual(len(notes), 3)

	def test_table_the_ai_left_out_is_noted(self):
		_books, notes = scan.read_tables(unit([], boxes("IMO", SG, {"4"}, 10)))
		self.assertEqual(len(notes), 1)
		self.assertIn("class 4", notes[0])

	def test_dash_unreadable_and_wrong_total(self):
		books, notes = scan.read_tables(unit([table("ISO", "PYP", {"1": "0", "2": "?", "3": "4"}, "9")], boxes("ISO", PYP, {"1", "2", "3"}, 10)))
		self.assertEqual(books, {("ISO", PYP, "3"): 4})
		self.assertEqual(len(notes), 2)

	def test_na_across_a_table_is_no_order(self):
		inked = boxes("ISO", SG, {"3", "4", "5"}, 10)
		self.assertEqual(scan.read_tables(unit([table("ISO", "SG", {}, "NA")], inked)), ({}, []))
		self.assertEqual(len(scan.read_tables(unit([table("ISO", "SG", {}, "")], inked))[1]), 1)
		self.assertEqual(scan.read_tables(unit([table("ISO", "SG", {"3": "4"}, "NA")], boxes("ISO", SG, {"3"}, 10)))[0], {("ISO", SG, "3"): 4})

	def test_the_amount_confirms_the_boxes_when_the_total_is_wrong(self):
		one = {**table("ISO", "WB", {"1": "80", "2": "07"}, "67"), "total_amount": "9,570"}
		self.assertEqual(scan.read_tables(unit([one], boxes("ISO", WB, {"1", "2"}))), ({("ISO", WB, "1"): 80, ("ISO", WB, "2"): 7}, []))
		self.assertEqual(len(scan.read_tables(unit([{**one, "total_amount": "9460"}], boxes("ISO", WB, {"1", "2"})))[1]), 1)
		# The numbers fit the total but not the amount, and a table without any total: both are for a person.
		for total, amount in (("87", "9460"), ("", "")):
			self.assertEqual(len(scan.read_tables(unit([{**one, "total_copies": total, "total_amount": amount}], boxes("ISO", WB, {"1", "2"})))[1]), 1)

	def test_only_doubtful_tables_are_read_again_and_the_better_reading_is_kept(self):
		first = {"page_type": "form", "tables": [table("ISO", "WB", {"1": "0", "2": "3"}), table("IMO", "WB", {"1": "5"}), table("EIO", "WB", {"1": "4"}), table("ISO", "SG", {}, "NA")]}
		again = {
			"totals": [table("ISO", "WB", {}, "9"), table("IMO", "WB", {}, "5"), table("EIO", "WB", {}, "8")],
			("ISO", WB): [table("", "", {"1": "06", "2": "3"})], ("EIO", WB): [table("", "", {"1": "3"})],
		}
		page = {"total_lines": set(), "cut": lambda *key: key, "totals": lambda keys: "totals" if set(keys) == {("ISO", WB), ("IMO", WB), ("EIO", WB)} else None, "boxes": {**boxes("ISO", WB, {"1", "2"}), **boxes("ISO", SG, {"4", "5"}, 10), **boxes("IMO", WB, {"1"}), **boxes("EIO", WB, {"1"})}}
		asked = []

		def read(_service, _usage, key):
			asked.append(key)
			return {"page_type": "form", "tables": again[key]}

		with patch.object(scan, "read_image", read):
			reading = scan.check_reading(None, None, page, first)
		self.assertEqual(asked, ["totals", ("ISO", WB), ("EIO", WB)])
		books, notes = scan.read_tables(unit(reading["tables"], page["boxes"]))
		self.assertEqual(books, {("ISO", WB, "1"): 6, ("ISO", WB, "2"): 3, ("IMO", WB, "1"): 5, ("EIO", WB, "1"): 4})
		self.assertEqual(len(notes), 1)

	def test_two_readings_are_combined_only_when_one_choice_fits_the_total(self):
		first = {**table("IDO", "WB", {"1": "3", "3": "5", "5": "8"}, "19"), "total_amount": "2090"}
		both = scan.combine(first, table("", "", {"1": "3", "3": "8", "5": "6"}), ("IDO", WB))
		books, notes = scan.read_tables(unit([both], boxes("IDO", WB, {"1", "3", "5"}, 10), "school_books_2"))
		self.assertEqual((list(books.values()), len(notes)), ([3, 8, 8], 1))
		# 5 and 8 or 8 and 5: both give the total, so neither is taken.
		self.assertIsNone(scan.combine({**first, "total_copies": "16", "total_amount": ""}, table("", "", {"1": "3", "3": "8", "5": "5"}), ("IDO", WB)))

	def test_box_left_out_by_the_ai_is_a_dash_when_the_total_fits(self):
		inked = boxes("ISO", WB, {"3", "12"})
		self.assertEqual(scan.read_tables(unit([table("ISO", "WB", {"3": "4"}, "4")], inked)), ({("ISO", WB, "3"): 4}, []))
		self.assertEqual(len(scan.read_tables(unit([table("ISO", "WB", {"3": "4"}, "6")], inked))[1]), 2)

	def test_table_with_dashes_for_its_totals_is_crossed_out(self):
		inked = {**boxes("ISO", WB, {"1"}), **boxes("ISO", SG, {"3", "4"}, 10), **boxes("ISO", PYP, {"5"}, 10)}
		page = {"boxes": inked, "total_lines": {("ISO", WB), ("ISO", SG)}, "totals": lambda _keys: "totals", "cut": lambda *_key: "cut"}
		replies = {"totals": [table("ISO", "WB", {}, "4")], "cut": []}
		with patch.object(scan, "read_image", lambda _service, _usage, image: {"page_type": "form", "tables": replies[image]}):
			reading = scan.check_reading(None, None, page, {"page_type": "form", "tables": [table("ISO", "WB", {"1": "4"})]})
		notes = scan.read_tables(unit(reading["tables"], inked))[1]
		self.assertEqual(len(notes), 1)
		self.assertIn("class 5", notes[0])

	def test_box_that_is_not_on_the_form_is_left_out(self):
		books, notes = scan.read_tables(unit([table("CIO", "SG", {"11": "4"}), table("ISO", "SG", {"11": "4"})], {}))
		self.assertEqual(books, {})
		self.assertEqual(len(notes), 2)

	def test_unknown_print_is_read_but_flagged(self):
		merged = scan.merge_units([unit([table("ISO", "WB", {"3": "12"})], None, None)])
		self.assertEqual(merged["books"], {("ISO", WB, "3"): 12})
		self.assertEqual(len(merged["notes"]), 1)

	def test_missing_page_of_the_form_is_noted(self):
		merged = scan.merge_units([unit([], {}, "school_books_1")])
		self.assertEqual(len(merged["notes"]), 2)

	def test_amounts_as_written(self):
		for text, number in (("₹ 1,23,450/-", 123450), ("4730.00", 4730), ("", None), ("nil", None), ("Rs. 500", 500)):
			self.assertEqual(scan.as_number(text), number, text)


class UnitTestBookOrderBilling(UnitTestCase):
	def order(self, **details):
		books = [{"subject": "S", "class_grade": "3", WB: 4, SG: 2}, {"subject": "S", "class_grade": "4", WB: 5}]
		return frappe.get_doc({"doctype": "Study Material Order", "customer": "XX0001", "round": "Round 1", "select_books": books, **details})

	def test_books_become_lines_and_a_book_without_price_is_named(self):
		rows = [
			frappe._dict({"parent": "S", "parentfield": WB, "class": "3", "item": "B1", "item_price": 110}),
			frappe._dict({"parent": "S", "parentfield": WB, "class": "4", "item": "B1", "item_price": 110}),
			frappe._dict({"parent": "S", "parentfield": SG, "class": "3", "item": "B2", "item_price": 0}),
		]
		with patch.object(billing.frappe, "get_all", return_value=rows):
			items, notes = billing.order_items(self.order())
		self.assertEqual(items, [{"item_code": "B1", "rate": 110, "qty": 9}])
		self.assertEqual(len(notes), 1)
		self.assertIn("S Student Guide, class 3", notes[0])

	def test_no_second_order_and_no_change_of_a_submitted_one(self):
		lines = ([{"item_code": "B1", "rate": 110, "qty": 9}], [])
		with (
			patch.object(billing, "order_items", return_value=lines), patch.object(billing, "book_company", return_value="C"),
			patch.object(billing, "save_sales_order") as save, patch.object(billing.frappe.db, "get_value") as value,
		):
			value.return_value = "SO-1"
			order = self.order()
			self.assertIn("SO-1", billing._draft_billing(order)[0])
			value.return_value = 1
			self.assertIn("already submitted", billing._draft_billing(self.order(sales_order="SO-2"))[0])
			save.assert_not_called()
			self.assertFalse(order.sales_order)

	def test_a_billing_problem_keeps_the_books(self):
		order = self.order(sales_order="SO-3")
		with (
			patch.object(billing, "_draft_billing", side_effect=frappe.ValidationError("no warehouse")), patch.object(billing.frappe, "log_error"),
			patch.object(billing.frappe.db, "savepoint"), patch.object(billing.frappe.db, "rollback") as rollback,
		):
			self.assertIn("no warehouse", billing.draft_billing(order)[0])
		rollback.assert_called_once_with(save_point="draft_billing")
		self.assertEqual((order.sales_order, len(order.select_books)), ("SO-3", 2))
