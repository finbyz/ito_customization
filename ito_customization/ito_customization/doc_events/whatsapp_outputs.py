"""WhatsApp notifications for event registrations, sent through Whatomate.

Manual only: a user picks a Whatomate Template on the ITO Event (sends to every approved registration),
on one registration, or on selected registrations in the list. Only approved registrations get a message.

Template variables are filled from Jinja set once on the Whatomate Template ({{ doc.full_name }},
{{ event.date_long }}, ...), with the same context as the event emails (see event_outputs.render_context).
The send dialog may override them for one send. Every message is one Whatomate Message Log row.
"""

import json
from collections import defaultdict

import frappe
from frappe.utils import add_days, add_to_date, cint, cstr, format_datetime, now_datetime

from ito_customization.ito_customization import whatomate
from ito_customization.ito_customization.doc_events import whatsapp_mapping
from ito_customization.ito_customization.doc_events.event_outputs import (
	DOCTYPE,
	EVENT_DOCTYPE,
	_ensure_token,
	event_for,
	find_output,
	is_approved,
	pdf_file_name,
	render_context,
)

LOG = "Whatomate Message Log"
TEMPLATE = whatomate.TEMPLATE
DONE = ("Queued", "Sent")  # a registration with one of these already has (or is getting) the message
INLINE_LIMIT = 25  # an event send larger than this is queued by a background job


# ----------------------------------------------------------------------------
# Building one message
# ----------------------------------------------------------------------------


def parse_json(value):
	if isinstance(value, str):
		value = frappe.parse_json(value) if value.strip() else None
	return value or {}


_parse = parse_json


def get_template(template):
	if not template or not frappe.db.exists(TEMPLATE, template):
		frappe.throw(f"WhatsApp template {template} does not exist. Sync templates in Whatomate Settings.")
	doc = frappe.get_cached_doc(TEMPLATE, template)
	if not cint(doc.active):
		frappe.throw(f"WhatsApp template {doc.template_name} is no longer approved in Whatomate.")
	return doc


def phone_for(doc, settings):
	return whatomate.normalize_phone(doc.get("mobile_number"), settings.default_country_code)


def block_reason(doc, phone, check_permission=True):
	"""Why this registration cannot get a WhatsApp message, or None if it can."""
	if check_permission and not doc.has_permission("write"):
		return "Not permitted"
	if not is_approved(doc):
		return "Registration is not approved"
	if not phone:
		return "No valid mobile number"
	return None


def render_params(template_doc, ctx, overrides=None, preview=False):
	"""{variable: text} for the template, from the template's mapping for the record's form.
	A non-empty override (typed in the send dialog) replaces a variable for this send.
	Raises frappe.ValidationError naming the first empty variable."""
	overrides = _parse(overrides)
	mapped = whatsapp_mapping.mapped_values(template_doc, ctx["doc"], ctx, preview=preview)
	params = {}
	for row in template_doc.variables:
		source = cstr(overrides.get(row.variable) or "").strip()
		text = frappe.render_template(source, ctx).strip() if source else mapped.get(row.variable, "")
		if not text:
			frappe.throw(f"Variable {{{{{row.variable}}}}} is empty", title="Empty variable")
		params[row.variable] = text
	return params


def fill(text, params):
	return whatomate.VARIABLE_RE.sub(lambda m: params.get(m.group(1), m.group(0)), text or "")


def _context(doc, event):
	_ensure_token(doc)  # so {{ page_url }} works, as in the event emails
	return render_context(doc, event, output="WhatsApp")


def new_log(reference_doctype, reference_name, template_doc, phone, status, params=None, error=None, **extra):
	"""Insert a Whatomate Message Log row. extra: event, recipient_name and the header_* fields."""
	log = frappe.get_doc(
		{
			"doctype": LOG,
			"status": status,
			"template": template_doc.name,
			"phone": phone,
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"params": json.dumps(params or {}, ensure_ascii=False, indent=1),
			"error": error,
			"sent_by": frappe.session.user,
			**extra,
		}
	)
	log.insert(ignore_permissions=True)
	return log


