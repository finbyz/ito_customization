"""School-wide student list for the ITO, Little Champ and WOF Registration wizards.

A school is one of:
- a WOF school (Customer.custom_is_wof): classes 1 to 12, WOF Olympiad subjects, no free subjects,
  its counts go to the WOF Exams Summary (is_wof = 1). WOF has no Student Portal link yet.
- a Little Champ school (Customer.custom_is_little_champ): Nursery, Junior KG and Senior KG, no free
  subjects.
- otherwise an ITO school: classes 1 to 12, one subject in four free.

The school uploads one sheet holding every class. Registered Students (source "School") is the single
source of truth: the Exam Summary counts and the registration fee are derived from it on the server and
nothing the browser sends for them is trusted.
"""

import base64
import csv
import io
import re
from collections import defaultdict

import frappe
from ito_customization.ito_customization.academic_year import (
    DEFAULT_ACADEMIC_YEAR,
    academic_year_filter,
    academic_year_variants,
    normalize_academic_year,
)
from frappe import _
from frappe.utils import cint

SOURCE_SCHOOL = "School"
SOURCE_LINK = "Student Portal Link"
SOURCE_LABELS = {SOURCE_SCHOOL: "Paid via School", SOURCE_LINK: "Paid individually via Link"}
# Records created before registration_source existed and not made through the portal link.
SOURCE_UNKNOWN = ""
SOURCE_UNKNOWN_LABEL = "Not recorded"

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_ROWS = 1500
# One subject in every four is free for a student (the "3 + 1 free" rule of the Student List grid).
SUBJECTS_PER_FREE = 4

CLASS_PATTERN = re.compile(r"^(?:class|std|standard)?\s*0*(\d{1,2})\s*(?:st|nd|rd|th)?$", re.IGNORECASE)
YES_VALUES = {"1", "y", "yes", "true", "x", "✓", "✔", "tick", "ticked"}
NO_VALUES = {"", "0", "n", "no", "false", "-", "–", "—", "na", "n/a"}
NAME_HEADERS = {"studentname", "name", "nameofstudent", "nameofthestudent"}
CLASS_HEADERS = {"class", "std", "standard", "classstd"}
MOBILE_HEADERS = {"mobileno", "mobile", "mobilenumber", "phone", "phoneno", "contact", "contactno", "whatsappno"}
SERIAL_HEADERS = {"srno", "sr", "serialno", "serial", "slno", "sno"}

# Little Champ classes and the spellings schools use for them (compared after _normalise_header).
LC_CLASSES = ("Nursery", "Junior KG", "Senior KG")
LC_CLASS_ALIASES = {
    "nursery": "Nursery", "nur": "Nursery", "playgroup": "Nursery",
    "juniorkg": "Junior KG", "jrkg": "Junior KG", "jkg": "Junior KG", "lkg": "Junior KG", "lowerkg": "Junior KG",
    "seniorkg": "Senior KG", "srkg": "Senior KG", "skg": "Senior KG", "ukg": "Senior KG", "upperkg": "Senior KG",
}
_LC_ORDER = {name: index for index, name in enumerate(LC_CLASSES)}


def class_sort_key(value) -> tuple:
    """Order Nursery, Junior KG, Senior KG, then 1 to 12, then anything else."""
    value = str(value or "")
    if value in _LC_ORDER:
        return (0, _LC_ORDER[value], value)
    if value.isdigit():
        return (1, int(value), value)
    return (2, 0, value)


# Subjects of the Chitrakala form that can lack the for_chitrakala flag; the WOF form hides them by name.
WOF_EXCLUDED_SUBJECT_WORDS = ("handwriting", "colouring", "coloring", "sketching", "cartoon", "caricature", "greeting")


def school_program(customer: str) -> frappe._dict:
    """is_wof / is_lc flags of a school. WOF wins over Little Champ, as in the portal menu."""
    flags = frappe.db.get_value("Customer", customer, ["custom_is_wof", "custom_is_little_champ"], as_dict=True) or {}
    is_wof = bool(cint(flags.get("custom_is_wof")))
    return frappe._dict(is_wof=is_wof, is_lc=not is_wof and bool(cint(flags.get("custom_is_little_champ"))))


def is_little_champ_school(customer: str) -> bool:
    return school_program(customer).is_lc


# --------------------------------------------------------------------------------------------------
# School and year
# --------------------------------------------------------------------------------------------------

def get_session_school() -> frappe._dict:
    """The school (Customer) of the logged-in portal user. The client never names the school."""
    if frappe.session.user == "Guest":
        frappe.throw(_("Please log in to continue."), frappe.PermissionError)

    customer = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
    if not customer:
        frappe.throw(_("No school is linked to this user."), frappe.PermissionError)
    return get_school_details(customer)


