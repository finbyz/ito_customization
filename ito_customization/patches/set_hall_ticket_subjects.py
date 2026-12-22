import frappe

from ito_customization.ito_customization.doc_events.hall_ticket_slot import _extract_code

# How each exam looked on the ITO hall ticket while the list was part of the print format.
EXAMS = {
	"ISO": ("Science Olympiad", "#e53935"),
	"IMO": ("Maths Olympiad", "#1e7ad6"),
	"EIO": ("English Olympiad", "#f28a13"),
	"GKIO": ("General Knowledge Olympiad", "#8a63c9"),
	"ICO": ("Computer Olympiad", "#10acc9"),
	"IDO": ("Drawing Olympiad", "#16b38a"),
	"NESO": ("Essay Olympiad", "#e5245f"),
	"NSSO": ("Science & Social Studies Olympiad", "#f7931e"),
	"NLRO": ("Logical Reasoning Olympiad", "#4b2c8f"),
	"NHO": ("Hindi Olympiad", "#5b3bb0"),
	"AO": ("Achievers Olympiad", "#2e9e3e"),
	"CIO": ("Commerce Olympiad", "#0a8fc7"),
	"ASTRONOMY": ("Astronomy Space Olympiad", "#c2185b"),
}
CODES = {"ASTRONOMY": "ASO"}


def execute():
	"""Move the exam names and colours of the ITO hall ticket to School Subject."""
	frappe.reload_doc("ito_customization", "doctype", "school_subject")

	for subject in frappe.get_all(
		"School Subject",
		filters={"little_champ": 0},
		fields=["name", "abbr", "hall_ticket_code", "hall_ticket_name", "hall_ticket_color"],
	):
		code = (subject.abbr or "").strip().upper() or _extract_code(subject.name)
		if code not in EXAMS:
			continue
		name, color = EXAMS[code]
		values = {"hall_ticket_code": CODES.get(code), "hall_ticket_name": name, "hall_ticket_color": color}
		values = {field: value for field, value in values.items() if value and not subject.get(field)}
		if values:
			frappe.db.set_value("School Subject", subject.name, values, update_modified=False)