def _new_log(doc, template_doc, event, phone, status, params=None, error=None, **extra):
	return new_log(
		DOCTYPE, doc.name, template_doc, phone, status, params, error,
		event=event, recipient_name=doc.get("full_name"), **extra,
	)  # fmt: skip


BATCH_SIZE = 25  # messages per background job; Frappe refuses new jobs once ~500 are waiting


def enqueue_send(log_name):
	"""Send the log once this transaction commits. Logs queued in one request go out in jobs of BATCH_SIZE,
	so a send to a thousand people is 40 jobs, not a thousand."""
	flags = frappe.local.flags
	if not flags.get("whatsapp_pending"):
		flags.whatsapp_pending = []
		frappe.db.after_commit.add(_flush_pending)
		frappe.db.after_rollback.add(lambda: flags.pop("whatsapp_pending", None))
	flags.whatsapp_pending.append(log_name)


def _flush_pending():
	names = frappe.local.flags.pop("whatsapp_pending", None) or []
	for i in range(0, len(names), BATCH_SIZE):
		frappe.enqueue(
			"ito_customization.ito_customization.doc_events.whatsapp_outputs.send_batch",
			queue="short",
			timeout=1500,
			log_names=names[i : i + BATCH_SIZE],
		)


def send_batch(log_names):
	"""Send a batch. One message's unexpected error is kept on its log and the rest still go."""
	for name in log_names:
		frappe.db.savepoint("whatsapp_send")
		try:
			send_one(name)
		except Exception as e:
			frappe.db.rollback(save_point="whatsapp_send")
			frappe.clear_last_message()
			frappe.log_error(title=f"WhatsApp send failed for {name}")
			frappe.db.set_value(LOG, name, {"status": "Failed", "error": f"Could not send: {e}"[:1000]})


def header_type(template_doc):
	return (template_doc.header_type or "").upper()


MEDIA = ("IMAGE", "DOCUMENT", "VIDEO")
FILE_KINDS = {
	"DOCUMENT": (".pdf",),
	"IMAGE": (".jpg", ".jpeg", ".png"),
	"VIDEO": (".mp4", ".3gp"),
}
WHAT = {"DOCUMENT": "a PDF", "IMAGE": "an image (JPG or PNG)", "VIDEO": "a video (MP4)"}


def file_header(file_url, kind):
	"""Log fields for a chosen header file. The file must suit the header and be one the user may use:
	their own upload, or a file of an ITO Event or registration they can read."""
	file = frappe.db.get_value(
		"File", {"file_url": file_url}, ["file_name", "file_url", "owner", "attached_to_doctype", "attached_to_name"], as_dict=True
	) if file_url else None
	if not file:
		frappe.throw(f"Choose {WHAT[kind]} to send with this template.")
	if not (file.file_name or "").lower().endswith(FILE_KINDS[kind]):
		frappe.throw(f"This template's header needs {WHAT[kind]}. {file.file_name} is not one.")
	allowed = file.owner == frappe.session.user or (
		file.attached_to_doctype in (EVENT_DOCTYPE, DOCTYPE, TEMPLATE)
		and file.attached_to_name
		and frappe.has_permission(file.attached_to_doctype, "read", doc=file.attached_to_name)
	)
	if not allowed:
		frappe.throw(f"You cannot send {file.file_name}. Upload the file yourself, or pick one attached to the event.")
	return {"header_source": "File", "header_file": file.file_url, "header_file_name": file.file_name}


def template_pdf_output(template_doc):
	"""The event output (e.g. "E-Pass") the template sends in its document header by default, or None."""
	if header_type(template_doc) == "DOCUMENT" and template_doc.get("document_header") == "Event output PDF":
		return template_doc.get("event_output") or None
	return None


