import frappe

from ito_customization.ito_customization.doctype.result.result import latest_academic_year


def execute():
	"""Fill the new Result.academic_year from the Round 1 and Round 2 rows of existing Results."""
	frappe.reload_doc("ito_customization", "doctype", "result")

	years = {}
	for doctype, field in (("Result Round 1", "academic_year"), ("Result Round 2", "academic_year_2")):
		for row in frappe.get_all(
			doctype, filters={"parenttype": "Result", field: ["is", "set"]}, fields=["parent", field]
		):
			years.setdefault(row.parent, []).append(row.get(field))

	by_year = {}
	for name, values in years.items():
		year = latest_academic_year(values)
		if year:
			by_year.setdefault(year, []).append(name)

	for year, names in by_year.items():
		for start in range(0, len(names), 1000):
			frappe.db.set_value(
				"Result",
				{"name": ["in", names[start : start + 1000]]},
				"academic_year",
				year,
				update_modified=False,
			)
