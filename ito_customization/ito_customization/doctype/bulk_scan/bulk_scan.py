# Copyright (c) 2026, FinByz Tech Pvt Ltd and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class BulkScan(Document):
	def validate(self):
		if not self.is_new() and self.status != "Draft":
			for field in ("academic_year", "round"):
				if self.has_value_changed(field):
					frappe.throw(_("{0} cannot be changed after the scan was started.").format(_(self.meta.get_label(field))))

	def on_trash(self):
		from ito_customization.ito_customization.bulk_scan import is_running

		if is_running(self.name):
			frappe.throw(_("This scan is still running."))
		# The saved sheets show their page from this file, which is deleted together with the scan.
		sheets = [row.reference_name for row in self.results if row.reference_name]
		if self.scan_type == "OMR" and sheets and frappe.db.exists("OMR Sheet", {"name": ["in", sheets]}):
			frappe.throw(_("OMR Sheets were saved from this scan and still show its pages. Delete those sheets first."))
