import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import now_datetime

from ito_customization.ito_customization.academic_year import year_key


class Round2Registration(Document):
	def autoname(self):
		# One record per school and year, so the name says which: R2-TS1500-2026
		# One a student made on the link has the roll number too: R2-TS1500-2026-TS1500005001
		self.name = f"R2-{self.customer}-{year_key(self.academic_year) or self.academic_year}"
		if self.student_result:
			self.name += f"-{(frappe.db.get_value('Result', self.student_result, 'roll_no') or self.student_result).upper()}"

	def validate(self):
		self.validate_one_per_year()
		self.validate_students()
		self.set_totals()
		self.set_student_status()

	def on_update(self):
		if self.student_result:
			from ito_customization.ito_customization import round_two

			round_two.remove_from_school(self)

	def set_student_status(self):
		"""A student has nothing to submit: the registration stands once a subject is paid for."""
		if not self.student_result:
			return
		paid = any(row.fee_covered for row in self.students)
		self.status = "Submitted" if paid else "Draft"
		self.submitted_on = (self.submitted_on or now_datetime()) if paid else None

	def validate_one_per_year(self):
		other = frappe.db.get_value(
			"Round 2 Registration",
			{
				"customer": self.customer,
				"academic_year": self.academic_year,
				"student_result": self.student_result or ["is", "not set"],
				"name": ["!=", self.name or ""],
			},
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
