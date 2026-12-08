"""Send a WhatsApp template from any document type listed in Whatomate Settings > Send WhatsApp From.

One message to one person, started by a user on the form (Lead, Customer, Teacher, ...). Campaigns stay
in Whatomate, as agreed with ITO. The flow:
  1. get_dialog_data: who can get it (numbers on the record and on its linked Contacts) and the files
     the record has, for templates with an image or document header.
  2. prepare_template: the template's variables, already filled for this record, so the user sees and
     edits plain text, never Jinja.
  3. send_message: checks everything, writes a Whatomate Message Log row and queues the send
     (whatsapp_outputs.send_one, the same job the event sends use).

Values typed in the dialog are sent as plain text. Only the mapping saved on the Whatomate Template
is rendered as Jinja, so a user cannot run template code by typing it into the dialog.
"""

import mimetypes

import frappe
from frappe.utils import cint, formatdate, get_fullname, today

from ito_customization.ito_customization import whatomate
from ito_customization.ito_customization.doc_events.whatsapp_outputs import (
	LOG,
	enqueue_send,
	get_template,
	new_log,
	parse_json,
)

SETTINGS_TABLE = "enabled_doctypes"
CACHE_KEY = "whatomate_enabled_doctypes"
MEDIA_HEADERS = ("IMAGE", "DOCUMENT", "VIDEO")
MAX_CONTACTS = 20

# These already have their own WhatsApp buttons (event audience, approval rules, E-Pass).
OWN_BUTTONS = {
	"Web Forms Registration": "Web Forms Registration already has its own WhatsApp button, under Send.",
	"ITO Event": "ITO Event already has its own Send WhatsApp Notification button.",
}

# Checked in this order when the Mobile Number Field is left empty.
PREFERRED_MOBILE_FIELDS = (
	"whatsapp_no",
	"custom_whatsapp_no",
	"whatsapp_number",
	"custom_whatsapp_number",
	"mobile_no",
	"mobile_number",
	"custom_mobile_no",
	"mobile",
	"phone_number",
	"phone",
	"contact_no",
	"custom_contact_no",
)
PHONE_WORDS = ("mobile", "phone", "whatsapp", "contact_no")
CONTACT_FIELDS = ("custom_whatsapp_no", "mobile_no", "phone")

FILE_KINDS = {
	"DOCUMENT": (".pdf",),
	"IMAGE": (".jpg", ".jpeg", ".png"),
	"VIDEO": (".mp4", ".3gp"),
}


# ----------------------------------------------------------------------------
# Settings
# ----------------------------------------------------------------------------


def phone_fields(meta):
	"""[(fieldname, label)] of fields that may hold a phone number."""
	out = []
	for df in meta.fields:
		if df.fieldtype not in ("Data", "Phone") or df.fieldname.endswith("_ext"):
			continue
		if df.fieldtype == "Phone" or df.options in ("Phone", "Mobile") or any(w in df.fieldname for w in PHONE_WORDS):
			out.append((df.fieldname, df.label or df.fieldname))
	return out


def detect_mobile_field(meta):
	names = [f for f, _ in phone_fields(meta)]
	for name in PREFERRED_MOBILE_FIELDS:
		if name in names:
			return name
	return names[0] if names else None


