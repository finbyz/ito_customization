"""Create a WhatsApp template from ERP, with buttons, and submit it to Meta through Whatomate.

Used by "New WhatsApp Template" (Whatomate Template list) and "Copy as New Template" (template form).
An approved template cannot be changed in place without going back to Meta and being unusable while it
waits, so a change is made as a new template; the old one keeps working until the new one is approved.

Whatomate API (shridarpatil/whatomate, internal/handlers/templates.go):
  POST /api/templates                 create a local draft
  POST /api/templates/upload-media    sample file for an IMAGE / DOCUMENT header -> {"handle"}
  POST /api/templates/{id}/publish    submit to Meta (status becomes PENDING)
Once Meta approves it, the hourly sync (or Sync Templates) brings it into ERP.

Buttons: QUICK_REPLY (text), URL (text, url; a dynamic one ends in {{1}} and needs an example), PHONE_NUMBER
(text, phone_number). "Download E-Pass" is a URL button whose link ends with each person's E-Pass code.
"""

import re

import frappe
from frappe.utils import cint

from ito_customization.ito_customization import whatomate

ROLES = ("System Manager", "ITO Event Manager")
CATEGORIES = ("UTILITY", "MARKETING")
HEADERS = ("NONE", "TEXT", "DOCUMENT", "IMAGE")
MAX_BUTTONS = 10
SAMPLE_TOKEN = "a1b2c3d4e5f6a7b8c9d0e1f2"
EPASS_METHOD = "doc_events.epass.download_pdf"
MEDIA_TYPES = {"DOCUMENT": (".pdf",), "IMAGE": (".jpg", ".jpeg", ".png")}


def epass_button_url():
	"""The Download E-Pass link with {{1}} where each person's code goes. Always https for WhatsApp."""
	from ito_customization.ito_customization.doc_events.epass import pdf_download_url

	return re.sub(r"^http://", "https://", pdf_download_url("{{1}}"))


@frappe.whitelist()
def get_builder_defaults(template=None):
	"""Values for the dialog: an existing template to copy (with "_v2" added to its name), or a blank one."""
	frappe.only_for(ROLES)
	out = {"epass_url": epass_button_url(), "categories": CATEGORIES, "template": None}
	if template:
		t = frappe.get_doc(whatomate.TEMPLATE, template)
		samples = {v.variable: v.sample_value or "" for v in t.variables}
		buttons = []
		for b in frappe.parse_json(t.buttons or "[]") or []:
			if not isinstance(b, dict):
				continue
			kind = (b.get("type") or "").upper()
			if kind == "URL" and EPASS_METHOD in (b.get("url") or ""):
				# An E-Pass button copied from another site (e.g. dev) must point to this site's link instead.
				buttons.append({"type": "Download E-Pass", "text": b.get("text") or "Download E-Pass", "url": "", "phone_number": ""})
				continue
			buttons.append({
				"type": {"URL": "Link", "PHONE_NUMBER": "Call"}.get(kind, "Quick Reply"),
				"text": b.get("text") or "", "url": b.get("url") or "", "phone_number": b.get("phone_number") or "",
			})  # fmt: skip
		out["template"] = {
			"name": f"{t.template_name}_v2",
			"language": t.language or "en",
			"category": (t.category or "UTILITY").upper(),
			"header_type": (t.header_type or "NONE").upper() if (t.header_type or "").upper() in HEADERS else "NONE",
			"header_text": t.header_text or "",
			"body": t.body or "",
			"footer": t.footer or "",
			"samples": [{"variable": v, "sample": samples.get(v, "")} for v in whatomate.extract_variables(t.header_text, t.body)],
			"buttons": buttons,
		}
	return out


def clean_name(name):
	"""Whatomate / Meta template names: lowercase letters, digits and underscores."""
	name = re.sub(r"[\s\-]+", "_", (name or "").strip().lower())
	return re.sub(r"[^a-z0-9_]", "", name)[:512]


