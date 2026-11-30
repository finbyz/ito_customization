"""Data for the Chitrakala hall ticket (print format "Chitrakala Hall Ticket").

Chitrakala students are Registered Students like ITO students; their school has Customer.is_chitrakala
ticked. The ticket ticks the competitions the student entered and lists each one's date.

Chitrakala schools do not pick an exam slot (their Exams Summary only counts students per group), so
the date printed is TG Date 1 of the competition in the Yearly Exam Date:

	Registered Students.school (Customer)
		-> Exams Summary.exam_detail, or else the Yearly Exam Date of the student's academic year
			-> Yearly Exam Date CT (for_chitrakala = 1).tg_date_1
"""

import frappe
from frappe.utils import getdate

from ito_customization.ito_customization.academic_year import academic_year_variants

# The six competitions, in the order the ticket design shows them. Each is matched on words in the
# subject name, since the School Subject names vary ("Caricature (Cartoon)", "Cartoon Making").
# Caricature comes before Cartoon Making: "Caricature (Cartoon)" also contains "cartoon".
COMPETITIONS = [
	("colouring", "Colouring Competition", ("colouring", "coloring")),
	("handwriting", "Handwriting Competition", ("handwriting",)),
	("sketching", "Sketching Competition", ("sketching",)),
	("caricature", "Caricature", ("caricature",)),
	("cartoon", "Cartoon Making", ("cartoon",)),
	("greeting", "Greeting Card Making", ("greeting",)),
]
# Display order on the ticket (Cartoon Making is above Caricature in the design).
TICKET_ORDER = ["colouring", "handwriting", "sketching", "cartoon", "caricature", "greeting"]


def competition_key(subject):
	"""'Sketching Competition' -> 'sketching'; None when the subject is not a Chitrakala competition."""
	text = str(subject or "").lower()
	for key, _label, words in COMPETITIONS:
		if any(word in text for word in words):
			return key
	return None


def is_chitrakala_school(school):
	if not school:
		return False
	return bool(frappe.db.get_value("Customer", school, "is_chitrakala"))


def _exam_detail(school, academic_year):
	"""The Yearly Exam Date that holds the school's Chitrakala dates."""
	for summary in frappe.get_all(
		"Exams Summary",
		filters={"customer": school, "is_little_champ": 0},
		fields=["exam_detail"],
		order_by="modified desc",
	):
		if summary.exam_detail and frappe.db.exists(
			"Yearly Exam Date CT", {"parent": summary.exam_detail, "for_chitrakala": 1}
		):
			return summary.exam_detail

	filters = {"docstatus": 1, "is_little_champ": 0}
	if academic_year:
		filters["academic_year"] = ["in", academic_year_variants(academic_year)]
	for name in frappe.get_all("Yearly Exam Date", filters=filters, pluck="name", order_by="creation desc"):
		if frappe.db.exists("Yearly Exam Date CT", {"parent": name, "for_chitrakala": 1}):
			return name
	return None


def competition_dates(school, academic_year=None):
	"""{competition key: 'dd-mm-yyyy'}: TG Date 1 of each Chitrakala competition for the school."""
	dates = {}
	exam_detail = _exam_detail(school, academic_year) if school else None
	if not exam_detail:
		return dates
	for row in frappe.get_all(
		"Yearly Exam Date CT",
		filters={"parent": exam_detail, "for_chitrakala": 1},
		fields=["subject", "tg_date_1"],
		order_by="idx asc",
	):
		key = competition_key(row.subject)
		if key and row.tg_date_1 and key not in dates:
			dates[key] = getdate(row.tg_date_1).strftime("%d-%m-%Y")
	return dates


def competition_labels(subjects):
	"""The Chitrakala competitions among a student's subjects, as ticket labels in ticket order."""
	keys = {competition_key(s) for s in subjects or []} - {None}
	labels = {key: label for key, label, _words in COMPETITIONS}
	return [labels[key] for key in TICKET_ORDER if key in keys]


def _city_state(school):
	if not school:
		return ""
	rows = frappe.db.sql(
		"""
		select addr.city, addr.state
		from `tabAddress` addr
		inner join `tabDynamic Link` dl on dl.parent = addr.name
		where dl.link_doctype = 'Customer' and dl.link_name = %s
		order by addr.is_primary_address desc, addr.modified desc
		limit 1
		""",
		school,
		as_dict=True,
	)
	if not rows:
		return ""
	return ", ".join(part for part in (rows[0].city, rows[0].state) if part).upper()


def get_chitrakala_hall_ticket_data(doc):
	"""Everything the Chitrakala ticket prints for one Registered Students record.

	{
		"competitions": [{"key", "label", "registered", "date"}, ...]   # all six, in ticket order
		"dates": [{"label", "date"}, ...]                                 # the student's, for the box
		"city_state": "CHENNAI, TAMIL NADU",
	}
	"""
	school = doc.get("school")

	registered = set()
	for row in doc.get("subjects_registered") or []:
		key = competition_key(row.get("subject")) or competition_key(row.get("abbr"))
		if key:
			registered.add(key)

	dates = competition_dates(school, doc.get("academic_year"))

	labels = {key: label for key, label, _words in COMPETITIONS}
	competitions = [
		{"key": key, "label": labels[key], "registered": key in registered, "date": dates.get(key, "")}
		for key in TICKET_ORDER
	]
	return {
		"competitions": competitions,
		"dates": [{"label": c["label"], "date": c["date"]} for c in competitions if c["registered"]],
		"city_state": _city_state(school),
	}