def check_header(template_doc, pdf_output=None, event=None, header_file=None):
	"""What goes in the template's header, checked once before a send.
	DOCUMENT: an event output's PDF (each person gets their own, e.g. the E-Pass) or one chosen PDF.
	IMAGE / VIDEO: one chosen file, the same for everyone.
	Returns the file's log fields, {} for a per-person PDF, or None for a template without a media header."""
	kind = header_type(template_doc)
	if kind not in MEDIA:
		return None
	# Nothing chosen in the dialog: the template's default attachment.
	if not pdf_output and not header_file:
		pdf_output, header_file = template_pdf_output(template_doc), template_doc.get("header_file")
	if kind == "DOCUMENT" and pdf_output and not header_file:
		if event:
			row = find_output(event, pdf_output)
			if not row or not row.print_format:
				frappe.throw(f"{pdf_output} has no Print Format on this event, so there is no PDF to send.")
		return {}
	return file_header(header_file, kind)


def queue_message(doc, template_doc, settings, overrides=None, check_permission=True, pdf_output=None, header=None):
	"""Check, render and queue one message. Returns (log name or None, skip reason or None).
	pdf_output: event output whose PDF goes in the template's document header (e.g. "E-Pass").
	header: log fields of a file chosen for the header (from check_header), the same for everyone."""
	event = event_for(doc)
	phone = phone_for(doc, settings)
	reason = block_reason(doc, phone, check_permission=check_permission)
	if reason:
		return None, reason

	kind = header_type(template_doc)
	if header:
		header = dict(header)
	elif kind == "DOCUMENT" and (pdf_output or template_pdf_output(template_doc)):
		pdf_output = pdf_output or template_pdf_output(template_doc)
		row = find_output(event, pdf_output)
		if not row or not row.print_format:
			return None, f"{pdf_output} is not set up for this registration's event"
		header = {
			"header_source": "Document PDF",
			"print_format": row.print_format,
			"header_file_name": f"{pdf_file_name(doc, row.output_name)}.pdf",
		}
	elif kind in MEDIA:
		return None, f"No file chosen for the template's {kind.lower()} header"
	else:
		header = {}

	try:
		params = render_params(template_doc, _context(doc, event), overrides)
	except frappe.ValidationError as e:
		frappe.clear_last_message()
		reason = str(e) or "A variable is empty"
		_new_log(doc, template_doc, event, phone, "Skipped", error=reason)
		return None, reason

	log = _new_log(doc, template_doc, event, phone, "Queued", params=params, **header)
	enqueue_send(log.name)
	return log.name, None


# ----------------------------------------------------------------------------
# Background jobs
# ----------------------------------------------------------------------------


def _message_id(body):
	if isinstance(body, dict):
		for key in ("message_id", "id", "wamid"):
			if body.get(key):
				return str(body[key])
		for key in ("data", "message"):
			if isinstance(body.get(key), dict):
				found = _message_id(body[key])
				if found:
					return found
	return None


def send_one(log_name):
	"""Send one queued message. Any failure is kept on the log, so one bad number never stops a batch."""
	log = frappe.get_doc(LOG, log_name)
	if log.status != "Queued":
		return
	template_doc = frappe.get_cached_doc(TEMPLATE, log.template)
	settings = whatomate.get_settings()
	params, button_params = whatomate.split_button_params(json.loads(log.params or "{}"))
	payload = {
		"phone_number": log.phone,
		"template_name": template_doc.template_name,
		"template_params": params,
		# The docs name it account_name, the live sync endpoint wants whatsapp_account: send both.
		"account_name": settings.account_name,
		"whatsapp_account": settings.account_name,
	}
	# Variables in a text header go separately (Whatomate's header_params).
	if button_params:
		payload["button_params"] = button_params  # the end of each dynamic URL button's link
	header_vars = whatomate.extract_variables(template_doc.header_text)
	if header_vars:
		payload["header_params"] = {v: params[v] for v in header_vars if v in params}

	try:
		files = None
		if log.header_source:
			# Imported here: whatsapp_documents imports this module.
			from ito_customization.ito_customization.doc_events.whatsapp_documents import header_file_content

			try:
				name, content, mime = header_file_content(log)
			except Exception as e:
				frappe.clear_last_message()
				raise whatomate.WhatomateError(f"Header file could not be prepared: {e}") from e
			payload["header_media_filename"] = name
			files = {"header_file": (name, content, mime)}
		body = whatomate.request("POST", "/api/messages/template", payload=payload, settings=settings, files=files)
	except whatomate.WhatomateError as e:
		log.status = "Failed"
		log.update(failure_values(str(e)))
		log.response = json.dumps(e.body or {}, ensure_ascii=False, indent=1)
	else:
		log.status = "Sent"  # accepted by Whatomate; refresh_statuses() follows it to Delivered / Read / Failed
		log.message_id = _message_id(body)
		log.contact_id = _contact_id_from(body)
		log.sent_on = now_datetime()
		log.response = json.dumps(body, ensure_ascii=False, indent=1)
	log.save(ignore_permissions=True)
	_note_on_timeline(log, template_doc)


