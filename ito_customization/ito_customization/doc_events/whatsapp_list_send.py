"""Send a WhatsApp template to an uploaded list (Excel or CSV): one row per person.

For people who are not in ERP. Anyone in ERP is better sent from their form's list view, where the
variables fill themselves from each record.

The sheet: a Mobile column, an optional Name column, and one column per variable, headed with the
variable ({{1}} or just 1, {{school_name}} or school_name). "Download Sample Sheet" makes one.
Each message is a Whatomate Message Log row that points at the uploaded file.
"""

import re

import frappe
from frappe.utils import cstr

from ito_customization.ito_customization import whatomate
from ito_customization.ito_customization.doc_events.whatsapp_documents import display_phone
from ito_customization.ito_customization.doc_events.whatsapp_outputs import (
	LOG,
	MEDIA,
	TEMPLATE,
	enqueue_send,
	file_header,
	get_template,
	header_type,
	new_log,
	parse_json,
)

MAX_ROWS = 1000
INLINE = 25
MOBILE_HEADERS = ("mobile", "mobile number", "mobile no", "phone", "phone number", "whatsapp", "whatsapp number", "number")
NAME_HEADERS = ("name", "full name", "recipient", "recipient name")
SHEET_TYPES = (".xlsx", ".csv")


def _check_access(t):
	t.check_permission("write")  # the people who look after the templates


def _key(text):
	return re.sub(r"[\s{}]+", "", cstr(text)).lower()


@frappe.whitelist()
def download_sample(template):
	"""An Excel sheet with the columns this template needs and one example row."""
	from frappe.utils.xlsxutils import build_xlsx_response

	t = get_template(template)
	_check_access(t)
	header = ["Mobile", "Name", *["{{" + v.variable + "}}" for v in t.variables]]
	example = ["9876543210", "Asha Rao", *[v.sample_value or "" for v in t.variables]]
	build_xlsx_response([header, example], f"whatsapp-{frappe.scrub(t.template_name)[:40]}")


def _sheet(file_url):
	file = frappe.get_doc("File", {"file_url": file_url})
	if file.owner != frappe.session.user:
		file.check_permission("read")
	name = (file.file_name or "").lower()
	if not name.endswith(SHEET_TYPES):
		frappe.throw("Upload the list as an Excel (.xlsx) or CSV file.")
	content = file.get_content()
	if name.endswith(".csv"):
		from frappe.utils.csvutils import read_csv_content

		rows = read_csv_content(content)
	else:
		from frappe.utils.xlsxutils import read_xlsx_file_from_attached_file

		rows = read_xlsx_file_from_attached_file(fcontent=content)
	rows = [r for r in rows or [] if any(cstr(c).strip() for c in r)]
	if len(rows) < 2:
		frappe.throw("The sheet has no rows under the heading row.")
	if len(rows) - 1 > MAX_ROWS:
		frappe.throw(f"Send to at most {MAX_ROWS} people at a time. Split the sheet.")
	return file, rows


def _cell(value):
	if isinstance(value, float) and value.is_integer():
		value = int(value)  # Excel stores 9876543210 as 9876543210.0
	return cstr(value).strip()


def read_list(t, file_url, overrides=None):
	"""Each row of the sheet as the message it would send, with the reason it cannot be sent (if so)."""
	file, rows = _sheet(file_url)
	settings = whatomate.get_settings()
	head = [_key(h) for h in rows[0]]
	variables = [v.variable for v in t.variables]

	mobile = next((i for i, h in enumerate(head) if h in {_key(m) for m in MOBILE_HEADERS}), None)
	if mobile is None:
		frappe.throw("The sheet needs a Mobile column (the heading of the column with the numbers).")
	name_col = next((i for i, h in enumerate(head) if h in {_key(n) for n in NAME_HEADERS}), None)
	columns = {v: head.index(_key(v)) for v in variables if _key(v) in head}
	overrides = {k: cstr(v).strip() for k, v in parse_json(overrides).items() if cstr(v).strip()}
	missing_columns = [v for v in variables if v not in columns and v not in overrides]

	out, seen = [], set()
	for n, row in enumerate(rows[1:], start=2):
		row = list(row) + [None] * (len(head) - len(row))
		phone = whatomate.normalize_phone(_cell(row[mobile]), settings.default_country_code)
		values = {v: overrides.get(v) or (_cell(row[columns[v]]) if v in columns else "") for v in variables}
		empty = [v for v, text in values.items() if not text]
		reason = None
		if not phone:
			reason = f"Not a valid mobile number: {_cell(row[mobile]) or 'empty'}"
		elif phone in seen:
			reason = "Same number as an earlier row"
		elif empty:
			reason = "Empty: " + ", ".join("{{" + v + "}}" for v in empty)
		if phone:
			seen.add(phone)
		out.append({
			"row": n, "phone": phone, "display": display_phone(phone) if phone else _cell(row[mobile]),
			"name": _cell(row[name_col]) if name_col is not None else "", "values": values, "reason": reason,
		})  # fmt: skip
	return file, out, missing_columns


@frappe.whitelist()
def prepare_list(template, file_url, overrides=None):
	"""Check table for the dialog."""
	t = get_template(template)
	_check_access(t)
	_, rows, missing_columns = read_list(t, file_url, overrides)
	return {
		"variables": [v.variable for v in t.variables],
		"missing_columns": missing_columns,
		"rows": rows,
		"ready": sum(1 for r in rows if not r["reason"]),
	}


def _list_header(t, header_file=None):
	kind = header_type(t)
	if kind not in MEDIA:
		return {}
	if not (header_file or t.get("header_file")):
		frappe.throw(f"This template starts with a {kind.lower()}. Set its Default File on the template first.")
	return file_header(header_file or t.get("header_file"), kind)


@frappe.whitelist()
def send_list(template, file_url, overrides=None, header_file=None):
	"""Queue the template for every ready row of the sheet. Large lists are queued in the background and
	report back with the realtime event "whatsapp_bulk_send_done"."""
	t = get_template(template)
	_check_access(t)
	header = _list_header(t, header_file)
	_, rows, _ = read_list(t, file_url, overrides)
	args = {"template": t.name, "file_url": file_url, "overrides": parse_json(overrides), "header": header}
	if len(rows) <= INLINE:
		return {"background": False, **queue_list(**args)}
	frappe.enqueue(
		"ito_customization.ito_customization.doc_events.whatsapp_list_send.queue_list",
		queue="long",
		timeout=3600,
		user=frappe.session.user,
		notify=1,
		enqueue_after_commit=True,
		**args,
	)
	return {"background": True, "expected": sum(1 for r in rows if not r["reason"])}


def queue_list(template, file_url, overrides, header, user=None, notify=0):
	t = get_template(template)
	file, rows, _ = read_list(t, file_url, overrides)
	queued, skipped = [], []
	for r in rows:
		if r["reason"]:
			skipped.append({"name": f"Row {r['row']}", "full_name": r["name"], "mobile_number": r["display"], "reason": r["reason"]})
			continue
		log = new_log("File", file.name, t, r["phone"], "Queued", params=r["values"], recipient_name=r["name"] or None, **header)
		enqueue_send(log.name)
		queued.append(f"Row {r['row']}")
	result = {"queued": queued, "skipped": skipped}
	if notify and user:
		frappe.publish_realtime("whatsapp_bulk_send_done", {"doctype": LOG, **result}, user=user, after_commit=True)
	return result

