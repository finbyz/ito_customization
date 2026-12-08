"""Give WhatsApp messages Meta already refused the plain explanation and retry time new failures get."""

import frappe
from frappe.utils import add_to_date, format_datetime

from ito_customization.ito_customization.doc_events.whatsapp_outputs import (
	LOG,
	MARKETING_LIMIT,
	RETRY_AFTER_HOURS,
	failure_values,
	meta_block,
)


def execute():
	if not frappe.db.has_column(LOG, "meta_block"):
		return
	for log in frappe.get_all(
		LOG, filters={"status": "Failed", "meta_block": ["is", "not set"]}, fields=["name", "error", "modified"]
	):
		if not meta_block(log.error):
			continue
		values = failure_values(log.error)
		if values["meta_block"] == MARKETING_LIMIT:
			# Count the day from when it failed, not from now.
			retry_after = add_to_date(log.modified, hours=RETRY_AFTER_HOURS)
			values["error"] = values["error"].replace(
				format_datetime(values["retry_after"], "d MMM, h:mm a"), format_datetime(retry_after, "d MMM, h:mm a")
			)
			values["retry_after"] = retry_after
		frappe.db.set_value(LOG, log.name, values, update_modified=False)