def build_buttons(rows):
	"""Dialog rows to Whatomate button objects. Raises frappe.ValidationError with a plain message."""
	out = []
	for i, r in enumerate(rows or [], start=1):
		kind, text = r.get("type") or "Quick Reply", (r.get("text") or "").strip()
		if not text:
			frappe.throw(f"Button {i} needs its text, e.g. Download E-Pass.")
		if len(text) > 25:
			frappe.throw(f"Button {i}: WhatsApp allows 25 characters for button text. {text!r} has {len(text)}.")
		if kind == "Download E-Pass":
			out.append({"type": "URL", "text": text, "url": epass_button_url(),
				"example": epass_button_url().replace("{{1}}", SAMPLE_TOKEN)})  # fmt: skip
		elif kind == "Link":
			url = (r.get("url") or "").strip()
			if not re.match(r"^https?://", url):
				frappe.throw(f"Button {i}: the link must start with https://")
			button = {"type": "URL", "text": text, "url": url}
			if "{{" in url:
				if not re.search(r"\{\{\s*1\s*\}\}$", url):
					frappe.throw(f"Button {i}: a changing part is only allowed at the very end of the link, as {{{{1}}}}.")
				sample = (r.get("sample") or "").strip()
				if not sample:
					frappe.throw(f"Button {i}: give an example of the changing part, so Meta can check the link.")
				button["example"] = re.sub(r"\{\{\s*1\s*\}\}$", sample, url)
			out.append(button)
		elif kind == "Call":
			cc = frappe.db.get_single_value(whatomate.SETTINGS, "default_country_code") or "91"
			phone = whatomate.normalize_phone(r.get("phone_number"), cc)
			if not phone:
				frappe.throw(f"Button {i}: give a valid phone number, e.g. 9876543210 or +919876543210.")
			out.append({"type": "PHONE_NUMBER", "text": text, "phone_number": f"+{phone}"})
		else:
			out.append({"type": "QUICK_REPLY", "text": text})
	if len(out) > MAX_BUTTONS:
		frappe.throw(f"WhatsApp allows at most {MAX_BUTTONS} buttons.")
	if sum(1 for b in out if b["type"] == "URL") > 2:
		frappe.throw("WhatsApp allows at most 2 link buttons in one template.")
	return out


def build_payload(data, settings):
	"""The Whatomate create-template body from the dialog values."""
	name = clean_name(data.get("name"))
	if not name:
		frappe.throw("Give the template a name, e.g. bengaluru_event_epass.")
	category = (data.get("category") or "UTILITY").upper()
	if category not in CATEGORIES:
		frappe.throw("Category must be UTILITY or MARKETING.")
	header_type = (data.get("header_type") or "NONE").upper()
	if header_type not in HEADERS:
		frappe.throw("Header must be None, Text, Document or Image.")
	body = (data.get("body") or "").strip()
	if not body:
		frappe.throw("Write the message text.")
	if len(body) > 1024:
		frappe.throw(f"WhatsApp allows 1024 characters in the message. This one has {len(body)}.")
	header_text = (data.get("header_text") or "").strip() if header_type == "TEXT" else ""
	if header_type == "TEXT" and not header_text:
		frappe.throw("Write the header text, or choose no header.")
	if len(whatomate.extract_variables(header_text)) > 1:
		frappe.throw("A text header can have at most one variable.")

	variables = whatomate.extract_variables(header_text, body)
	if variables and not all(v.isdigit() for v in variables):
		frappe.throw("Use numbered variables only: {{1}}, {{2}}, ...")
	samples = {str(r.get("variable")): (r.get("sample") or "").strip() for r in data.get("samples") or []}
	missing = [v for v in variables if not samples.get(v)]
	if missing:
		frappe.throw("Give an example for " + ", ".join("{{" + v + "}}" for v in missing) + ". Meta needs one to approve the template.")

	sample_values = []
	body_vars = whatomate.extract_variables(body)
	for v in body_vars:
		sample_values.append({"component": "body", "index": int(v), "value": samples[v]})
	for v in whatomate.extract_variables(header_text):
		sample_values.append({"component": "header", "index": int(v), "value": samples[v]})

	return {
		"whatsapp_account": settings.account_name,
		"name": name,
		"display_name": name,
		"language": (data.get("language") or "en").strip(),
		"category": category,
		"header_type": header_type,
		"header_content": header_text,
		"body_content": body,
		"footer_content": (data.get("footer") or "").strip(),
		"buttons": build_buttons(data.get("buttons")),
		"sample_values": sample_values,
	}