def validate_settings(settings):
	"""Called from WhatomateSettings.validate: one row per document type, and a usable mobile field."""
	seen = set()
	for row in settings.get(SETTINGS_TABLE) or []:
		dt = row.document_type
		if dt in seen:
			frappe.throw(f"Row {row.idx}: {dt} is listed twice.")
		seen.add(dt)
		if dt in OWN_BUTTONS:
			frappe.throw(f"Row {row.idx}: {OWN_BUTTONS[dt]} Remove it from this table.")

		meta = frappe.get_meta(dt)
		if meta.istable or meta.issingle:
			frappe.throw(f"Row {row.idx}: {dt} is a {'child table' if meta.istable else 'single'} doctype, so it has no records to message.")

		row.mobile_field = (row.mobile_field or "").strip() or detect_mobile_field(meta)
		if row.mobile_field and not meta.has_field(row.mobile_field):
			options = ", ".join(f for f, _ in phone_fields(meta)) or "none found"
			frappe.throw(f"Row {row.idx}: {dt} has no field {row.mobile_field}. Phone fields on it: {options}.")
		if not row.mobile_field and not cint(row.use_contacts):
			frappe.throw(f"Row {row.idx}: {dt} has no phone field. Turn on linked Contacts' numbers, or name the field.")

		if row.print_format and frappe.db.get_value("Print Format", row.print_format, "doc_type") != dt:
			frappe.throw(f"Row {row.idx}: Print Format {row.print_format} is not for {dt}.")
		if not cint(row.attach_pdf):
			row.print_format = None


def clear_cache():
	frappe.cache.delete_value(CACHE_KEY)


def enabled_doctypes():
	"""{doctype: settings row as dict} for the enabled rows. Empty while Whatomate is off."""
	cached = frappe.cache.get_value(CACHE_KEY)
	if cached is not None:
		return cached
	settings = frappe.get_cached_doc(whatomate.SETTINGS)
	rows = {}
	if cint(settings.enabled):
		for row in settings.get(SETTINGS_TABLE) or []:
			if cint(row.enabled) and row.document_type not in OWN_BUTTONS:
				rows[row.document_type] = row.as_dict(no_default_fields=True)
	frappe.cache.set_value(CACHE_KEY, rows)
	return rows


def boot_session(bootinfo):
	"""The form script adds the WhatsApp button to these doctypes."""
	try:
		bootinfo.whatsapp_doctypes = sorted(enabled_doctypes())
	except Exception:
		# Never stop the desk from loading over this.
		frappe.log_error(title="WhatsApp doctypes could not be loaded at boot")
		bootinfo.whatsapp_doctypes = []


def config_for(doctype):
	row = enabled_doctypes().get(doctype)
	if not row:
		frappe.throw(f"WhatsApp is not turned on for {doctype}. Add it in Whatomate Settings > Send WhatsApp From.")
	return frappe._dict(row)


@frappe.whitelist()
def suggest_mobile_field(doctype):
	"""For the settings form: the detected field and every phone-like field of the doctype."""
	frappe.only_for("System Manager")
	meta = frappe.get_meta(doctype)
	return {"detected": detect_mobile_field(meta), "fields": [{"fieldname": f, "label": label} for f, label in phone_fields(meta)]}


# ----------------------------------------------------------------------------
# One record
# ----------------------------------------------------------------------------


def _load(doctype, name, ptype="write"):
	doc = frappe.get_doc(doctype, name)
	doc.check_permission(ptype)
	return doc


def title_of(doc):
	return (doc.get_title() or doc.name or "").strip()


def recipients(doc, row, settings):
	"""Numbers this record can be messaged on, the record's own field first, one entry per number."""
	cc = settings.default_country_code
	meta = frappe.get_meta(doc.doctype)
	labels = dict(phone_fields(meta))
	out, seen = [], set()

	def add(raw, person, source):
		phone = whatomate.normalize_phone(raw, cc)
		if phone and phone not in seen:
			seen.add(phone)
			out.append({"phone": phone, "display": display_phone(phone), "name": person, "source": source})

	title = title_of(doc)
	fields = [row.mobile_field] if row.mobile_field else []
	fields += [f for f in labels if f not in fields]
	for field in fields:
		if doc.get(field):
			add(doc.get(field), title, labels.get(field, field))
	for p in doc.get("phone_nos") or []:  # Contact keeps all its numbers in this table
		add(p.phone, title, "Phone")

	if cint(row.use_contacts):
		contacts = frappe.get_all(
			"Dynamic Link",
			filters={"parenttype": "Contact", "link_doctype": doc.doctype, "link_name": doc.name},
			pluck="parent",
			limit=MAX_CONTACTS,
		)
		for name in contacts:
			contact = frappe.get_doc("Contact", name)
			person = (contact.full_name or name).strip()
			for field in CONTACT_FIELDS:
				if contact.get(field):
					add(contact.get(field), person, "Contact")
			for p in contact.get("phone_nos") or []:
				add(p.phone, person, "Contact")
	return out


