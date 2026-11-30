"""Data for the WOF hall ticket (print format "WOF Hall Ticket").

WOF students are Registered Students like ITO students; their school has Customer.custom_is_wof
ticked. The ticket lists the student's WOF exams on the right with the date of each one. Nothing on
the exam panel is fixed: the exams and their order come from the school's WOF Exams Summary.

	Registered Students.school (Customer)
		-> Exams Summary (is_wof = 1), else the school's ITO Exams Summary
			.exam_detail -> Yearly Exam Date CT: the exams and their order (Chitrakala rows left out)
			.exam_summary (Exam Summary CT) for the student's class: the date (slot_date) of each exam
		Registered Students CT: the exams the student registered for

Dates are the slot dates the school picked, as on the ITO ticket. An exam with no slot date prints
with an empty date box.
"""

import re

import frappe
from frappe.utils import cint, getdate

from ito_customization.ito_customization.academic_year import academic_year_variants

# Rows in the design's exam panel. The panel is 112 mm tall below its header.
PANEL_BODY_MM = 112.0
MAX_ROW_MM = 14.0


def is_wof_school(school):
	if not school:
		return False
	return bool(cint(frappe.db.get_value("Customer", school, "custom_is_wof")))


def _norm(text):
	return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def _code_in_brackets(subject):
	match = re.search(r"\(([^)]+)\)\s*$", str(subject or ""))
	return match.group(1).strip() if match else ""


def _display_name(subject):
	"""'Commerce Olympiad (CIO)' -> 'Commerce Olympiad'."""
	return re.sub(r"\s*\([^)]*\)\s*$", "", str(subject or "")).strip()


def _wof_summary(school):
	"""The school's WOF Exams Summary, or its ITO one when it has no WOF one."""
	for is_wof in (1, 0):
		rows = frappe.get_all(
			"Exams Summary",
			filters={"customer": school, "is_little_champ": 0, "is_wof": is_wof},
			fields=["name", "exam_detail"],
			order_by="modified desc",
			limit_page_length=1,
		)
		if rows:
			return rows[0]
	return None


def _fallback_exam_detail(academic_year):
	filters = {"docstatus": 1, "is_little_champ": 0}
	if academic_year:
		filters["academic_year"] = ["in", academic_year_variants(academic_year)]
	return frappe.db.get_value("Yearly Exam Date", filters, "name", order_by="creation desc")


def _abbr_map(subjects):
	if not subjects:
		return {}
	return {
		row.name: row.abbr.strip()
		for row in frappe.get_all(
			"School Subject", filters={"name": ["in", list(subjects)]}, fields=["name", "abbr"]
		)
		if row.abbr and row.abbr.strip()
	}


def get_wof_hall_ticket_data(doc):
	"""Everything the WOF ticket prints for one Registered Students record.

	{
		"exams": [{"code", "name", "date"}, ...],   # the student's exams, in Yearly Exam Date order
		"city_state": "CHENNAI, TAMIL NADU",
		"row_mm": 12.44,                             # row height that fills the panel
		"filler_mm": 0,                              # empty space under the last row
		"size": "lg" | "md" | "sm",
	}
	"""
	from ito_customization.ito_customization.doc_events.chitrakala_hall_ticket import (
		_city_state,
		competition_key,
	)

	school = doc.get("school")
	student_class = str(doc.get("class") or "").strip()

	summary = _wof_summary(school) if school else None
	exam_detail = (summary.exam_detail if summary else None) or _fallback_exam_detail(doc.get("academic_year"))

	# 1. The exams of the year, in order (Chitrakala competitions are not WOF exams).
	detail_rows = []
	if exam_detail:
		detail_rows = [
			row
			for row in frappe.get_all(
				"Yearly Exam Date CT",
				filters={"parent": exam_detail},
				fields=["subject", "school_subject", "for_chitrakala"],
				order_by="idx asc",
			)
			if row.subject and not cint(row.for_chitrakala)
		]

	# 2. The student's registered exams.
	registered = []
	for row in doc.get("subjects_registered") or []:
		subject = row.get("subject")
		if subject:
			registered.append({"subject": subject, "abbr": (row.get("abbr") or "").strip()})

	# 3. The slot dates the school picked for the student's class.
	class_dates = {}
	if summary and student_class:
		for row in frappe.get_all(
			"Exam Summary CT",
			filters={"parent": summary.name, "parenttype": "Exams Summary", "class": student_class},
			fields=["subject", "slot_date"],
		):
			if row.subject and row.slot_date:
				class_dates.setdefault(row.subject, row.slot_date)

	abbr = _abbr_map(
		{r.subject for r in detail_rows} | {r["subject"] for r in registered} | set(class_dates)
	)

	def code_of(subject, fallback=""):
		return (abbr.get(subject) or fallback or _code_in_brackets(subject) or _display_name(subject)).upper()

	# Keys a subject can be matched on: its name, its name without "(CODE)", and its code.
	def keys_of(subject, code):
		return {k for k in (_norm(subject), _norm(_display_name(subject)), _norm(code)) if k}

	registered_keys = set()
	for row in registered:
		registered_keys |= keys_of(row["subject"], code_of(row["subject"], row["abbr"]))

	dates_by_key = {}
	for subject, slot_date in class_dates.items():
		for key in keys_of(subject, code_of(subject)):
			dates_by_key.setdefault(key, slot_date)

	def date_for(keys):
		for key in keys:
			if key in dates_by_key:
				return getdate(dates_by_key[key]).strftime("%d-%m-%Y")
		return ""

	exams, seen = [], set()

	def add(subject, code):
		keys = keys_of(subject, code)
		if keys & seen:
			return
		seen.update(keys)
		exams.append({"code": code, "name": _display_name(subject) or subject, "date": date_for(keys)})

	for row in detail_rows:
		code = code_of(row.subject, row.school_subject)
		if keys_of(row.subject, code) & registered_keys:
			add(row.subject, code)
	# Registered exams that the Yearly Exam Date does not list still go on the ticket,
	# except Chitrakala competitions, which have their own ticket.
	for row in registered:
		if competition_key(row["subject"]):
			continue
		add(row["subject"], code_of(row["subject"], row["abbr"]))

	# A student with no subjects at all: show what the school booked for the class instead.
	if not exams and not registered:
		for row in detail_rows:
			code = code_of(row.subject, row.school_subject)
			if date_for(keys_of(row.subject, code)):
				add(row.subject, code)

	count = len(exams) or 1
	row_mm = round(min(PANEL_BODY_MM / count, MAX_ROW_MM), 2)
	filler_mm = round(max(PANEL_BODY_MM - row_mm * len(exams), 0), 2)
	return {
		"exams": exams,
		"city_state": _city_state(school),
		"row_mm": row_mm,
		"filler_mm": filler_mm,
		"size": "lg" if row_mm >= 12 else ("md" if row_mm >= 9.5 else "sm"),
	}
