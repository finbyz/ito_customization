import frappe
from frappe import _
from frappe.desk.notifications import get_open_count

EXAM_DETAIL = "Yearly Exam Date"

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
				"Exams Summary": _("Student count per exam"),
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
				"Issue": _("Problems and questions"),
			},
		),
	]


def get_data(data):
	"""Rearrange the Customer connections. Used by override_doctype_dashboards."""
	data.non_standard_fieldnames["Result"] = "school"

	# Has no customer field, the school reaches it through its Exams Summary: get_connection_counts
	# finds the records. Being an internal link also hides the + button, which could not link it.
	data.internal_links[EXAM_DETAIL] = "exam_detail"
	data.method = f"{__name__}.get_connection_counts"

	existing = [item for group in data.transactions for item in group["items"]]
	existing += [doctype for doctype in ("Result", EXAM_DETAIL) if doctype not in existing]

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


@frappe.whitelist(methods=["GET"])
def get_connection_counts(doctype: str, name: str, items: str | list | None = None):
	"""Standard connection counts, plus the Exam Details used in this school's Exams Summary."""
	out = get_open_count(doctype, name, items)
	counts = out.get("count")
	if doctype != "Customer" or not counts or not frappe.has_permission(EXAM_DETAIL, "read"):
		return out

	used = frappe.get_all(
		"Exams Summary", filters={"customer": name, "exam_detail": ["is", "set"]}, pluck="exam_detail", distinct=True
	)
	names = frappe.get_list(EXAM_DETAIL, filters={"name": ["in", used]}, pluck="name") if used else []

	counts["external_links_found"] = [d for d in counts["external_links_found"] if d["doctype"] != EXAM_DETAIL]
	counts["internal_links_found"].append(
		{"doctype": EXAM_DETAIL, "open_count": 0, "count": len(names), "names": names}
	)
	return out
