import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import getdate

from ito_customization.ito_customization.round_two import get_subjects


class Round2Settings(Document):
	def validate(self):
		self.validate_fee_item()
		self.validate_dates()
		self.validate_subjects()

	def validate_fee_item(self):
		"""Round 2 payments are told apart by their item, so it cannot be a Round 1 item."""
		if not self.fee_item:
			return
		form_name = frappe.db.get_value("Item", self.fee_item, "custom_form_name")
		if form_name:
			frappe.throw(
				_("{0} is already the fee item of {1}. Create a separate Item for Round 2.").format(
					frappe.bold(self.fee_item), form_name
				)
			)

	def validate_dates(self):
		opens, deadline, review = (
			getdate(value) if value else None
			for value in (self.registration_opens_on, self.application_deadline, self.review_window_deadline)
		)
		if opens and deadline and opens > deadline:
			frappe.throw(_("Registration Opens On must be on or before the Application Deadline."))
		if deadline and review and review < deadline:
			frappe.throw(_("Review Window Deadline must be on or after the Application Deadline."))

	def validate_subjects(self):
		# The same exam can exist under two names, so compare the exam codes.
		seen = set()
		for row, subject in zip(self.subjects, get_subjects(self), strict=True):
			if subject["abbr"] in seen:
				frappe.throw(_("Row {0}: {1} is already in the list.").format(row.idx, subject["abbr"]))
			seen.add(subject["abbr"])