def _note_on_timeline(log, template_doc):
	"""A line on the record's timeline, so the team sees what went out without opening the log."""
	if log.reference_doctype == "File":  # an uploaded contact list: no timeline worth noting on
		return
	if not (log.reference_doctype and log.reference_name and frappe.db.exists(log.reference_doctype, log.reference_name)):
		return
	what = "sent" if log.status == "Sent" else "failed"
	text = (
		f"WhatsApp {what}: <b>{frappe.utils.escape_html(template_doc.template_name)}</b> to +{log.phone}"
		f"{' with ' + frappe.utils.escape_html(log.header_file_name) if log.header_file_name else ''}"
		f" (<a href='/app/whatomate-message-log/{log.name}'>{log.name}</a>)"
	)
	if log.status != "Sent" and log.error:
		text += f"<br>{frappe.utils.escape_html(log.error[:300])}"
	try:
		frappe.get_doc(log.reference_doctype, log.reference_name).add_comment("Info", text)
	except Exception:
		frappe.log_error(title=f"WhatsApp timeline note failed for {log.name}")


# ----------------------------------------------------------------------------
# Delivery status: Whatomate only queues the message, WhatsApp reports back later
# ----------------------------------------------------------------------------

STATUS_MAP = {"sent": "Sent", "delivered": "Delivered", "read": "Read", "failed": "Failed"}
OPEN = ("Sent", "Delivered")  # can still change
STATUS_WINDOW_DAYS = 3
MAX_MESSAGE_PAGES = 10


# Meta refuses some MARKETING templates outright. Whatomate passes on Meta's text, so match on that
# (and on the error code, in case a later Whatomate version includes it).
MARKETING_LIMIT = "Marketing limit"
META_EXPERIMENT = "Meta experiment"
META_BLOCKS = {
	MARKETING_LIMIT: ("healthy ecosystem engagement", "131049"),
	META_EXPERIMENT: ("part of an experiment", "130472"),
}
RETRY_AFTER_HOURS = 24  # Meta does not publish the window; a day is what it usually takes


def meta_block(error):
	"""MARKETING_LIMIT, META_EXPERIMENT or None for an error text from WhatsApp."""
	text = (error or "").lower()
	for block, needles in META_BLOCKS.items():
		if any(n in text for n in needles):
			return block
	return None


def failure_values(raw):
	"""Log fields for a failed message: an error the team can act on, and for a Meta block its kind
	and when a retry makes sense. Meta's own text is kept at the end."""
	raw = (raw or "WhatsApp could not deliver the message.").strip()
	block = meta_block(raw)
	values = {"meta_block": block, "retry_after": None}
	if block == MARKETING_LIMIT:
		values["retry_after"] = add_to_date(now_datetime(), hours=RETRY_AFTER_HOURS)
		text = (
			"Meta held back this marketing message because the number has had several marketing messages "
			f"from businesses recently. Retry after {format_datetime(values['retry_after'], 'd MMM, h:mm a')}, "
			"send a UTILITY template instead, or send it by email."
		)
	elif block == META_EXPERIMENT:
		text = (
			"Meta does not deliver marketing messages to this number (it is in a Meta test group), "
			"so retrying will not help. Send a UTILITY template instead, or send it by email."
		)
	else:
		return {**values, "error": raw[:1000]}
	values["error"] = f"{text}\n\nMeta's message: {raw}"[:1000]
	return values


def _contact_id_from(body):
	data = body.get("data") if isinstance(body, dict) else None
	return (data or {}).get("contact_id") if isinstance(data, dict) else None


