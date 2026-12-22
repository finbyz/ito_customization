import frappe


def execute():
	"""Books Selection is now Study Material Order. Runs before the doctypes are synced, so the
	existing records move with the name."""
	if frappe.db.exists("DocType", "Books Selection") and not frappe.db.exists("DocType", "Study Material Order"):
		frappe.rename_doc("DocType", "Books Selection", "Study Material Order", force=True)