def get_school_details(customer: str) -> frappe._dict:
    """A school with its programme, academic year and dates. The caller has checked who may see it."""
    school = frappe.db.get_value(
        "Customer",
        customer,
        [
            "name",
            "customer_name",
            "custom_ito_school_code",
            "custom_school_code",
            "custom_current_academic_year",
            "custom_registration_date",
            "custom_application_deadline",
            "custom_is_little_champ",
            "custom_last_date_of_reg",
            "custom_last_date_of_reg_2",
            "custom_is_wof",
            "custom_wof_registration_date",
            "custom_review_window_deadline",
        ],
        as_dict=True,
    )
    school.academic_year = resolve_academic_year(school.custom_current_academic_year)
    school.is_wof = bool(cint(school.custom_is_wof))
    school.is_lc = not school.is_wof and bool(cint(school.custom_is_little_champ))
    return school


def resolve_academic_year(raw_year: str | None) -> str | None:
    """The school's academic year, or the portal default when the school has none.

    WOF registration does not set Customer.custom_current_academic_year, so the fallback matters.
    It used to be the newest School Academic Year on record, which is often next year's, with no
    exam schedule yet: the subject list then came back empty.
    """
    for candidate in (raw_year, DEFAULT_ACADEMIC_YEAR):
        year = normalize_academic_year(candidate, default=None)
        if year and frappe.db.exists("School Academic Year", year):
            return year
    # Last resort: the year of the newest submitted exam schedule, then the newest year on record.
    return frappe.db.get_value(
        "Yearly Exam Date", {"docstatus": 1}, "academic_year", order_by="creation desc"
    ) or frappe.db.get_value("School Academic Year", {}, "name", order_by="creation desc")


def registration_deadline(school):
    """ITO: the application deadline. Little Champ: the later of the two slot dates (the form stays
    open until both slots have closed), falling back to the application deadline."""
    if school.get("is_lc"):
        slots = [d for d in (school.get("custom_last_date_of_reg"), school.get("custom_last_date_of_reg_2")) if d]
        if slots:
            return max(frappe.utils.getdate(d) for d in slots)
    return school.get("custom_application_deadline")


def get_school_code(school) -> str:
    """The code on roll numbers and hall tickets. Little Champ schools carry theirs in custom_school_code."""
    code = school.get("custom_ito_school_code")
    if not code and cint(school.get("custom_is_little_champ")):
        code = school.get("custom_school_code")
    return (code or "").strip().upper()


def is_locked(school) -> bool:
    """The list can be uploaded or replaced until the registration deadline (the whole deadline day is
    still open). Submitting the registration does not lock it."""
    deadline = registration_deadline(school)
    if not deadline:
        return False
    return frappe.utils.getdate(frappe.utils.nowdate()) > frappe.utils.getdate(deadline)


def is_review_window_open(school) -> bool:
    """The review window: after the registration deadline, up to and including the review window
    deadline day. The same rule the registration page uses to open its review mode."""
    deadline = registration_deadline(school)
    review = school.get("custom_review_window_deadline")
    if not deadline or not review:
        return False
    today = frappe.utils.getdate(frappe.utils.nowdate())
    return frappe.utils.getdate(deadline) < today <= frappe.utils.getdate(review)


def can_edit_student_names(school) -> bool:
    """ITO and Little Champ schools may correct their students' names from View Student List while the
    review window is open."""
    return not school.is_wof and is_review_window_open(school)


# --------------------------------------------------------------------------------------------------
# Reading the uploaded sheet
# --------------------------------------------------------------------------------------------------

