import frappe

from ito_customization.ito_customization.doctype.result.result import ROUND_2_COLUMNS, find_row

CHUNK = 1000


def execute():
	"""Move qualified subjects from empty Round 2 rows to the Round 1 rows, then remove those rows.

	A Round 2 row is now a Round 2 result. One without a matching Round 1 subject is kept, as it is
	the only record that the student qualified in it.
	"""
	frappe.reload_doc("ito_customization", "doctype", "result_round_1")

	empty = [
		row
		for row in frappe.get_all(
			"Result Round 2",
			filters={"parenttype": "Result", "parentfield": "round_2"},
			fields=["name", "parent", "subject_2", "academic_year_2", *ROUND_2_COLUMNS],
		)
		if not any(str(row.get(field) or "").strip() for field in ROUND_2_COLUMNS)
	]
	if not empty:
		return

	round_1 = {}
	for parents in chunks(sorted({row.parent for row in empty})):
		for row in frappe.get_all(
			"Result Round 1",
			filters={"parent": ["in", parents], "parenttype": "Result", "parentfield": "round_1"},
			fields=["name", "parent", "subject", "academic_year"],
			order_by="parent asc, idx asc",
		):
			round_1.setdefault(row.parent, []).append(row)

	ticked, removed = set(), []
	for row in empty:
		match = find_row(round_1.get(row.parent), "subject", "academic_year", row.subject_2, row.academic_year_2)
		if match:
			ticked.add(match.name)
			removed.append(row.name)

	for names in chunks(sorted(ticked)):
		frappe.db.set_value(
			"Result Round 1", {"name": ["in", names]}, "qualified_round_two", 1, update_modified=False
		)
	for names in chunks(removed):
		frappe.db.delete("Result Round 2", {"name": ["in", names]})


def chunks(items):
	for start in range(0, len(items), CHUNK):
		yield items[start : start + CHUNK]
