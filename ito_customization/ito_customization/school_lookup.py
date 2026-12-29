"""Find the school a scanned form belongs to."""

import re
from difflib import SequenceMatcher

import frappe

CODE_FIELDS = ("name", "custom_ito_school_code", "custom_school_code")


def clean_code(code) -> str:
	return re.sub(r"[^A-Z0-9]", "", str(code or "").upper())


def school_codes(customer: str) -> set[str]:
	values = frappe.db.get_value("Customer", customer, CODE_FIELDS) or ()
	return {clean_code(value) for value in values if value}


def find_school(code) -> str | None:
	"""The Customer with exactly this school code. None when there is none, or more than one."""
	code = clean_code(code)
	if not code:
		return None
	found = {name for field in CODE_FIELDS for name in frappe.get_all("Customer", {field: code}, pluck="name")}
	return found.pop() if len(found) == 1 else None


def name_likeness(written, name) -> float:
	plain = lambda text: re.sub(r"[^a-z0-9]", "", str(text or "").lower())
	return SequenceMatcher(None, plain(written), plain(name)).ratio()


def suggest_school(name) -> str | None:
	"""The school whose name is most like the written one. Only a suggestion for a person to confirm."""
	if not name:
		return None
	best = max(
		((name_likeness(name, row.customer_name), row.name) for row in frappe.get_all("Customer", fields=["name", "customer_name"], limit=0)),
		default=(0, None),
	)
	return best[1] if best[0] > 0.7 else None
