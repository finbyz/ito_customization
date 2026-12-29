import frappe
from frappe import _
from frappe.desk.notifications import get_open_count

EXAM_DETAIL = "Yearly Exam Date"
TICKET = "HD Ticket"

# ERPNext connections ITO does not use on a school
HIDDEN = {
	"Bank Account",
	"Dunning",
	"Installation Note",
	"Maintenance Visit",
	"Party Specific Item",
	"Pricing Rule",
	"Project",
	"Subscription",
	"Warranty Claim",
}


def get_layout():
	"""Groups in the order the school moves through them, with one line about each record."""
	return [
		(
			_("Registration"),
			{
				"School Registration Scan": _("Scanned registration forms"),
				"Exams Summary": _("Student count per exam"),
				"Round 2 Registration": _("Students going to Round 2"),
				"Teacher": _("Teachers and coordinators"),
				"Teacher Entry": _("WOF teacher entries"),
				"Competition Entry Matrix": _("WOF entries by group"),
			},
		),
		(
			_("Students"),
			{
				"Registered Students": _("Students with roll numbers"),
				"Bulk Student List": _("Lists sent from the portal"),
				"Student Portal": _("Self-registered students"),
			},
		),
		(
			_("Exams and Results"),
			{
				EXAM_DETAIL: _("Exam dates and subjects"),
				"OMR": _("OMR sheet status by round"),
				"Result": _("Round 1 and 2 results"),
			},
		),
		(
			_("Books and Orders"),
			{
				"Study Material Order": _("Books ordered"),
				"Sales Order": _("Confirmed orders"),
				"Delivery Note": _("Items dispatched"),
			},
		),
		(
			_("Billing"),
			{
				"Sales Invoice": _("Invoices raised"),
				"Payment Entry": _("Payments received"),
			},
		),
		(
			_("Enquiries and Support"),
			{
				"Opportunity": _("Enquiries and app leads"),
				"Quotation": _("Prices offered"),
				TICKET: _("Helpdesk tickets"),
				"Issue": _("Problems and questions"),
			},
		),
	]


def get_data(data):
	"""Rearrange the Customer connections. Used by override_doctype_dashboards."""
	data.non_standard_fieldnames["Result"] = "school"

	# These do not link to Customer directly, so get_connection_counts finds the records.
	# Being internal links also hides the + button, which could not link a new record.
	for doctype in INDIRECT:
		data.internal_links[doctype] = "indirect"
	data.method = f"{__name__}.get_connection_counts"

	existing = [item for group in data.transactions for item in group["items"]]
	existing += [doctype for doctype in ("Result", "Round 2 Registration", "School Registration Scan", *INDIRECT) if doctype not in existing]

	transactions, descriptions = [], {}
	for label, records in get_layout():
		items = [doctype for doctype in records if doctype in existing]
		if items:
			transactions.append(make_group(label, items, data))
			descriptions.update({doctype: records[doctype] for doctype in items})

	# A connection added later in Customize Form still shows, at the end
	other = [doctype for doctype in existing if doctype not in descriptions and doctype not in HIDDEN]
	if other:
		transactions.append(make_group(_("Other"), other, data))

	data.transactions = transactions
	data.link_descriptions = descriptions
	data.link_labels = {EXAM_DETAIL: _("Exam Detail")}
	return data


def make_group(label, items, data):
	return {
		"label": label,
		"items": items,
		"fieldnames": {doctype: data.non_standard_fieldnames.get(doctype, data.fieldname) for doctype in items},
	}


def get_exam_details(customer):
	"""Exam Details used in the school's Exams Summary."""
	used = frappe.get_all(
		"Exams Summary",
		filters={"customer": customer, "exam_detail": ["is", "set"]},
		pluck="exam_detail",
		distinct=True,
	)
	return frappe.get_list(EXAM_DETAIL, filters={"name": ["in", used]}, pluck="name") if used else []


def get_tickets(customer):
	"""Tickets of the school's HD Customer, and tickets with no HD Customer raised by its contacts."""
	names = []
	if hd_customers := frappe.get_all("HD Customer", filters={"erpnext_customer": customer}, pluck="name"):
		names += frappe.get_list(TICKET, filters={"customer": ["in", hd_customers]}, pluck="name")

	contacts = frappe.get_all(
		"Dynamic Link",
		filters={"parenttype": "Contact", "link_doctype": "Customer", "link_name": customer},
		pluck="parent",
	)
	if contacts:
		names += frappe.get_list(
			TICKET, filters={"customer": ["is", "not set"], "contact": ["in", contacts]}, pluck="name"
		)
	return names


INDIRECT = {EXAM_DETAIL: get_exam_details, TICKET: get_tickets}


@frappe.whitelist(methods=["GET"])
def get_connection_counts(doctype: str, name: str, items: str | list | None = None):
	"""Standard connection counts, plus the records in INDIRECT."""
	out = get_open_count(doctype, name, items)
	counts = out.get("count")
	if doctype != "Customer" or not counts:
		return out

	for key in ("internal_links_found", "external_links_found"):
		counts[key] = [d for d in counts[key] if d["doctype"] not in INDIRECT]

	for linked, get_names in INDIRECT.items():
		names = [str(n) for n in get_names(name)] if frappe.has_permission(linked, "read") else []
		counts["internal_links_found"].append(
			{"doctype": linked, "open_count": 0, "count": len(names), "names": names}
		)
	return out
