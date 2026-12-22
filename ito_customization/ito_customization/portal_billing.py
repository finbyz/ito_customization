"""Lets a school login save invoices for itself, without giving it lasting rights on billing records."""

from contextlib import contextmanager

import frappe


@contextmanager
def billing_access(customer, company, items, accounts=()):
	"""Save or submit a school's own invoice or payment as the school's login.

	Schools have no rights on invoices, items and accounts. ERPNext also checks read access to the items
	and to the receivable account (since November 2026), with no flag to skip that. Those records are
	shared for the length of the block and unshared in the same transaction.

	Callers must have checked that the customer is the user's own school.
	"""
	from erpnext.accounts.party import find_party_account

	needed = {("Item", item) for item in items}
	needed |= {("Account", account) for account in (find_party_account("Customer", customer, company), *accounts)}
	shares = []
	for doctype, name in needed:
		if name and not frappe.has_permission(doctype, "read", name):
			share = frappe.new_doc(
				"DocShare", share_doctype=doctype, share_name=name, user=frappe.session.user, read=1
			)
			share.set_new_name()
			shares.append(share)

	original = frappe.flags.ignore_permissions
	try:
		# Written directly: a normal share leaves "shared" and "unshared" comments on the document.
		for share in shares:
			share.db_insert()
		frappe.flags.ignore_permissions = True
		yield
	finally:
		frappe.flags.ignore_permissions = original
		if shares:
			frappe.db.delete("DocShare", {"name": ["in", [share.name for share in shares]]})