def _log_contact_id(log):
	if log.get("contact_id"):
		return log.contact_id
	try:
		return _contact_id_from(json.loads(log.get("response") or "{}"))
	except ValueError:
		return None


def _contact_messages(contact_id, wanted, settings):
	"""{whatomate id: message} for the contact, paging until every wanted id is found."""
	found = {}
	for page in range(1, MAX_MESSAGE_PAGES + 1):
		body = whatomate.request(
			"GET", f"/api/contacts/{contact_id}/messages", params={"limit": 100, "page": page}, settings=settings
		)
		data = body.get("data") if isinstance(body, dict) else None
		data = data if isinstance(data, dict) else {}
		for m in data.get("messages") or []:
			if m.get("id"):
				found[m["id"]] = m
		if wanted <= found.keys() or not data.get("has_more"):
			break
	return found


def refresh_statuses(names=None):
	"""Ask Whatomate what WhatsApp reported for sent messages and update their logs.
	A failure is also noted on the record's timeline. Returns the number of logs that changed."""
	filters = {"status": ["in", OPEN], "message_id": ["is", "set"]}
	if names:
		filters["name"] = ["in", list(names)]
	else:
		filters["creation"] = [">", add_days(now_datetime(), -STATUS_WINDOW_DAYS)]
	logs = frappe.get_all(
		LOG, filters=filters, fields=["name", "status", "message_id", "contact_id", "response", "template"], limit=500
	)
	by_contact = defaultdict(list)
	for log in logs:
		contact_id = _log_contact_id(log)
		if contact_id:
			by_contact[contact_id].append(log)
	if not by_contact:
		return 0

	settings = whatomate.get_settings()
	changed = 0
	for contact_id, items in by_contact.items():
		try:
			messages = _contact_messages(contact_id, {log.message_id for log in items}, settings)
		except whatomate.WhatomateError:
			frappe.log_error(title=f"WhatsApp status check failed for Whatomate contact {contact_id}")
			continue
		for log in items:
			m = messages.get(log.message_id)
			if not m:
				continue
			values = {"status_checked_on": now_datetime(), "contact_id": contact_id, "wamid": m.get("wamid") or None}
			new = STATUS_MAP.get((m.get("status") or "").lower())
			if new and new != log.status:
				values["status"] = new
				if new == "Failed":
					values.update(failure_values(m.get("error_message")))
				changed += 1
			frappe.db.set_value(LOG, log.name, values, update_modified=bool(values.get("status")))
			if values.get("status") == "Failed":
				_note_on_timeline(frappe.get_doc(LOG, log.name), frappe.get_cached_doc(TEMPLATE, log.template))
	return changed


def scheduled_status_refresh():
	if cint(frappe.db.get_single_value(whatomate.SETTINGS, "enabled")):
		refresh_statuses()


@frappe.whitelist()
def check_status(names):
	"""Status check for the given logs, from the log form or a record's Message History."""
	names = parse_json(names) if isinstance(names, str) else names
	for name in names or []:
		log = frappe.get_doc(LOG, name)
		if log.reference_doctype and log.reference_name:
			frappe.has_permission(log.reference_doctype, "read", doc=log.reference_name, throw=True)
		else:
			log.check_permission("read")
	return refresh_statuses(names)


def queue_for_event(event, template, overrides=None, resend=0, user=None, pdf_output=None, header=None):
	"""Queue the template for every approved registration of the event. Returns {queued, skipped}."""
	template_doc = get_template(template)
	settings = whatomate.get_settings()
	already = set() if cint(resend) else _already_sent(event, template_doc.name)

	queued, skipped = [], []
	for name in frappe.get_all(DOCTYPE, filters={"event": event, "status": "Approve"}, pluck="name"):
		if name in already:
			skipped.append({"name": name, "reason": "Already sent"})
			continue
		doc = frappe.get_doc(DOCTYPE, name)
		log, reason = queue_message(doc, template_doc, settings, overrides, pdf_output=pdf_output, header=header)
		if log:
			queued.append(name)
		else:
			skipped.append(_skip_row(doc, reason))

	result = {"queued": queued, "skipped": skipped}
	if user:
		frappe.publish_realtime("whatsapp_event_send_done", {"event": event, **result}, user=user, after_commit=True)
	return result


