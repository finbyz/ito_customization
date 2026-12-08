"""What to do with a WhatsApp message that failed: retry it, or send the same message by email.

Meta refuses some MARKETING templates (see whatsapp_outputs.failure_values):
  - Marketing limit: the number has had many marketing messages lately. A retry after about a day works.
  - Meta experiment: the number is in a Meta test group that gets no marketing messages. A retry never works.
Either way the person can still get the message by email, with the same attachment.

Used from the Whatomate Message Log form and list, and from a record's WhatsApp > Message History.
"""

import json
import re

import frappe
from frappe.utils import escape_html, format_datetime, get_datetime, now_datetime, validate_email_address

from ito_customization.ito_customization.doc_events.whatsapp_outputs import (
	LOG,
	META_EXPERIMENT,
	TEMPLATE,
	enqueue_send,
	fill,
	get_template,
	parse_json,
)

BULK_LIMIT = 200
# Fields a retry copies from the failed log, so it sends exactly the same message.
COPY_FIELDS = (
	"template", "phone", "reference_doctype", "reference_name", "event", "recipient_name", "params",
	"header_source", "print_format", "header_file", "header_file_name",
)  # fmt: skip


def _load(name):
	"""The log, if the user may act on the record it was sent from."""
	log = frappe.get_doc(LOG, name)
	if log.reference_doctype and log.reference_name and frappe.db.exists(log.reference_doctype, log.reference_name):
		frappe.has_permission(log.reference_doctype, "write", doc=log.reference_name, throw=True)
	else:
		frappe.only_for("System Manager")
	return log


def _names(names):
	names = parse_json(names) if isinstance(names, str) else names
	names = list(dict.fromkeys(names or []))
	if len(names) > BULK_LIMIT:
		frappe.throw(f"Select at most {BULK_LIMIT} messages at a time.")
	return names


# ----------------------------------------------------------------------------
# Retry
# ----------------------------------------------------------------------------


def retry_block(log):
	"""Why this log cannot be retried now, or None."""
	if log.status != "Failed":
		return "Only failed messages can be retried"
	if log.retried_as:
		return f"Already retried as {log.retried_as}"
	if log.meta_block == META_EXPERIMENT:
		return "Meta never delivers marketing messages to this number. Use a UTILITY template or send it by email"
	if log.retry_after and get_datetime(log.retry_after) > now_datetime():
		return f"Meta usually lifts this limit after a day. Retry after {format_datetime(log.retry_after, 'd MMM, h:mm a')}"
	return None


def _retry(log):
	reason = retry_block(log)
	if reason:
		frappe.throw(reason + ".", title="Cannot retry yet")
	get_template(log.template)  # still approved
	new = frappe.get_doc(
		{"doctype": LOG, "status": "Queued", "retry_of": log.name, "sent_by": frappe.session.user}
		| {f: log.get(f) for f in COPY_FIELDS}
	)
	new.insert(ignore_permissions=True)
	log.db_set("retried_as", new.name)
	enqueue_send(new.name)
	return new.name


@frappe.whitelist()
def retry_message(name):
	"""Send a failed message again, exactly as before. Returns the new log's name."""
	return _retry(_load(name))


@frappe.whitelist()
def bulk_retry(names):
	queued, skipped = [], []
	for name in _names(names):
		try:
			queued.append(_retry(_load(name)))
		except (frappe.ValidationError, frappe.PermissionError) as e:
			frappe.clear_last_message()
			skipped.append({"name": name, "reason": str(e) or "Cannot retry"})
	return {"queued": queued, "skipped": skipped}


# ----------------------------------------------------------------------------
# Send by email instead
# ----------------------------------------------------------------------------


def email_addresses(doc):
	"""Email addresses on the record and on its linked Contacts, the record's own first."""
	found = []

	def add(value):
		for email in validate_email_address(value or "").split(","):
			email = email.strip().lower()
			if email and email not in found:
				found.append(email)

	for df in frappe.get_meta(doc.doctype).fields:
		if df.fieldtype == "Data" and df.options == "Email":
			add(doc.get(df.fieldname))
	for row in doc.get("email_ids") or []:  # Contact keeps all its addresses in this table
		add(row.email_id)
	contacts = frappe.get_all(
		"Dynamic Link",
		filters={"parenttype": "Contact", "link_doctype": doc.doctype, "link_name": doc.name},
		pluck="parent",
		limit=20,
	)
	for name in contacts:
		add(frappe.db.get_value("Contact", name, "email_id"))
	return found