def _upload_header_sample(file_url, header_type, settings):
	"""Upload the sample file Meta shows for a DOCUMENT / IMAGE header. Returns Meta's handle."""
	if not file_url:
		frappe.throw(f"Attach a sample {'PDF' if header_type == 'DOCUMENT' else 'image'} for the header. Meta needs it to approve the template.")
	file = frappe.get_doc("File", {"file_url": file_url})
	if file.owner != frappe.session.user:
		file.check_permission("read")
	if not (file.file_name or "").lower().endswith(MEDIA_TYPES[header_type]):
		frappe.throw(f"The header sample must be {'a PDF' if header_type == 'DOCUMENT' else 'a JPG or PNG image'}.")
	import mimetypes

	body = whatomate.request(
		"POST",
		"/api/templates/upload-media",
		payload={"account": settings.account_name},
		files={"file": (file.file_name, file.get_content(), mimetypes.guess_type(file.file_name)[0] or "application/octet-stream")},
		settings=settings,
	)
	handle = _find(body, "handle")
	if not handle:
		frappe.throw("Whatomate did not return a handle for the header sample.")
	return handle


def _find(body, key):
	"""body[key], also when Whatomate wraps it in "data" or "template"."""
	if isinstance(body, dict):
		if body.get(key):
			return body[key]
		for wrap in ("data", "template"):
			found = _find(body.get(wrap), key)
			if found:
				return found
	return None


def _template_status(body):
	"""The template's status from a publish response. The top-level "status" is often just "success"."""
	for wrap in ("template", "data"):
		inner = body.get(wrap) if isinstance(body, dict) else None
		if isinstance(inner, dict) and inner.get("status"):
			return str(inner["status"]).upper()
	status = str(body.get("status") or "").upper() if isinstance(body, dict) else ""
	return status if status in ("PENDING", "APPROVED", "REJECTED") else "PENDING"


@frappe.whitelist()
def create_template(data, submit=1):
	"""Create the template in Whatomate and (by default) submit it to Meta. Returns what happened."""
	frappe.only_for(ROLES)
	data = frappe.parse_json(data) if isinstance(data, str) else data
	try:
		return _create(data, cint(submit))
	except whatomate.WhatomateError as e:
		frappe.throw(f"Whatomate did not accept the template: {e}", title="Template not created")


def _create(data, submit):
	settings = whatomate.get_settings()
	payload = build_payload(data, settings)
	if payload["header_type"] in MEDIA_TYPES:
		payload["header_content"] = _upload_header_sample(data.get("header_sample"), payload["header_type"], settings)

	try:
		created = whatomate.request("POST", "/api/templates", payload=payload, settings=settings)
	except whatomate.WhatomateError as e:
		if "409" in str(e):
			frappe.throw(f"A template called {payload['name']} already exists in Whatomate. Choose another name.")
		raise
	template_id = _find(created, "id")
	result = {"name": payload["name"], "id": template_id, "submitted": False, "status": "DRAFT"}
	if submit and template_id:
		try:
			published = whatomate.request("POST", f"/api/templates/{template_id}/publish", settings=settings)
		except whatomate.WhatomateError as e:
			result["error"] = f"Saved in Whatomate as a draft, but Meta did not accept it: {e}"
			return result
		result.update(submitted=True, status=_template_status(published))
	return result
