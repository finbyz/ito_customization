# Copyright (c) 2026, FinByz Tech Pvt Ltd and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

MAX_QUESTIONS = 50
JUNIOR_QUESTIONS = 35  # "Question No. 36 onwards for class 5th and above"


class OMRSheet(Document):
	def validate(self):
		self.set_roll_no()
		self.set_answer_counts()

	def on_update(self):
		update_omr_counts(self.omr)

	def after_delete(self):
		update_omr_counts(self.omr)

	def set_roll_no(self):
		student_class = str(self.get("class") or "")
		parts = [
			(self.school_code or "").strip().upper(),
			student_class.zfill(2) if student_class.isdigit() else student_class,
			(self.serial_no or "").strip().zfill(3) if self.serial_no else "",
		]
		# Same shape as the roll numbers generated on Registered Students: HP1028 + 08 + 033.
		self.roll_no = "".join(parts) if all(parts) else None

	def set_answer_counts(self):
		junior = cint(self.get("class")) in (1, 2, 3, 4)
		self.total_questions = JUNIOR_QUESTIONS if junior else MAX_QUESTIONS
		answers = [self.get(f"q{number}") or "" for number in range(1, self.total_questions + 1)]
		self.multiple = answers.count("Multiple")
		self.blank = answers.count("")
		self.answered = len(answers) - self.blank - self.multiple


@frappe.whitelist(methods=["POST"])
def set_reviewed(name: str, reviewed: int = 1) -> str:
	"""Mark a sheet as checked by a person, or send it back for review."""
	sheet = frappe.get_doc("OMR Sheet", name)
	sheet.check_permission("write")
	sheet.status = "Reviewed" if cint(reviewed) else "Needs Review"
	sheet.save()
	return sheet.status


def update_omr_counts(omr: str) -> None:
	if not omr or not frappe.db.exists("OMR", omr):
		return
	frappe.db.set_value("OMR", omr, {
		"sheets_scanned": frappe.db.count("OMR Sheet", {"omr": omr}),
		"sheets_to_review": frappe.db.count("OMR Sheet", {"omr": omr, "status": "Needs Review"}),
	})
