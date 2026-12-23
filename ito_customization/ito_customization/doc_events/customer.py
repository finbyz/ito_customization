

import frappe
import re
from frappe.utils import cint, flt


def sync_teachers(doc, method=None):

    # Teachers currently selected in child table
    current_teachers = {
        row.name1
        for row in doc.custom_school_teacher_details
        if row.name1
    }

    # Teachers already linked to this customer
    linked_teachers = frappe.get_all(
        "Teacher",
        filters={"school_name": doc.name},
        pluck="name"
    )

    # Remove school_name from deleted teachers
    for teacher_name in linked_teachers:
        if teacher_name not in current_teachers:
            # Only school_name changes, so write that field alone: a full save re-runs the Teacher's
            # validations (unique email) and can stop the Customer save on unrelated old data.
            frappe.db.set_value("Teacher", teacher_name, "school_name", "")

    # Update school_name for current teachers
    for teacher_name in current_teachers:
        if frappe.db.exists(
            "Teacher",
            teacher_name
        ):
            if frappe.db.get_value("Teacher", teacher_name, "school_name") == doc.name:
                continue
            frappe.db.set_value("Teacher", teacher_name, "school_name", doc.name)


def sync_school_name(doc, method=None):
    """A corrected school name reaches the copies other records keep of it.

    Registered Students.full_name (printed on the hall tickets) and the Exams Summary name are fetched
    from the Customer only when those records are saved, so they would keep the old name. Records are
    matched on the Customer ID, which is the school code, never on the name.
    """
    if doc.is_new() or not doc.has_value_changed("customer_name"):
        return
    for doctype, link_field, name_field in (
        ("Registered Students", "school", "full_name"),
        ("Exams Summary", "customer", "customer_name"),
    ):
        frappe.db.set_value(
            doctype, {link_field: doc.name}, name_field, doc.customer_name, update_modified=False
        )
    # Only the open Study Material Order: submitted ones are orders already placed.
    frappe.db.set_value(
        "Study Material Order", {"customer": doc.name, "is_submitted": 0}, "customer_name", doc.customer_name,
        update_modified=False,
    )


# custom_state stores a plain state name (from frappe.boot.india_state_options).
# Used only for domestic (non-Overseas) School Customers.
STATE_NAME_TO_CODE = {
    "Andhra Pradesh": "AP",
    "Arunachal Pradesh": "AR",
    "Assam": "AS",
    "Bihar": "BR",
    "Chhattisgarh": "CG",
    "Goa": "GA",
    "Gujarat": "GJ",
    "Haryana": "HR",
    "Himachal Pradesh": "HP",
    "Jharkhand": "JH",
    "Karnataka": "KA",
    "Kerala": "KR",
    "Madhya Pradesh": "MP",
    "Maharashtra": "MH",
    "Manipur": "MN",
    "Meghalaya": "ML",
    "Mizoram": "MZ",
    "Nagaland": "NL",
    "Odisha": "OD",
    "Punjab": "PB",
    "Rajasthan": "RJ",
    "Sikkim": "SK",
    "Tamil Nadu": "TN",
    "Telangana": "TS",
    "Tripura": "TR",
    "Uttar Pradesh": "UP",
    "Uttarakhand": "UK",
    "West Bengal": "WB",
    "Andaman and Nicobar Islands": "AN",
    "Chandigarh": "CH",
    "Dadra and Nagar Haveli and Daman and Diu": "DN",
    "Delhi": "DL",
    "Jammu and Kashmir": "JK",
    "Ladakh": "LA",
    "Lakshadweep Islands": "LD",
    "Puducherry": "PY",
    "Other Territory": "OT",
}


def get_prefix(doc):
    """Resolve the state or country prefix, with LC for Little Champ schools."""

    if doc.gst_category == "Overseas":
        if not doc.custom_country:
            return None

        country_code = frappe.db.get_value("Country", doc.custom_country, "code")
        prefix = country_code.upper() if country_code else None
    else:
        prefix = STATE_NAME_TO_CODE.get(doc.custom_state)

    return f"LC{prefix}" if prefix and doc.custom_is_little_champ else prefix