def display_phone(phone):
	"""919876543210 -> +91 98765 43210, easier to check by eye."""
	if len(phone) == 12 and phone.startswith("91"):
		return f"+91 {phone[2:7]} {phone[7:]}"
	return f"+{phone}"


def render_context(doc, recipient_name=None):
	"""What a template's variable mapping can use on any document type."""
	person = (recipient_name or title_of(doc)).strip()
	return {
		"doc": doc,
		"title": title_of(doc),
		"recipient_name": person,
		"first_name": person.split(" ")[0] if person else "",
		"sender": get_fullname(frappe.session.user),
		"today": formatdate(today(), "d MMMM yyyy"),
	}


def _try_render(source, ctx):
	"""The mapped value for this record, or "" if it does not apply here (e.g. {{ doc.full_name }} on a Lead)."""
	if not source:
		return ""
	try:
		text = frappe.render_template(source, ctx).strip()
	except Exception:
		frappe.clear_last_message()
		return ""
	# Frappe prints a missing field as "{{ no such element: ... }}": that is no value.
	return "" if "no such element" in text else text


def attached_files(doc):
	return frappe.get_all(
		"File",
		filters={"attached_to_doctype": doc.doctype, "attached_to_name": doc.name, "is_folder": 0},
		fields=["name", "file_name", "file_url"],
		order_by="creation desc",
		limit=50,
	)


def file_fits(file_name, header_type):
	return (file_name or "").lower().endswith(FILE_KINDS.get(header_type, ()))


# ----------------------------------------------------------------------------
# Desk API
# ----------------------------------------------------------------------------


@frappe.whitelist()
def get_dialog_data(doctype, name):
	row = config_for(doctype)
	doc = _load(doctype, name)
	settings = whatomate.get_settings()
	default = row.default_template
	if default and not frappe.db.get_value(whatomate.TEMPLATE, default, "active"):
		default = None
	return {
		"title": title_of(doc),
		"recipients": recipients(doc, row, settings),
		"country_code": settings.default_country_code,
		"default_template": default,
		"attach_pdf": cint(row.attach_pdf),
		"print_format": row.print_format,
		"files": attached_files(doc),
		"templates": frappe.get_all(
			whatomate.TEMPLATE,
			filters={"active": 1, "status": "APPROVED"},
			fields=["name", "template_name", "display_name", "language", "category", "header_type"],
			order_by="template_name asc",
			limit=0,
		),
	}


@frappe.whitelist()
def prepare_template(doctype, name, template, recipient_name=None):
	"""The template with each variable already filled for this record (empty where nothing fits)."""
	config_for(doctype)
	doc = _load(doctype, name)
	t = get_template(template)
	ctx = render_context(doc, recipient_name)
	return {
		"name": t.name,
		"template_name": t.template_name,
		"language": t.language,
		"header_type": (t.header_type or "").upper(),
		"category": (t.category or "").upper(),
		"header_text": t.header_text,
		"body": t.body,
		"footer": t.footer,
		"variables": [
			{"variable": r.variable, "value": _try_render(r.value, ctx), "sample": r.sample_value or ""}
			for r in t.variables
		],
	}


