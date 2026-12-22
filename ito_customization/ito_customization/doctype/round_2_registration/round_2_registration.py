import frappe
from frappe import _
from frappe.model.document import Document

from ito_customization.ito_customization.academic_year import year_key


class Round2Registration(Document):
	def autoname(self):
		# One record per school and year, so the name says which: R2-TS1500-2026
		self.name = f"R2-{self.customer}-{year_key(self.academic_year) or self.academic_year}"

	def validate(self):
		self.validate_one_per_year()
		self.validate_students()
		self.set_totals()

	def validate_one_per_year(self):
		other = frappe.db.get_value(
			"Round 2 Registration",
			{"customer": self.customer, "academic_year": self.academic_year, "name": ["!=", self.name or ""]},
		)
		if other:
			frappe.throw(_("{0} already has the Round 2 Registration {1} for this year.").format(self.customer, other))

	def validate_students(self):
		seen = set()
		for row in self.students:
			key = (row.result, row.subject)
			if key in seen:
				frappe.throw(
					_("Row {0}: {1} is already registered for {2}.").format(row.idx, row.student_name, row.subject)
				)
			seen.add(key)

	def set_totals(self):
		from ito_customization.ito_customization import round_two

		round_two.set_totals(self)

	@frappe.whitelist()
	def refresh_payment(self):
		self.check_permission("write")
		self.save()