def _target_field(doc):
    return "custom_school_code" if doc.custom_is_little_champ else "custom_ito_school_code"

def _get_next_number(prefix):
    """
    Look at existing Customer names for this prefix and return the next
    number in sequence (max + 1).
    """
    existing = frappe.db.sql(
        """
        select name from `tabCustomer`
        where name like %s
        for update
        """,
        (f"{prefix}%",),
    )

    pattern = re.compile(rf"^{re.escape(prefix)}(\d+)$")
    max_num = 0

    for (name,) in existing:
        m = pattern.match(name)
        if m:
            num = int(m.group(1))
            if num > max_num:
                max_num = num

    return max_num + 1


# def _generate_code(prefix):
#     # Numbering is derived live from the max existing Customer name for
#     # this prefix (see _get_next_number) — not from a separate naming
#     # series counter — so it stays correct regardless of whether records
#     # were created via the form, autoname(), or Data Import.
#     next_num = _get_next_number(prefix)
#     # keeps the existing 5-digit zero-padded style: WB-01218, WB-01219...
#     return f"{prefix}-{next_num:05d}"

def _generate_code(prefix):
    # Numbering is derived live from the max existing Customer name for
    # this prefix (see _get_next_number) — not from a separate naming
    # series counter — so it stays correct regardless of whether records
    # were created via the form, autoname(), or Data Import.
    next_num = _get_next_number(prefix)
    # 4-digit zero-padded, no separator: AP0001, AP0002...
    return f"{prefix}{next_num:04d}"

def autoname(doc, method):
    """
    Runs on NEW Customers only. If a school code was entered (form or Data
    Import), use it as the ID. Otherwise generate prefix + next number.
    """
    if doc.custom_customer_category != "School Customer":
        return

    target_field = _target_field(doc)
    other_field = (
        "custom_ito_school_code"
        if target_field == "custom_school_code"
        else "custom_school_code"
    )

    # Prefer the field matching the Little Champ flag, fall back to the other one
    entered_code = (doc.get(target_field) or doc.get(other_field) or "").strip()

    if entered_code:
        if doc.custom_is_little_champ:
            entered_code = "LC" + (
                entered_code[2:] if entered_code.upper().startswith("LC") else entered_code
            )

        if frappe.db.exists("Customer", entered_code):
            frappe.throw(f"Customer / School Code {entered_code} already exists.")

        doc.name = entered_code
        doc.set(target_field, entered_code)
        return

    # No code entered -> auto-generate as before
    prefix = get_prefix(doc)

    if not prefix:
        frappe.throw(
            "Please set State (for domestic customers) or Country + GST "
            "Category = Overseas (for international customers) before "
            "saving — the Customer ID is generated from this."
        )

    code = _generate_code(prefix)
    doc.name = code
    doc.set(target_field, code)


def sync_school_code(doc, method):
    if doc.custom_customer_category != "School Customer":
        return

    if doc.is_new():
        return

    prefix = get_prefix(doc)
    if not prefix:
        return

    match = re.match(r"^([A-Za-z]+)\d+$", doc.name)
    current_prefix = match.group(1) if match else None

    # Chitrakala (CKMP0001) and WOF (WFBR0001) codes have the program before the state code: keep it.
    program = re.match(r"(CK|WF)[A-Z]{2,}$", current_prefix or "")
    if program:
        prefix = program.group(1) + prefix

    if current_prefix == prefix:
        return  # ID already matches current state/category — nothing to do

    # ... rest unchanged

    relevant_change = (
        doc.has_value_changed("custom_state")
        or doc.has_value_changed("custom_country")
        or doc.has_value_changed("gst_category")
        or doc.has_value_changed("custom_is_little_champ")
    )

    if not relevant_change:
        return

    new_name = _generate_code(prefix)

    # ERPNext's Customer.after_rename() controller method automatically
    # overwrites customer_name to match the new document name whenever
    # Selling Settings > Customer Naming By = "Customer Name". That fires
    # as part of frappe.rename_doc() below, regardless of our own naming
    # scheme — so capture the real customer_name first and restore it
    # immediately after the rename completes.
    original_customer_name = doc.customer_name

    frappe.rename_doc(
        doc.doctype,
        doc.name,
        new_name,
        force=True,
    )

    frappe.db.set_value(doc.doctype, new_name, "customer_name", original_customer_name)
    doc.customer_name = original_customer_name

    target_field = _target_field(doc)
    frappe.db.set_value(doc.doctype, new_name, target_field, new_name)

    doc.name = new_name
    doc.set(target_field, new_name)


