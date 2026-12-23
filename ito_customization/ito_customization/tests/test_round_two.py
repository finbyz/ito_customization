import base64
import io
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, nowdate

from ito_customization.ito_customization.doc_events.hall_ticket_slot import get_exam_slot_summary
from ito_customization.ito_customization import registration_payment, round_two
from ito_customization.ito_customization import school_student_list as ssl
from ito_customization.ito_customization.doc_events import delivery_note

MATHS = "International Maths Olympiad"
SCIENCE = "International Science Olympiad"
ENGLISH = "English International Olympiad"
HINDI = "National Hindi Olympiad"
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

	def make_fee_item(self):
		item = frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": f"R2 Fee {self.suffix}",
				"item_name": f"R2 Fee {self.suffix}",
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
				"price_list_rate": 200,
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
			[{"subject": MATHS, "class_grade": "5", "student_guide_220": 2, "prev_year_paper_160": 3}]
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
