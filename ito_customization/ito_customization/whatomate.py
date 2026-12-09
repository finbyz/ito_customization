"""Whatomate (self-hosted WhatsApp) client and template sync.

Settings live in the "Whatomate Settings" single doctype. The API key is a Password field and is only
read here, through get_password. It is never logged or returned to the browser.

Whatomate API used (from its docs, confirm with "Test Connection" on a new server):
  POST /api/templates/sync       refresh templates from Meta for one account
  GET  /api/templates            list templates (status, account, limit, page)
  POST /api/messages/template    send a template message
Auth is the X-API-Key header.
"""

import json
import re

import frappe
import requests
from frappe.utils import cint, now_datetime

SETTINGS = "Whatomate Settings"
TEMPLATE = "Whatomate Template"
TIMEOUT = 30
PAGE_SIZE = 100
MAX_PAGES = 50  # 5,000 templates; guards against a server that ignores "page"
SYNC_ROLES = ("System Manager", "ITO Event Manager")

# {{1}}, {{ 2 }}, {{name}}, {{first_name}}
VARIABLE_RE = re.compile(r"{{\s*([A-Za-z0-9_]+)\s*}}")


class WhatomateError(Exception):
	"""args: (message, response body or None)"""

	def __str__(self):
		return str(self.args[0]) if self.args else ""

	@property
	def body(self):
		return self.args[1] if len(self.args) > 1 else None


# ----------------------------------------------------------------------------
# Settings and HTTP
# ----------------------------------------------------------------------------


def get_settings(require_enabled=True):
	s = frappe.get_cached_doc(SETTINGS)
	if require_enabled and not cint(s.enabled):
		frappe.throw("Whatomate is not enabled. Turn it on in Whatomate Settings.")
	if not s.base_url or not s.account_name:
		frappe.throw("Whatomate Settings needs the Whatomate URL and the WhatsApp Account.")
	return s


def _api_key(settings):
	key = settings.get_password("api_key", raise_exception=False)
	if not key:
		frappe.throw("Whatomate Settings has no API Key.")
	return key


def request(method, path, params=None, payload=None, settings=None, files=None):
	"""Call Whatomate and return the parsed JSON. Raises WhatomateError on a network error or non-2xx.
	With `files` the call is multipart: dict and list values of `payload` are sent JSON-encoded."""
	settings = settings or get_settings()
	url = f"{settings.base_url.rstrip('/')}/{path.lstrip('/')}"
	headers = {"X-API-Key": _api_key(settings), "Accept": "application/json"}
	body_args = {"json": payload}
	if files:
		form = {k: json.dumps(v) if isinstance(v, dict | list) else v for k, v in (payload or {}).items()}
		body_args = {"data": form, "files": files}
	try:
		resp = requests.request(method, url, params=params, headers=headers, timeout=TIMEOUT, **body_args)
	except requests.RequestException as e:
		raise WhatomateError(f"Could not reach Whatomate: {e.__class__.__name__}: {e}") from e

	try:
		body = resp.json()
	except ValueError:
		body = {"raw": (resp.text or "")[:2000]}

	if not resp.ok:
		raise WhatomateError(f"Whatomate returned HTTP {resp.status_code}: {_error_text(body)}", body)
	return body


def _error_text(body):
	if isinstance(body, dict):
		for key in ("message", "error", "detail", "raw"):
			if body.get(key):
				return str(body[key])[:500]
	return json.dumps(body)[:500]


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------


def normalize_phone(raw, country_code="91"):
	"""Digits with the country code and no "+", e.g. 919876543210. None if it cannot be a mobile number."""
	digits = re.sub(r"\D", "", str(raw or ""))
	if str(raw or "").strip().startswith("00"):
		digits = digits[2:]  # 00 international prefix
	digits = digits.lstrip("0")
	if len(digits) == 10 and country_code:
		digits = f"{country_code}{digits}"
	if len(digits) < 11 or len(digits) > 15:
		return None
	return digits


def extract_variables(*texts):
	"""Variable names in order of first appearance across the given texts: "Hi {{1}}, {{2}}" -> ["1", "2"]."""
	seen = []
	for text in texts:
		for name in VARIABLE_RE.findall(text or ""):
			if name not in seen:
				seen.append(name)
	return seen


BUTTON_PREFIX = "button_"  # button_1 = the template's first button, sent to Whatomate as index "0"


