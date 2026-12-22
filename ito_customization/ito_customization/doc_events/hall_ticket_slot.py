import re
from zlib import crc32

import frappe
from frappe.utils import getdate

# For a subject with no Colour on Ticket: the same one is picked every time
COLORS = ["#00796b", "#6d4c41", "#3949ab", "#ad1457", "#558b2f", "#ef6c00", "#5e35b1", "#0277bd"]

SLOT_LETTERS = ["A", "B", "C"]


def _extract_code(subject_text):
    """Extract exam code from subject text."""
    if not subject_text:
        return ""

    subject_text = str(subject_text)

    if "(" in subject_text and ")" in subject_text:
        return (
            subject_text
            .split("(")[-1]
            .split(")")[0]
            .strip()
            .upper()
        )

    return subject_text.strip().upper()


def _get_code(subject):
    """Exam code of a School Subject: its abbreviation, else the code in its name.

    "International Maths Olympiad" and "Maths Olympiad (IMO)" are both IMO.
    """
    abbr = frappe.db.get_value("School Subject", subject, "abbr", cache=True) if subject else None
    return str(abbr or "").strip().upper() or _extract_code(subject)


def _get_exams(subjects, dates):
    """The exams a ticket lists, first exam first: [{code, badge, name, color, date}].

    `subjects` is {exam code: School Subject}. The badge, name and colour are set on the School
    Subject. Little Champ subjects are left out, they have their own ticket.
    """
    exams = []
    for code, subject in subjects.items():
        look = frappe._dict()
        if subject:
            look = frappe.db.get_value(
                "School Subject",
                subject,
                ["little_champ", "hall_ticket_code", "hall_ticket_name", "hall_ticket_color"],
                as_dict=True,
                cache=True,
            ) or look
        if look.little_champ:
            continue
        exams.append({
            "code": code,
            "badge": (look.hall_ticket_code or code).strip().upper(),
            "name": look.hall_ticket_name or re.sub(r"\s*\([^)]*\)\s*$", "", subject or code),
            "color": look.hall_ticket_color or COLORS[crc32(code.encode()) % len(COLORS)],
            "date": dates.get(code),
        })
    return sorted(exams, key=lambda exam: (not exam["date"], getdate(exam["date"]), exam["name"]))


def get_exam_slot_summary(doc):
    """
    Return the exams, slots and selected dates for the student.

    Example:

    {
        "slots": {
            "A": ["CIO"],
            "B": ["ICO"],
            "C": ["IDO"]
        },
        "dates": {
            "CIO": "2026-10-10",
            "ICO": "2026-10-12",
            "IDO": "2026-10-15"
        },
        "exams": [{"code": "CIO", "badge": "CIO", "name": "Commerce Olympiad", ...}]
    }

    `slots` holds the codes as printed, `dates` is by exam code.
    """

    # Round 2 has one date per exam for every school, so there are no slots to look up.
    round_2_exams = doc.get("round_2_exams")
    if round_2_exams is not None:
        return {
            "slots": {},
            "dates": round_2_exams,
            "exams": _get_exams(doc.get("round_2_subjects") or dict.fromkeys(round_2_exams), round_2_exams),
        }

    school = doc.get("school")
    student_class = str(doc.get("class") or "")

    # ------------------------------------------------------------
    # Find Exams Summary for this school
    # ------------------------------------------------------------

    summary_name = None
    exam_detail = None

    try:
        summary_name = frappe.db.get_value(
            "Exams Summary",
            {"customer": school},
            "name",
            order_by="modified desc",
        )

        if summary_name:
            exam_detail = frappe.db.get_value(
                "Exams Summary",
                summary_name,
                "exam_detail",
            )

    except Exception:
        frappe.log_error(
            frappe.get_traceback(),
            "Hall Ticket: Exams Summary lookup failed",
        )


    # ------------------------------------------------------------
    # Get selected slot_date for this class
    # ------------------------------------------------------------

    class_subject_date = {}

    if summary_name:
        try:
            summary_rows = frappe.db.sql(
                """
                SELECT
                    subject,
                    slot_date
                FROM `tabExam Summary CT`
                WHERE
                    parent = %s
                    AND class = %s
                """,
                (summary_name, student_class),
                as_dict=True,
            )

        except Exception:
            frappe.log_error(
                frappe.get_traceback(),
                "Hall Ticket: Exam Summary CT lookup failed",
            )
            summary_rows = []

        for row in summary_rows:
            code = _get_code(row.subject)

            if code and row.slot_date:
                class_subject_date[code] = row.slot_date


    # ------------------------------------------------------------
    # Get candidate dates from Yearly Exam Date
    # ------------------------------------------------------------

    code_dates = {}

    if exam_detail:
        try:
            date_rows = frappe.db.sql(
                """
                SELECT
                    subject,
                    tg_date_1,
                    tg_date_2,
                    tg_date_3
                FROM `tabYearly Exam Date CT`
                WHERE parent = %s
                """,
                (exam_detail,),
                as_dict=True,
            )

        except Exception:
            frappe.log_error(
                frappe.get_traceback(),
                "Hall Ticket: Yearly Exam Date CT lookup failed",
            )
            date_rows = []

        for row in date_rows:
            code = _get_code(row.subject)
            dates = [row.tg_date_1, row.tg_date_2, row.tg_date_3]

            # An exam can be listed under two names, one of them without dates
            if code and any(dates) and code not in code_dates:
                code_dates[code] = dates


    # ------------------------------------------------------------
    # Build slot groups
    # ------------------------------------------------------------

    slots = {
        "A": [],
        "B": [],
        "C": [],
    }

    unresolved = []

    registered = {}

    for row in doc.get("subjects_registered") or []:

        abbr = str(row.get("abbr") or "").strip().upper()

        if not abbr:
            abbr = _get_code(row.get("subject"))

        if abbr:
            registered[abbr] = registered.get(abbr) or row.get("subject")

    # Only the student's own exams, not every exam of the class
    dates = {code: date for code, date in class_subject_date.items() if code in registered}
    exams = _get_exams(registered, dates)

    for exam in exams:

        code = exam["code"]

        selected_date = class_subject_date.get(code)

        targets = code_dates.get(code, [])

        letter = ""

        for idx, target_date in enumerate(targets):

            if (
                selected_date
                and target_date
                and str(selected_date)[:10]
                == str(target_date)[:10]
            ):
                letter = SLOT_LETTERS[idx]
                break

        if letter:
            slots[letter].append(exam["badge"])
        else:
            unresolved.append(exam["badge"])


    if unresolved:
        slots["Other"] = unresolved


    return {
        "slots": slots,
        "dates": dates,
        "exams": exams,
    }
