# Copyright (c) 2026, FinByz Tech Pvt Ltd and contributors

from frappe.model.document import Document


class StudentNameChangeLog(Document):
	"""One student name change a school made from View Student List during the review window.

	Written only by school_student_list.update_student_name; read in the portal's Check Log pop-up.
	"""

	pass