def button_variables(buttons):
	"""Dynamic URL buttons (url ending in {{1}}) as variables: [{variable, index, text, url, sample}].
	The variable is filled like any other; its value is the end of that person's link."""
	if isinstance(buttons, str):
		try:
			buttons = json.loads(buttons or "[]")
		except ValueError:
			buttons = []
	out = []
	for i, b in enumerate(buttons if isinstance(buttons, list) else []):
		if not isinstance(b, dict) or (b.get("type") or "").upper() != "URL" or "{{" not in (b.get("url") or ""):
			continue
		example = b.get("example") or ""
		if isinstance(example, list):
			example = example[0] if example else ""
		prefix = b["url"].split("{{", 1)[0]
		sample = example[len(prefix):] if isinstance(example, str) and example.startswith(prefix) else _text(example)
		out.append({"variable": f"{BUTTON_PREFIX}{i + 1}", "index": i, "text": b.get("text") or "", "url": b["url"], "sample": sample})
	return out


def split_button_params(params):
	"""(template_params, button_params) for a send: button_1 -> {"0": value}."""
	text, buttons = {}, {}
	for key, value in (params or {}).items():
		if key.startswith(BUTTON_PREFIX) and key[len(BUTTON_PREFIX):].isdigit():
			buttons[str(int(key[len(BUTTON_PREFIX):]) - 1)] = value
		else:
			text[key] = value
	return text, buttons


def _unwrap_list(body):
	"""The list of items in a Whatomate list response, whatever it is wrapped in."""
	if isinstance(body, list):
		return body
	if isinstance(body, dict):
		for key in ("templates", "data", "items", "results"):
			value = body.get(key)
			if isinstance(value, list):
				return value
			if isinstance(value, dict):
				inner = _unwrap_list(value)
				if inner:
					return inner
	return []


def _text(value):
	if value is None:
		return ""
	if isinstance(value, dict | list):
		return json.dumps(value, ensure_ascii=False)
	return str(value)


def _parse_template(t):
	"""A Whatomate template dict as Whatomate Template field values."""
	header = t.get("header")
	header_type, header_text = t.get("header_type") or "", t.get("header_content") or t.get("header_text") or ""
	if isinstance(header, dict):
		header_type = header.get("type") or header.get("format") or header_type
		header_text = header.get("text") or header.get("content") or header_text
	elif isinstance(header, str):
		header_text = header_text or header

	footer = t.get("footer") or t.get("footer_content") or ""
	if isinstance(footer, dict):
		footer = footer.get("text") or ""

	# Whatomate: [{"component": "body", "index": 1, "value": "student_name"}]. Keyed by position ("1", "2", ...),
	# and upsert_template matches the n-th variable to sample "n".
	samples = t.get("sample_values") or {}
	if isinstance(samples, list):
		as_dict = {}
		for i, s in enumerate(samples):
			if isinstance(s, dict):
				if (s.get("component") or "body").lower() != "body":
					continue
				as_dict[str(s.get("index") or i + 1)] = s.get("value")
			else:
				as_dict[str(i + 1)] = s
		samples = as_dict
	elif not isinstance(samples, dict):
		samples = {}

	# For an IMAGE / VIDEO / DOCUMENT header, header_content is a Meta media handle, not text.
	if _text(header_type).upper() not in ("", "TEXT", "NONE"):
		header_text = ""

	body = t.get("body_content") or t.get("body") or ""
	if isinstance(body, dict):
		body = body.get("text") or ""

	return {
		"template_name": t.get("name") or "",
		"display_name": t.get("display_name") or t.get("name") or "",
		"language": t.get("language") or t.get("language_code") or "en",
		"category": t.get("category") or "",
		"status": (t.get("status") or "").upper(),
		"header_type": _text(header_type).upper(),
		"header_text": _text(header_text),
		"body": _text(body),
		"footer": _text(footer),
		"buttons": json.dumps(t.get("buttons") or [], ensure_ascii=False, indent=1),
		"whatomate_id": _text(t.get("id")),
		"samples": {str(k): _text(v) for k, v in samples.items()},
	}


# ----------------------------------------------------------------------------
# Template sync
# ----------------------------------------------------------------------------


def fetch_templates(settings):
	"""Every APPROVED template of the account, page by page."""
	found, seen = [], set()
	for page in range(1, MAX_PAGES + 1):
		body = request(
			"GET",
			"/api/templates",
			params={"status": "APPROVED", "account": settings.account_name, "limit": PAGE_SIZE, "page": page},
			settings=settings,
		)
		items = _unwrap_list(body)
		new = [t for t in items if (t.get("id") or (t.get("name"), t.get("language"))) not in seen]
		for t in new:
			seen.add(t.get("id") or (t.get("name"), t.get("language")))
		found.extend(new)
		if len(items) < PAGE_SIZE or not new:
			break
	return found


SAMPLE_MAX = 140  # the Sample field's length; a sample is only a hint, so a longer one is cut


def _sample(value):
	text = _text(value)
	return text if len(text) <= SAMPLE_MAX else text[: SAMPLE_MAX - 1] + "…"