def _already_sent(event, template):
	return set(
		frappe.get_all(
			LOG,
			filters={"reference_doctype": DOCTYPE, "event": event, "template": template, "status": ["in", DONE]},
			pluck="reference_name",
		)
	)


def _skip_row(doc, reason):
	return {
		"name": doc.name,
		"full_name": doc.get("full_name"),
		"mobile_number": doc.get("mobile_number"),
		"status": doc.get("status"),
		"reason": reason,
	}


# ----------------------------------------------------------------------------
# Desk API
# ----------------------------------------------------------------------------


@frappe.whitelist()
def get_pdf_outputs(event=None, docname=None):
	"""Event outputs that have a PDF (e.g. E-Pass), for templates with a document header."""
	from ito_customization.ito_customization.doc_events.event_outputs import get_active_event, get_outputs

	if docname:
		doc = frappe.get_doc(DOCTYPE, docname)
		doc.check_permission("read")
		event = event_for(doc)
	elif event:
		frappe.has_permission(EVENT_DOCTYPE, "read", doc=event, throw=True)
	else:
		frappe.has_permission(DOCTYPE, "read", throw=True)
		event = get_active_event()
	return [row.output_name for row in get_outputs(event) if row.print_format] if event else []


@frappe.whitelist()
def get_header_files(kind, event=None, docname=None):
	"""Images / videos / PDFs attached to the event (and the registration), for the header picker.
	Also returns the event, so a new upload is kept on it for next time."""
	from ito_customization.ito_customization.doc_events.event_outputs import get_active_event

	kind = (kind or "").upper()
	if kind not in MEDIA:
		return {"event": None, "files": []}
	targets = []
	if docname:
		doc = frappe.get_doc(DOCTYPE, docname)
		doc.check_permission("read")
		event = event_for(doc)
		targets.append((DOCTYPE, docname))
	elif event:
		frappe.has_permission(EVENT_DOCTYPE, "read", doc=event, throw=True)
	else:
		frappe.has_permission(DOCTYPE, "read", throw=True)
		event = get_active_event()
	if event:
		targets.append((EVENT_DOCTYPE, event))

	files = []
	for dt, name in targets:
		for f in frappe.get_all(
			"File",
			filters={"attached_to_doctype": dt, "attached_to_name": name, "is_folder": 0},
			fields=["file_name", "file_url"],
			order_by="creation desc",
			limit=50,
		):
			if (f.file_name or "").lower().endswith(FILE_KINDS[kind]):
				files.append(f)
	return {"event": event, "can_attach": bool(event and frappe.has_permission(EVENT_DOCTYPE, "write", doc=event)), "files": files}


@frappe.whitelist()
def get_template_details(template):
	"""Variables (with their mapped values) and body, for the send dialog."""
	frappe.has_permission(TEMPLATE, "read", throw=True)
	t = get_template(template)
	source = whatsapp_mapping.describe(t, DOCTYPE)
	return {
		"name": t.name,
		"template_name": t.template_name,
		"language": t.language,
		"header_type": header_type(t),
		"category": (t.category or "").upper(),
		"header_text": t.header_text,
		"body": t.body,
		"footer": t.footer,
		"document_header": t.get("document_header") or "",
		"event_output": template_pdf_output(t),
		"header_file": t.get("header_file") or "",
		"unmapped": whatsapp_mapping.unmapped(t, DOCTYPE),
		# value: typed in the dialog to replace the mapped value for this send only.
		"variables": [
			{"variable": r.variable, "source": source.get(r.variable, ""), "value": "", "sample_value": r.sample_value}
			for r in t.variables
		],
	}