def _whatsapp_to_html(text):
	"""WhatsApp text to email HTML: *bold*, _italic_, ~strike~ and line breaks."""
	html = escape_html(text or "")
	html = re.sub(r"\*([^*\n]+)\*", r"<b>\1</b>", html)
	html = re.sub(r"(?<![\w/])_([^_\n]+)_(?!\w)", r"<i>\1</i>", html)
	html = re.sub(r"~([^~\n]+)~", r"<s>\1</s>", html)
	return html.replace("\n", "<br>")


def _buttons_html(template_doc):
	"""The template's link and call buttons, as plain links (quick replies mean nothing in an email)."""
	try:
		buttons = json.loads(template_doc.buttons or "[]")
	except ValueError:
		return ""
	links = []
	for b in buttons if isinstance(buttons, list) else []:
		if not isinstance(b, dict):
			continue
		text = escape_html(b.get("text") or "")
		if (b.get("type") or "").upper() == "URL" and b.get("url") and "{{" not in b["url"]:
			links.append(f'<a href="{escape_html(b["url"])}">{text or escape_html(b["url"])}</a>')
		elif (b.get("type") or "").upper() == "PHONE_NUMBER" and b.get("phone_number"):
			links.append(f"{text}: {escape_html(b['phone_number'])}")
	return "<p>" + "<br>".join(links) + "</p>" if links else ""


def email_content(log):
	"""(subject, html, attachment file name or None) for the failed message."""
	t = frappe.get_cached_doc(TEMPLATE, log.template)
	params = json.loads(log.params or "{}")
	header = fill(t.header_text, params).strip() if (t.header_type or "").upper() == "TEXT" else ""
	if header:
		subject = header
	elif log.event:
		subject = frappe.db.get_value("ITO Event", log.event, "event_name") or log.event
	else:
		subject = (t.display_name or t.template_name or "").replace("_", " ").strip().capitalize()
	parts = [f"<p>{_whatsapp_to_html(fill(t.body, params))}</p>"]
	if t.footer:
		parts.append(f'<p style="color:#667">{_whatsapp_to_html(t.footer)}</p>')
	parts.append(_buttons_html(t))
	attachment = (log.header_file_name or (log.header_file or "").rsplit("/", 1)[-1] or None) if log.header_source else None
	return subject, "".join(p for p in parts if p), attachment


def email_block(log):
	if log.status != "Failed":
		return "Only failed messages can be sent by email"
	if not log.params or not log.template:
		return "This message was never prepared, so there is nothing to send"
	if not (log.reference_doctype and log.reference_name and frappe.db.exists(log.reference_doctype, log.reference_name)):
		return "The record it was sent from no longer exists"
	return None


@frappe.whitelist()
def get_email_fallback(name):
	"""What the email would look like, and the addresses it could go to."""
	log = _load(name)
	reason = email_block(log)
	if reason:
		frappe.throw(reason + ".")
	subject, html, attachment = email_content(log)
	doc = frappe.get_doc(log.reference_doctype, log.reference_name)
	return {
		"emails": email_addresses(doc),
		"subject": subject,
		"message": html,
		"attachment": attachment,
		"emailed_to": log.emailed_to,
	}


def _send_email(log, email=None, subject=None):
	reason = email_block(log)
	if reason:
		frappe.throw(reason + ".")
	default_subject, html, _ = email_content(log)
	if not email:
		emails = email_addresses(frappe.get_doc(log.reference_doctype, log.reference_name))
		if not emails:
			frappe.throw("The record has no email address.")
		email = emails[0]
	email = validate_email_address(email.strip(), throw=True)

	attachments = []
	if log.header_source:
		from ito_customization.ito_customization.doc_events.whatsapp_documents import header_file_content

		file_name, content, _ = header_file_content(log)
		attachments.append({"fname": file_name, "fcontent": content})

	frappe.sendmail(
		recipients=[email],
		subject=(subject or default_subject).strip() or default_subject,
		message=html,
		attachments=attachments,
		reference_doctype=log.reference_doctype,
		reference_name=log.reference_name,
	)
	log.db_set({"emailed_to": email, "emailed_on": now_datetime()})
	return email


@frappe.whitelist()
def send_email_fallback(name, email, subject=None):
	"""Email the failed WhatsApp message (same text and attachment). Returns the address used."""
	return _send_email(_load(name), email, subject)


@frappe.whitelist()
def bulk_email_fallback(names):
	"""Email each failed message to the first address on its record. Already-emailed ones are skipped."""
	sent, skipped = [], []
	for name in _names(names):
		try:
			log = _load(name)
			if log.emailed_to:
				skipped.append({"name": name, "reason": f"Already emailed to {log.emailed_to}"})
				continue
			sent.append({"name": name, "email": _send_email(log)})
		except (frappe.ValidationError, frappe.PermissionError) as e:
			frappe.clear_last_message()
			skipped.append({"name": name, "reason": str(e) or "Cannot send"})
	return {"sent": sent, "skipped": skipped}
