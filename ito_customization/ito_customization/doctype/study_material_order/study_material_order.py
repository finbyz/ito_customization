import frappe
from frappe.model.document import Document
from frappe.model.naming import make_autoname
from frappe.utils import cint, flt

# Book fields of the rows. School Subject has a table with the same name for each, with item and price.
BOOK_FIELDS = {
    "practice_workbook_110": "Workbook",
    "student_guide_220": "Student Guide",
    "prev_year_paper_160": "Previous Years' Paper",
    "text_book": "Text Book",
    "work_book": "Work Book",
}


class StudyMaterialOrder(Document):
    def autoname(self):
        if not self.customer:
            frappe.throw("Customer is required before creating Study Material Order")

        self.name = make_autoname(f"{self.customer}-.####")

    def validate(self):
        # Scanned orders only: a correction during the review must change the total as well.
        if self.scan_file:
            self.set_order_totals()

    def set_order_totals(self):
        prices = get_book_prices({row.subject for row in self.select_books if row.subject})
        self.total_copies = self.total_amount = 0
        for row in self.select_books:
            for field in BOOK_FIELDS:
                copies = cint(row.get(field))
                self.total_copies += copies
                self.total_amount += copies * prices.get((row.subject, field, str(row.class_grade)), 0)


def get_book_prices(subjects) -> dict:
    """{(subject, book field, class): price} from the book tables of the subjects."""
    if not subjects:
        return {}
    rows = frappe.get_all(
        "School Subject CT",
        filters={"parenttype": "School Subject", "parent": ["in", list(subjects)], "parentfield": ["in", list(BOOK_FIELDS)]},
        fields=["parent", "parentfield", "class", "item_price"],
        order_by="idx desc",  # the first row of a class counts, as on the book order page
    )
    return {(row.parent, row.parentfield, str(row["class"])): flt(row.item_price) for row in rows}