@frappe.whitelist()
def preview(template, docname=None, event=None, overrides=None):
	"""The message as one registration would get it. Sends nothing."""
	t = get_template(template)
	if not docname and event:
		docname = frappe.db.get_value(DOCTYPE, {"event": event, "status": "Approve"}, "name")
	if not docname:
		frappe.throw("There is no approved registration to preview with.")
	doc = frappe.get_doc(DOCTYPE, docname)
	doc.check_permission("read")

	try:
		params = render_params(t, render_context(doc, event_for(doc), output="WhatsApp"), overrides, preview=True)
		error = None
	except frappe.ValidationError as e:
		frappe.clear_last_message()
		params, error = {}, str(e)
	return {
		"docname": doc.name,
		"full_name": doc.get("full_name"),
		"phone": phone_for(doc, frappe.get_cached_doc(whatomate.SETTINGS)),
		"header": fill(t.header_text, params),
		"body": fill(t.body, params),
		"footer": t.footer,
		"params": params,
		"error": error,
	}


@frappe.whitelist()
def get_event_audience(event, template=None, resend=0):
	"""How many approved registrations of the event a send would reach, and why the others would not."""
	frappe.has_permission(EVENT_DOCTYPE, "read", doc=event, throw=True)
	settings = frappe.get_cached_doc(whatomate.SETTINGS)
	regs = frappe.get_all(DOCTYPE, filters={"event": event, "status": "Approve"}, fields=["name", "mobile_number"])
	already = _already_sent(event, template) if template and not cint(resend) else set()
	no_phone = sum(1 for r in regs if r.name not in already and not phone_for(r, settings))
	sent_before = sum(1 for r in regs if r.name in already)
	return {
		"approved": len(regs),
		"no_phone": no_phone,
		"already_sent": sent_before,
		"will_send": len(regs) - no_phone - sent_before,
	}


@frappe.whitelist()
def send_for_event(event, template, overrides=None, resend=0, pdf_output=None, header_file=None):
	"""Queue the template for the event's approved registrations. Large events are queued in the background,
	and the result then arrives as the realtime event "whatsapp_event_send_done"."""
	frappe.has_permission(EVENT_DOCTYPE, "write", doc=event, throw=True)
	frappe.has_permission(DOCTYPE, "write", throw=True)
	header = check_header(get_template(template), pdf_output, event, header_file)
	whatomate.get_settings()

	audience = get_event_audience(event, template, resend)
	if audience["approved"] <= INLINE_LIMIT:
		return {"background": False, **queue_for_event(event, template, overrides, resend, pdf_output=pdf_output, header=header)}

	frappe.enqueue(
		"ito_customization.ito_customization.doc_events.whatsapp_outputs.queue_for_event",
		queue="long",
		timeout=3600,
		event=event,
		template=template,
		overrides=_parse(overrides),
		resend=cint(resend),
		pdf_output=pdf_output,
		header=header,
		user=frappe.session.user,
		enqueue_after_commit=True,
		job_id=f"whatsapp_event_send::{event}::{template}",
		deduplicate=True,
	)
	return {"background": True, "expected": audience["will_send"]}


@frappe.whitelist()
def send_for_registration(docname, template, overrides=None, pdf_output=None, header_file=None):
	"""Queue one message for one registration, even if it was sent before."""
	doc = frappe.get_doc(DOCTYPE, docname)
	doc.check_permission("write")
	template_doc = get_template(template)
	header = check_header(template_doc, pdf_output, event_for(doc), header_file)
	log, reason = queue_message(doc, template_doc, whatomate.get_settings(), overrides, pdf_output=pdf_output, header=header)
	if reason:
		frappe.throw(f"WhatsApp message cannot be sent: {reason}.")
	return log


@frappe.whitelist()
def bulk_send(names, template, overrides=None, pdf_output=None, header_file=None):
	"""Queue one message for each selected registration. Records that cannot be sent are reported back."""
	names = _parse(names) if isinstance(names, str) else names
	template_doc = get_template(template)
	header = check_header(template_doc, pdf_output, header_file=header_file)
	settings = whatomate.get_settings()

	queued, skipped = [], []
	for name in names or []:
		if not frappe.db.exists(DOCTYPE, name):
			skipped.append({"name": name, "reason": "Not found"})
			continue
		doc = frappe.get_doc(DOCTYPE, name)
		log, reason = queue_message(doc, template_doc, settings, overrides, pdf_output=pdf_output, header=header)
		if log:
			queued.append(name)
		else:
			skipped.append(_skip_row(doc, reason))
	return {"queued": queued, "skipped": skipped}
