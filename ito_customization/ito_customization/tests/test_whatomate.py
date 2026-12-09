# Copyright (c) 2026, FinByz Tech Pvt Ltd and Contributors
# See license.txt

"""Whatomate client, template sync and WhatsApp sending. All HTTP calls are mocked."""

import json
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from ito_customization.ito_customization import whatomate
from ito_customization.ito_customization.doc_events import whatsapp_documents, whatsapp_outputs

REQUEST = "ito_customization.ito_customization.whatomate.requests.request"
LOG = "Whatomate Message Log"


def response(body, status=200):
	r = MagicMock()
	r.ok = 200 <= status < 300
	r.status_code = status
	r.json.return_value = body
	r.text = json.dumps(body)
	return r


def tiny_pdf():
	from io import BytesIO

	from pypdf import PdfWriter

	w, out = PdfWriter(), BytesIO()
	w.add_blank_page(width=72, height=72)
	w.write(out)
	return out.getvalue()


# 1x1 transparent PNG
PNG = bytes.fromhex(
	"89504e470d0a1a0a0000000d4948445200000001000000010806000000"
	"1f15c4890000000d49444154789c6360000002000105fe02fea70000000049454e44ae426082"
)


def template_json(name, body, language="en", status="APPROVED", **extra):
	return {"id": f"id-{name}-{language}", "name": name, "language": language, "status": status,
		"category": "UTILITY", "body_content": body, **extra}


class TestWhatomateHelpers(IntegrationTestCase):
	def test_normalize_phone(self):
		n = whatomate.normalize_phone
		self.assertEqual(n("9876543210", "91"), "919876543210")
		self.assertEqual(n("+91 98765 43210", "91"), "919876543210")
		self.assertEqual(n("098765-43210", "91"), "919876543210")
		self.assertEqual(n("0091 9876543210", "91"), "919876543210")
		self.assertEqual(n("971501234567", "91"), "971501234567")
		self.assertIsNone(n("12345", "91"))
		self.assertIsNone(n("", "91"))
		self.assertIsNone(n(None, "91"))

	def test_extract_variables(self):
		self.assertEqual(whatomate.extract_variables("Hi {{1}}, see you on {{ 2 }}. {{1}}"), ["1", "2"])
		self.assertEqual(whatomate.extract_variables("Hello {{name}}", "Venue {{venue}}"), ["name", "venue"])
		self.assertEqual(whatomate.extract_variables("No variables", None), [])

	def test_parse_template_shapes(self):
		values = whatomate._parse_template(
			template_json("x", "Hi {{1}}", header={"type": "text", "text": "Hello {{1}}"},
				footer="ITO", sample_values=["Ravi"])
		)
		self.assertEqual(values["header_type"], "TEXT")
		self.assertEqual(values["header_text"], "Hello {{1}}")
		self.assertEqual(values["footer"], "ITO")
		self.assertEqual(values["samples"], {"1": "Ravi"})

	def test_parse_real_whatomate_shape(self):
		# As returned by connect.itointernal.com on 7 Dec 2026
		values = whatomate._parse_template(
			template_json("exam", "Dear {{student_name}}", header_type="IMAGE", header_content="4:aGFuZGxl:xyz",
				footer_content="", sample_values=[{"component": "body", "index": 1, "value": "student_name"}])
		)
		self.assertEqual(values["header_type"], "IMAGE")
		self.assertEqual(values["header_text"], "")  # a media handle, not text
		self.assertEqual(values["samples"], {"1": "student_name"})

	def test_unwrap_list(self):
		items = [{"name": "a"}]
		self.assertEqual(whatomate._unwrap_list(items), items)
		self.assertEqual(whatomate._unwrap_list({"templates": items}), items)
		self.assertEqual(whatomate._unwrap_list({"data": {"templates": items, "total": 1}}), items)


class WhatomateTestBase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		s = frappe.get_single("Whatomate Settings")
		s.update({"enabled": 1, "base_url": "https://wa.example.test/", "account_name": "Test Account",
			"default_country_code": "91", "auto_sync": 0, "api_key": "whm_test_key_not_real"})
		s.save(ignore_permissions=True)


class TestTemplateSync(WhatomateTestBase):
	def setUp(self):
		frappe.db.delete("Whatomate Template Variable", {"parenttype": "Whatomate Template"})
		frappe.db.delete("Whatomate Template")

	def _sync(self, templates):
		def fake(method, url, **kwargs):
			if url.endswith("/api/templates/sync"):
				return response({"message": "ok"})
			return response({"templates": templates if kwargs["params"]["page"] == 1 else []})

		with patch(REQUEST, side_effect=fake) as mocked:
			result = whatomate.sync_templates()
		return result, mocked

	def test_sync_creates_updates_and_keeps_mapping(self):
		result, mocked = self._sync([template_json("event_invite", "Hi {{1}}, event on {{2}}")])
		self.assertEqual(result["created"], 1)
		headers = mocked.call_args.kwargs["headers"]
		self.assertEqual(headers["X-API-Key"], "whm_test_key_not_real")

		name = frappe.db.get_value("Whatomate Template", {"template_name": "event_invite"})
		doc = frappe.get_doc("Whatomate Template", name)
		self.assertEqual([r.variable for r in doc.variables], ["1", "2"])
		doc.variables[0].value = "{{ doc.full_name }}"
		doc.save(ignore_permissions=True)

		# Body changes: {{2}} stays, {{3}} is new, mapping of {{1}} is kept
		result, _ = self._sync([template_json("event_invite", "Hi {{1}}, event on {{2}} at {{3}}")])
		self.assertEqual(result["updated"], 1)
		doc.reload()
		self.assertEqual([r.variable for r in doc.variables], ["1", "2", "3"])
		self.assertEqual(doc.variables[0].value, "{{ doc.full_name }}")

	def test_sync_turns_off_missing_templates(self):
		self._sync([template_json("a", "A"), template_json("b", "B")])
		result, _ = self._sync([template_json("a", "A")])
		self.assertEqual(result["deactivated"], 1)
		self.assertEqual(frappe.db.get_value("Whatomate Template", {"template_name": "b"}, "active"), 0)

	def test_empty_result_turns_nothing_off(self):
		self._sync([template_json("a", "A")])
		result, _ = self._sync([])
		self.assertEqual(result["deactivated"], 0)
		self.assertEqual(frappe.db.get_value("Whatomate Template", {"template_name": "a"}, "active"), 1)

	def test_refresh_failure_still_syncs(self):
		def fake(method, url, **kwargs):
			if url.endswith("/api/templates/sync"):
				return response({"error": "forbidden"}, status=403)
			return response({"templates": [template_json("a", "A")] if kwargs["params"]["page"] == 1 else []})

		with patch(REQUEST, side_effect=fake):
			result = whatomate.sync_templates()
		self.assertEqual(result["created"], 1)
		self.assertIn("403", result["refresh_error"])


