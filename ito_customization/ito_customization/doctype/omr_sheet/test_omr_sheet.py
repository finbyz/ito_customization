# Copyright (c) 2026, FinByz Tech Pvt Ltd and Contributors
# See license.txt

from unittest.mock import patch

import cv2
import frappe
import numpy as np
from frappe.tests import UnitTestCase

from ito_customization.ito_customization import omr_agent_setup, omr_scan, omr_sheet_reader as reader

STEP = 34
LEFT, TOP = 56, 140
PINK, PEN = (170, 60, 235), (120, 40, 30)


def draw_sheet(filled=(), layout="2026-27", pen=PEN):
	"""A blank answer sheet with its timing marks and circles; `filled` holds (column, row) points."""
	page = np.full((TOP * 2 + 58 * STEP, LEFT * 2 + 48 * STEP, 3), 255, np.uint8)
	at = lambda x, y: (round(LEFT + x * STEP), round(TOP + y * STEP))
	for row in range(reader.MARKS):
		for x in (0, reader.GRID_COLUMNS):
			cx, cy = at(x, row)
			cv2.rectangle(page, (cx - 15, cy - 5), (cx + 15, cy + 5), (0, 0, 0), -1)
	for row in (0, reader.MARKS - 1):  # small squares beside the first and last left mark
		cx, cy = at(1, row)
		cv2.rectangle(page, (cx - 6, cy - 6), (cx + 6, cy + 6), (0, 0, 0), -1)
	circles = [point for question in reader.ANSWERS.values() for point in question.values()]
	circles += [point for columns in reader.FIELDS.values() for column in columns for point in column.values()]
	circles += [point for group in reader.LAYOUTS[layout].values() for point in group.values()]
	for point in circles:
		cv2.circle(page, at(*point), 11, PINK, 2)
	for point in filled:
		cv2.circle(page, at(*point), 11, pen, -1)
	return page


def jpeg(page):
	return cv2.imencode(".jpg", page)[1].tobytes()


def marks_for(answers, **fields):
	points = [reader.ANSWERS[q][option] for q, options in answers.items() for option in options]
	for name, value in fields.items():
		points += [reader.FIELDS[name][i][char] for i, char in enumerate(value) if char != "?"]
	return points


ANSWERS = {q: "ABCD"[q % 4] for q in range(1, 51) if q != 13}
ANSWERS[44] = "BD"


def ai_reading(**changes):
	reading = {field: "" for field in ("grade", "gender", "stream", "corrected_name", "parent_name")}
	reading.update({
		"page_type": "front", "round": "1", "sheet_no": "NSSO-381362", "printed_name": "ASHA",
		"printed_school_code": "HP1028", "printed_class": "08", "printed_serial_no": "033",
		"school_code": "HP1028", "class": "08", "serial_no": "033", "subject": "NSSO",
		"percentage": "092", "mobile_no": "9000000001", "uncertain_fields": [],
		"answers": [{"q": q, "a": ANSWERS.get(q, "")} for q in range(1, 51)],
	})
	return {**reading, **changes}


class UnitTestOMRSheetReader(UnitTestCase):
	def test_reads_answers_and_fields_on_every_printed_version_and_turn(self):
		for layout in reader.LAYOUTS:
			points = marks_for(ANSWERS, school_code="HP1028", **{"class": "08"}, serial_no="033", mobile_no="9000000001")
			points.append(reader.LAYOUTS[layout]["subject"]["NSSO"])
			page = draw_sheet(points, layout)
			for turns in range(4):
				with self.subTest(layout=layout, turns=turns):
					result = reader.read_sheet(jpeg(np.rot90(page, turns).copy()))
					self.assertEqual(result["layout"], layout)
					self.assertEqual(result["answers"], {q: ANSWERS.get(q, "") for q in range(1, 51)})
					self.assertEqual(
						[result[k] for k in ("school_code", "class", "serial_no", "mobile_no", "subject", "percentage")],
						["HP1028", "08", "033", "9000000001", "NSSO", ""],
					)
					self.assertEqual((result["unclear_answers"], result["unclear_fields"]), ([], []))

	def test_reads_pencil_on_black_and_white_scan(self):
		page = draw_sheet(marks_for(ANSWERS), pen=(110, 110, 110))
		grey = cv2.cvtColor(cv2.cvtColor(page, cv2.COLOR_BGR2GRAY), cv2.COLOR_GRAY2BGR)
		self.assertEqual(reader.read_sheet(jpeg(grey))["answers"][44], "BD")

	def test_other_documents_are_refused(self):
		self.assertIsNone(reader.read_sheet(jpeg(np.full((1600, 1200, 3), 255, np.uint8))))
		self.assertIsNone(reader.read_sheet(b"not an image"))


