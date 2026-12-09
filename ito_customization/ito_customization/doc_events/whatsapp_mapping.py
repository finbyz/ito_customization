"""Which field of a form fills each variable of a WhatsApp template.

A template's "Fill Variables From" table holds one row per (form, variable): a field of that form, fixed
text, or (for admins) a Jinja expression. Every send, single or bulk, fills the variables from the
record with this, so nobody types per-person values. Forms without a row fall back to the template's
Jinja column (Variables (advanced)), which is how the first templates were mapped.

The Map Variables dialog on the template lists the form's fields and suggests a match for each
variable from the words in front of it ("School Code: {{2}}" -> School Code, "Dear {{1}}" -> name).
"""

import re
from urllib.parse import urlencode

import frappe
from frappe.utils import add_days, cint, cstr, format_datetime, formatdate, get_fullname, get_url, strip_html, today

from ito_customization.ito_customization import whatomate

TEMPLATE = whatomate.TEMPLATE
REGISTRATION = "Web Forms Registration"

VALUE_TYPES = (
	"Data", "Select", "Link", "Dynamic Link", "Date", "Datetime", "Time", "Int", "Float", "Currency",
	"Percent", "Small Text", "Text", "Long Text", "Text Editor", "Phone", "Read Only", "Autocomplete",
	"Check", "Rating", "Duration",
)  # fmt: skip

# Values any form has. Stored in the Field column with a leading "__".
SPECIALS = {
	"__title": "Record title (e.g. the customer name)",
	"__first_name": "First word of the record title",
	"__sender": "Name of the user sending it",
	"__today": "Today's date, e.g. 7 December 2026",
	"name": "ID",
}
# Registrations also have their event. Stored as expressions, rendered with the event context.
EVENT_VALUES = {
	"{{ event.event_name }}": "Event name",
	"{{ event.date_long }}": "Event date, e.g. 23 November 2026",
	"{{ event.weekday }}": "Event weekday",
	"{{ event.time_display }}": "Event time, e.g. 10:00 AM – 1:00 PM",
	"{{ event.venue_name }}": "Venue name",
	"{{ event.venue_address }}": "Venue address",
	"{{ event.venue_map_url }}": "Google Maps link of the venue",
	"{{ page_url }}": "Link to the online E-Pass",
	"{{ doc.epass_token }}": "E-Pass code (the end of a Download E-Pass button link)",
}
EPASS_CODE = "{{ doc.epass_token }}"
PDF_LINK = "PDF Link"
PDF_LINK_DAYS = 90  # how long a sent PDF link keeps working
PDF_PREFIX = "pdf:"

PDF_WORDS = {"pdf", "download", "link", "pass", "epass", "certificate", "invoice", "receipt", "here"}
GREETINGS = {"dear", "hi", "hello", "hey", "greetings", "namaste", "respected"}
NAME_FIELDS = (
	"full_name", "first_name", "lead_name", "customer_name", "contact_display", "teacher_name",
	"employee_name", "student_name", "person_name", "title",
)  # fmt: skip


# ----------------------------------------------------------------------------
# Fields of a form
# ----------------------------------------------------------------------------


def field_options(doctype):
	"""[{value, label, group}] for the Map Variables picker."""
	meta = frappe.get_meta(doctype)
	out = []
	for df in meta.fields:
		if df.fieldtype in VALUE_TYPES and df.fieldname and not df.fieldname.startswith("_"):
			out.append({"value": df.fieldname, "label": f"{df.label or df.fieldname} ({df.fieldname})", "group": "Field"})
	out.extend({"value": k, "label": v, "group": "Any form"} for k, v in SPECIALS.items())
	if doctype == REGISTRATION:
		out.extend({"value": k, "label": v, "group": "Event", "expression": 1} for k, v in EVENT_VALUES.items())
	out.extend(
		{"value": PDF_PREFIX + f, "label": f"Link to this record's PDF ({f})", "group": "PDF link", "pdf": 1}
		for f in print_formats(doctype)
	)
	return out