def _normalise_header(value) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def _clean(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def read_sheet(filedata: str, filename: str) -> list[list[str]]:
    """Return the first sheet of a CSV or XLSX upload as rows of strings."""
    if not filedata:
        frappe.throw(_("No file data provided."))

    if "," in filedata[:100] and filedata.startswith("data:"):
        filedata = filedata.split(",", 1)[1]
    try:
        content = base64.b64decode(filedata, validate=False)
    except Exception:
        frappe.throw(_("The uploaded file could not be read."))
    if not content:
        frappe.throw(_("The uploaded file is empty."))
    if len(content) > MAX_FILE_BYTES:
        frappe.throw(_("The file is larger than {0} MB.").format(MAX_FILE_BYTES // (1024 * 1024)))

    extension = (filename or "").rsplit(".", 1)[-1].lower() if "." in (filename or "") else "csv"
    if extension in ("csv", "txt"):
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = content.decode("latin-1")
        return [[_clean(cell) for cell in row] for row in csv.reader(io.StringIO(text))]

    if extension == "xlsx":
        from openpyxl import load_workbook

        try:
            workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
            sheet = workbook.worksheets[0]
            rows = [[_clean(cell) for cell in row] for row in sheet.iter_rows(values_only=True)]
            workbook.close()
            return rows
        except Exception:
            frappe.throw(_("The Excel file could not be read. Save it as .xlsx or .csv and upload it again."))

    frappe.throw(_("Upload an Excel (.xlsx) or CSV file."))


def get_subject_columns(school) -> list[dict]:
    """Subjects offered to this school, as {name, abbr}."""
    from ito_customization.ito_customization.api import get_subjects_for_year

    if school.get("is_wof"):
        subjects = get_subjects_for_year(school.academic_year, 0, customer_name=school.name, for_wof_olympiad=1)
        subjects = [
            s for s in subjects
            if not cint(s.get("for_chitrakala"))
            and not any(word in (s["name"] or "").lower() for word in WOF_EXCLUDED_SUBJECT_WORDS)
        ]
    else:
        subjects = get_subjects_for_year(school.academic_year, 1 if school.get("is_lc") else 0, customer_name=school.name)
    seen, result = set(), []
    for subject in subjects:
        if subject["name"] in seen:
            continue
        seen.add(subject["name"])
        result.append({"name": subject["name"], "abbr": subject["abbr"]})
    return result


def _parse_class(raw_class: str, is_lc: bool):
    """Return (class name, error)."""
    if is_lc:
        class_name = LC_CLASS_ALIASES.get(_normalise_header(raw_class))
        if not class_name:
            return None, _("Class must be Nursery, Junior KG or Senior KG (found '{0}').").format(raw_class)
    else:
        match = CLASS_PATTERN.match(raw_class.strip()) if raw_class else None
        if not (match and 1 <= int(match.group(1)) <= 12):
            return None, _("Class must be a number from 1 to 12 (found '{0}').").format(raw_class)
        class_name = str(int(match.group(1)))
    if not frappe.db.exists("Class", class_name):
        return None, _("Class {0} is not set up.").format(class_name)
    return class_name, None


def parse_student_sheet(rows: list[list[str]], subjects: list[dict], is_lc: bool = False) -> dict:
    """Validate a sheet. Nothing is saved; every row carries its own errors."""
    result = {"rows": [], "errors": [], "warnings": [], "subject_columns": []}

    header_index = next((i for i, row in enumerate(rows) if any(row)), None)
    if header_index is None:
        result["errors"].append(_("The file has no rows."))
        return result

    header = rows[header_index]
    lookup = {}
    for subject in subjects:
        for key in (subject["abbr"], subject["name"]):
            if key:
                lookup.setdefault(_normalise_header(key), subject)

    columns = {}
    subject_by_column = {}
    unknown = []
    for index, title in enumerate(header):
        key = _normalise_header(title)
        if not key:
            continue
        if key in NAME_HEADERS and "name" not in columns:
            columns["name"] = index
        elif key in CLASS_HEADERS and "class" not in columns:
            columns["class"] = index
        elif key in MOBILE_HEADERS and "mobile" not in columns:
            columns["mobile"] = index
        elif key in SERIAL_HEADERS and "serial" not in columns:
            columns["serial"] = index
        elif key in lookup:
            subject_by_column.setdefault(index, lookup[key])
        else:
            unknown.append(title)

    for required, label in (("name", "Student Name"), ("class", "Class")):
        if required not in columns:
            result["errors"].append(_("Required column missing: {0}.").format(label))
    if not subject_by_column:
        result["errors"].append(
            _("No subject columns found. Use these headers: {0}.").format(
                ", ".join(subject["abbr"] for subject in subjects)
            )
        )
    if unknown:
        result["warnings"].append(
            _("These columns are not recognised and were ignored: {0}.").format(", ".join(unknown))
        )
    if result["errors"]:
        return result

    result["subject_columns"] = [subject["abbr"] for subject in subject_by_column.values()]
    seen_students = {}

    for offset, row in enumerate(rows[header_index + 1:], start=header_index + 2):
        def cell(key):
            index = columns.get(key)
            return row[index] if index is not None and index < len(row) else ""

        marks = {
            index: (row[index].strip().lower() if index < len(row) else "")
            for index in subject_by_column
        }
        if not any(row) or not (cell("name") or cell("class") or any(m not in NO_VALUES for m in marks.values())):
            continue
        if len(result["rows"]) >= MAX_ROWS:
            result["errors"].append(_("The sheet has more than {0} students. Split it and upload in parts.").format(MAX_ROWS))
            break

        errors = []
        name = " ".join(cell("name").split()).upper()
        if not name:
            errors.append(_("Student name is missing."))
        elif len(name) > 100:
            errors.append(_("Student name is longer than 100 characters."))

        raw_class = cell("class")
        class_name, class_error = _parse_class(raw_class, is_lc)
        if class_error:
            errors.append(class_error)

        mobile = cell("mobile")
        digits = re.sub(r"[\s+\-()]", "", mobile)
        if mobile and not (digits.isdigit() and 7 <= len(digits) <= 15):
            errors.append(_("Mobile number '{0}' is not valid.").format(mobile))

        chosen = []
        for index, mark in marks.items():
            if mark in YES_VALUES:
                chosen.append(subject_by_column[index])
            elif mark not in NO_VALUES:
                errors.append(
                    _("{0}: use Yes/No or 1/0 (found '{1}').").format(subject_by_column[index]["abbr"], row[index])
                )
        if not chosen:
            errors.append(_("Select at least one subject."))

        if name and class_name:
            key = (name, class_name, digits)
            if key in seen_students:
                errors.append(_("Duplicate of row {0} (same name, class and mobile).").format(seen_students[key]))
            else:
                seen_students[key] = offset

        result["rows"].append(
            {
                "row": offset,
                "serial_no": cell("serial"),
                "student_name": name,
                "class": class_name or raw_class,
                "mobile": mobile,
                "subjects": [subject["abbr"] for subject in chosen],
                "subject_names": [subject["name"] for subject in chosen],
                "errors": errors,
            }
        )

    if not result["rows"] and not result["errors"]:
        result["errors"].append(_("The file has no student rows."))
    return result


def _student_key(name, class_name, mobile) -> tuple:
    """Same student: same name, class and mobile digits, however they were spaced or cased."""
    return (" ".join(str(name or "").split()).upper(), str(class_name or ""), re.sub(r"\D", "", str(mobile or "")))


def _saved_student_keys(school) -> set:
    """Keys of the students the school has already uploaded (source School, still registered)."""
    names = {row.name for row in _student_rows(school.name, school.academic_year) if row.source == SOURCE_SCHOOL}
    if not names:
        return set()
    return {
        _student_key(row.student_name, row["class"], row.mobile_number)
        for row in frappe.get_all(
            "Registered Students",
            filters={"name": ["in", list(names)]},
            fields=["student_name", "class", "mobile_number"],
        )
    }


def _summarise_preview(parsed: dict, school) -> dict:
    """Uploads add to the saved list: a row matching a saved student is marked already_saved and skipped."""
    saved = _saved_student_keys(school)
    for row in parsed["rows"]:
        row["already_saved"] = not row["errors"] and _student_key(row["student_name"], row["class"], row["mobile"]) in saved
    invalid = [row for row in parsed["rows"] if row["errors"]]
    new = [row for row in parsed["rows"] if not row["errors"] and not row["already_saved"]]
    by_class = defaultdict(int)
    for row in new:
        by_class[row["class"]] += 1
    return {
        "rows": parsed["rows"],
        "errors": parsed["errors"],
        "warnings": parsed["warnings"],
        "subject_columns": parsed["subject_columns"],
        "total_rows": len(parsed["rows"]),
        "valid_rows": len(parsed["rows"]) - len(invalid),
        "invalid_rows": len(invalid),
        "new_rows": len(new),
        "already_saved_rows": len(parsed["rows"]) - len(invalid) - len(new),
        "by_class": dict(sorted(by_class.items(), key=lambda item: class_sort_key(item[0]))),
        "can_save": bool(new) and not invalid and not parsed["errors"] and not is_locked(school),
        "locked": is_locked(school),
        "existing_students": len(saved),
    }


# --------------------------------------------------------------------------------------------------
# Stored students
# --------------------------------------------------------------------------------------------------

def _student_rows(school_name: str, academic_year: str | None) -> list[frappe._dict]:
    """One row per (student, subject) for the school's active students, with the student's source."""
    year_filter = "and rs.academic_year in %(years)s" if academic_year else ""
    return frappe.db.sql(
        f"""
        select rs.name, rs.student_name, rs.class, rs.roll_no, rs.mobile_number,
            case
                when ifnull(rs.registration_source, '') != '' then rs.registration_source
                when rs.from_student_portal = 1 then %(link)s
                else ''
            end as source,
            ct.subject, ct.abbr
        from `tabRegistered Students` rs
        left join `tabRegistered Students CT` ct
            on ct.parent = rs.name and ct.parenttype = 'Registered Students'
        where rs.school = %(school)s and rs.not_registered = 0 and rs.docstatus < 2 {year_filter}
        order by rs.creation, rs.name, ct.idx
        """,
        {"school": school_name, "years": tuple(academic_year_variants(academic_year)) if academic_year else (), "link": SOURCE_LINK},
        as_dict=True,
    )


def count_school_students(school) -> int:
    return len({row.name for row in _student_rows(school.name, school.academic_year) if row.source == SOURCE_SCHOOL})


def derive_registration(school) -> dict:
    """Counts and fee basis derived from the school's own students.

    Each student is counted once per class and subject. The free subjects follow the per-student rule:
    a student with n subjects gets n // 4 of them free.
    """
    subjects_of = defaultdict(dict)
    class_of = {}
    for row in _student_rows(school.name, school.academic_year):
        if row.source != SOURCE_SCHOOL:
            continue
        class_of[row.name] = str(row["class"] or "")
        if row.subject:
            subjects_of[row.name][row.subject] = row.abbr

    counts = defaultdict(int)
    entries = free = 0
    # Little Champ and WOF have no free subjects.
    per_free = 0 if (school.get("is_lc") or school.get("is_wof")) else SUBJECTS_PER_FREE
    for name, subjects in subjects_of.items():
        entries += len(subjects)
        free += len(subjects) // per_free if per_free else 0
        for subject in subjects:
            counts[(class_of[name], subject)] += 1

    return {
        "students": len(class_of),
        "entries": entries,
        "free": free,
        "paid": entries - free,
        "counts": dict(counts),
    }


def get_fee_basis(customer: str) -> dict:
    """Server-side fee basis for a customer, used by the payment code. has_list is False when the
    school has no list (older registrations), and the caller then keeps its previous behaviour."""
    year = resolve_academic_year(frappe.db.get_value("Customer", customer, "custom_current_academic_year"))
    derived = derive_registration(frappe._dict(name=customer, academic_year=year, **school_program(customer)))
    return {
        "has_list": derived["students"] > 0,
        "students": derived["students"],
        "entries": derived["entries"],
        "free": derived["free"],
        "paid": derived["paid"],
    }


# --------------------------------------------------------------------------------------------------
# Exam Summary
# --------------------------------------------------------------------------------------------------

def _get_or_create_exams_summary(customer: str, is_lc: bool = False, is_wof: bool = False):
    if is_lc:
        from ito_customization.ito_customization.api import _get_little_champ_exam_summary

        return _get_little_champ_exam_summary(customer)

    is_wof = 1 if is_wof else 0
    name = frappe.db.get_value("Exams Summary", {"customer": customer, "is_little_champ": 0, "is_wof": is_wof})
    if name:
        return frappe.get_doc("Exams Summary", name)

    year = resolve_academic_year(frappe.db.get_value("Customer", customer, "custom_current_academic_year"))
    filters = {"docstatus": 1, "is_little_champ": 0}
    if year:
        filters["academic_year"] = academic_year_filter(year)
    exam_detail = frappe.db.get_value("Yearly Exam Date", filters, "name", order_by="creation desc")
    if not exam_detail:
        frappe.throw(_("No submitted exam schedule is available for this school."))
    doc = frappe.new_doc("Exams Summary")
    doc.customer = customer
    doc.exam_detail = exam_detail
    doc.is_little_champ = 0
    doc.is_wof = is_wof
    return doc


def _resolve_subject(key, known: dict) -> str | None:
    """Match a subject key sent by the browser to a School Subject, without creating anything."""
    key = str(key or "").strip()
    if key in known.values():
        return key
    return known.get(key.lower())


def _class_key(value) -> str:
    """Class names compared without case: the site's Case Format rule stores "Senior KG" in the
    Exam Summary (a Data field) as "Senior Kg"."""
    return str(value or "").strip().lower()


def exams_from_little_champ_payload(exams: dict | None) -> dict:
    """The Little Champ wizard sends {subject: {subject, exam_date, registrations: [...]}}; return the
    {subject: [rows]} shape sync_exam_summary takes."""
    result = {}
    for key, value in (exams or {}).items():
        if isinstance(value, dict):
            rows = value.get("registrations") or []
            exam_date = value.get("exam_date")
            rows = [
                {**row, "slot_date": row.get("slot_date") or exam_date} for row in rows if isinstance(row, dict)
            ]
            if rows:
                result[value.get("subject") or key] = rows
        elif isinstance(value, list) and value:
            result[key] = value
    return result


def sync_exam_summary(customer: str, client_exams: dict | None = None) -> None:
    """Rebuild the school's Exams Summary (ITO, Little Champ or WOF) from its student list.

    Counts always come from the list. The browser may only supply teacher name, WhatsApp number and the
    exam date; those are matched to a class and subject that the list produced. A school without a
    list keeps its stored counts.
    """
    school = frappe._dict(
        name=customer,
        academic_year=resolve_academic_year(frappe.db.get_value("Customer", customer, "custom_current_academic_year")),
        **school_program(customer),
    )
    derived = derive_registration(school)
    doc = _get_or_create_exams_summary(customer, school.is_lc, school.is_wof)

    known = {}
    for row in frappe.get_all("School Subject", fields=["name", "abbr"]):
        known[row.name.lower()] = row.name
        if row.abbr:
            known.setdefault(row.abbr.lower(), row.name)

    # Teacher details and dates: what is already stored, then what the browser sent.
    details = {}
    slot_dates = {}
    for row in doc.exam_summary:
        details[(_class_key(row.get("class")), row.subject)] = {
            "teacher_name": row.teacher_name,
            "whatsapp_no": row.whatsapp_no,
            "slot_date": row.slot_date,
        }
        if row.slot_date and row.subject not in slot_dates:
            slot_dates[row.subject] = row.slot_date

    for key, rows in (client_exams or {}).items():
        subject = _resolve_subject(key, known)
        if not subject or not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            entry = details.setdefault((_class_key(row.get("class")), subject), {})
            entry["teacher_name"] = row.get("teacher_name") or ""
            entry["whatsapp_no"] = row.get("whatsapp") or row.get("whatsapp_no") or ""
            if row.get("slot_date"):
                entry["slot_date"] = row["slot_date"]
                slot_dates[subject] = row["slot_date"]

    if derived["students"]:
        doc.exam_summary = []
        for (class_name, subject), count in sorted(
            derived["counts"].items(), key=lambda item: (item[0][1], class_sort_key(item[0][0]))
        ):
            entry = details.get((_class_key(class_name), subject), {})
            doc.append(
                "exam_summary",
                {
                    "subject": subject,
                    "class": class_name,
                    "teacher_name": entry.get("teacher_name"),
                    "whatsapp_no": entry.get("whatsapp_no"),
                    "slot_date": entry.get("slot_date") or slot_dates.get(subject) or None,
                    "no_of_students": count,
                },
            )
    else:
        # No list: never touch the counts, only the teacher fields of rows that already exist.
        for row in doc.exam_summary:
            entry = details.get((_class_key(row.get("class")), row.subject), {})
            row.teacher_name = entry.get("teacher_name")
            row.whatsapp_no = entry.get("whatsapp_no")
            row.slot_date = entry.get("slot_date") or row.slot_date

    if doc.is_new():
        doc.insert(ignore_permissions=True)
    else:
        doc.save(ignore_permissions=True)


# --------------------------------------------------------------------------------------------------
# Whitelisted API
# --------------------------------------------------------------------------------------------------

@frappe.whitelist()
def get_student_list_state():
    """What the wizard needs to decide whether the list is saved and what it implies."""
    school = get_session_school()
    derived = derive_registration(school)
    return {
        "has_list": derived["students"] > 0,
        "locked": is_locked(school),
        "students": derived["students"],
        "entries": derived["entries"],
        "free": derived["free"],
        "paid": derived["paid"],
        "academic_year": school.academic_year,
        "deadline": str(registration_deadline(school) or "") or None,
        "program": "wof" if school.is_wof else "lc" if school.is_lc else "ito",
        **_fee_progress(school, derived),
    }


def _fee_progress(school, derived: dict) -> dict:
    """Fee entries earlier payments already cover and those still due, for ITO and WOF schools.

    Students are only ever added, so the school pays for what it added since its last payment.
    Little Champ has its own fee and gets neither field.
    """
    if school.is_lc or not derived["students"]:
        return {}
    from ito_customization.ito_customization import registration_payment as rp

    form_name = "WOF Olympiad" if school.is_wof else rp.PAGE
    try:
        settings, _page = rp._get_razorpay_settings(form_name=form_name, customer=school.name)
        fee_item = rp._get_registration_fee_item(company=settings.company, form_name=form_name, customer=school.name)
    except Exception:
        return {}
    if not fee_item:
        return {}
    covered = cint(rp._covered_fee_entries(school.name, settings.company, fee_item))
    return {"covered": min(covered, derived["paid"]), "due": max(0, derived["paid"] - covered)}



@frappe.whitelist()
def download_school_student_template():
    """CSV template: Sr. No., Student Name, Class, Mobile No. and one column per subject."""
    school = get_session_school()
    subjects = get_subject_columns(school)
    if not subjects:
        if school.is_wof:
            frappe.throw(
                _(
                    "No WOF Olympiad subjects are set up for academic year {0}. Subjects ticked "
                    "For Chitrakala are left out of this template, so check that the Olympiad subjects "
                    "in the submitted Yearly Exam Date are not ticked For Chitrakala."
                ).format(school.academic_year or _("(not set)"))
            )
        frappe.throw(
            _("No subjects are set up for academic year {0}. Check the submitted Yearly Exam Date for this year.").format(
                school.academic_year or _("(not set)")
            )
        )

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    first, second = ("Nursery", "Senior KG") if school.is_lc else ("5", "8")
    writer.writerow(["Sr. No.", "Student Name", "Class", "Mobile No."] + [s["abbr"] for s in subjects])
    writer.writerow(["1", "DEMO STUDENT", first, "9999999999"] + ["Yes"] + ["No"] * (len(subjects) - 1))
    writer.writerow(["2", "DEMO STUDENT TWO", second, ""] + ["Yes"] * min(2, len(subjects)) + ["No"] * max(len(subjects) - 2, 0))
    prefix = "WOF" if school.is_wof else "Little_Champ" if school.is_lc else "ITO"
    return {"filename": f"{prefix}_Student_List_Template_{frappe.utils.today()}.csv", "content": buffer.getvalue()}


@frappe.whitelist()
def preview_school_student_list(filedata=None, filename=None):
    """Validate an upload and return it row by row. Saves nothing."""
    school = get_session_school()
    parsed = parse_student_sheet(read_sheet(filedata, filename), get_subject_columns(school), school.is_lc)
    return _summarise_preview(parsed, school)


@frappe.whitelist()
def save_school_student_list(filedata=None, filename=None, replace=0):
    """Validate the upload again on the server and add its new students to the school's list.

    The file is re-read here rather than trusting a preview from the browser. Students already saved
    (same name, class and mobile) are skipped, so a school can upload only its new students or its full
    list again. Saved students are never removed or changed here. `replace` is accepted from older
    browsers and ignored.
    """
    school = get_session_school()
    if is_locked(school):
        frappe.throw(_("The registration deadline has passed, so the student list can no longer be changed."))

    parsed = parse_student_sheet(read_sheet(filedata, filename), get_subject_columns(school), school.is_lc)
    preview = _summarise_preview(parsed, school)
    if not preview["can_save"]:
        if not parsed["errors"] and not preview["invalid_rows"] and preview["rows"] and not preview["new_rows"]:
            message = _("Every student in this file is already saved. There is nothing new to add.")
        else:
            message = _("Fix the errors in the file before saving.")
        return {"success": False, "message": message, "preview": preview}

    code = get_school_code(school)
    if not code:
        frappe.throw(_("School Code is required before registering students."))

    added = [row for row in parsed["rows"] if not row["errors"] and not row["already_saved"]]
    flags = frappe.flags.ignore_permissions
    frappe.flags.ignore_permissions = True
    try:
        for row in added:
            student = frappe.new_doc("Registered Students")
            student.student_name = row["student_name"]
            student.school = school.name
            student.full_name = school.customer_name
            student.ito_school_code = code
            student.academic_year = school.academic_year
            student.set("class", row["class"])
            student.mobile_number = row["mobile"]
            student.serial_number = row["serial_no"]
            student.registration_source = SOURCE_SCHOOL
            if school.is_wof:
                student.custom_is_wof = 1
            for subject_name, abbr in zip(row["subject_names"], row["subjects"]):
                student.append("subjects_registered", {"subject": subject_name, "abbr": abbr})
            student.insert(ignore_permissions=True)

        sync_exam_summary(school.name)
        # The fee follows the list, so a changed list reopens payment; the school submits again.
        # WOF keeps its own submitted date: custom_registration_date is shared with the Chitrakala form.
        submitted_field = "custom_wof_registration_date" if school.is_wof else "custom_registration_date"
        if school.get(submitted_field):
            frappe.db.set_value("Customer", school.name, submitted_field, None)
    finally:
        frappe.flags.ignore_permissions = flags

    return {
        "success": True,
        "added": len(added),
        "skipped": preview["already_saved_rows"],
        "students": count_school_students(school),
        "state": get_student_list_state(),
    }


@frappe.whitelist()
def get_school_student_list(filters=None):
    """Read-only list of every student of the logged-in school, from both channels."""
    school = get_session_school()
    filters = frappe.parse_json(filters) if isinstance(filters, str) else (filters or {})
    class_filter = str(filters.get("class") or "").strip()
    subject_filter = str(filters.get("subject") or "").strip().upper()
    source_filter = str(filters.get("source") or "").strip()

    students = {}
    for row in _student_rows(school.name, school.academic_year):
        student = students.setdefault(
            row.name,
            {
                "name": row.name,
                "roll_no": row.roll_no or "",
                "student_name": row.student_name,
                "class": str(row["class"] or ""),
                "source": row.source,
                "source_label": SOURCE_LABELS.get(row.source, SOURCE_UNKNOWN_LABEL),
                "subjects": [],
            },
        )
        if row.subject:
            student["subjects"].append(row.abbr or row.subject)

    rows = list(students.values())
    # Totals are for the whole school so the filters narrow the table, not the headline numbers.
    totals = {
        "school": sum(1 for s in rows if s["source"] == SOURCE_SCHOOL),
        "link": sum(1 for s in rows if s["source"] == SOURCE_LINK),
        "not_recorded": sum(1 for s in rows if s["source"] not in SOURCE_LABELS),
        "total": len(rows),
    }
    can_edit = can_edit_student_names(school)
    if can_edit and rows:
        changes = dict(
            frappe.db.sql(
                """select student, count(*) from `tabStudent Name Change Log`
                where student in %(names)s group by student""",
                {"names": tuple(s["name"] for s in rows)},
            )
        )
        for student in rows:
            student["name_changes"] = cint(changes.get(student["name"]))
    classes = sorted({s["class"] for s in rows if s["class"]}, key=class_sort_key)
    subjects = sorted({abbr for s in rows for abbr in s["subjects"]})

    if class_filter:
        rows = [s for s in rows if s["class"] == class_filter]
    if subject_filter:
        rows = [s for s in rows if subject_filter in {abbr.upper() for abbr in s["subjects"]}]
    if source_filter:
        rows = [s for s in rows if (s["source"] if s["source"] in SOURCE_LABELS else SOURCE_UNKNOWN) == (source_filter if source_filter in SOURCE_LABELS else SOURCE_UNKNOWN)]

    rows.sort(key=lambda s: (class_sort_key(s["class"]), s["student_name"]))
    return {
        "students": rows,
        "totals": totals,
        "shown": len(rows),
        "filters": {"classes": classes, "subjects": subjects, "sources": list(SOURCE_LABELS)},
        # WOF has no Student Portal link yet.
        "show_link": not school.is_wof,
        # During the review window an ITO or Little Champ school may correct student names; each change is logged.
        "can_edit_names": can_edit,
        "review_window_deadline": str(school.custom_review_window_deadline or "") or None,
    }


def _school_student(school, student: str):
    """A student of the logged-in school for its current year, or a PermissionError."""
    if not student or student not in {row.name for row in _student_rows(school.name, school.academic_year)}:
        frappe.throw(_("This student is not in your school's list."), frappe.PermissionError)
    return frappe.get_doc("Registered Students", student)


@frappe.whitelist(methods=["POST"])
def update_student_name(student=None, student_name=None):
    """Correct one student's name during the review window. Only the name changes, and the change
    is logged with the old and the new name."""
    school = get_session_school()
    if not can_edit_student_names(school):
        frappe.throw(_("Student names can only be changed while the review window is open."))

    new_name = " ".join(str(student_name or "").split()).upper()
    if not new_name:
        frappe.throw(_("Student name is required."))
    if len(new_name) > 100:
        frappe.throw(_("Student name is longer than 100 characters."))

    doc = _school_student(school, student)
    old_name = doc.student_name or ""
    if new_name == " ".join(old_name.split()).upper():
        frappe.throw(_("The new name is the same as the current name."))

    doc.student_name = new_name
    doc.flags.ignore_permissions = True
    doc.save(ignore_permissions=True)
    # The saved name, after any site-wide name formatting.
    saved_name = frappe.db.get_value("Registered Students", doc.name, "student_name")

    frappe.get_doc(
        {
            "doctype": "Student Name Change Log",
            "student": doc.name,
            "school": school.name,
            "old_name": old_name,
            "new_name": saved_name,
            "changed_by": frappe.session.user,
            "changed_on": frappe.utils.now_datetime(),
        }
    ).insert(ignore_permissions=True)

    return {
        "student": doc.name,
        "student_name": saved_name,
        "name_changes": frappe.db.count("Student Name Change Log", {"student": doc.name}),
    }


@frappe.whitelist()
def get_student_name_log(student=None):
    """Every name change of one of the school's students, oldest first."""
    school = get_session_school()
    doc = _school_student(school, student)
    entries = frappe.get_all(
        "Student Name Change Log",
        filters={"student": doc.name},
        fields=["old_name", "new_name", "changed_on", "changed_by"],
        order_by="changed_on asc, creation asc",
    )
    for entry in entries:
        entry["changed_by_name"] = frappe.utils.get_fullname(entry.changed_by) if entry.changed_by else ""
        entry["changed_on"] = str(entry.changed_on or "")
    return {"student": doc.name, "student_name": doc.student_name, "entries": entries}