class UnitTestOMRMerge(UnitTestCase):
	def circles(self, **changes):
		points = marks_for(ANSWERS, school_code="HP1028", **{"class": "08"}, serial_no="033", percentage="092", mobile_no="9000000001")
		points.append(reader.LAYOUTS["2026-27"]["subject"]["NSSO"])
		return {**reader.read_sheet(jpeg(draw_sheet(points))), **changes}

	def test_only_the_double_answer_is_flagged_when_both_readings_agree(self):
		values, answers, notes, flagged = omr_scan.merge_readings(ai_reading(), self.circles())
		self.assertEqual(flagged, [44])
		self.assertEqual(len(notes), 1)
		self.assertEqual(answers[13], "")
		self.assertEqual((values["school_code"], values["percentage"], values["subject"]), ("HP1028", "92", "NSSO"))

	def test_measured_circle_wins_and_difference_is_flagged(self):
		reading = ai_reading(mobile_no="9000000007")
		reading["answers"][0]["a"] = "D"
		values, answers, notes, flagged = omr_scan.merge_readings(reading, self.circles())
		self.assertEqual((answers[1], flagged), ("B", [1, 44]))
		self.assertEqual(values["mobile_no"], "9000000001")
		self.assertTrue(any(note.startswith("Mobile number") for note in notes))

	def test_forgotten_circle_is_completed_from_the_written_box(self):
		values = omr_scan.merge_readings(ai_reading(percentage="097"), self.circles(percentage="?97"))[0]
		self.assertEqual(values["percentage"], "97")
		self.assertEqual(omr_scan.complete("?97", "085"), "")

	def test_without_circles_the_whole_sheet_goes_to_review(self):
		_values, answers, notes, _flagged = omr_scan.merge_readings(ai_reading(), None)
		self.assertEqual(answers[1], "B")
		self.assertIn("black marks", notes[0])

	def test_partial_ai_reply_does_not_lose_answers(self):
		_values, answers, notes, _flagged = omr_scan.merge_readings(ai_reading(answers=[]), self.circles())
		self.assertEqual(answers[2], ANSWERS[2])
		self.assertTrue(any("0 of 50" in note for note in notes))


class UnitTestOMRCost(UnitTestCase):
	PRICES = {"ai_input_price": 0.057, "ai_output_price": 0.339, "usd_to_inr": 96.7}

	def test_cost_of_front_and_back_page_is_added_up(self):
		sheet = frappe.new_doc("OMR Sheet")
		tokens = {"input_tokens": 5418, "output_tokens": 1003, "ai_model": "model"}
		with patch.object(omr_scan.frappe.db, "get_single_value", side_effect=lambda _doctype, field: self.PRICES[field]):
			omr_scan.add_sheet_cost(sheet, tokens)
			self.assertAlmostEqual(sheet.ai_cost, 0.0627, places=4)
			omr_scan.add_sheet_cost(sheet, tokens)
		self.assertEqual((sheet.input_tokens, sheet.output_tokens, sheet.ai_model), (10836, 2006, "model"))
		self.assertAlmostEqual(sheet.ai_cost, 0.1255, places=4)

	def test_without_prices_tokens_are_kept_and_cost_is_zero(self):
		with patch.object(omr_scan.frappe.db, "get_single_value", return_value=None):
			self.assertEqual(omr_scan.ai_cost({"input_tokens": 5418, "output_tokens": 1003}), 0)