# Customer Type of every Little Champ school, whatever the form, import or portal set.
LC_CUSTOMER_TYPE = "Littlechamp"


def validate(doc, method):
    if doc.custom_is_little_champ:
        doc.customer_type = LC_CUSTOMER_TYPE

    if doc.custom_customer_category != "School Customer":
        return

    if doc.gst_category == "Overseas":
        if doc.custom_country == "India":
            doc.custom_country = ""
    else:
        if doc.custom_country != "India":
            doc.custom_country = "India"



@frappe.whitelist()
def get_customer_summary(customer):
    """
    Return registration and book order summary
    for a Customer based on submitted Sales Invoices.
    """
    summary = {
        "registration_count": 0,
        "registration_amount": 0,
        "book_order_count": 0,
        "book_order_amount": 0,
    }

    if not customer:
        return summary

    invoices = frappe.get_all(
        "Sales Invoice",
        filters={"customer": customer, "docstatus": 1},
        pluck="name",
    )

    if invoices:
        registration_rows = frappe.get_all(
            "Sales Invoice Item",
            filters={
                "parent": ["in", invoices],
                "parenttype": "Sales Invoice",
                "item_group": "Fee component",
            },
            fields=[
                {"SUM": "qty", "as": "total_qty"},
                {"SUM": "amount", "as": "total_amount"},
            ],
            parent_doctype="Sales Invoice",
        )

        if registration_rows:
            summary["registration_count"] = cint(registration_rows[0].total_qty)
            summary["registration_amount"] = flt(registration_rows[0].total_amount)

    book_groups = frappe.get_all(
        "Item Group",
        filters={"custom_is_book": 1},
        pluck="name",
    )
    if not book_groups:
        return summary

    orders = frappe.get_all(
        "Sales Order",
        filters={"customer": customer, "docstatus": 1},
        pluck="name",
    )
    if not orders:
        return summary

    book_rows = frappe.get_all(
        "Sales Order Item",
        filters={
            "parent": ["in", orders],
            "parenttype": "Sales Order",
            "item_group": ["in", book_groups],
        },
        fields=[
            {"SUM": "qty", "as": "total_qty"},
            {"SUM": "amount", "as": "total_amount"},
        ],
        parent_doctype="Sales Order",
    )

    if book_rows:
        summary["book_order_count"] = cint(book_rows[0].total_qty)
        summary["book_order_amount"] = flt(book_rows[0].total_amount)

    return summary


def sync_token_expiry_with_deadline(doc, method=None):
    """Keep the student portal token expiry in step with the application deadline."""
    if doc.is_new() or not doc.get("custom_consent_token"):
        return
    if not doc.has_value_changed("custom_application_deadline"):
        return

    from ito_customization.ito_customization.doctype.student_portal.student_portal import (
        TOKEN_EXPIRY_FIELD,
        get_token_expiry,
    )

    frappe.db.set_value(
        "Customer",
        doc.name,
        TOKEN_EXPIRY_FIELD,
        get_token_expiry(doc.get("custom_application_deadline")),
        update_modified=False,
    )
