import base64
import io
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, nowdate

from ito_customization.ito_customization.doc_events.hall_ticket_slot import get_exam_slot_summary
from ito_customization.ito_customization import registration_payment, round_two, round_two_student
from ito_customization.ito_customization import school_student_list as ssl
from ito_customization.ito_customization.doc_events import delivery_note

MATHS = "International Maths Olympiad"
SCIENCE = "International Science Olympiad"
ENGLISH = "English International Olympiad"
HINDI = "National Hindi Olympiad"
LC_MATHS = "Little Champ Maths Olympiad"
LC_ENGLISH = "Little Champ English Olympiad"
CONTACT = {"name": "Asha Rao", "mobile": "+91 9876543210", "email": "asha@example.com"}


class TestRoundTwo(IntegrationTestCase):
	def setUp(self):
		# Integration Request commits as it goes; without this the test records would stay on the site.
		commit = patch.object(frappe.db, "commit")
		commit.start()
		self.addCleanup(commit.stop)
		frappe.set_user("Administrator")
		self.suffix = frappe.generate_hash(length=6)
		self.year = ssl.resolve_academic_year(None)
		self.fee_item = self.make_fee_item()
		self.set_settings()
		self.school, self.user = self.make_school("A")
		# Qualified in Maths and Science, and in Hindi, which is not a Round 2 subject.
		self.asha = self.make_result("Asha", "5", {MATHS: 1, SCIENCE: 1, ENGLISH: 0, HINDI: 1})
		self.ravi = self.make_result("Ravi", "6", {MATHS: 1})
		self.make_result("Failed", "6", {MATHS: 0})
		frappe.set_user(self.user)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.clear_document_cache(round_two.SETTINGS, round_two.SETTINGS)

	# ---- records -----------------------------------------------------------------------------------

	def make_fee_item(self, label="Fee", rate=200):
		item = frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": f"R2 {label} {self.suffix}",
				"item_name": f"R2 {label} {self.suffix}",
				"item_group": frappe.db.get_value("Item", {"custom_form_name": "ITO Registration"}, "item_group"),
				"stock_uom": "Nos",
				# CustomItem.validate skips ERPNext's own, which would add this row.
				"uoms": [{"uom": "Nos", "conversion_factor": 1}],
				"is_stock_item": 0,
				"custom_company": frappe.db.get_value(
					"Item", {"custom_form_name": "ITO Registration"}, "custom_company"
				),
				"gst_hsn_code": frappe.db.get_value("Item", {"custom_form_name": "ITO Registration"}, "gst_hsn_code"),
			}
		)
		item.insert(ignore_permissions=True)
		frappe.get_doc(
			{
				"doctype": "Item Price",
				"item_code": item.name,
				"price_list": "Standard Selling",
				"price_list_rate": rate,
			}
		).insert(ignore_permissions=True)
		return item.name

	def set_settings(self, **values):
		doc = frappe.get_doc(round_two.SETTINGS)
		doc.update(
			{
				"enabled": 1,
				"academic_year": self.year,
				"fee_item": self.fee_item,
				"free_subject_every": 0,
				"registration_opens_on": None,
				"application_deadline": add_days(nowdate(), 5),
				"review_window_deadline": add_days(nowdate(), 10),
				"apply_book_rule": 0,
				"workbook_offer": "Same Book as Round 1",
				"guide_offer": "Same Book as Round 1",
				"paper_offer": "Do Not Offer",
				"books": [],
				"lc_enabled": 0,
				"lc_fee_item": None,
				"lc_registration_opens_on": None,
				"lc_application_deadline": None,
				"lc_review_window_deadline": None,
				"lc_text_book_offer": "Do Not Offer",
				"lc_work_book_offer": "Do Not Offer",
				"lc_subjects": [],
				"subjects": [
					{"subject": MATHS, "exam_date": "2027-02-10"},
					{"subject": SCIENCE, "exam_date": "2027-02-11"},
					{"subject": ENGLISH, "exam_date": "2027-02-12"},
				],
				**values,
			}
		)
		doc.save(ignore_permissions=True)

	def make_school(self, label):
		school = frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": f"Round Two School {label} {self.suffix}",
				"custom_ito_school_code": f"R2{label}{self.suffix}".upper(),
				"custom_current_academic_year": self.year,
				"default_currency": "INR",
			}
		)
		school.flags.ignore_mandatory = True
		school.insert(ignore_permissions=True)
		user = frappe.get_doc(
			{
				"doctype": "User",
				"email": f"r2-{label}-{self.suffix}@example.com".lower(),
				"first_name": "R2",
				"send_welcome_email": 0,
				"user_type": "Website User",
			}
		).insert(ignore_permissions=True)
		school.append("portal_users", {"user": user.name})
		school.flags.ignore_mandatory = True
		school.save(ignore_permissions=True)
		return school.name, user.name

	def make_result(self, name, class_name, subjects, school=None, year=None):
		self.serial = getattr(self, "serial", 0) + 1
		doc = frappe.new_doc("Result")
		doc.update(
			{
				"school": school or self.school,
				"student_name": name,
				"roll_no": f"{self.suffix}{self.serial:03}".upper(),
				"class": class_name,
			}
		)
		for subject, qualified in subjects.items():
			doc.append(
				"round_1",
				{
					"subject": subject,
					"academic_year": year or self.year,
					"score": 30,
					"qualified_round_two": qualified,
				},
			)
		return doc.insert(ignore_permissions=True)

	def pay_offline(self, amount, reference="UTR1"):
		return round_two.submit_registration(
			{
				"mode": "neft",
				"payment_details": {
					"bank_name": "SBI",
					"utr_no": f"{reference}{self.suffix}",
					"date": nowdate(),
					"amount": amount,
				},
			}
		)

	def registration(self):
		return frappe.get_doc(round_two.REGISTRATION, {"customer": self.school})

	def save_all(self):
		return round_two.save_selection({self.asha.name: ["IMO", "ISO"], self.ravi.name: ["IMO"]}, CONTACT)

	# ---- who can register --------------------------------------------------------------------------

	def test_only_qualified_round_2_subjects_ticked_by_default(self):
		self.make_result("Last Year", "6", {MATHS: 1}, year=self.previous_year())
		state = round_two.get_state()
		self.assertEqual(state["window"]["state"], "open")
		self.assertEqual([s["student_name"] for s in state["students"]], ["Asha", "Ravi"])
		self.assertCountEqual(state["students"][0]["selected"], ["IMO", "ISO"])
		self.assertFalse(state["saved"])

	def test_only_the_tick_on_the_round_1_row_qualifies(self):
		frappe.set_user("Administrator")
		doc = self.make_result("No Ticks", "6", {MATHS: 0, SCIENCE: 0})
		doc.append("round_2", {"subject_2": MATHS, "academic_year_2": self.year, "score_2": "40"})
		doc.save(ignore_permissions=True)
		frappe.set_user(self.user)
		self.assertNotIn(doc.name, [s["result"] for s in round_two.get_state()["students"]])

	def test_results_with_the_other_subject_name_count(self):
		short_name = "Maths Olympiad (IMO)"
		if not frappe.db.exists("School Subject", short_name):
			frappe.get_doc({"doctype": "School Subject", "__newname": short_name}).insert(ignore_permissions=True)
		other_name = self.make_result("Zara", "9", {"Maths Olympiad (IMO)": 1})
		students = {s["result"]: s["selected"] for s in round_two.get_state()["students"]}
		self.assertEqual(students[other_name.name], ["IMO"])

	def previous_year(self):
		name = "R2T 2019-20"
		if not frappe.db.exists("School Academic Year", name):
			frappe.get_doc({"doctype": "School Academic Year", "year_name": name}).insert(ignore_permissions=True)
		return name

	def test_not_qualified_and_other_schools_are_refused(self):
		with self.assertRaisesRegex(frappe.ValidationError, "did not qualify"):
			round_two.save_selection({self.ravi.name: ["ISO"]}, CONTACT)
		frappe.set_user("Administrator")
		other, _user = self.make_school("B")
		foreign = self.make_result("Foreign", "5", {MATHS: 1}, school=other)
		frappe.set_user(self.user)
		with self.assertRaisesRegex(frappe.ValidationError, "not in your qualified list"):
			round_two.save_selection({foreign.name: ["IMO"]}, CONTACT)

	def test_window(self):
		def state(**values):
			frappe.set_user("Administrator")
			self.set_settings(**values)
			frappe.set_user(self.user)
			return round_two.get_state()["window"]["state"]

		self.assertEqual(state(enabled=0), "off")
		self.assertEqual(state(registration_opens_on=add_days(nowdate(), 1)), "upcoming")
		self.assertEqual(state(application_deadline=nowdate()), "open")
		self.assertEqual(state(application_deadline=add_days(nowdate(), -1)), "review")
		with self.assertRaises(frappe.ValidationError):
			self.save_all()
		self.assertEqual(
			state(application_deadline=add_days(nowdate(), -2), review_window_deadline=add_days(nowdate(), -1)),
			"closed",
		)
		# The school's own deadline wins.
		frappe.db.set_value("Customer", self.school, "custom_round_2_deadline", nowdate())
		self.assertEqual(round_two.get_state()["window"]["state"], "open")

	# ---- fee ---------------------------------------------------------------------------------------

	def test_offline_payment_then_more_students(self):
		fee = self.save_all()["fee"]
		self.assertEqual((fee["fee_entries"], fee["due_amount"]), (3, 600))
		state = self.pay_offline(600)
		self.assertEqual((state["status"], state["fee"]["payment_status"]), ("Submitted", "To Be Checked"))

		invoice = frappe.get_doc("Sales Invoice", state["fee"]["payments"][0]["invoice"])
		self.assertEqual((invoice.docstatus, invoice.grand_total, invoice.custom_round), (0, 600, "Round 2"))
		self.assertEqual(invoice.taxes, [])
		self.assertFalse(frappe.db.exists("DocShare", {"user": self.user, "share_doctype": ["in", ["Account", "Item"]]}))

		# Paid entries stay; a student who qualifies later is billed alone.
		with self.assertRaisesRegex(frappe.ValidationError, "already paid"):
			round_two.save_selection({self.ravi.name: ["IMO"]}, CONTACT)
		frappe.set_user("Administrator")
		late = self.make_result("Late", "7", {ENGLISH: 1})
		frappe.set_user(self.user)
		state = round_two.save_selection(
			{self.asha.name: ["IMO", "ISO"], self.ravi.name: ["IMO"], late.name: ["EIO"]}, CONTACT
		)
		self.assertEqual((state["status"], state["fee"]["due_amount"]), ("Draft", 200))
		self.assertEqual(self.registration().payment_status, "Partly Paid")

		# Deleting the reported payment frees the entries again.
		frappe.set_user("Administrator")
		frappe.delete_doc("Sales Invoice", invoice.name)
		doc = self.registration()
		self.assertEqual((doc.payment_status, doc.due_entries), ("Unpaid", 4))
		self.assertFalse(any(row.fee_covered for row in doc.students))

	def test_payment_reference_cannot_be_used_twice(self):
		self.save_all()
		self.pay_offline(600)
		frappe.set_user("Administrator")
		late = self.make_result("Late", "7", {ENGLISH: 1})
		frappe.set_user(self.user)
		round_two.save_selection(
			{self.asha.name: ["IMO", "ISO"], self.ravi.name: ["IMO"], late.name: ["EIO"]}, CONTACT
		)
		with self.assertRaisesRegex(frappe.ValidationError, "already used"):
			self.pay_offline(200)

	def test_free_subject_rule_is_a_setting(self):
		frappe.set_user("Administrator")
		self.set_settings(free_subject_every=2)
		frappe.set_user(self.user)
		fee = self.save_all()["fee"]
		self.assertEqual((fee["free_entries"], fee["fee_entries"]), (1, 2))

	@contextmanager
	def fake_razorpay(self):
		"""The real gateway code with only the calls to Razorpay replaced."""
		from multi_company_razorpay.multi_company_razorpay.doctype.multi_company_razorpay_settings import (
			multi_company_razorpay_settings as gateway,
		)

		client, orders = MagicMock(), {}

		def create(data):
			order = {**data, "id": f"order_{frappe.generate_hash(length=10)}", "status": "created"}
			orders[order["id"]] = order
			return order

		def fetch(payment_id):
			order = orders[payment_id.replace("pay_", "", 1)]
			return {
				"id": payment_id,
				"order_id": order["id"],
				"amount": order["amount"],
				"currency": order["currency"],
				"status": "captured",
			}

		client.order.create.side_effect = create
		client.payment.fetch.side_effect = fetch
		with (
			patch.object(gateway.MultiCompanyRazorpaySettings, "get_client", return_value=client),
			patch.object(gateway.MultiCompanyRazorpaySettings, "verify_checkout_signature", return_value=True),
		):
			yield

	def allow_payment_entry(self):
		"""ERPNext's get_payment_entry (since September 2026) needs a role that schools do not have, so on
		that version the shared Razorpay code cannot record any school's online payment. These tests cover
		the Round 2 side only; remove this once the Razorpay app no longer depends on the role."""
		frappe.set_user("Administrator")
		frappe.get_doc("User", self.user).add_roles("Accounts User")
		frappe.set_user(self.user)

	def payment_response(self, checkout):
		return (checkout["integration_request"], "pay_" + checkout["order_id"], checkout["order_id"], "signature")

	def assert_no_lasting_access(self):
		self.assertFalse(frappe.db.exists("DocShare", {"user": self.user, "share_doctype": "Account"}))

	def test_online_payment(self):
		self.save_all()
		self.allow_payment_entry()
		with self.fake_razorpay():
			first = round_two.initiate_payment()
			round_two.save_selection({self.asha.name: ["IMO"]}, CONTACT)
			second = round_two.initiate_payment()
			self.assertEqual(first["sales_invoice"], second["sales_invoice"])
			self.assertEqual(second["display_amount"], 200)
			with self.assertRaisesRegex(frappe.ValidationError, "Complete the online payment"):
				round_two.submit_registration({"mode": "razorpay"})
			result = round_two.confirm_payment(*self.payment_response(second))
			self.assertTrue(result["paid"])
			self.assertEqual(result["state"]["fee"]["payment_status"], "Paid")
			self.assertTrue(round_two.initiate_payment()["already_paid"])
		self.assert_no_lasting_access()
		self.assertEqual(round_two.submit_registration()["status"], "Submitted")

		# Cancelling the payment puts the fee back.
		frappe.set_user("Administrator")
		entry = frappe.db.get_value(
			"Payment Entry Reference", {"reference_name": second["sales_invoice"], "docstatus": 1}, "parent"
		)
		frappe.get_doc("Payment Entry", entry).cancel()
		self.assertEqual(self.registration().payment_status, "Unpaid")

	def order_books(self, mode):
		from ito_customization.ito_customization.doc_events.web_page import littile_champ_book_order_api as api
		from ito_customization.ito_customization.doc_events.web_page import olympiad_book_order as books

		workbooks = next(s for s in books.get_books_order_subjects("Round 2") if s["subject"] == MATHS)
		book = next(b for b in workbooks["practice_workbook_110"] if b["class"].endswith("5"))
		items = frappe.as_json([{"item": book["item"], "qty": 1, "rate": book["item_price"]}])
		order = api.create_sales_order_from_books_order(items, self.school, "Round 2")
		self.assertTrue(order["success"], order)
		return api, order["sales_order"], {"trans_item_json": items, "payment_mode": mode}

	def test_books_offline_payment(self):
		self.save_all()
		self.pay_offline(600)
		api, order, args = self.order_books("neft")
		invoice = api.submit_little_champ_books_order(order, self.school, **args)["sales_invoice"]
		self.assertEqual(frappe.db.get_value("Sales Order", order, ["docstatus", "custom_round"]), (1, "Round 2"))
		self.assertEqual(frappe.db.get_value("Sales Invoice", invoice, ["docstatus", "custom_round"]), (0, "Round 2"))
		self.assertFalse(frappe.db.get_value("Sales Invoice", invoice, "custom_round_2_registration"))
		self.assert_no_lasting_access()
		self.assertEqual(delivery_note.get_customer_totals(self.school), (0, 0))

	def test_books_online_payment(self):
		self.save_all()
		self.pay_offline(600)
		api, order, args = self.order_books("online")
		self.allow_payment_entry()
		with self.fake_razorpay():
			checkout = api.initiate_little_champ_books_order_payment(order, self.school, **args)
			self.assertTrue(checkout.get("order_id"), checkout)
			result = api.confirm_little_champ_books_order_payment(*self.payment_response(checkout))
		self.assertTrue(result["paid"], result)
		self.assertEqual(frappe.db.get_value("Sales Invoice", result["sales_invoice"], "outstanding_amount"), 0)
		self.assertEqual(frappe.db.get_value("Sales Invoice", result["sales_invoice"], "custom_round"), "Round 2")
		self.assertTrue(api.get_little_champ_books_order_payment_status(round_name="Round 2")["paid"])
		self.assertFalse(api.get_little_champ_books_order_payment_status().get("paid"))
		self.assert_no_lasting_access()

	def test_round_1_fee_ignores_round_2_payments(self):
		self.save_all()
		self.pay_offline(600)
		frappe.set_user("Administrator")
		item = frappe.db.get_value("Item", {"custom_form_name": "ITO Registration"})
		company = frappe.db.get_value("Sales Invoice", {"custom_round_2_registration": self.registration().name}, "company")
		self.assertIsNone(registration_payment._find_registration_fee_invoice(self.school, company, fee_item=item))
		self.assertEqual(delivery_note.get_customer_totals(self.school), (0, 0))

	def test_round_1_item_is_refused_as_round_2_fee(self):
		frappe.set_user("Administrator")
		item = frappe.db.get_value("Item", {"custom_form_name": "ITO Registration"})
		with self.assertRaisesRegex(frappe.ValidationError, "separate Item"):
			self.set_settings(fee_item=item)

	# ---- Excel -------------------------------------------------------------------------------------

	def edited_list(self, change):
		from openpyxl import load_workbook

		book = load_workbook(io.BytesIO(base64.b64decode(round_two.download_list()["content"])))
		change(book.worksheets[0])
		output = io.BytesIO()
		book.save(output)
		return round_two.check_upload(base64.b64encode(output.getvalue()).decode(), "list.xlsx")

	def test_excel_round_trip(self):
		report = self.edited_list(lambda sheet: None)
		self.assertEqual((report["errors"], report["students"], report["entries"]), ([], 2, 3))

		# Asha drops Science, Ravi's row is deleted.
		def change(sheet):
			self.assertEqual([c.value for c in sheet[2]][3:], ["Yes", "Yes", "-"])
			sheet["E2"] = "No"
			sheet.delete_rows(3)

		report = self.edited_list(change)
		self.assertEqual(report["errors"], [])
		self.assertEqual(report["selection"], {self.asha.name: ["IMO"], self.ravi.name: []})
		self.assertEqual(report["left_out"], ["Ravi"])

	def test_excel_errors(self):
		def change(sheet):
			sheet["F2"] = "Yes"
			sheet["D3"] = "maybe"
			sheet.append(["NOPE1", "Stranger", "5", "Yes", "No", "No"])

		messages = " ".join(e["message"] for e in self.edited_list(change)["errors"])
		for text in ("did not qualify in EIO", "use Yes or No", "NOPE1 is not in your list"):
			self.assertIn(text, messages)

	# ---- books, delivery and hall tickets ----------------------------------------------------------

	def test_books_need_a_submitted_registration_and_keep_rounds_apart(self):
		from ito_customization.ito_customization.doc_events.web_page import olympiad_book_order as books

		self.save_all()
		self.assertFalse(round_two.get_books_state()["can_order"])
		with self.assertRaises(frappe.ValidationError):
			round_two.require_submitted_registration(self.school)
		self.pay_offline(600)
		row = {"subject": MATHS, "class_grade": "5", "practice_workbook_110": 1}
		first = books.create_or_update_books_selection(self.school, [row])
		second = books.create_or_update_books_selection(self.school, [row], round_name="Round 2")
		self.assertNotEqual(first, second)
		state = round_two.get_books_state()
		self.assertTrue(state["can_order"])
		self.assertEqual(len(state["books_selection"]), 1)
		self.assertIn({"subject": MATHS, "class": "5", "students": 1}, state["counts"])
		self.assertEqual([s["subject"] for s in books.get_books_order_subjects("Round 2")], [MATHS, SCIENCE, ENGLISH])

	def round_1_paper(self, class_name="5"):
		return frappe.db.get_value(
			"School Subject CT", {"parent": MATHS, "parentfield": "prev_year_paper_160", "class": class_name}, "item"
		)

	def other_paper(self):
		return frappe.db.get_value("School Subject CT", {"parent": MATHS, "parentfield": "practice_workbook_110"}, "item")

	def test_settings_choose_the_round_2_books(self):
		frappe.set_user("Administrator")
		own = {"book_type": "Previous Year Paper", "subject": MATHS, "class": "5", "item": self.other_paper()}
		offers = {
			"workbook_offer": "Do Not Offer",
			"guide_offer": "Same Book as Round 1",
			"paper_offer": "Separate Round 2 Book",
		}
		self.set_settings(**offers, books=[own])
		maths, science, _english = round_two.get_books()
		self.assertEqual(maths["practice_workbook_110"], [])
		self.assertTrue(maths["student_guide_220"])
		# Only the Round 2 paper: a class or subject without one never gets the Round 1 paper.
		self.assertEqual([(b["class"], b["item"]) for b in maths["prev_year_paper_160"]], [("5", own["item"])])
		self.assertEqual(science["prev_year_paper_160"], [])
		self.assertEqual([t["offer"] for t in round_two.get_books_preview()["types"]][0], None)

		self.assertRaises(frappe.ValidationError, self.set_settings, **offers, books=[own, dict(own)])
		without_price = {**own, "class": "6", "item": self.fee_item}
		frappe.db.delete("Item Price", {"item_code": self.fee_item})
		self.assertRaises(frappe.ValidationError, self.set_settings, **offers, books=[without_price])

	def test_only_offered_books_can_be_ordered(self):
		from ito_customization.ito_customization.doc_events.web_page import littile_champ_book_order_api as api

		self.save_all()
		self.pay_offline(600)
		book = next(s for s in round_two.get_books() if s["subject"] == MATHS)["student_guide_220"][0]

		def order(item, rate):
			rows = frappe.as_json([{"item": item, "qty": 1, "rate": rate}])
			return api.create_sales_order_from_books_order(rows, self.school, "Round 2")

		self.assertTrue(order(book["item"], book["item_price"])["success"])
		self.assertFalse(order(book["item"], 1)["success"])
		name = order(book["item"], book["item_price"])["sales_order"]
		paper = [{"item": self.round_1_paper(), "qty": 1, "rate": 160}]
		self.assertFalse(order(**{"item": paper[0]["item"], "rate": 160})["success"])
		with self.assertRaises(frappe.ValidationError):
			api.submit_little_champ_books_order(name, self.school, trans_item_json=frappe.as_json(paper))
		self.assertFalse(
			api.initiate_little_champ_books_order_payment(name, self.school, trans_item_json=frappe.as_json(paper))["success"]
		)
		kept = round_two.keep_offered_books(
			[{"subject": MATHS, "class_grade": "5", "student_guide_220": 2, "prev_year_paper_160": 3}], self.school
		)
		self.assertEqual((kept[0]["student_guide_220"], kept[0]["prev_year_paper_160"]), (2, 0))

	def test_menu_hides_books_when_none_are_offered(self):
		self.save_all()
		self.pay_offline(600)
		self.assertTrue(round_two.get_menu_state()["books"])
		frappe.set_user("Administrator")
		self.set_settings(workbook_offer="Do Not Offer", guide_offer="Do Not Offer")
		frappe.set_user(self.user)
		self.assertFalse(round_two.get_menu_state()["books"])
		self.assertRaises(frappe.PermissionError, round_two.find_books, "Pyqp - 2", [MATHS])

	# ---- Little Champ schools ----------------------------------------------------------------------

	def open_little_champ(self, **values):
		"""A Little Champ school with two students, and the settings that open Round 2 for it."""
		frappe.set_user("Administrator")
		self.lc_fee_item = self.make_fee_item("LC Fee", 150)
		self.set_settings(
			**{
				"lc_enabled": 1,
				"lc_fee_item": self.lc_fee_item,
				"lc_application_deadline": add_days(nowdate(), 5),
				# Little Champ has no free subjects, whatever the ITO rule is.
				"free_subject_every": 2,
				"lc_text_book_offer": "Same Book as Round 1",
				"lc_work_book_offer": "Do Not Offer",
				"lc_subjects": [
					{"subject": LC_MATHS, "exam_date": "2027-02-15"},
					{"subject": LC_ENGLISH, "exam_date": None},
				],
				**values,
			}
		)
		self.school, self.user = self.make_school("L")
		self.lc_code = f"LC{self.suffix}".upper()
		frappe.db.set_value(
			"Customer",
			self.school,
			{"custom_is_little_champ": 1, "custom_school_code": self.lc_code, "custom_ito_school_code": None},
		)
		self.asha = self.make_result("Tara", "Nursery", {LC_MATHS: 1, LC_ENGLISH: 1})
		self.ravi = self.make_result("Veer", "Senior KG", {LC_MATHS: 1, LC_ENGLISH: 0})
		frappe.set_user(self.user)

	def register_little_champ(self):
		saved = round_two.save_selection({self.asha.name: ["LCMO", "LCEO"], self.ravi.name: ["LCMO"]}, CONTACT)
		self.pay_offline(450)
		return saved

	def test_little_champ_is_closed_until_the_settings_open_it(self):
		self.open_little_champ(lc_enabled=0)
		self.assertEqual(round_two.get_state()["window"]["state"], "off")
		self.assertFalse(round_two.get_menu_state()["registration"])
		with self.assertRaises(frappe.ValidationError):
			round_two.save_selection({self.asha.name: ["LCMO"]}, CONTACT)

	def test_each_program_has_its_own_switch(self):
		self.open_little_champ()
		lc_user = self.user
		frappe.set_user("Administrator")
		ito_school, ito_user = self.make_school("I")
		self.make_result("Ito Student", "5", {MATHS: 1}, school=ito_school)
		for ito, little_champ in ((1, 1), (1, 0), (0, 1), (0, 0)):
			frappe.set_user("Administrator")
			doc = frappe.get_doc(round_two.SETTINGS)
			doc.update({"enabled": ito, "lc_enabled": little_champ})
			doc.save(ignore_permissions=True)
			for user, is_open in ((ito_user, ito), (lc_user, little_champ)):
				frappe.set_user(user)
				with self.subTest(ito=ito, little_champ=little_champ, user=user):
					self.assertEqual(round_two.get_state()["window"]["state"], "open" if is_open else "off")
					self.assertEqual(bool(round_two.get_menu_state()["registration"]), bool(is_open))

	def test_each_program_has_its_own_dates(self):
		self.open_little_champ()
		lc_user = self.user
		frappe.set_user("Administrator")
		_school, ito_user = self.make_school("I")

		def states(**dates):
			frappe.set_user("Administrator")
			doc = frappe.get_doc(round_two.SETTINGS)
			doc.update(
				{
					"registration_opens_on": None,
					"application_deadline": add_days(nowdate(), 5),
					"review_window_deadline": None,
					"lc_registration_opens_on": None,
					"lc_application_deadline": add_days(nowdate(), 5),
					"lc_review_window_deadline": None,
					**dates,
				}
			)
			doc.save(ignore_permissions=True)
			result = []
			for user in (ito_user, lc_user):
				frappe.set_user(user)
				result.append(round_two.get_state()["window"]["state"])
			return result

		past, future = add_days(nowdate(), -1), add_days(nowdate(), 1)
		self.assertEqual(states(lc_application_deadline=past), ["open", "closed"])
		self.assertEqual(states(application_deadline=past), ["closed", "open"])
		self.assertEqual(states(lc_registration_opens_on=future), ["open", "upcoming"])
		# An ITO date is never used for Little Champ.
		self.assertEqual(states(registration_opens_on=future), ["upcoming", "open"])
		self.assertEqual(states(lc_application_deadline=past, lc_review_window_deadline=future), ["open", "review"])
		with self.assertRaisesRegex(frappe.ValidationError, "Little Champ Dates"):
			states(lc_registration_opens_on=add_days(nowdate(), 9))
		with self.assertRaisesRegex(frappe.ValidationError, "set the Application Deadline"):
			states(lc_application_deadline=None)

	def test_little_champ_registration(self):
		self.open_little_champ()
		state = round_two.get_state()
		self.assertEqual(state["school"]["code"], self.lc_code)
		self.assertEqual([s["abbr"] for s in state["subjects"]], ["LCMO", "LCEO"])
		self.assertEqual(
			[(s["student_name"], s["class"], sorted(s["qualified"])) for s in state["students"]],
			[("Tara", "Nursery", ["LCEO", "LCMO"]), ("Veer", "Senior KG", ["LCMO"])],
		)
		self.assertEqual(self.register_little_champ()["fee"]["due_amount"], 450)
		doc = self.registration()
		self.assertEqual(doc.docstatus if doc.meta.is_submittable else 1, 1)
		items = frappe.get_all(
			"Sales Invoice Item",
			{"parent": ["in", frappe.get_all("Sales Invoice", {"customer": self.school}, pluck="name")]},
			["item_code", "qty", "rate"],
		)
		self.assertEqual([(i.item_code, i.qty, i.rate) for i in items], [(self.lc_fee_item, 3, 150)])

	def test_little_champ_books(self):
		from ito_customization.ito_customization.doc_events.web_page import littile_champ_book_order_api as api
		from ito_customization.ito_customization.doc_events.web_page import olympiad_book_order as books

		self.open_little_champ()
		self.register_little_champ()
		state = round_two.get_books_state()
		self.assertEqual((state["can_order"], state["book_types"]), (True, ["text_book"]))
		maths, english = books.get_books_order_subjects("Round 2")
		self.assertEqual((maths["subject"], english["subject"]), (LC_MATHS, LC_ENGLISH))
		self.assertNotIn("practice_workbook_110", maths)
		self.assertEqual(maths["work_book"], [])
		book = next(b for b in maths["text_book"] if b["class"] == "Nursery")

		# The Work Book is not offered and is dropped, and a Round 1 save leaves the Round 2 order alone.
		row = {"subject": LC_MATHS, "class_grade": "Nursery", "text_book": 2, "work_book": 4}
		kept = round_two.keep_offered_books([row], self.school)
		self.assertEqual((kept[0]["text_book"], kept[0]["work_book"]), (2, 0))
		second = books.create_or_update_books_selection(self.school, kept, round_name="Round 2")
		first = api.create_or_update_books_selection(self.school, [{**row, "text_book": 9}])
		self.assertNotEqual(first, second)
		self.assertEqual(round_two.get_books_state()["books_selection"][0]["text_book"], 2)

		def order(item, rate):
			rows = frappe.as_json([{"item": item, "qty": 2, "rate": rate}])
			return api.create_sales_order_from_books_order(rows, self.school, "Round 2")["success"]

		work_book = frappe.db.get_value("School Subject CT", {"parent": LC_MATHS, "parentfield": "work_book"}, "item")
		ito_guide = round_two.get_books()[0]["student_guide_220"][0]
		self.assertTrue(order(book["item"], book["item_price"]))
		self.assertFalse(order(work_book, 170))
		self.assertFalse(order(ito_guide["item"], ito_guide["item_price"]))

	def test_little_champ_books_page_saves_the_logged_in_school(self):
		from ito_customization.ito_customization.doc_events.web_page import olympiad_book_order as books

		self.open_little_champ()
		self.register_little_champ()
		# An ITO school with the same name must not get the order.
		name = frappe.db.get_value("Customer", self.school, "customer_name")
		address = frappe.get_all("Address", {"state": ["is", "set"], "city": ["is", "set"]}, ["state", "city"], limit=1)[0]
		data = {
			"round": "Round 2",
			"school_info": {"school_name": name, "ito_school_code": "WRONG", "school_address": "Road", **address},
			"books_selection": [{"subject": LC_MATHS, "class_grade": "Nursery", "text_book": 1}],
		}
		with patch.object(frappe.db, "exists", wraps=frappe.db.exists) as exists:
			result = books.save_books_order(data)
		self.assertNotIn({"customer_name": name}, [call.args[1] for call in exists.call_args_list if len(call.args) > 1])
		self.assertEqual((result["success"], result.get("customer")), (True, self.school), result)
		codes = frappe.db.get_value("Customer", self.school, ["custom_school_code", "custom_ito_school_code"])
		self.assertEqual((codes[0], codes[1] or None), (self.lc_code, None))

	def test_little_champ_settings_checks(self):
		frappe.set_user("Administrator")
		lc_item = frappe.db.get_value("Item", {"custom_form_name": "Little Champ Registration"})
		for wrong in (
			{"lc_fee_item": lc_item},
			{"lc_subjects": [{"subject": MATHS}]},
			{"subjects": [{"subject": LC_MATHS}]},
			{"books": [{"book_type": "Text Book", "subject": MATHS, "class": "5", "item": self.other_paper()}]},
		):
			with self.assertRaises(frappe.ValidationError):
				self.set_settings(**wrong)

		text_book, lc_evs = "Text Book", "Little Champ EVS Olympiad"
		kinds = {row["kind"] for row in round_two.get_book_kinds() if row["little_champ"]}
		self.assertIn(text_book, kinds)
		found = round_two.find_books(text_book, [LC_MATHS])["books"]
		self.assertEqual([b["class"] for b in found], ["Nursery", "Junior KG", "Senior KG"])
		self.assertEqual(round_two.find_books(text_book, [lc_evs])["missing"], [])
		own = [{**book, "book_type": text_book} for book in found[:1]]
		self.open_little_champ(lc_text_book_offer="Separate Round 2 Book", books=own)
		maths = round_two.get_books(little_champ=True)[0]
		self.assertEqual([(b["class"], b["item"]) for b in maths["text_book"]], [("Nursery", found[0]["item"])])
		frappe.set_user("Administrator")
		preview = round_two.get_books_preview()
		self.assertEqual(preview["little_champ"]["subjects"][0]["classes"], [["Nursery"], []])

	def test_little_champ_hall_tickets(self):
		from ito_customization.ito_customization.doc_events import hall_ticket
		from ito_customization.ito_customization.doc_events.little_champ_hall_ticket import get_little_champ_exam_dates

		self.open_little_champ()
		self.register_little_champ()
		page = round_two.get_hall_ticket_students("Nursery")
		self.assertEqual((page["program"], page["classes"]), ("little_champ", ["Nursery", "Senior KG"]))
		self.assertEqual(page["students"][0]["subjects"], ["LCMO", "LCEO"])
		with patch.object(hall_ticket, "render_tickets") as render:
			round_two.download_hall_tickets(selected_class="Nursery")
		(design, (ticket,)), = render.call_args.args[0].items()
		self.assertEqual((design, ticket["ito_school_code"]), (hall_ticket.LITTLE_CHAMP_FORMAT, self.lc_code))
		self.assertEqual([row.abbr for row in ticket["subjects_registered"]], ["LCMO", "LCEO"])
		dates = get_little_champ_exam_dates(ticket)
		self.assertTrue(dates["LCMO"])
		self.assertFalse(dates["LCEO"] or dates["LCDO"])

	def test_fill_books_finds_one_item_per_class(self):
		frappe.set_user("Administrator")
		kind = "Pyqp - 1"
		self.assertIn(kind, [row["kind"] for row in round_two.get_book_kinds()])
		found = round_two.find_books(kind, [MATHS, HINDI])
		self.assertIn((MATHS, "5", self.round_1_paper()), [(b["subject"], b["class"], b["item"]) for b in found["books"]])
		self.assertEqual(found["missing"], [HINDI])
		self.assertEqual(len({b["class"] for b in found["books"]}), len(found["books"]))

	def test_delivery_rule_is_off_for_round_2(self):
		note = frappe.new_doc("Delivery Note")
		note.customer = self.school
		note.append("items", {"against_sales_order": "SO-R2"})
		with (
			patch.object(delivery_note.frappe, "get_all", return_value=["Round 2"]),
			patch.object(delivery_note, "get_customer_totals") as totals,
		):
			delivery_note.validate_book_order_requirement(note)
		totals.assert_not_called()

	def test_hall_tickets(self):
		self.save_all()
		self.assertEqual(round_two.get_hall_ticket_students("5")["students"], [])
		self.pay_offline(600)
		page = round_two.get_hall_ticket_students("5")
		self.assertEqual(page["classes"], ["5", "6"])
		self.assertEqual(page["students"][0]["subjects"], ["IMO", "ISO"])
		round_two.download_hall_tickets(selected_class="5")
		self.assertTrue(frappe.local.response.filecontent.startswith(b"%PDF"))

	def test_review_window_changes_names_and_contact_only(self):
		self.save_all()
		self.pay_offline(600)
		with self.assertRaises(frappe.ValidationError):
			round_two.update_student_name(self.asha.name, "Asha R")
		frappe.set_user("Administrator")
		self.set_settings(application_deadline=add_days(nowdate(), -1))
		frappe.set_user(self.user)
		round_two.update_student_name(self.asha.name, "Asha Raoo")
		round_two.save_contact({**CONTACT, "name": "Meena"})
		doc = self.registration()
		self.assertEqual({r.student_name.upper() for r in doc.students if r.result == self.asha.name}, {"ASHA RAOO"})
		self.assertEqual(doc.contact_name, "Meena")
		self.assertEqual(doc.status, "Submitted")

	def test_ticket_exams_come_from_school_subject(self):
		subject = frappe.get_doc(
			{"doctype": "School Subject", "__newname": "Robotics Olympiad (ROBOX)", "abbr": "ROBOX"}
		).insert(ignore_permissions=True)
		student = frappe._dict(
			{"school": None, "class": "5", "subjects_registered": [frappe._dict(subject=subject.name, abbr=None)]}
		)
		exam = get_exam_slot_summary(student)["exams"][0]
		self.assertEqual((exam["badge"], exam["name"]), ("ROBOX", "Robotics Olympiad"))
		self.assertTrue(exam["color"])

		subject.update({"hall_ticket_code": "RO", "hall_ticket_name": "Robotics", "hall_ticket_color": "#123456"}).save(
			ignore_permissions=True
		)
		frappe.db.value_cache.clear()
		summary = get_exam_slot_summary(student)
		exam = summary["exams"][0]
		self.assertEqual((exam["badge"], exam["name"], exam["color"]), ("RO", "Robotics", "#123456"))
		self.assertEqual(summary["slots"]["Other"], ["RO"])

	# ---- one student on the Student Portal link ----------------------------------------------------

	def open_link(self, school=None):
		"""The school's link, already past its Round 1 expiry, opened by a guest."""
		frappe.set_user("Administrator")
		token = frappe.generate_hash(length=20)
		frappe.db.set_value(
			"Customer",
			school or self.school,
			{"custom_consent_token": token, "custom_consent_token_expiry": add_days(nowdate(), -3)},
		)
		frappe.set_user("Guest")
		return token

	def pay_as_student(self, token, student, checkout):
		result = round_two_student.confirm_payment(token, student.roll_no, *self.payment_response(checkout))
		self.assertTrue(result["paid"])
		return result["state"]

	def register_student(self, token, student, subjects):
		checkout = round_two_student.register(token, student.roll_no, subjects, CONTACT)
		return self.pay_as_student(token, student, checkout)

	def registered_by(self, state):
		return {s["abbr"]: s["registered_by"] for s in state["subjects"]}

	def test_link_opens_round_2_after_the_round_1_deadline(self):
		token = self.open_link()
		self.assertEqual(round_two_student.get_link_state(token)["window"]["state"], "open")
		state = round_two_student.find_student(token, self.asha.roll_no.lower())
		self.assertEqual((state["student"]["name"], self.registered_by(state)), ("Asha", {"IMO": None, "ISO": None}))
		self.assertEqual((state["fee"]["rate"], state["hall_ticket"], state["books"]), (200, False, []))
		for call, text in (
			(lambda: round_two_student.get_link_state(""), "not valid|School Not Found"),
			(lambda: round_two_student.get_link_state("x" * 20), "Invalid"),
			(lambda: round_two_student.find_student(token, "NOPE"), "No Round 1 result"),
			(lambda: round_two_student.download_hall_ticket(token, self.asha.roll_no), "once the student is registered"),
			(lambda: round_two_student.order_books(token, self.asha.roll_no, {"X": 1}), "Register for Round 2"),
			(lambda: round_two_student.register(token, self.ravi.roll_no, ["ISO"], CONTACT), "did not qualify"),
			(lambda: round_two_student.register(token, self.ravi.roll_no, ["IMO"], {"name": "A"}), "email"),
		):
			with self.assertRaisesRegex(Exception, text):
				call()
		frappe.set_user("Administrator")
		other, _user = self.make_school("B")
		foreign = self.make_result("Foreign", "5", {MATHS: 1}, school=other)
		failed = frappe.db.get_value("Result", {"school": self.school, "student_name": "Failed"}, "roll_no")
		frappe.set_user("Guest")
		with self.assertRaisesRegex(frappe.ValidationError, "No Round 1 result"):
			round_two_student.find_student(token, foreign.roll_no)
		with self.assertRaisesRegex(frappe.ValidationError, "did not qualify for Round 2"):
			round_two_student.find_student(token, failed)

	def test_qualified_subject_that_round_2_does_not_offer_is_shown(self):
		# Hindi is not a Round 2 subject in the settings.
		frappe.set_user("Administrator")
		only_hindi = self.make_result("Omkar", "5", {HINDI: 1, MATHS: 0})
		token = self.open_link()
		state = round_two_student.find_student(token, only_hindi.roll_no)
		self.assertEqual((state["subjects"], state["not_offered"]), ([], [{"name": HINDI, "score": "30"}]))
		with self.assertRaisesRegex(frappe.ValidationError, "did not qualify in NHO"):
			round_two_student.register(token, only_hindi.roll_no, ["NHO"], CONTACT)
		state = round_two_student.find_student(token, self.asha.roll_no)
		self.assertEqual((len(state["subjects"]), [s["name"] for s in state["not_offered"]]), (2, [HINDI]))

	def test_link_follows_the_window(self):
		token = self.open_link()
		frappe.set_user("Administrator")
		self.set_settings(application_deadline=add_days(nowdate(), -1))
		frappe.set_user("Guest")
		self.assertEqual(round_two_student.find_student(token, self.asha.roll_no)["window"]["state"], "review")
		with self.assertRaisesRegex(frappe.ValidationError, "deadline has passed"):
			round_two_student.register(token, self.asha.roll_no, ["IMO"], CONTACT)
		frappe.set_user("Administrator")
		self.set_settings(enabled=0)
		frappe.set_user("Guest")
		self.assertEqual(round_two_student.get_link_state(token), {"window": {**round_two_student.get_link_state(token)["window"], "state": "off"}})
		with self.assertRaises(frappe.ValidationError):
			round_two_student.find_student(token, self.asha.roll_no)

	def test_student_pays_and_the_school_no_longer_lists_the_subject(self):
		# The school saved its list, without paying yet.
		self.save_all()
		token = self.open_link()
		with self.fake_razorpay():
			first = round_two_student.register(token, self.asha.roll_no, ["IMO", "ISO"], CONTACT)
			self.assertEqual(first["display_amount"], 400)
			# Changing the choice before paying reuses the registration and its invoice.
			second = round_two_student.register(token, self.asha.roll_no, ["IMO"], CONTACT)
			self.assertEqual((second["display_amount"], second["sales_invoice"]), (200, first["sales_invoice"]))
			self.assertEqual(self.registered_by(round_two_student.find_student(token, self.asha.roll_no)), {"IMO": None, "ISO": None})
			state = self.pay_as_student(token, self.asha, second)
			self.assertEqual((self.registered_by(state), state["hall_ticket"]), ({"IMO": "student", "ISO": None}, True))
			with self.assertRaisesRegex(frappe.ValidationError, "already registered"):
				round_two_student.register(token, self.asha.roll_no, ["IMO"], CONTACT)

			own = frappe.get_doc(round_two.REGISTRATION, {"student_result": self.asha.name})
			self.assertEqual((own.status, own.payment_status, own.registration_source), ("Submitted", "Paid", "Student Portal Link"))
			frappe.set_user(self.user)
			state = round_two.get_state()
			asha = next(s for s in state["students"] if s["result"] == self.asha.name)
			self.assertEqual((list(asha["qualified"]), asha["by_student"], asha["selected"]), (["ISO"], ["IMO"], ["ISO"]))
			self.assertEqual(state["fee"]["total_entries"], 2)
			# A page left open still sends the old choice.
			self.assertEqual(self.save_all()["fee"]["due_amount"], 400)
			self.pay_offline(400)

			frappe.set_user("Guest")
			state = round_two_student.find_student(token, self.asha.roll_no)
			self.assertEqual(self.registered_by(state), {"IMO": "student", "ISO": "school"})

		# One ticket per student, with the subjects of both.
		frappe.set_user(self.user)
		students = {s["student_name"]: s["subjects"] for s in round_two.get_hall_ticket_students("5")["students"]}
		self.assertCountEqual(students["Asha"], ["IMO", "ISO"])
		frappe.set_user("Guest")
		round_two_student.download_hall_ticket(token, self.asha.roll_no)
		self.assertTrue(frappe.response.filecontent.startswith(b"%PDF"))

		# Without the payment the subject is free again.
		frappe.set_user("Administrator")
		entry = frappe.db.get_value(
			"Payment Entry Reference", {"reference_name": second["sales_invoice"], "docstatus": 1}, "parent"
		)
		frappe.get_doc("Payment Entry", entry).cancel()
		self.assertEqual(own.reload().status, "Draft")
		frappe.set_user("Guest")
		self.assertEqual(self.registered_by(round_two_student.find_student(token, self.asha.roll_no))["IMO"], None)

	def test_school_registration_covers_the_student_on_the_link(self):
		self.save_all()
		self.pay_offline(600)
		token = self.open_link()
		state = round_two_student.find_student(token, self.ravi.roll_no)
		self.assertEqual((self.registered_by(state), state["hall_ticket"]), ({"IMO": "school"}, True))
		self.assertTrue(state["books"])
		with self.assertRaisesRegex(frappe.ValidationError, "already registered"):
			round_two_student.register(token, self.ravi.roll_no, ["IMO"], CONTACT)

	def test_free_subject_counts_over_two_payments(self):
		frappe.set_user("Administrator")
		self.set_settings(free_subject_every=2)
		token = self.open_link()
		with self.fake_razorpay():
			state = self.register_student(token, self.asha, ["IMO"])
			self.assertEqual((state["fee"]["own_subjects"], state["fee"]["paid_entries"]), (1, 1))
			# The second subject is the free one, so there is nothing to pay.
			self.assertTrue(round_two_student.register(token, self.asha.roll_no, ["ISO"], CONTACT)["already_paid"])
		self.assertEqual(
			self.registered_by(round_two_student.find_student(token, self.asha.roll_no)), {"IMO": "student", "ISO": "student"}
		)

	def test_student_orders_books(self):
		from ito_customization.ito_customization.doc_events.web_page import littile_champ_book_order_api as api

		token = self.open_link()
		with self.fake_razorpay():
			state = self.register_student(token, self.asha, ["IMO"])
			book = state["books"][0]
			self.assertEqual({b["abbr"] for b in state["books"]}, {"IMO"})
			for books, text in (({self.fee_item: 1}, "no longer offered"), ({book["item"]: 51}, "between 1 and 50"), ({book["item"]: -1}, "between"), ({}, "at least one")):
				with self.assertRaisesRegex(frappe.ValidationError, text):
					round_two_student.order_books(token, self.asha.roll_no, books)
			first = round_two_student.order_books(token, self.asha.roll_no, {book["item"]: 1})
			checkout = round_two_student.order_books(token, self.asha.roll_no, {book["item"]: 2})
			self.assertEqual(checkout["display_amount"], 2 * book["price"])
			filters = {"custom_round_2_student": self.asha.name}
			self.assertEqual(frappe.db.count("Sales Order", filters), 1)
			self.assertNotEqual(first["order_id"], checkout["order_id"])
			state = self.pay_as_student(token, self.asha, checkout)
		self.assertEqual([(o["amount"], o["books"][0]["qty"]) for o in state["orders"]], [(2 * book["price"], 2)])
		order = frappe.get_doc("Sales Order", filters)
		self.assertEqual((order.docstatus, order.custom_round, order.customer), (1, "Round 2", self.school))
		invoice = frappe.db.get_value("Sales Invoice Item", {"sales_order": order.name}, "parent")
		self.assertEqual(frappe.db.get_value("Sales Invoice", invoice, ["docstatus", "outstanding_amount", "custom_round"]), (1, 0, "Round 2"))
		# The fee of the student is not touched by the books, and the school's own order stays apart.
		self.assertEqual(frappe.db.count("Sales Invoice", {"custom_round_2_registration": ["like", f"%{self.asha.roll_no}"]}), 1)
		frappe.set_user(self.user)
		self.assertFalse(api.get_little_champ_books_order_payment_status(round_name="Round 2").get("paid"))
		self.assertFalse(frappe.db.exists("DocShare", {"user": "Guest"}))