def print_formats(doctype):
	"""Print formats a PDF link can use: the form's own ones, its default first, then Standard."""
	own = frappe.get_all("Print Format", filters={"doc_type": doctype, "disabled": 0}, pluck="name", order_by="name asc")
	default = frappe.get_meta(doctype).default_print_format
	ordered = ([default] if default in own else []) + [f for f in own if f != default]
	return [*ordered, "Standard"]


# ----------------------------------------------------------------------------
# PDF links: WhatsApp can only carry a file in a template's document header, so any other template
# gets a link that opens the record's PDF (no login needed) instead.
# ----------------------------------------------------------------------------


def pdf_link(doc, print_format, preview=False):
	"""A link that opens this record's PDF for anyone who has it, for PDF_LINK_DAYS days.
	preview: a stand-in text, so previews and check tables do not create share keys."""
	if not (frappe.has_permission(doc.doctype, "print", doc=doc) or frappe.has_permission(doc.doctype, "read", doc=doc)):
		return ""
	if preview:
		return f"[link to the {print_format} PDF of {doc.name}]"
	key = doc.get_document_share_key(expires_on=add_days(today(), PDF_LINK_DAYS))
	query = {"doctype": doc.doctype, "name": doc.name, "key": key}
	if print_format and print_format != "Standard":
		query["format"] = print_format
	return f"{get_url()}/api/method/frappe.utils.print_format.download_pdf?{urlencode(query)}"


def field_label(doctype, field):
	if field in SPECIALS:
		return SPECIALS[field]
	df = frappe.get_meta(doctype).get_field(field)
	return (df.label or field) if df else field


def field_text(doc, field):
	"""The field's value as a person would read it: dates spelled out, checkboxes as Yes / No."""
	if field == "__title" or field == "__first_name":
		title = cstr(doc.get_title() or doc.name).strip()
		return title.split(" ")[0] if field == "__first_name" and title else title
	if field == "__sender":
		return get_fullname(frappe.session.user)
	if field == "__today":
		return formatdate(today(), "d MMMM yyyy")
	value = doc.get(field)
	if value in (None, ""):
		return ""
	df = frappe.get_meta(doc.doctype).get_field(field)
	kind = df.fieldtype if df else "Data"
	if kind == "Date":
		return formatdate(value, "d MMMM yyyy")
	if kind == "Datetime":
		return format_datetime(value, "d MMMM yyyy, h:mm a")
	if kind == "Check":
		return "Yes" if value else "No"
	if kind in ("Currency", "Float", "Percent", "Int", "Time", "Duration"):
		return cstr(frappe.format_value(value, df, doc)).strip()
	if kind == "Text Editor":
		return strip_html(cstr(value)).strip()
	return cstr(value).strip()


# ----------------------------------------------------------------------------
# Filling a template for one record
# ----------------------------------------------------------------------------


def _render(source, ctx):
	"""A Jinja value, or "" where it does not apply to this record (e.g. {{ doc.full_name }} on a Lead)."""
	if not source:
		return ""
	try:
		text = frappe.render_template(source, ctx).strip()
	except Exception:
		frappe.clear_last_message()
		return ""
	return "" if "no such element" in text else text


def rows_for(template_doc, doctype):
	return {m.variable: m for m in template_doc.get("mappings") or [] if m.document_type == doctype}


def mapped_values(template_doc, doc, ctx, preview=False):
	"""{variable: text} for this record; "" where nothing fills a variable.
	preview: PDF links are shown as a stand-in instead of being made (see pdf_link)."""
	rows = rows_for(template_doc, doc.doctype)
	out = {}
	for v in template_doc.variables:
		m = rows.get(v.variable)
		if not m:
			out[v.variable] = _render(v.value, ctx)
		elif m.value_type == PDF_LINK:
			out[v.variable] = pdf_link(doc, m.field or "Standard", preview=preview)
		elif m.value_type == "Field":
			out[v.variable] = field_text(doc, m.field) if m.field else ""
		elif m.value_type == "Fixed Text":
			out[v.variable] = (m.text or "").strip()
		else:
			out[v.variable] = _render(m.text, ctx)
	return out


