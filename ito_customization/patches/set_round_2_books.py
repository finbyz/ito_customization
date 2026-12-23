import frappe


def execute():
	"""Round 2 offers the Round 1 student guide and its own previous year papers, unless already chosen."""
	offers = {
		"workbook_offer": "Do Not Offer",
		"guide_offer": "Same Book as Round 1",
		"paper_offer": "Separate Round 2 Book",
	}
	for field, offer in offers.items():
		if not frappe.db.get_single_value("Round 2 Settings", field):
			frappe.db.set_single_value("Round 2 Settings", field, offer, update_modified=False)