class TestWhatsAppSend(WhatomateTestBase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		t = frappe.get_doc({"doctype": "Whatomate Template", "template_name": f"wa_test_{frappe.generate_hash(length=6)}",
			"language": "en", "status": "APPROVED", "active": 1, "body": "Hi {{1}}, see you at {{2}}",
			"variables": [{"variable": "1", "value": "{{ doc.full_name }}"},
				{"variable": "2", "value": "{{ event.venue_name }}"}]})
		cls.template = t.insert(ignore_permissions=True)

	def setUp(self):
		# A new event per test, so registrations made by other tests are not counted.
		self.event = frappe.get_doc({"doctype": "ITO Event", "event_name": f"WA Test {frappe.generate_hash(length=6)}",
			"status": "Draft", "venue_name": "Test Hall", "event_date": "2026-12-20"}).insert(ignore_permissions=True)

	def registration(self, status="Approve", mobile=None):
		mobile = mobile if mobile is not None else "9" + str(int(frappe.generate_hash(length=8), 16) % 10**9).zfill(9)
		return frappe.get_doc({"doctype": "Web Forms Registration", "event": self.event.name,
			"full_name": "Ravi Kumar", "mobile_number": mobile, "status": status}).insert(ignore_permissions=True)

	def logs(self, reg):
		return frappe.get_all(LOG, filters={"reference_name": reg.name}, fields=["name", "status", "params", "phone", "error"])

	def test_send_for_event_skips_and_resend(self):
		ok = self.registration()
		self.registration(status="Reject")
		no_phone = self.registration(mobile="123")

		res = whatsapp_outputs.queue_for_event(self.event.name, self.template.name)
		self.assertIn(ok.name, res["queued"])
		reasons = {s["name"]: s["reason"] for s in res["skipped"]}
		self.assertEqual(reasons[no_phone.name], "No valid mobile number")
		self.assertEqual(len(res["queued"]) + len(res["skipped"]), 2)  # the rejected one is not even considered

		log = self.logs(ok)[0]
		self.assertEqual(log.status, "Queued")
		self.assertEqual(json.loads(log.params), {"1": "Ravi Kumar", "2": "Test Hall"})
		self.assertTrue(log.phone.startswith("91"))

		again = whatsapp_outputs.queue_for_event(self.event.name, self.template.name)
		self.assertNotIn(ok.name, again["queued"])
		self.assertIn({"name": ok.name, "reason": "Already sent"}, again["skipped"])

		forced = whatsapp_outputs.queue_for_event(self.event.name, self.template.name, resend=1)
		self.assertIn(ok.name, forced["queued"])

	def test_unapproved_registration_is_blocked(self):
		reg = self.registration(status="Reject")
		with self.assertRaises(frappe.ValidationError):
			whatsapp_outputs.send_for_registration(reg.name, self.template.name)

	def test_override_and_empty_variable(self):
		reg = self.registration()
		whatsapp_outputs.send_for_registration(reg.name, self.template.name, overrides={"2": "Main Hall"})
		self.assertEqual(json.loads(self.logs(reg)[0].params)["2"], "Main Hall")

		reg2 = self.registration()
		res = whatsapp_outputs.bulk_send([reg2.name], self.template.name, overrides={"2": "{{ event.details.missing }}"})
		self.assertEqual(res["queued"], [])
		self.assertIn("empty", res["skipped"][0]["reason"])
		self.assertEqual(self.logs(reg2)[0].status, "Skipped")

	def test_send_one_success_and_failure(self):
		reg = self.registration()
		log_name = whatsapp_outputs.send_for_registration(reg.name, self.template.name)
		with patch(REQUEST, return_value=response({"data": {"message_id": "wamid.123"}})) as mocked:
			whatsapp_outputs.send_one(log_name)
		payload = mocked.call_args.kwargs["json"]
		self.assertEqual(payload["template_name"], self.template.template_name)
		self.assertEqual(payload["account_name"], "Test Account")
		self.assertEqual(payload["template_params"], {"1": "Ravi Kumar", "2": "Test Hall"})
		log = frappe.get_doc(LOG, log_name)
		self.assertEqual((log.status, log.message_id), ("Sent", "wamid.123"))

		log_name = whatsapp_outputs.send_for_registration(reg.name, self.template.name)
		with patch(REQUEST, return_value=response({"error": "invalid number"}, status=400)):
			whatsapp_outputs.send_one(log_name)
		log = frappe.get_doc(LOG, log_name)
		self.assertEqual(log.status, "Failed")
		self.assertIn("invalid number", log.error)
		self.assertNotIn("whm_test_key_not_real", log.error + (log.response or ""))

	def test_preview_fills_variables(self):
		reg = self.registration()
		p = whatsapp_outputs.preview(self.template.name, docname=reg.name)
		self.assertEqual(p["body"], "Hi Ravi Kumar, see you at Test Hall")
		self.assertIsNone(p["error"])


class TestDocumentWhatsApp(WhatomateTestBase):
	"""Sends from any doctype listed in Whatomate Settings > Send WhatsApp From (here Contact and ToDo)."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		s = frappe.get_single("Whatomate Settings")
		s.set("enabled_doctypes", [
			{"document_type": "Contact", "enabled": 1, "use_contacts": 0},
			{"document_type": "ToDo", "enabled": 1, "use_contacts": 1},
		])
		s.save(ignore_permissions=True)
		t = frappe.get_doc({"doctype": "Whatomate Template", "template_name": f"wa_doc_{frappe.generate_hash(length=6)}",
			"language": "en", "status": "APPROVED", "active": 1, "body": "Dear {{1}}, from {{2}}",
			"variables": [{"variable": "1", "value": "{{ recipient_name }}"},
				{"variable": "2", "value": "{{ doc.company_name }}"}]})
		cls.template = t.insert(ignore_permissions=True)
		pdf = frappe.get_doc({"doctype": "Whatomate Template", "template_name": f"wa_pdf_{frappe.generate_hash(length=6)}",
			"language": "en", "status": "APPROVED", "active": 1, "header_type": "DOCUMENT", "body": "Your file"})
		cls.pdf_template = pdf.insert(ignore_permissions=True)

	def contact(self, **kw):
		return frappe.get_doc({"doctype": "Contact", "first_name": "Asha", "last_name": "Rao", **kw}).insert(ignore_permissions=True)

	def test_settings_detect_and_reject(self):
		rows = {r.document_type: r for r in frappe.get_single("Whatomate Settings").enabled_doctypes}
		meta = frappe.get_meta("Contact")
		self.assertIn(rows["Contact"].mobile_field, [f for f, _ in whatsapp_documents.phone_fields(meta)])
		self.assertIsNone(rows["ToDo"].mobile_field)
		self.assertEqual(sorted(whatsapp_documents.enabled_doctypes()), ["Contact", "ToDo"])

		for bad in (
			[{"document_type": "Web Forms Registration"}],  # has its own button
			[{"document_type": "Contact"}, {"document_type": "Contact"}],  # twice
			[{"document_type": "Contact Phone"}],  # child table
			[{"document_type": "Contact", "mobile_field": "no_such_field"}],
			[{"document_type": "ToDo", "use_contacts": 0}],  # no phone at all
		):
			s = frappe.get_single("Whatomate Settings")
			s.set("enabled_doctypes", bad)
			with self.assertRaises(frappe.ValidationError, msg=bad):
				s.save(ignore_permissions=True)
			frappe.clear_last_message()

	def test_recipients_own_fields_and_linked_contacts(self):
		c = self.contact(phone_nos=[{"phone": "98765 43210", "is_primary_mobile_no": 1},
			{"phone": "+91 9876543210", "is_primary_phone": 1}])
		data = whatsapp_documents.get_dialog_data("Contact", c.name)
		self.assertEqual([r["phone"] for r in data["recipients"]], ["919876543210"])  # same number once
		self.assertEqual(data["recipients"][0]["display"], "+91 98765 43210")
		self.assertIn(self.template.name, [t.name for t in data["templates"]])

		todo = frappe.get_doc({"doctype": "ToDo", "description": "Call back"}).insert(ignore_permissions=True)
		self.contact(phone_nos=[{"phone": "9123456780", "is_primary_mobile_no": 1}], links=[{"link_doctype": "ToDo", "link_name": todo.name}])
		got = whatsapp_documents.get_dialog_data("ToDo", todo.name)["recipients"]
		self.assertEqual([(r["phone"], r["name"], r["source"]) for r in got], [("919123456780", "Asha Rao", "Contact")])

	def test_prepare_fills_what_fits(self):
		c = self.contact(company_name="Sunrise School")
		t = whatsapp_documents.prepare_template("Contact", c.name, self.template.name, recipient_name="Asha Rao")
		self.assertEqual({v["variable"]: v["value"] for v in t["variables"]}, {"1": "Asha Rao", "2": "Sunrise School"})

		todo = frappe.get_doc({"doctype": "ToDo", "description": "x"}).insert(ignore_permissions=True)
		t = whatsapp_documents.prepare_template("ToDo", todo.name, self.template.name, recipient_name="Ravi")
		self.assertEqual(t["variables"][1]["value"], "")  # ToDo has no company_name: left for the user

	def test_send_message_queues_plain_text(self):
		c = self.contact()
		res = whatsapp_documents.send_message("Contact", c.name, self.template.name, "9876543210",
			values={"1": "Asha", "2": "{{ 7 * 7 }}"}, recipient_name="Asha Rao")
		self.assertEqual(res["phone"], "+91 98765 43210")
		log = frappe.get_doc(LOG, res["log"])
		self.assertEqual((log.status, log.reference_doctype, log.reference_name, log.recipient_name),
			("Queued", "Contact", c.name, "Asha Rao"))
		self.assertEqual(json.loads(log.params), {"1": "Asha", "2": "{{ 7 * 7 }}"})  # typed text is never run as Jinja

		with self.assertRaises(frappe.ValidationError):
			whatsapp_documents.send_message("Contact", c.name, self.template.name, "9876543210", values={"1": "Asha"})
		with self.assertRaises(frappe.ValidationError):
			whatsapp_documents.send_message("Contact", c.name, self.template.name, "12345", values={"1": "a", "2": "b"})
		note = frappe.get_doc({"doctype": "Note", "title": f"n {frappe.generate_hash(length=5)}"}).insert(ignore_permissions=True)
		with self.assertRaises(frappe.ValidationError):  # not listed in settings
			whatsapp_documents.send_message("Note", note.name, self.template.name, "9876543210", values={"1": "a", "2": "b"})
		frappe.clear_last_message()

	def test_header_file_rules_and_multipart_send(self):
		c = self.contact()
		with self.assertRaises(frappe.ValidationError):  # document header needs a file
			whatsapp_documents.send_message("Contact", c.name, self.pdf_template.name, "9876543210")
		with self.assertRaises(frappe.ValidationError):  # PDF of the record is off for Contact
			whatsapp_documents.send_message("Contact", c.name, self.pdf_template.name, "9876543210", header_source="Document PDF")
		other = self.contact()
		stray = frappe.get_doc({"doctype": "File", "file_name": "stray.pdf", "content": tiny_pdf(),
			"attached_to_doctype": "Contact", "attached_to_name": other.name, "is_private": 1}).insert(ignore_permissions=True)
		with self.assertRaises(frappe.ValidationError):  # a file of another record
			whatsapp_documents.send_message("Contact", c.name, self.pdf_template.name, "9876543210",
				header_source="File", header_file=stray.file_url)
		frappe.clear_last_message()

		pdf_bytes = tiny_pdf()
		mine = frappe.get_doc({"doctype": "File", "file_name": "brochure.pdf", "content": pdf_bytes,
			"attached_to_doctype": "Contact", "attached_to_name": c.name, "is_private": 1}).insert(ignore_permissions=True)
		res = whatsapp_documents.send_message("Contact", c.name, self.pdf_template.name, "9876543210",
			header_source="File", header_file=mine.file_url)
		with patch(REQUEST, return_value=response({"data": {"id": "m-1"}})) as mocked:
			whatsapp_outputs.send_one(res["log"])
		kwargs = mocked.call_args.kwargs
		self.assertNotIn("json", kwargs)
		self.assertEqual(kwargs["files"]["header_file"][:2], ("brochure.pdf", pdf_bytes))
		self.assertEqual(kwargs["data"]["header_media_filename"], "brochure.pdf")
		self.assertEqual(json.loads(kwargs["data"]["template_params"]), {})
		self.assertEqual(frappe.db.get_value(LOG, res["log"], "status"), "Sent")
		notes = frappe.get_all("Comment", filters={"reference_doctype": "Contact", "reference_name": c.name,
			"comment_type": "Info"}, pluck="content")
		self.assertTrue(any("WhatsApp sent" in n and res["log"] in n for n in notes))

	def test_registration_header_rules(self):
		img = frappe.get_doc({"doctype": "Whatomate Template", "template_name": f"wa_img_{frappe.generate_hash(length=6)}",
			"language": "en", "status": "APPROVED", "active": 1, "header_type": "IMAGE", "body": "Offer"}).insert(ignore_permissions=True)
		with self.assertRaises(frappe.ValidationError):  # image header, no image chosen
			whatsapp_outputs.check_header(img)
		with self.assertRaises(frappe.ValidationError):  # document header without a PDF chosen
			whatsapp_outputs.check_header(self.pdf_template)
		self.assertIsNone(whatsapp_outputs.check_header(self.template))

		pdf = frappe.get_doc({"doctype": "File", "file_name": "notes.pdf", "content": tiny_pdf(), "is_private": 1}).insert(ignore_permissions=True)
		with self.assertRaises(frappe.ValidationError):  # a PDF is not an image
			whatsapp_outputs.check_header(img, header_file=pdf.file_url)
		pdf.db_set("owner", "Guest")  # someone else's unattached file
		with self.assertRaises(frappe.ValidationError):
			whatsapp_outputs.check_header(self.pdf_template, header_file=pdf.file_url)
		frappe.clear_last_message()

	def test_bulk_send_with_image(self):
		img = frappe.get_doc({"doctype": "Whatomate Template", "template_name": f"wa_img_{frappe.generate_hash(length=6)}",
			"language": "en", "status": "APPROVED", "active": 1, "header_type": "IMAGE", "body": "Offer"}).insert(ignore_permissions=True)
		event = frappe.get_doc({"doctype": "ITO Event", "event_name": f"WA Img {frappe.generate_hash(length=6)}",
			"status": "Draft", "venue_name": "Hall", "event_date": "2026-12-20"}).insert(ignore_permissions=True)
		reg = frappe.get_doc({"doctype": "Web Forms Registration", "event": event.name, "full_name": "Ravi Kumar",
			"mobile_number": "9876501234", "status": "Approve"}).insert(ignore_permissions=True)
		banner = frappe.get_doc({"doctype": "File", "file_name": "banner.png", "content": PNG, "is_private": 1,
			"attached_to_doctype": "ITO Event", "attached_to_name": event.name}).insert(ignore_permissions=True)

		listed = whatsapp_outputs.get_header_files("IMAGE", docname=reg.name)
		self.assertEqual([f.file_url for f in listed["files"]], [banner.file_url])

		res = whatsapp_outputs.bulk_send([reg.name], img.name, header_file=banner.file_url)
		self.assertEqual(res["queued"], [reg.name])
		log = frappe.get_all(LOG, filters={"reference_name": reg.name, "template": img.name},
			fields=["header_source", "header_file", "header_file_name"])[0]
		self.assertEqual((log.header_source, log.header_file, log.header_file_name), ("File", banner.file_url, "banner.png"))


class TestDeliveryStatus(WhatomateTestBase):
	def test_refresh_follows_whatsapp_status(self):
		t = frappe.get_doc({"doctype": "Whatomate Template", "template_name": f"wa_st_{frappe.generate_hash(length=6)}",
			"language": "en", "status": "APPROVED", "active": 1, "body": "Hello"}).insert(ignore_permissions=True)
		contact = frappe.get_doc({"doctype": "Contact", "first_name": "Status"}).insert(ignore_permissions=True)
		logs = []
		for mid in ("m-read", "m-failed", "m-pending"):
			log = whatsapp_outputs.new_log("Contact", contact.name, t, "919876543210", "Queued")
			with patch(REQUEST, return_value=response({"data": {"id": mid, "contact_id": "c-1", "status": "pending"}})):
				whatsapp_outputs.send_one(log.name)
			logs.append(log.name)
		self.assertEqual(frappe.db.get_value(LOG, logs[0], "status"), "Sent")

		def fake(method, url, **kwargs):
			self.assertTrue(url.endswith("/api/contacts/c-1/messages"))
			return response({"data": {"has_more": False, "messages": [
				{"id": "m-read", "status": "read", "wamid": "wamid.R"},
				{"id": "m-failed", "status": "failed", "wamid": "wamid.F", "error_message": "Invalid number"},
				{"id": "m-pending", "status": "pending"},
			]}})

		with patch(REQUEST, side_effect=fake):
			changed = whatsapp_outputs.refresh_statuses(logs)
		self.assertEqual(changed, 2)
		read, failed, pending = (frappe.get_doc(LOG, n) for n in logs)
		self.assertEqual((read.status, read.wamid), ("Read", "wamid.R"))
		self.assertEqual((failed.status, failed.error), ("Failed", "Invalid number"))
		self.assertEqual(pending.status, "Sent")
		notes = frappe.get_all("Comment", filters={"reference_doctype": "Contact", "reference_name": contact.name,
			"comment_type": "Info"}, pluck="content")
		self.assertTrue(any("WhatsApp failed" in n and failed.name in n for n in notes))


class TestFailureFollowup(WhatomateTestBase):
	CAP = "In order to maintain a healthy ecosystem engagement, the message failed to be delivered."
	EXPERIMENT = "Failed to send message because this user's phone number is part of an experiment"

	def _failed_log(self, meta_error, header=None):
		t = frappe.get_doc({"doctype": "Whatomate Template", "template_name": f"wa_fu_{frappe.generate_hash(length=6)}",
			"language": "en", "status": "APPROVED", "active": 1, "category": "MARKETING", "header_type": "TEXT",
			"header_text": "Pass for {{1}}", "body": "Dear *{{1}}*,\nSee you.",
			"variables": [{"variable": "1", "value": "{{ doc.first_name }}"}]}).insert(ignore_permissions=True)
		contact = frappe.get_doc({"doctype": "Contact", "first_name": "Asha",
			"email_ids": [{"email_id": "asha.fu@example.com", "is_primary": 1}]}).insert(ignore_permissions=True)
		log = whatsapp_outputs.new_log("Contact", contact.name, t, "919876543210", "Queued", params={"1": "Asha"},
			**(header or {}))
		with patch(REQUEST, return_value=response({"data": {"id": "m-x", "contact_id": "c-x", "status": "pending"}})):
			whatsapp_outputs.send_one(log.name)
		messages = {"data": {"has_more": False, "messages": [{"id": "m-x", "status": "failed", "error_message": meta_error}]}}
		with patch(REQUEST, return_value=response(messages)):
			whatsapp_outputs.refresh_statuses([log.name])
		return frappe.get_doc(LOG, log.name)

	def test_meta_errors_are_explained(self):
		self.assertEqual(whatsapp_outputs.meta_block(self.CAP), whatsapp_outputs.MARKETING_LIMIT)
		self.assertEqual(whatsapp_outputs.meta_block(self.EXPERIMENT), whatsapp_outputs.META_EXPERIMENT)
		self.assertIsNone(whatsapp_outputs.meta_block("invalid number"))

		capped = self._failed_log(self.CAP)
		self.assertEqual((capped.status, capped.meta_block), ("Failed", "Marketing limit"))
		self.assertTrue(capped.retry_after)
		self.assertIn("Retry after", capped.error)
		self.assertIn(self.CAP, capped.error)  # Meta's own words are kept

		test_group = self._failed_log(self.EXPERIMENT)
		self.assertEqual(test_group.meta_block, "Meta experiment")
		self.assertIn("retrying will not help", test_group.error)
		self.assertFalse(test_group.retry_after)

	def test_retry_rules(self):
		from ito_customization.ito_customization.doc_events import whatsapp_followup as fu

		capped = self._failed_log(self.CAP)
		with self.assertRaises(frappe.ValidationError):
			fu.retry_message(capped.name)  # too early
		frappe.clear_last_message()

		with self.assertRaises(frappe.ValidationError):
			fu.retry_message(self._failed_log(self.EXPERIMENT).name)  # never works
		frappe.clear_last_message()

		capped.db_set("retry_after", frappe.utils.add_to_date(frappe.utils.now_datetime(), hours=-1))
		new = fu.retry_message(capped.name)
		retry = frappe.get_doc(LOG, new)
		self.assertEqual((retry.status, retry.retry_of, retry.params, retry.phone), ("Queued", capped.name, capped.params, capped.phone))
		self.assertEqual(frappe.db.get_value(LOG, capped.name, "retried_as"), new)
		with self.assertRaises(frappe.ValidationError):
			fu.retry_message(capped.name)  # only once
		frappe.clear_last_message()

		res = fu.bulk_retry([capped.name])
		self.assertEqual(res["queued"], [])
		self.assertIn("Already retried", res["skipped"][0]["reason"])

	def test_email_fallback(self):
		from ito_customization.ito_customization.doc_events import whatsapp_followup as fu

		banner = frappe.get_doc({"doctype": "File", "file_name": "pass.png", "content": PNG, "is_private": 1}).insert(ignore_permissions=True)
		log = self._failed_log(self.EXPERIMENT, header={"header_source": "File", "header_file": banner.file_url,
			"header_file_name": "pass.png"})

		data = fu.get_email_fallback(log.name)
		self.assertEqual(data["emails"], ["asha.fu@example.com"])
		self.assertEqual(data["subject"], "Pass for Asha")
		self.assertIn("Dear <b>Asha</b>,<br>See you.", data["message"])
		self.assertEqual(data["attachment"], "pass.png")

		with patch("frappe.sendmail") as sendmail:
			used = fu.send_email_fallback(log.name, "asha.fu@example.com", "Your pass")
		self.assertEqual(used, "asha.fu@example.com")
		kwargs = sendmail.call_args.kwargs
		self.assertEqual((kwargs["recipients"], kwargs["subject"]), (["asha.fu@example.com"], "Your pass"))
		self.assertEqual(kwargs["attachments"][0]["fname"], "pass.png")
		self.assertEqual(kwargs["attachments"][0]["fcontent"], PNG)
		self.assertEqual(frappe.db.get_value(LOG, log.name, "emailed_to"), "asha.fu@example.com")

		with patch("frappe.sendmail"):
			res = fu.bulk_email_fallback([log.name])
		self.assertIn("Already emailed", res["skipped"][0]["reason"])

		with self.assertRaises(frappe.ValidationError):
			fu.send_email_fallback(log.name, "not-an-email")
		frappe.clear_last_message()


class TestMappingAndBulk(WhatomateTestBase):
	"""Variables filled from each record's fields, bulk sends from a list, and sends to an uploaded sheet."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		s = frappe.get_single("Whatomate Settings")
		s.set("enabled_doctypes", [{"document_type": "Contact", "enabled": 1, "use_contacts": 0}])
		s.save(ignore_permissions=True)

	def setUp(self):
		self.t = frappe.get_doc({"doctype": "Whatomate Template", "template_name": f"wa_map_{frappe.generate_hash(length=6)}",
			"language": "en", "status": "APPROVED", "active": 1, "category": "UTILITY",
			"body": "Dear {{1}},\nCompany Name: {{2}}\nFrom {{3}}",
			"variables": [{"variable": "1"}, {"variable": "2"}, {"variable": "3"}]}).insert(ignore_permissions=True)

	def contact(self, first, phone=None, company=None):
		return frappe.get_doc({"doctype": "Contact", "first_name": first, "company_name": company,
			"phone_nos": [{"phone": phone, "is_primary_mobile_no": 1}] if phone else []}).insert(ignore_permissions=True)

	def test_suggest_and_save_mapping(self):
		from ito_customization.ito_customization.doc_events import whatsapp_mapping as wm

		editor = wm.get_mapping_editor(self.t.name, "Contact")
		got = {v["variable"]: v for v in editor["variables"]}
		self.assertEqual((got["1"]["field"], got["1"]["suggested"]), ("full_name", 1))  # "Dear {{1}}"
		self.assertEqual(got["2"]["field"], "company_name")  # "Company Name: {{2}}"
		self.assertFalse(got["3"]["suggested"])

		wm.save_mappings(self.t.name, "Contact", [
			{"variable": "1", "value_type": "Field", "field": "first_name"},
			{"variable": "2", "value_type": "Field", "field": "company_name"},
			{"variable": "3", "value_type": "Fixed Text", "text": "Team ITO"},
		])
		with self.assertRaises(frappe.ValidationError):
			wm.save_mappings(self.t.name, "Contact", [{"variable": "1", "value_type": "Field", "field": "no_such_field"}])
		frappe.clear_last_message()

		t = frappe.get_doc("Whatomate Template", self.t.name)
		c = self.contact("Asha", company="St Paul's")
		self.assertEqual(wm.mapped_values(t, c, wm.context_for(c)), {"1": "Asha", "2": "St Paul's", "3": "Team ITO"})
		self.assertEqual(wm.unmapped(t, "Contact"), [])
		self.assertEqual(wm.unmapped(t, "ToDo"), ["1", "2", "3"])

		todo = frappe.get_doc({"doctype": "ToDo", "description": "x", "date": "2026-11-23"}).insert(ignore_permissions=True)
		self.assertEqual(wm.field_text(todo, "date"), "23 November 2026")

		prepared = whatsapp_documents.prepare_template("Contact", c.name, self.t.name)
		self.assertEqual([v["value"] for v in prepared["variables"]], ["Asha", "St Paul's", "Team ITO"])

	def test_bulk_send_from_list(self):
		from ito_customization.ito_customization.doc_events import whatsapp_mapping as wm

		wm.save_mappings(self.t.name, "Contact", [
			{"variable": "1", "value_type": "Field", "field": "first_name"},
			{"variable": "2", "value_type": "Field", "field": "company_name"},
		])
		ok = self.contact("Asha", "9876500001", "St Paul's")
		no_company = self.contact("Ravi", "9876500002")
		no_phone = self.contact("Meena", company="DPS")
		names = [ok.name, no_company.name, no_phone.name]

		check = whatsapp_documents.bulk_prepare("Contact", names, self.t.name, overrides={"3": "Team ITO"})
		rows = {r["name"]: r for r in check["rows"]}
		self.assertEqual(check["ready"], 1)
		self.assertEqual(check["unmapped"], ["3"])
		self.assertEqual(rows[ok.name]["values"], {"1": "Asha", "2": "St Paul's", "3": "Team ITO"})
		self.assertIn("{{2}}", rows[no_company.name]["reason"])
		self.assertEqual(rows[no_phone.name]["reason"], "No valid mobile number")

		res = whatsapp_documents.bulk_send("Contact", names, self.t.name, overrides={"3": "Team ITO"})
		self.assertEqual(res["queued"], [ok.name])
		self.assertEqual(len(res["skipped"]), 2)
		log = frappe.get_all(LOG, filters={"reference_name": ok.name, "template": self.t.name}, fields=["phone", "params", "recipient_name"])[0]
		self.assertEqual((log.phone, json.loads(log.params)["1"]), ("919876500001", "Asha"))

		again = whatsapp_documents.bulk_prepare("Contact", [ok.name], self.t.name, overrides={"3": "x"})
		self.assertEqual(again["rows"][0]["reason"], "Already got this template")
		self.assertEqual(whatsapp_documents.bulk_prepare("Contact", [ok.name], self.t.name, overrides={"3": "x"}, skip_sent=0)["ready"], 1)

	def test_send_to_uploaded_sheet(self):
		from ito_customization.ito_customization.doc_events import whatsapp_list_send as ls

		csv = "Mobile,Name,{{1}},{{2}},3\n9876500011,Asha,Asha,St Paul's,ITO\n9876500011,Dup,A,B,C\nabc,Bad,A,B,C\n9876500012,Ravi,Ravi,,ITO\n"
		sheet = frappe.get_doc({"doctype": "File", "file_name": "list.csv", "content": csv, "is_private": 1}).insert(ignore_permissions=True)
		check = ls.prepare_list(self.t.name, sheet.file_url)
		self.assertEqual(check["ready"], 1)
		reasons = [r["reason"] for r in check["rows"]]
		self.assertIsNone(reasons[0])
		self.assertIn("Same number", reasons[1])
		self.assertIn("Not a valid mobile", reasons[2])
		self.assertIn("{{2}}", reasons[3])

		res = ls.send_list(self.t.name, sheet.file_url)
		self.assertEqual((res["background"], res["queued"]), (False, ["Row 2"]))
		log = frappe.get_all(LOG, filters={"reference_doctype": "File", "reference_name": sheet.name}, fields=["phone", "recipient_name", "params"])[0]
		self.assertEqual((log.phone, log.recipient_name), ("919876500011", "Asha"))
		self.assertEqual(json.loads(log.params), {"1": "Asha", "2": "St Paul's", "3": "ITO"})

	def test_registration_uses_mapping(self):
		from ito_customization.ito_customization.doc_events import whatsapp_mapping as wm

		wm.save_mappings(self.t.name, "Web Forms Registration", [
			{"variable": "1", "value_type": "Field", "field": "full_name"},
			{"variable": "2", "value_type": "Expression", "text": "{{ event.venue_name }}"},
			{"variable": "3", "value_type": "Fixed Text", "text": "ITO"},
		])
		event = frappe.get_doc({"doctype": "ITO Event", "event_name": f"WA Map {frappe.generate_hash(length=6)}",
			"status": "Draft", "venue_name": "Grand Hall", "event_date": "2026-12-20"}).insert(ignore_permissions=True)
		reg = frappe.get_doc({"doctype": "Web Forms Registration", "event": event.name, "full_name": "Ravi Kumar",
			"mobile_number": "9876501299", "status": "Approve"}).insert(ignore_permissions=True)
		t = frappe.get_doc("Whatomate Template", self.t.name)
		p = whatsapp_outputs.preview(self.t.name, docname=reg.name)
		self.assertEqual(p["params"], {"1": "Ravi Kumar", "2": "Grand Hall", "3": "ITO"})
		p = whatsapp_outputs.preview(self.t.name, docname=reg.name, overrides={"3": "Team ITO", "1": ""})
		self.assertEqual((p["params"]["1"], p["params"]["3"]), ("Ravi Kumar", "Team ITO"))
		self.assertEqual(whatsapp_outputs.get_template_details(t.name)["unmapped"], [])

	def test_sends_go_out_in_batches(self):
		frappe.local.flags.pop("whatsapp_pending", None)
		for i in range(30):
			whatsapp_outputs.enqueue_send(f"LOG-{i}")
		with patch("frappe.enqueue") as enqueue:
			whatsapp_outputs._flush_pending()
		self.assertEqual([len(c.kwargs["log_names"]) for c in enqueue.call_args_list], [25, 5])
		self.assertIsNone(frappe.local.flags.get("whatsapp_pending"))

	def test_pdf_link_variable(self):
		from urllib.parse import parse_qs, urlparse

		from ito_customization.ito_customization.doc_events import whatsapp_mapping as wm

		t = frappe.get_doc({"doctype": "Whatomate Template", "template_name": f"wa_pdf_link_{frappe.generate_hash(length=6)}",
			"language": "en", "status": "APPROVED", "active": 1, "body": "Dear {{1}}, download your pass here: {{2}}",
			"variables": [{"variable": "1"}, {"variable": "2"}]}).insert(ignore_permissions=True)
		got = {v["variable"]: v for v in wm.get_mapping_editor(t.name, "Contact")["variables"]}
		self.assertEqual((got["2"]["value_type"], got["2"]["field"]), ("PDF Link", "pdf:" + wm.print_formats("Contact")[0]))

		wm.save_mappings(t.name, "Contact", [
			{"variable": "1", "value_type": "Field", "field": "first_name"},
			{"variable": "2", "value_type": "PDF Link", "field": "pdf:Standard"},
		])
		with self.assertRaises(frappe.ValidationError):
			wm.save_mappings(t.name, "Contact", [{"variable": "2", "value_type": "PDF Link", "field": "pdf:No Such Format"}])
		frappe.clear_last_message()

		c = self.contact("Asha", "9876500031")
		check = whatsapp_documents.bulk_prepare("Contact", [c.name], t.name)
		self.assertEqual(check["ready"], 1)
		self.assertIn("[link to the Standard PDF", check["rows"][0]["values"]["2"])
		self.assertFalse(frappe.db.exists("Document Share Key", {"reference_doctype": "Contact", "reference_docname": c.name}))

		whatsapp_documents.bulk_send("Contact", [c.name], t.name)
		params = json.loads(frappe.get_all(LOG, filters={"reference_name": c.name, "template": t.name}, pluck="params")[0])
		url = urlparse(params["2"])
		self.assertTrue(url.path.endswith("/api/method/frappe.utils.print_format.download_pdf"))
		query = {k: v[0] for k, v in parse_qs(url.query).items()}
		self.assertEqual((query["doctype"], query["name"]), ("Contact", c.name))
		self.assertNotIn("format", query)  # Standard

		# The key lets someone who is not logged in open the PDF.
		from frappe.www.printview import validate_print_permission

		frappe.set_user("Guest")
		try:
			frappe.form_dict.key = query["key"]
			validate_print_permission(frappe.get_doc("Contact", c.name))
			frappe.form_dict.key = "wrong-key"
			with self.assertRaises(frappe.PermissionError):
				validate_print_permission(frappe.get_doc("Contact", c.name))
		finally:
			frappe.form_dict.pop("key", None)
			frappe.set_user("Administrator")


class TestButtons(WhatomateTestBase):
	"""Dynamic URL buttons ("Download E-Pass"), the E-Pass PDF link, and creating templates from ERP."""

	BUTTONS = [
		{"type": "QUICK_REPLY", "text": "Thanks"},
		{"type": "URL", "text": "Download E-Pass", "url": "https://ito.example.test/epass_pdf?t={{1}}",
			"example": ["https://ito.example.test/epass_pdf?t=abc123"]},
	]

	def _template(self):
		values = whatomate._parse_template(template_json(f"wa_btn_{frappe.generate_hash(length=6)}", "Dear {{1}}, your pass is ready.",
			buttons=self.BUTTONS, sample_values=[{"component": "body", "index": 1, "value": "Asha"}]))
		name, _ = whatomate.upsert_template(values)
		return frappe.get_doc("Whatomate Template", name)

	def test_long_samples_are_cut(self):
		long_example = "https://other.example.test/" + "x" * 300
		values = whatomate._parse_template(template_json(f"wa_long_{frappe.generate_hash(length=6)}", "Hi {{1}}",
			buttons=[{"type": "URL", "text": "Open", "url": "https://ito.example.test/go/{{1}}", "example": [long_example]}],
			sample_values=[{"component": "body", "index": 1, "value": "y" * 500}]))
		name, _ = whatomate.upsert_template(values)
		samples = [v.sample_value for v in frappe.get_doc("Whatomate Template", name).variables]
		self.assertEqual([len(x) for x in samples], [140, 140])

	def test_button_becomes_a_variable_and_is_sent(self):
		t = self._template()
		self.assertEqual([(v.variable, v.sample_value) for v in t.variables], [("1", "Asha"), ("button_2", "abc123")])
		self.assertEqual(whatomate.split_button_params({"1": "A", "button_2": "tok"}), ({"1": "A"}, {"1": "tok"}))

		contact = frappe.get_doc({"doctype": "Contact", "first_name": "Btn"}).insert(ignore_permissions=True)
		log = whatsapp_outputs.new_log("Contact", contact.name, t, "919876543210", "Queued", params={"1": "Asha", "button_2": "tok"})
		with patch(REQUEST, return_value=response({"data": {"id": "m1", "contact_id": "c1"}})) as req:
			whatsapp_outputs.send_one(log.name)
		payload = req.call_args.kwargs["json"]
		self.assertEqual((payload["template_params"], payload["button_params"]), ({"1": "Asha"}, {"1": "tok"}))

	def test_epass_button_mapping_for_registrations(self):
		from ito_customization.ito_customization.doc_events import whatsapp_mapping as wm

		t = self._template()
		got = {v["variable"]: v for v in wm.get_mapping_editor(t.name, "Web Forms Registration")["variables"]}
		self.assertEqual((got["button_2"]["value_type"], got["button_2"]["text"]), ("Expression", wm.EPASS_CODE))
		self.assertEqual(got["button_2"]["button"]["text"], "Download E-Pass")

		wm.save_mappings(t.name, "Web Forms Registration", [
			{"variable": "1", "value_type": "Field", "field": "full_name"},
			{"variable": "button_2", "value_type": "Expression", "text": wm.EPASS_CODE},
		])
		event = frappe.get_doc({"doctype": "ITO Event", "event_name": f"WA Btn {frappe.generate_hash(length=6)}",
			"status": "Draft", "venue_name": "Hall", "event_date": "2026-12-20"}).insert(ignore_permissions=True)
		reg = frappe.get_doc({"doctype": "Web Forms Registration", "event": event.name, "full_name": "Ravi Kumar",
			"mobile_number": "9876501288", "status": "Approve"}).insert(ignore_permissions=True)
		res = whatsapp_outputs.bulk_send([reg.name], t.name)
		self.assertEqual(res["queued"], [reg.name])
		params = json.loads(frappe.get_all(LOG, filters={"reference_name": reg.name}, pluck="params")[0])
		token = frappe.db.get_value("Web Forms Registration", reg.name, "epass_token")
		self.assertTrue(token)
		self.assertEqual(params, {"1": "Ravi Kumar", "button_2": token})

	def test_epass_pdf_download(self):
		from ito_customization.ito_customization.doc_events import epass

		event = frappe.get_doc({"doctype": "ITO Event", "event_name": f"WA Pdf {frappe.generate_hash(length=6)}",
			"status": "Draft", "venue_name": "Hall", "event_date": "2026-12-20"}).insert(ignore_permissions=True)
		reg = frappe.get_doc({"doctype": "Web Forms Registration", "event": event.name, "full_name": "Ravi Kumar",
			"mobile_number": "9876501277", "status": "Approve", "epass_token": "tok_pdf_test_123"}).insert(ignore_permissions=True)
		reg.db_set("e_pass_pdf", None)
		fake = {"fname": "E-Pass-Ravi.pdf", "fcontent": tiny_pdf()}
		frappe.set_user("Guest")
		try:
			with patch("ito_customization.ito_customization.doc_events.event_outputs._make_pdf", return_value=fake), \
				patch("ito_customization.ito_customization.doc_events.event_outputs.find_output", return_value=frappe._dict(print_format="X")):
				epass.download_pdf(t="tok_pdf_test_123")
			self.assertEqual((frappe.response["type"], frappe.response["filename"]), ("pdf", "E-Pass-Ravi.pdf"))
			with self.assertRaises(frappe.DoesNotExistError):
				epass.download_pdf(t="wrong")
		finally:
			frappe.set_user("Administrator")
		self.assertIn("download_pdf?t=tok", epass.pdf_download_url("tok"))

	def test_copy_points_epass_button_to_this_site(self):
		from ito_customization.ito_customization.doc_events import whatsapp_template_builder as tb

		dev_url = "https://dev.example.test/api/method/ito_customization.ito_customization.doc_events.epass.download_pdf?t={{1}}"
		values = whatomate._parse_template(template_json(f"wa_copy_{frappe.generate_hash(length=6)}", "Dear {{1}}",
			buttons=[{"type": "URL", "text": "Download E-Pass", "url": dev_url, "example": [dev_url.replace("{{1}}", "abc")]},
				{"type": "URL", "text": "Website", "url": "https://indiantalent.org"}],
			sample_values=[{"component": "body", "index": 1, "value": "Asha"}]))
		name, _ = whatomate.upsert_template(values)
		buttons = tb.get_builder_defaults(name)["template"]["buttons"]
		self.assertEqual([b["type"] for b in buttons], ["Download E-Pass", "Link"])
		self.assertEqual(buttons[1]["url"], "https://indiantalent.org")

	def test_create_template_with_buttons(self):
		from ito_customization.ito_customization.doc_events import whatsapp_template_builder as tb

		data = {"name": "Bengaluru Event-Pass", "category": "UTILITY", "header_type": "NONE",
			"body": "Dear {{1}}, your pass for {{2}} is ready.", "footer": "Team ITO",
			"samples": [{"variable": "1", "sample": "Asha"}, {"variable": "2", "sample": "ITO Felicitation"}],
			"buttons": [{"type": "Download E-Pass", "text": "Download E-Pass"}, {"type": "Call", "text": "Call us", "phone_number": "9987621382"}]}
		calls = []

		def fake(method, url, **kwargs):
			calls.append((method, url, kwargs.get("json")))
			if url.endswith("/api/templates"):
				return response({"data": {"id": "tpl-1", "status": "DRAFT"}})
			return response({"status": "success", "data": {"status": "PENDING"}})

		with patch(REQUEST, side_effect=fake):
			res = tb.create_template(data)
		self.assertEqual(res, {"name": "bengaluru_event_pass", "id": "tpl-1", "submitted": True, "status": "PENDING"})
		payload = calls[0][2]
		self.assertEqual(payload["sample_values"], [{"component": "body", "index": 1, "value": "Asha"},
			{"component": "body", "index": 2, "value": "ITO Felicitation"}])
		epass_btn, call_btn = payload["buttons"]
		self.assertTrue(epass_btn["url"].startswith("https://") and epass_btn["url"].endswith("download_pdf?t={{1}}"))
		self.assertTrue(epass_btn["example"].endswith(tb.SAMPLE_TOKEN))
		self.assertEqual(call_btn, {"type": "PHONE_NUMBER", "text": "Call us", "phone_number": "+919987621382"})
		self.assertTrue(calls[1][1].endswith("/api/templates/tpl-1/publish"))

		for bad in (
			{**data, "samples": []},  # Meta needs examples
			{**data, "buttons": [{"type": "Link", "text": "Go", "url": "https://x.test/{{1}}/page"}]},  # {{1}} not at the end
			{**data, "buttons": [{"type": "Link", "text": "Go", "url": "https://x.test/{{1}}"}]},  # no example
			{**data, "buttons": [{"type": "Quick Reply", "text": "x" * 26}]},
		):
			with self.assertRaises(frappe.ValidationError):
				tb.build_payload(bad, whatomate.get_settings())
			frappe.clear_last_message()
