# Copyright (c) 2026, FinByz Tech Pvt Ltd and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from ito_customization.ito_customization.registration_approval import compare_with_erp


class SchoolRegistrationScan(Document):
	def validate(self):
		if not self.is_new() and self.get_doc_before_save().status == "Approved":
			frappe.throw(_("This form is approved. Change the school itself, or scan a new form."))
		if self.status == "To Review":
			compare_with_erp(self)
