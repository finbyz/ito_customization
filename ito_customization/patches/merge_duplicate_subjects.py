import frappe
from frappe.model.rename_doc import rename_doc

# Created by the registration code beside the subjects that hold the abbreviation, books and exam dates.
DUPLICATES = {
	"Science Olympiad (ISO)": "International Science Olympiad",
	"Maths Olympiad (IMO)": "International Maths Olympiad",
	"English Olympiad (EIO)": "English International Olympiad",
	"General Knowledge Olympiad (GKIO)": "General Knowledge International Olympiad",
	"Computer Olympiad (ICO)": "International Computer Olympiad",
	"Drawing Olympiad (IDO)": "International Drawing Olympiad",
	"Essay Olympiad (NESO)": "National Essay Olympiad",
	"Social Studies Olympiad (NSSO)": "National Social Studies Olympiad",
	"Hindi Olympiad (NHO)": "National Hindi Olympiad",
	"Logical Reasoning Olympiad (NLRO)": "National Logical Reasoning Olympiad",
	"Commerce Olympiad (CIO)": "Commerce International Olympiad",
}


def execute():
	"""Merge the duplicate School Subjects. A subject that cannot be merged without losing data is left
	as it is and logged, so one of them never stops the migration."""
	merged = {}
	for old, new in DUPLICATES.items():
		if not (frappe.db.exists("School Subject", old) and frappe.db.exists("School Subject", new)):
			continue
		problem = get_problem(old, new)
		if problem:
			print(f"{old} not merged: {problem}")
			frappe.log_error("Duplicate School Subject not merged", f"{old} into {new}: {problem}")
			continue
		remove_repeated_rows("Yearly Exam Date CT", old, new)
		remove_repeated_rows("Round 2 Subject", old, new)
		rename_doc("School Subject", old, new, merge=True, show_alert=False, rebuild_search=False)
		merged[old] = new
		print(f"{old} merged into {new}")
	update_import_undo(merged)


def get_parents(doctype, subject):
	return set(frappe.get_all(doctype, filters={"subject": subject}, pluck="parent"))


def get_problem(old, new):
	if frappe.db.exists("School Subject CT", {"parenttype": "School Subject", "parent": old}):
		return "it has books of its own"
	repeated = get_parents("Yearly Exam Date CT", old) & get_parents("Yearly Exam Date CT", new)
	for row in frappe.get_all(
		"Yearly Exam Date CT",
		filters={"subject": old, "parent": ["in", list(repeated)]},
		fields=["parent", "tg_date_1", "tg_date_2", "tg_date_3"],
	):
		if row.tg_date_1 or row.tg_date_2 or row.tg_date_3:
			return f"both have exam dates in {row.parent}"
	for doctype in ("Exam Summary CT", "Books Selection CT", "Registered Students CT", "Result Round 1"):
		both = get_parents(doctype, old) & get_parents(doctype, new)
		if both:
			return f"both are used in {doctype} of {', '.join(sorted(both)[:5])}"
	return None


def remove_repeated_rows(doctype, old, new):
	"""Remove the old subject's row where the new subject is already listed, and close the gap in the row numbers."""
	for parent in get_parents(doctype, old) & get_parents(doctype, new):
		frappe.db.delete(doctype, {"parent": parent, "subject": old})
		for idx, name in enumerate(
			frappe.get_all(doctype, filters={"parent": parent}, pluck="name", order_by="idx asc"), start=1
		):
			frappe.db.set_value(doctype, name, "idx", idx, update_modified=False)


def update_import_undo(merged):
	"""Undoing an earlier bulk import puts rows back by subject name, so the name must still exist."""
	for old, new in merged.items():
		for row in frappe.get_all(
			"ITO Bulk Import Log", filters={"undo_data": ["like", f'%"{old}"%']}, fields=["name", "undo_data"]
		):
			frappe.db.set_value(
				"ITO Bulk Import Log",
				row.name,
				"undo_data",
				row.undo_data.replace(f'"{old}"', f'"{new}"'),
				update_modified=False,
			)