def upsert_template(values):
	"""Create or update one Whatomate Template. Keeps the mapped value of every variable that still exists."""
	samples = values.pop("samples", {})
	name = frappe.db.get_value(TEMPLATE, {"template_name": values["template_name"], "language": values["language"]})
	doc = frappe.get_doc(TEMPLATE, name) if name else frappe.new_doc(TEMPLATE)
	created = not name

	old_values = {row.variable: row.value for row in doc.get("variables") or []}
	doc.update(values)
	doc.active = 1
	doc.last_synced_on = now_datetime()
	doc.set("variables", [])
	body_vars = extract_variables(values.get("body"))
	for var in extract_variables(values.get("header_text"), values.get("body")):
		position = str(body_vars.index(var) + 1) if var in body_vars else None
		sample = samples.get(var) or (samples.get(position) if position else "") or ""
		doc.append("variables", {"variable": var, "sample_value": _sample(sample), "value": old_values.get(var, "")})
	for b in button_variables(values.get("buttons")):
		doc.append("variables", {"variable": b["variable"], "sample_value": _sample(b["sample"]), "value": old_values.get(b["variable"], "")})

	if created:
		doc.insert(ignore_permissions=True)
	else:
		doc.save(ignore_permissions=True)
	return doc.name, created


def sync_templates():
	"""Pull approved templates from Whatomate into ERPNext. Returns a summary dict."""
	settings = get_settings()
	refresh_error = None
	try:
		request("POST", "/api/templates/sync", payload={"whatsapp_account": settings.account_name}, settings=settings)
	except WhatomateError as e:
		# Still sync what Whatomate already has.
		refresh_error = str(e)

	templates = fetch_templates(settings)
	created = updated = 0
	kept = set()
	for t in templates:
		values = _parse_template(t)
		if not values["template_name"] or values["status"] not in ("", "APPROVED"):
			continue
		if t.get("whatsapp_account") and t["whatsapp_account"] != settings.account_name:
			continue  # in case the server ignores the "account" filter
		name, is_new = upsert_template(values)
		kept.add(name)
		created += is_new
		updated += not is_new

	deactivated = 0
	# An empty list is more likely a wrong account or response shape than "every template was deleted",
	# so nothing is turned off then.
	for name in frappe.get_all(TEMPLATE, filters={"active": 1}, pluck="name") if kept else []:
		if name not in kept:
			frappe.db.set_value(TEMPLATE, name, "active", 0)
			deactivated += 1

	result = {"created": created, "updated": updated, "deactivated": deactivated, "refresh_error": refresh_error}
	summary = f"{created} new, {updated} updated, {deactivated} turned off."
	if refresh_error:
		summary += f" Refresh from Meta failed: {refresh_error}"
	frappe.db.set_single_value(SETTINGS, {"last_synced_on": now_datetime(), "last_sync_result": summary})
	return result


def run_sync_job():
	"""Background job for the button: sync and tell the user how it went."""
	user = frappe.session.user
	try:
		result = sync_templates()
		message, indicator = (
			f"Whatomate templates synced: {result['created']} new, {result['updated']} updated, "
			f"{result['deactivated']} turned off.",
			"orange" if result["refresh_error"] else "green",
		)
	except Exception as e:
		frappe.log_error(title="Whatomate template sync failed")
		frappe.db.set_single_value(SETTINGS, {"last_synced_on": now_datetime(), "last_sync_result": f"Failed: {e}"})
		message, indicator = f"Whatomate template sync failed: {e}", "red"
	frappe.publish_realtime("whatomate_sync_done", {"message": message, "indicator": indicator}, user=user)


def scheduled_sync():
	"""Hourly, when Whatomate is enabled and "Sync Templates Every Hour" is on."""
	settings = frappe.get_cached_doc(SETTINGS)
	if not (cint(settings.enabled) and cint(settings.auto_sync) and settings.base_url):
		return
	try:
		sync_templates()
	except Exception:
		frappe.log_error(title="Whatomate scheduled template sync failed")


# ----------------------------------------------------------------------------
# Desk API
# ----------------------------------------------------------------------------


@frappe.whitelist()
def sync_now():
	frappe.only_for(SYNC_ROLES)
	get_settings()
	frappe.enqueue(
		"ito_customization.ito_customization.whatomate.run_sync_job",
		queue="long",
		job_id="whatomate_template_sync",
		deduplicate=True,
		enqueue_after_commit=True,
	)
	return True


@frappe.whitelist()
def test_connection():
	"""First page of approved templates, raw, to check the key and see the real response shape."""
	frappe.only_for("System Manager")
	settings = get_settings(require_enabled=False)
	try:
		body = request(
			"GET",
			"/api/templates",
			params={"status": "APPROVED", "account": settings.account_name, "limit": 5, "page": 1},
			settings=settings,
		)
	except WhatomateError as e:
		return {"ok": False, "error": str(e)}
	return {"ok": True, "count": len(_unwrap_list(body)), "response": body}