class UnitTestRapidRouter(UnitTestCase):
	"""The models of the scans work with FinByz AI as it is. No call is made."""

	def setUp(self):
		if "finbyzai" not in frappe.get_installed_apps():
			self.skipTest("FinByz AI is not installed")

	def chat(self, name, credentials=("key", "https://gateway.test/v1")):
		llm = frappe.get_doc({"doctype": "LLM", "name": name, "title": name, "provider": "Test"})
		module = "ito_customization.ito_customization.override.rapid_router_llm.model_credentials"
		with patch(module, return_value=credentials), patch(
			"finbyzai.ai.doctype.llm.llm.model_credentials", return_value=credentials
		):
			return llm.llm

	def test_gateway_gets_the_model_name_without_its_prefix(self):
		chat = self.chat(omr_agent_setup.DEFAULT_LLM)
		self.assertEqual((chat.model, chat.custom_llm_provider), ("qwen/qwen4-35b-a3b", "openai"))
		self.assertEqual(chat.api_base, "https://gateway.test/v1")
		self.assertEqual(chat.model_kwargs, {"extra_body": {"reasoning_effort": "none"}})

	def test_other_models_stay_as_finbyz_ai_made_them(self):
		chat = self.chat("openrouter/openai/gpt-4.1-mini")
		self.assertEqual((chat.model, chat.custom_llm_provider), ("openrouter/openai/gpt-4.1-mini", None))

	def test_missing_key_is_reported_before_any_call(self):
		self.assertRaises(
			frappe.ValidationError, self.chat, omr_agent_setup.DEFAULT_LLM, ("", "https://gateway.test/v1")
		)

	def trial_setup(self):
		frappe.db.savepoint("rapid_router")
		self.addCleanup(frappe.db.rollback, save_point="rapid_router")
		names = {"LLM_PROVIDER": "Trial Gateway", "DEFAULT_LLM": "rapidrouter/trial/model"}
		patcher = patch.multiple(omr_agent_setup, **names)
		patcher.start()
		self.addCleanup(patcher.stop)
		omr_agent_setup.ensure_rapid_router()

	def test_new_site_gets_the_records_once(self):
		self.trial_setup()
		omr_agent_setup.ensure_rapid_router()
		self.assertEqual(omr_agent_setup.rapid_router_llm(), "rapidrouter/trial/model")
		self.assertEqual(frappe.db.get_value("LLM Provider", "Trial Gateway", "api_base"), omr_agent_setup.API_BASE)
		flow = frappe.get_doc("Flow Model", "rapidrouter/trial/model")
		self.assertEqual((flow.model_id, flow.base_url), ("custom_openai/trial/model", omr_agent_setup.API_BASE))

	def test_capitalised_address_is_corrected_and_another_one_is_kept(self):
		self.trial_setup()
		cases = {"Https://Rapidrouter.Ai/Api/V1": omr_agent_setup.API_BASE, "https://other.test/v1": "https://other.test/v1"}
		records = (("LLM Provider", "Trial Gateway", "api_base"), ("Flow Model", "rapidrouter/trial/model", "base_url"))
		for before, after in cases.items():
			for doctype, name, field in records:
				frappe.db.set_value(doctype, name, field, before)
			omr_agent_setup.ensure_rapid_router()
			for doctype, name, field in records:
				self.assertEqual(frappe.db.get_value(doctype, name, field), after)

	def test_key_in_the_flow_model_is_used(self):
		self.trial_setup()
		flow = frappe.get_doc("Flow Model", "rapidrouter/trial/model")
		flow.api_key = "trial-key"
		flow.save(ignore_permissions=True)
		chat = frappe.get_doc("LLM", "rapidrouter/trial/model").llm
		self.assertEqual((chat.api_key, chat.api_base, chat.model), ("trial-key", omr_agent_setup.API_BASE, "trial/model"))
