import frappe

GROUPS = {
	"Group A": ("Nursery", "Junior KG", "Senior KG"),
	"Group B": ("1", "2"),
	"Group C": ("3", "4", "5"),
	"Group D": ("6", "7", "8"),
	"Group E": ("9", "10", "11", "12"),
}


def execute():
	"""Class now holds its Chitrakala group. Start with the groups that were fixed in the code."""
	if frappe.db.exists("Class", {"chitrakala_group": ["is", "set"]}):
		return
	for group, classes in GROUPS.items():
		frappe.db.set_value(
			"Class", {"name": ["in", classes]}, "chitrakala_group", group, update_modified=False
		)
