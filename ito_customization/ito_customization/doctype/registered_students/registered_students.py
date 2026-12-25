
import json

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.model.naming import make_autoname
from frappe.utils import format_date, getdate, today

from ito_customization.ito_customization.school_student_list import get_school_code


class RegisteredStudents(Document):
    def autoname(self):
        if not self.student_name or not self.student_name.strip():
            frappe.throw(_("Student Name is required."))

        name = self.student_name.strip()
        # A school-wide list holds many students with the same name; only a name that is already
        # taken gets a suffix, so every record that could be inserted before keeps its name.
        self.name = name
        suffix = 0
        while frappe.db.exists("Registered Students", self.name):
            suffix += 1
            self.name = f"{name}-{suffix}"

    def validate(self):
        # from_student_portal predates registration_source; keep the two in step so the portal-link
        # flow and hall-ticket lookups, which read from_student_portal, keep working.
        if self.registration_source == "Student Portal Link":
            self.from_student_portal = 1
        elif self.from_student_portal and not self.registration_source:
            self.registration_source = "Student Portal Link"


@frappe.whitelist(methods=["POST"])
def generate_roll_numbers_for_hall_tickets(school, student_class, names):
    if not frappe.has_permission("Registered Students", "write"):
        frappe.throw(
            _("You do not have permission to update Registered Students."),
            frappe.PermissionError,
        )

    if not isinstance(school, str) or not school.strip():
        frappe.throw(_("Select a valid School."))

    if not isinstance(student_class, str) or not student_class.strip():
        frappe.throw(_("Select both School and Class before generating roll numbers."))

    school = school.strip()
    student_class = student_class.strip()

    if isinstance(names, str):
        try:
            names = json.loads(names)
        except json.JSONDecodeError:
            frappe.throw(_("The selected student list is invalid."))

    if not isinstance(names, list) or not names:
        frappe.throw(_("Select at least one student."))

    if any(not isinstance(name, str) or not name for name in names):
        frappe.throw(_("The selected student list contains an invalid record."))

    school_doc = frappe.get_doc("Customer", school)
    school_doc.check_permission("read")

    application_deadline = school_doc.get("custom_application_deadline")
    if not application_deadline:
        frappe.throw(
            _("Set an Application Deadline on the selected Customer before generating roll numbers.")
        )

    if getdate(today()) <= getdate(application_deadline):
        frappe.throw(
            _(
                "Registration is ongoing. Application deadline: {0}. "
                "Roll numbers can only be generated after this date."
            ).format(format_date(application_deadline))
        )

    ito_code = get_school_code(school_doc)
    if not ito_code:
        frappe.throw(
            _("The selected school needs a School Code to generate roll numbers.")
        )

    student_docs = []

    for name in dict.fromkeys(names):
        student = frappe.get_doc("Registered Students", name)
        student.check_permission("write")

        if student.school != school or student.get("class") != student_class:
            frappe.throw(
                _("All selected students must match the filtered School and Class.")
            )

        if student.get("not_registered"):
            frappe.throw(_("Roll numbers cannot be generated for inactive students."))

        student_docs.append(student)

    student_docs.sort(
        key=lambda student: (
            (student.student_name or "").strip().casefold(),
            (student.serial_number or "").strip().casefold(),
            student.name.casefold(),
        )
    )

    class_code = student_class.lower().replace("class", "").strip()
    if class_code.isdigit():
        class_code = class_code.zfill(2)

    series = f"{ito_code}{class_code}.###"

    for student in student_docs:
        if not student.roll_no:
            student.roll_no = make_autoname(series)
            student.save()

    return {"names": [student.name for student in student_docs]}