@frappe.whitelist()
def send_message(doctype, name, template, phone, values=None, recipient_name=None, header_source=None, header_file=None):
	"""Queue one template message to one number. Returns {log, phone}."""
	row = config_for(doctype)
	doc = _load(doctype, name)
	settings = whatomate.get_settings()
	t = get_template(template)

	number = whatomate.normalize_phone(phone, settings.default_country_code)
	if not number:
		frappe.throw(f"{phone} is not a valid mobile number. Use 10 digits, or the full number with the country code.")

	values = parse_json(values)
	params = {}
	for r in t.variables:
		text = str(values.get(r.variable) or "").strip()
		if not text:
			frappe.throw(f"Fill in {{{{{r.variable}}}}} before sending.", title="Empty variable")
		params[r.variable] = text

	header = _header(doc, row, t, header_source, header_file)
	log = new_log(
		doctype,
		doc.name,
		t,
		number,
		"Queued",
		params=params,
		recipient_name=(recipient_name or title_of(doc)).strip(),
		**header,
	)
	enqueue_send(log.name)
	return {"log": log.name, "phone": display_phone(number)}


def _header(doc, row, t, source, file_url):
	"""Log fields for the template's header file, or {} for a template without one."""
	kind = (t.header_type or "").upper()
	if kind not in MEDIA_HEADERS:
		return {}
	what = {"DOCUMENT": "a PDF", "IMAGE": "an image (JPG or PNG)", "VIDEO": "a video (MP4)"}[kind]

	if source == "Document PDF":
		if kind != "DOCUMENT" or not cint(row.attach_pdf):
			frappe.throw("This template cannot carry the document PDF.")
		return {
			"header_source": "Document PDF",
			"print_format": row.print_format,
			"header_file_name": f"{frappe.scrub(title_of(doc)).replace('_', '-')[:40] or doc.name}.pdf",
		}

	if source == "File" and file_url:
		file = frappe.db.get_value(
			"File",
			{"file_url": file_url, "attached_to_doctype": doc.doctype, "attached_to_name": doc.name},
			["file_name", "file_url"],
			as_dict=True,
		)
		if not file:
			frappe.throw("Pick a file attached to this record.")
		if not file_fits(file.file_name, kind):
			frappe.throw(f"This template's header needs {what}. {file.file_name} is not one.")
		return {"header_source": "File", "header_file": file.file_url, "header_file_name": file.file_name}

	frappe.throw(f"This template has a {kind.lower()} header. Choose {what} to send with it.")


@frappe.whitelist()
def get_history(doctype, name):
	"""Last WhatsApp messages of this record, for the Message History dialog. Statuses are refreshed first."""
	_load(doctype, name, "read")
	from ito_customization.ito_customization.doc_events.whatsapp_outputs import OPEN, refresh_statuses

	open_logs = frappe.get_all(
		LOG, filters={"reference_doctype": doctype, "reference_name": name, "status": ["in", OPEN]}, pluck="name", limit=20
	)
	if open_logs:
		try:
			refresh_statuses(open_logs)
		except Exception:
			frappe.clear_last_message()
			frappe.log_error(title=f"WhatsApp status check failed for {doctype} {name}")
	return frappe.get_all(
		LOG,
		filters={"reference_doctype": doctype, "reference_name": name},
		fields=[
			"name", "status", "template", "phone", "recipient_name", "sent_by", "creation", "sent_on", "error",
			"meta_block", "retry_after", "retried_as", "emailed_to",
		],  # fmt: skip
		order_by="creation desc",
		limit=20,
	)


def header_file_content(log):
	"""(file name, bytes, mime type) for the log's header file. Raises frappe.ValidationError."""
	if log.header_source == "Document PDF":
		stem = (log.header_file_name or log.reference_name).removesuffix(".pdf")
		pdf = frappe.attach_print(log.reference_doctype, log.reference_name, file_name=stem, print_format=log.print_format or None)
		if not pdf["fname"].endswith(".pdf"):
			frappe.throw("The PDF could not be made. Check Print Settings > Send Print as PDF.")
		return pdf["fname"], pdf["fcontent"], "application/pdf"

	file = frappe.get_doc("File", {"file_url": log.header_file})
	name = log.header_file_name or file.file_name
	return name, file.get_content(), mimetypes.guess_type(name)[0] or "application/octet-stream"
