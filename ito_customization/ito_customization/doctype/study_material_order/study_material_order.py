import frappe
from frappe.model.document import Document
from frappe.model.naming import make_autoname


class StudyMaterialOrder(Document):
    def autoname(self):
        if not self.customer:
            frappe.throw("Customer is required before creating Study Material Order")

        self.name = make_autoname(f"{self.customer}-.####")