def describe(template_doc, doctype):
	"""{variable: where its value comes from}, for the send dialogs."""
	rows = rows_for(template_doc, doctype)
	out = {}
	for v in template_doc.variables:
		m = rows.get(v.variable)
		if m and m.value_type == "Field":
			out[v.variable] = field_label(doctype, m.field)
		elif m and m.value_type == PDF_LINK:
			out[v.variable] = f"Link to the {m.field or 'Standard'} PDF"
		elif m and m.value_type == "Fixed Text":
			out[v.variable] = f'"{m.text or ""}"'
		elif m:
			out[v.variable] = EVENT_VALUES.get((m.text or "").strip(), m.text or "")
		elif v.value:
			out[v.variable] = v.value
		else:
			out[v.variable] = ""
	return out


def unmapped(template_doc, doctype):
	rows = rows_for(template_doc, doctype)
	return [v.variable for v in template_doc.variables if v.variable not in rows and not v.value]


# ----------------------------------------------------------------------------
# Suggestions
# ----------------------------------------------------------------------------


def _norm(text):
	return re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower()).split()


def _words_before(template_doc, variable):
	"""Up to five words in front of the variable, on the same line."""
	for text in (template_doc.header_text, template_doc.body):
		m = re.search(r"([^\n{}]*)\{\{\s*" + re.escape(variable) + r"\s*\}\}", text or "")
		if m:
			return _norm(m.group(1))[-5:]
	return []


def buttons_by_variable(template_doc):
	return {b["variable"]: b for b in whatomate.button_variables(template_doc.buttons)}


def suggest(template_doc, doctype):
	"""{variable: {value_type, field or text}} for variables with a likely match."""
	meta = frappe.get_meta(doctype)
	fields = [df for df in meta.fields if df.fieldtype in VALUE_TYPES and df.fieldname]
	buttons = buttons_by_variable(template_doc)
	out = {}
	for v in template_doc.variables:
		if v.variable in buttons:
			b = buttons[v.variable]
			if doctype == REGISTRATION and "epass" in (b["url"] + b["text"]).lower().replace("-", "").replace(" ", ""):
				out[v.variable] = {"value_type": "Expression", "text": EPASS_CODE}
			continue
		words = _words_before(template_doc, v.variable)
		guess = None
		named = v.variable if not v.variable.isdigit() else ""
		if named:
			guess = next((df.fieldname for df in fields if df.fieldname == named or _norm(df.label) == _norm(named)), None)
		if not guess and words:
			tail = " ".join(words)
			# The longest field label the words end with: "school code" beats "code".
			best = 0
			for df in fields:
				label = " ".join(_norm(df.label))
				if label and len(label) > best and (tail == label or tail.endswith(" " + label)):
					guess, best = df.fieldname, len(label)
			if not guess and doctype == REGISTRATION:
				for expr, label in EVENT_VALUES.items():
					key = " ".join(_norm(label.split(",")[0]))
					if tail.endswith(key) or (key.startswith("event ") and tail.endswith(key[6:])):
						out[v.variable] = {"value_type": "Expression", "text": expr}
						break
			if not guess and v.variable not in out and any(w in PDF_WORDS for w in words[-2:]):
				out[v.variable] = {"value_type": PDF_LINK, "field": PDF_PREFIX + print_formats(doctype)[0]}
			if not guess and v.variable not in out and words[-1] in GREETINGS:
				guess = next((f for f in NAME_FIELDS if meta.get_field(f)), "__title")
		if guess:
			out[v.variable] = {"value_type": "Field", "field": guess}
	return out


# ----------------------------------------------------------------------------
# Desk API: the Map Variables dialog
# ----------------------------------------------------------------------------


def _mapping_forms():
	from ito_customization.ito_customization.doc_events.whatsapp_documents import enabled_doctypes

	return [REGISTRATION, *enabled_doctypes()]


@frappe.whitelist()
def get_mapping_editor(template, doctype=None):
	"""Variables, the form's fields, the saved mapping and suggestions for the rest."""
	t = frappe.get_doc(TEMPLATE, template)
	t.check_permission("read")
	forms = _mapping_forms()
	doctype = doctype or forms[0]
	saved = rows_for(t, doctype)
	suggestions = suggest(t, doctype)
	buttons = buttons_by_variable(t)
	variables = []
	for v in t.variables:
		b = buttons.get(v.variable)
		m = saved.get(v.variable)
		current = (
			{"value_type": m.value_type, "field": (PDF_PREFIX + (m.field or "Standard")) if m.value_type == PDF_LINK else m.field,
				"text": m.text, "saved": 1}
			if m
			else {**suggestions.get(v.variable, {}), "suggested": int(v.variable in suggestions)}
		)
		variables.append({
			"variable": v.variable, "sample": v.sample_value or "",
			"context": " ".join(_words_before(t, v.variable)),
			"button": {"text": b["text"], "url": b["url"]} if b else None,
			"jinja": v.value or "", **current,
		})  # fmt: skip
	return {"forms": forms, "doctype": doctype, "fields": field_options(doctype), "variables": variables}


@frappe.whitelist()
def save_mappings(template, doctype, rows):
	"""Replace the template's mapping for one form. rows: [{variable, value_type, field, text}]."""
	t = frappe.get_doc(TEMPLATE, template)
	t.check_permission("write")
	if not frappe.db.exists("DocType", doctype):
		frappe.throw(f"{doctype} is not a form.")
	rows = frappe.parse_json(rows) if isinstance(rows, str) else rows
	known = {v.variable for v in t.variables}
	allowed = {o["value"] for o in field_options(doctype) if not o.get("expression")}
	formats = set(print_formats(doctype))

	keep = [m for m in t.get("mappings") or [] if m.document_type != doctype]
	t.set("mappings", keep)
	for r in rows or []:
		variable, kind = r.get("variable"), r.get("value_type") or "Field"
		if variable not in known or kind not in ("Field", "Fixed Text", "Expression", PDF_LINK):
			continue
		field, text = (r.get("field") or "").strip(), (r.get("text") or "").strip()
		if kind == PDF_LINK:
			field = field.removeprefix(PDF_PREFIX) or "Standard"
			if field not in formats:
				frappe.throw(f"{field} is not a print format of {doctype}.")
			text = ""
		elif kind == "Field":
			if not field:
				continue
			if field not in allowed:
				frappe.throw(f"{field} is not a field of {doctype}.")
			text = ""
		elif not text:
			continue
		else:
			field = ""
		t.append("mappings", {
			"document_type": doctype, "variable": variable, "value_type": kind, "field": field, "text": text,
			"field_label": (f"PDF link ({field})" if kind == PDF_LINK else field_label(doctype, field)) if field else "",
		})  # fmt: skip
	t.save()
	return {"saved": len([m for m in t.mappings if m.document_type == doctype])}


@frappe.whitelist()
def preview_mapping(template, doctype, name):
	"""The variables filled from one record with the saved mapping. Sends nothing."""
	t = frappe.get_doc(TEMPLATE, template)
	t.check_permission("read")
	doc = frappe.get_doc(doctype, name)
	doc.check_permission("read")
	values = mapped_values(t, doc, context_for(doc), preview=True)
	return {"values": values, "body": whatomate.VARIABLE_RE.sub(lambda m: values.get(m.group(1)) or m.group(0), t.body or "")}


def context_for(doc, recipient_name=None):
	"""The Jinja context for a record: the event context for a registration, the plain one otherwise."""
	if doc.doctype == REGISTRATION:
		from ito_customization.ito_customization.doc_events.event_outputs import event_for, render_context

		return render_context(doc, event_for(doc), output="WhatsApp")
	from ito_customization.ito_customization.doc_events.whatsapp_documents import render_context

	return render_context(doc, recipient_name)
