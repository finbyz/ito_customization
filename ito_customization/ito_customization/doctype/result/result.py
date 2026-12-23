import re
from collections import Counter

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.model.naming import append_number_if_name_exists
from frappe.utils import cint, flt

from ito_customization.ito_customization.academic_year import year_key

# Uploads with more students than this run in a background job, so the request does not time out.
SYNC_IMPORT_LIMIT = 300

# Column headers accepted for each template field, after normalize_header().
# The template uses the snake_case names; the offline school export uses the others.
HEADER_ALIASES = {
	"school_code": ["school_code"],
	"student_name": ["student_name", "students_name", "student_s_name"],
	"parent_name": ["parent_name", "parents_name", "parent_s_name"],
	"roll_no": ["roll_no", "roll_number"],
	"std_id": ["std_id", "class"],
	"mobile": ["mobile", "mobile_no", "mobile_number"],
	"email_id": ["email_id", "email"],
	"qualified_round_two": ["qualified_round_two", "qualified_round_2", "qualified"],
	"subject_id": ["subject_id", "subject"],
	"subject_name": ["subject_name"],
	"academic_year": ["academic_year"],
	"round_1_score": ["round_1_score"],
	"round_1_rank": ["round_1_rank"],
	"round_1_award": ["round_1_award"],
	"round_1_topper": ["round_1_topper"],
	"round_1_message": ["round_1_message"],
	"round_2_score": ["round_2_score"],
	"round_2_rank": ["round_2_rank"],
	"round_2_award": ["round_2_award"],
	"round_2_topper": ["round_2_topper"],
	"round_2_message": ["round_2_message"],
}

# What a cell of the qualified_round_two column can say, in lower case.
QUALIFIED_VALUES = {
	**dict.fromkeys(("1", "yes", "y", "true"), 1),
	**dict.fromkeys(("0", "no", "n", "false"), 0),
}

# Numeric subject ids used by the old ITO system (the "subjects" sheet of the offline export).
LEGACY_SUBJECT_IDS = {
	"3": "International Maths Olympiad",
	"4": "International Science Olympiad",
	"7": "General Knowledge International Olympiad",
	"8": "English International Olympiad",
	"16": "International Drawing Olympiad",
	"17": "National Essay Olympiad",
	"19": "International Computer Olympiad",
	"20": "National Social Studies Olympiad",
	"22": "National Logical Reasoning Olympiad",
}


class Result(Document):
	def autoname(self):
		if not self.student_name:
			frappe.throw(_("Student Name is required"))

		# Roll numbers carry the school code, so they stay unique where student names do not.
		base = (self.roll_no or "").strip() or self.student_name
		self.name = append_number_if_name_exists("Result", base, separator="-")

	def validate(self):
		self.sync_round_1_values()
		self.set_academic_year()

	def set_academic_year(self):
		year = latest_academic_year(
			[row.academic_year for row in self.round_1 or []]
			+ [row.academic_year_2 for row in self.round_2 or []]
		)
		if year:
			self.academic_year = year

	def sync_round_1_values(self):
		"""Copy Round 1 score and topper into Round 2 rows that already exist.

		Rows are never added here: the upload adds them with Round 2 marks, or the user does.
		"""
		for round_1_row in self.round_1 or []:
			if not round_1_row.subject:
				continue

			round_2_row = find_row(
				self.round_2, "subject_2", "academic_year_2", round_1_row.subject, round_1_row.academic_year
			)
			if round_2_row:
				round_2_row.round_1_score = round_1_row.score
				round_2_row.round_1_topper = round_1_row.topper or ""


def latest_academic_year(years):
	"""The most recent of `years`, or None when none of them is filled."""
	years = [year for year in years if year_key(year) is not None]
	return max(years, key=year_key) if years else None


def find_row(rows, subject_field, year_field, subject, academic_year):
	"""The child row of this subject and academic year, or None.

	A year written differently ('AY-2026/27', '2026-27') still matches. A blank year on either
	side matches the last row of the subject.
	"""
	matches = [row for row in rows or [] if row.get(subject_field) == subject]
	key = year_key(academic_year)
	if key is None:
		return matches[-1] if matches else None

	same_year = [row for row in matches if year_key(row.get(year_field)) == key]
	without_year = [row for row in matches if year_key(row.get(year_field)) is None]
	return (same_year or without_year or [None])[-1]


@frappe.whitelist()
def upload_results(file_url):
	"""Import Result documents from an uploaded CSV/Excel file.

	Rows are grouped by roll number and academic year: each pair is one Result.
	Small files are imported at once; larger ones in a background job that reports back
	through the `result_import_done` realtime event.
	"""
	frappe.has_permission("Result", "create", throw=True)

	rows, _columns = load_result_rows(file_url)
	file_doc = frappe.get_doc("File", {"file_url": file_url})

	grouped = group_results(rows)
	if not grouped:
		frappe.throw(_("No row has a roll number. Check that the file has a ROLL NO (roll_no) column."))

	if len(grouped) <= SYNC_IMPORT_LIMIT:
		return import_results(rows)

	frappe.enqueue(
		import_results_job,
		queue="long",
		timeout=4 * 60 * 60,
		job_id=f"result_import::{file_doc.name}",
		deduplicate=True,
		file_url=file_url,
		user=frappe.session.user,
	)
	return {"queued": True, "students": len(grouped), "rows": len(rows)}


@frappe.whitelist()
def validate_results(file_url):
	"""Check an upload without saving anything.

	Returns how many students would be created, updated or fail, with the reason for each
	failure, so the user can fix the file before importing.
	"""
	frappe.has_permission("Result", "create", throw=True)

	rows, columns = load_result_rows(file_url)
	grouped = group_results(rows)
	report = check_results(grouped)

	# A Round 1 file without this column leaves every subject not qualified.
	needed = ["school_code", "student_name"] + (["qualified_round_two"] if "round_1_score" in columns else [])

	report.update(
		{
			"rows": len(rows),
			"students": len(grouped),
			"rows_without_roll_no": sum(1 for row in rows if not clean_value(row.get("roll_no"))),
			"ignored_columns": [str(column) for column in columns if column not in HEADER_ALIASES],
			"missing_columns": [
				field for field in needed if field not in columns
			]
			+ ([] if {"subject_id", "subject_name"} & set(columns) else ["subject_id / subject_name"]),
		}
	)
	return report


def load_result_rows(file_url):
	if not file_url:
		frappe.throw(_("Please upload a result file."))

	file_doc = frappe.get_doc("File", {"file_url": file_url})
	rows = read_result_file(file_doc.get_full_path())
	if not rows:
		frappe.throw(_("The uploaded file does not contain any data."))

	columns = list(rows[0].keys())
	if "roll_no" not in columns:
		frappe.throw(_("The file has no ROLL NO (roll_no) column."))

	return rows, columns


def check_results(grouped):
	"""Predict the import result of each student with a few bulk lookups, saving nothing."""
	schools = {clean_value(rows[0].get("school_code")) for rows in grouped.values()} - {""}
	existing_schools = set()
	for chunk in chunks(sorted(schools), 1000):
		existing_schools.update(frappe.get_all("Customer", filters={"name": ["in", chunk]}, pluck="name"))
	existing_schools = {school.lower() for school in existing_schools}

	classes = {name.lower() for name in frappe.get_all("Class", pluck="name")}
	years = {name.lower() for name in frappe.get_all("School Academic Year", pluck="name")}

	existing = get_results_by_roll(sorted({roll_no for roll_no, _year in grouped}))
	roll_counts = Counter(roll_no for roll_no, _year in grouped)

	subject_cache = {}
	report = {"create": 0, "update": 0, "qualified": 0, "errors": [], "warnings": []}

	for (roll_no, year), rows in grouped.items():
		label = group_label(roll_no, rows, roll_counts)
		problems = []
		first_row = rows[0]

		# A student already uploaded keeps the values the file leaves blank.
		is_new = not pick_result(existing.get(roll_no.lower(), []), year)

		if is_new and not first_value(rows, "student_name"):
			problems.append(_("Student Name is required"))

		school = clean_value(first_row.get("school_code"))
		if not school:
			if is_new:
				problems.append(_("School Code is missing"))
		elif school.lower() not in existing_schools:
			problems.append(_("Could not find School: {0}").format(school))

		class_name = clean_value(first_row.get("std_id"))
		if class_name and class_name.lower() not in classes:
			problems.append(_("Could not find Class: {0}").format(class_name))

		subjects = []
		qualified = 0
		for row in rows:
			year = clean_value(row.get("academic_year"))
			if year and year.lower() not in years:
				problems.append(_("Could not find School Academic Year: {0}").format(year))
			try:
				subjects.append((get_row_subject(row, subject_cache), year_key(year)))
				qualified += get_qualified(row) or 0
			except frappe.ValidationError as e:
				problems.append(get_error_text(e))
		frappe.clear_messages()

		if has_repeated_subject(subjects):
			problems.append(_("The same subject appears more than once"))

		if problems:
			report["errors"].append(f"{label}: {'; '.join(dict.fromkeys(problems))}")
			continue

		names = {clean_value(row.get("student_name")).lower() for row in rows} - {""}
		if len(names) > 1:
			report["warnings"].append(
				_("{0}: student name differs between subjects, '{1}' will be used").format(
					label, first_value(rows, "student_name")
				)
			)

		report["create" if is_new else "update"] += 1
		report["qualified"] += qualified

	return report


def chunks(items, size):
	for start in range(0, len(items), size):
		yield items[start : start + size]


def import_results_job(file_url, user):
	file_doc = frappe.get_doc("File", {"file_url": file_url})
	summary = import_results(read_result_file(file_doc.get_full_path()), user=user)

	if summary["errors"]:
		frappe.log_error(
			title=f"Result Import: {len(summary['errors'])} students failed ({file_doc.file_name})",
			message="\n".join(summary["errors"]),
		)

	shown = dict(summary, errors=summary["errors"][:500], error_count=len(summary["errors"]))
	frappe.publish_realtime("result_import_done", shown, user=user, after_commit=True)


def import_results(rows, user=None):
	grouped = group_results(rows)
	summary = {"created": 0, "updated": 0, "rows_processed": len(rows), "errors": []}
	subject_cache = {}
	total = len(grouped)
	roll_counts = Counter(roll_no for roll_no, _year in grouped)

	for index, ((roll_no, _year), student_rows) in enumerate(grouped.items(), start=1):
		frappe.db.savepoint("result_import")
		try:
			created = import_student_result(roll_no, student_rows, subject_cache)
			summary["created" if created else "updated"] += 1
		except Exception as e:
			frappe.db.rollback(save_point="result_import")
			frappe.clear_messages()
			label = group_label(roll_no, student_rows, roll_counts)
			summary["errors"].append(f"{label}: {get_error_text(e)}")

		if user and (index % 500 == 0 or index == total):
			frappe.publish_realtime(
				"result_import_progress",
				{"progress": index, "total": total},
				user=user,
			)

	return summary


def get_error_text(error):
	text = str(error) or error.__class__.__name__
	return re.sub(r"<[^>]+>", "", text).strip()


# ---------------------------------------------------------------------
# FILE READING
# ---------------------------------------------------------------------

def read_result_file(file_path):
	import os

	import pandas as pd

	extension = os.path.splitext(file_path)[1].lower()

	# Read as text so roll numbers, class and subject ids keep their exact form.
	if extension == ".csv":
		dataframe = pd.read_csv(file_path, dtype=str)
	elif extension in [".xlsx", ".xls"]:
		dataframe = pd.read_excel(file_path, sheet_name=0, dtype=str)
	else:
		frappe.throw(_("Only CSV and Excel files are supported."))

	dataframe = dataframe.fillna("")
	dataframe = dataframe.rename(columns=get_column_map(dataframe.columns))

	return dataframe.to_dict("records")


def normalize_header(header):
	header = str(header or "").strip().lower().replace("'", "").replace("\u2019", "")
	return re.sub(r"[^a-z0-9]+", "_", header).strip("_")


def get_column_map(columns):
	alias_to_field = {
		alias: field
		for field, aliases in HEADER_ALIASES.items()
		for alias in aliases
	}

	column_map = {}
	for column in columns:
		field = alias_to_field.get(normalize_header(column))
		if field and field not in column_map.values():
			column_map[column] = field

	return column_map


# ---------------------------------------------------------------------
# GROUP RESULTS
# ---------------------------------------------------------------------

def group_results(rows):
	"""Group rows by (roll number, starting academic year).

	A row without a year joins the roll number's year when the file has only one for it.
	"""
	by_roll = {}
	for row in rows:
		roll_no = clean_value(row.get("roll_no"))
		if roll_no:
			by_roll.setdefault(roll_no, []).append(row)

	grouped = {}
	for roll_no, roll_rows in by_roll.items():
		years = {year_key(row.get("academic_year")) for row in roll_rows} - {None}
		only_year = next(iter(years)) if len(years) == 1 else None
		for row in roll_rows:
			year = year_key(row.get("academic_year")) or only_year
			grouped.setdefault((roll_no, year), []).append(row)

	return grouped


def group_label(roll_no, rows, roll_counts):
	"""The roll number, with the year when the file has this roll number in several years."""
	year = first_value(rows, "academic_year")
	return f"{roll_no} ({year})" if roll_counts[roll_no] > 1 and year else roll_no


def get_results_by_roll(roll_nos):
	"""{roll number in lower case: [(Result name, {starting years it holds}), ...]}, newest first."""
	results = []
	for chunk in chunks(roll_nos, 1000):
		results += frappe.get_all(
			"Result",
			filters={"roll_no": ["in", chunk]},
			fields=["name", "roll_no", "academic_year"],
			order_by="creation desc",
		)

	years = {result.name: {year_key(result.academic_year)} for result in results}
	for doctype, field in (("Result Round 1", "academic_year"), ("Result Round 2", "academic_year_2")):
		for chunk in chunks(list(years), 1000):
			for row in frappe.get_all(
				doctype, filters={"parenttype": "Result", "parent": ["in", chunk]}, fields=["parent", field]
			):
				years[row.parent].add(year_key(row.get(field)))

	by_roll = {}
	for result in results:
		by_roll.setdefault(result.roll_no.lower(), []).append((result.name, years[result.name] - {None}))
	return by_roll


def pick_result(candidates, year):
	"""The Result of a roll number to update for `year`, or None to create one.

	The Result holding that year, else one with no year at all. A file without a year
	updates the latest one.
	"""
	if not candidates:
		return None
	if year is None:
		return max(candidates, key=lambda result: max(result[1], default=0))[0]

	same_year = [name for name, years in candidates if year in years]
	without_year = [name for name, years in candidates if not years]
	return (same_year or without_year or [None])[0]


# ---------------------------------------------------------------------
# IMPORT STUDENT RESULT
# ---------------------------------------------------------------------

def import_student_result(roll_no, rows, subject_cache=None):
	"""Create or update the Result of one student. Returns True when created.

	An update changes only the subjects and academic years in the file, and only with the cells
	that are filled. Everything else on the Result is kept.
	"""
	subject_cache = {} if subject_cache is None else subject_cache
	first_row = rows[0]

	year = next((key for key in (year_key(row.get("academic_year")) for row in rows) if key), None)
	existing_name = pick_result(get_results_by_roll([roll_no]).get(roll_no.lower(), []), year)
	if existing_name:
		doc = frappe.get_doc("Result", existing_name)
	else:
		doc = frappe.new_doc("Result")

	# Keeping school code exactly as received for now.
	set_if_filled(doc, "school", clean_value(first_row.get("school_code")))
	if not doc.school:
		frappe.throw(_("School Code is missing"))

	subjects = [get_row_subject(row, subject_cache) for row in rows]
	if has_repeated_subject(
		[(subject, year_key(row.get("academic_year"))) for row, subject in zip(rows, subjects)]
	):
		frappe.throw(_("The same subject appears more than once"))

	doc.roll_no = roll_no
	set_if_filled(doc, "student_name", first_value(rows, "student_name"))
	set_if_filled(doc, "parent_name", first_value(rows, "parent_name"))
	set_if_filled(doc, "class", clean_value(first_row.get("std_id")))
	set_if_filled(doc, "mobile", first_value(rows, "mobile"))
	set_if_filled(doc, "email", first_value(rows, "email_id"))

	for row, subject in zip(rows, subjects):
		add_round_1_row(doc, row, subject)
		add_round_2_row(doc, row, subject)

	doc.save(ignore_permissions=True)
	return not existing_name


def set_if_filled(doc, field, value):
	if has_value(value):
		doc.set(field, value)


def first_value(rows, field):
	"""The first non-empty value of `field` among the student's rows."""
	for row in rows:
		value = clean_value(row.get(field))
		if value:
			return value
	return ""


def get_qualified(row):
	"""1 or 0 as the file says for this subject, or None when the cell is blank."""
	value = clean_value(row.get("qualified_round_two"))
	if not value:
		return None
	if value.lower() not in QUALIFIED_VALUES:
		frappe.throw(_("Qualified for Round Two must be 1 or 0, not: {0}").format(value))
	return QUALIFIED_VALUES[value.lower()]


def has_value(value):
	return clean_value(value) != ""


# ---------------------------------------------------------------------
# ROUND 1
# ---------------------------------------------------------------------

def add_round_1_row(doc, row, subject):
	"""Update the Round 1 row of this subject and year, or add it."""
	academic_year = clean_value(row.get("academic_year"))
	# The file alone decides who qualified, subject by subject. A blank cell leaves the tick as it was.
	qualified = get_qualified(row)
	values = {
		"subject": subject,
		"academic_year": academic_year,
		"score": clean_value(row.get("round_1_score")),
		"rank": clean_value(row.get("round_1_rank")),
		"award": clean_value(row.get("round_1_award")),
		"topper": clean_value(row.get("round_1_topper")),
		"message": clean_value(row.get("round_1_message")),
		"qualified_round_two": "" if qualified is None else qualified,
	}

	# Don't create an empty Round 1 row.
	if not any(values.values()):
		return

	child = find_row(doc.round_1, "subject", "academic_year", subject, academic_year) if subject else None
	if not child:
		# A file with only Round 2 marks must not add a blank Round 1 row.
		round_1_fields = ("score", "rank", "award", "topper", "message")
		if has_round_2_data(row) and not any(values[field] for field in round_1_fields):
			return
		child = doc.append("round_1", {})

	if values["score"]:
		values["score"] = flt(values["score"])
	if values["rank"]:
		values["rank"] = cint(flt(values["rank"]))

	for field, value in values.items():
		if value != "" and value is not None:
			child.set(field, value)


# ---------------------------------------------------------------------
# ROUND 2
# ---------------------------------------------------------------------

ROUND_2_COLUMNS = {
	"score_2": "round_2_score",
	"rank_2": "round_2_rank",
	"award_2": "round_2_award",
	"topper_2": "round_2_topper",
	"message_2": "round_2_message",
}


def has_round_2_data(row):
	return any(has_value(row.get(column)) for column in ROUND_2_COLUMNS.values())


def add_round_2_row(doc, row, subject):
	"""Update the Round 2 row of this subject and year, or add it."""
	if not subject:
		return

	academic_year = clean_value(row.get("academic_year"))
	child = find_row(doc.round_2, "subject_2", "academic_year_2", subject, academic_year)

	# A Round 2 row is a Round 2 result. Qualifying alone is recorded on the Round 1 row.
	if not has_round_2_data(row):
		# A corrected "not qualified" removes the row, unless Round 2 marks were recorded on it.
		says_no = has_value(row.get("qualified_round_two"))
		if child and says_no and not any(has_value(child.get(field)) for field in ROUND_2_COLUMNS):
			doc.remove(child)
		return

	child = child or doc.append("round_2", {})
	child.subject_2 = subject
	set_if_filled(child, "academic_year_2", academic_year)

	for field, column in ROUND_2_COLUMNS.items():
		set_if_filled(child, field, clean_value(row.get(column)))


# ---------------------------------------------------------------------
# DYNAMIC SUBJECT MAPPING
# ---------------------------------------------------------------------

def get_row_subject(row, cache=None):
	"""The School Subject of a row: from subject_id when filled, else from subject_name."""
	cache = {} if cache is None else cache
	subject_id = clean_value(row.get("subject_id"))
	subject_name = clean_value(row.get("subject_name"))

	if not subject_id:
		return get_subject_from_excel(subject_name, cache)

	subject = get_subject_from_excel(subject_id, cache)
	# A short name such as "Maths" is fine next to an id; the full name of another subject is not.
	named = next((s.name for s in cache["__subjects__"] if s.name.lower() == subject_name.lower()), None)
	if named and named != subject:
		frappe.throw(
			_("Subject id {0} is '{1}' but Subject Name says '{2}'.").format(subject_id, subject, named)
		)
	return subject


def has_repeated_subject(subjects):
	"""`subjects` is a list of (subject, academic year) pairs."""
	subjects = [pair for pair in subjects if pair[0]]
	return len(subjects) != len(set(subjects))


def get_subject_from_excel(excel_subject, cache=None):
	excel_subject = clean_value(excel_subject)
	if not excel_subject:
		return None

	cache = {} if cache is None else cache
	if excel_subject not in cache:
		cache[excel_subject] = resolve_subject(excel_subject, cache)

	return cache[excel_subject]


def resolve_subject(excel_subject, cache):
	if "__subjects__" not in cache:
		cache["__subjects__"] = frappe.get_all("School Subject", fields=["name", "little_champ"])
	subjects = cache["__subjects__"]
	names = {subject.name for subject in subjects}

	# Old system subject id (3 = Maths, 8 = English ...).
	if excel_subject.isdigit():
		subject = LEGACY_SUBJECT_IDS.get(excel_subject)
		if not subject:
			frappe.throw(_("Subject id {0} is not mapped to a School Subject.").format(excel_subject))
		if subject not in names:
			frappe.throw(
				_("Subject id {0} maps to School Subject '{1}', which does not exist.").format(excel_subject, subject)
			)
		return subject

	if excel_subject in names:
		return excel_subject

	excel_normalized = normalize_subject(excel_subject)
	exact, partial = [], []

	for subject in subjects:
		subject_normalized = normalize_subject(subject.name)
		if not subject_normalized:
			continue
		if excel_normalized == subject_normalized:
			exact.append(subject)
		elif excel_normalized in subject_normalized or subject_normalized in excel_normalized:
			partial.append(subject)

	for candidates in (exact, partial):
		if len(candidates) > 1:
			# Little Champ subjects only win when the file names them.
			non_lc = [subject for subject in candidates if not subject.little_champ]
			candidates = non_lc or candidates
		if len(candidates) == 1:
			return candidates[0].name
		if len(candidates) > 1:
			frappe.throw(
				_("Multiple School Subjects matched '{0}': {1}").format(
					excel_subject, ", ".join(subject.name for subject in candidates)
				)
			)

	frappe.throw(_("Could not map Excel subject '{0}' to any School Subject.").format(excel_subject))


# ---------------------------------------------------------------------
# SUBJECT NORMALIZATION
# ---------------------------------------------------------------------

def normalize_subject(value):
	value = clean_value(value).lower()

	# Remove olympiad-related wording.
	value = re.sub(r"\bolympiad\b", "", value)

	# Remove brackets and their contents.
	value = re.sub(r"\([^)]*\)", "", value)

	# Normalize common subject variations.
	replacements = {
		"mathematics": "maths",
		"math": "maths",
	}
	for old_value, new_value in replacements.items():
		value = re.sub(rf"\b{re.escape(old_value)}\b", new_value, value)

	# Replace non-alphanumeric characters with spaces, then remove extra spaces.
	value = re.sub(r"[^a-z0-9]+", " ", value)
	return " ".join(value.split())


# ---------------------------------------------------------------------
# HELPERS
# ---------------------------------------------------------------------

def clean_value(value):
	if value is None:
		return ""

	value = str(value).strip()
	# Excel often stores whole numbers as floats: 3.0 -> 3
	if re.fullmatch(r"-?\d+\.0+", value):
		value = value.split(".")[0]
	return value


@frappe.whitelist()
def download_result_template():
    """
    Generate and download the Result import template.
    """

    from io import BytesIO

    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment

    headers = [
        "school_code",
        "student_name",
        "parent_name",
        "roll_no",
        "std_id",
        "mobile",
        "email_id",
        "qualified_round_two",
        "subject_id",
        "subject_name",
        "academic_year",
        "round_1_score",
        "round_1_rank",
        "round_1_award",
        "round_1_topper",
        "round_1_message",
        "round_2_score",
        "round_2_rank",
        "round_2_award",
        "round_2_topper",
        "round_2_message",
    ]

    workbook = Workbook()

    worksheet = workbook.active
    worksheet.title = "Result Import"

    # ---------------------------------------------------------
    # Headers
    # ---------------------------------------------------------

    for column_number, header in enumerate(headers, start=1):
        cell = worksheet.cell(
            row=1,
            column=column_number,
            value=header,
        )

        cell.font = Font(
            bold=True
        )

        cell.alignment = Alignment(
            horizontal="center"
        )

    # ---------------------------------------------------------
    # Example / Instructions Sheet
    # ---------------------------------------------------------

    instructions = workbook.create_sheet(
        "Instructions"
    )

    instruction_rows = [
		["Result Import Template"],
		["Uploading a roll number again for the same academic year updates only the subjects and cells you fill. A different year creates a new Result."],
		["Column", "Description"],

		[
			"school_code",
			"School code",
		],
		[
			"student_name",
			"Student name",
		],
		[
			"parent_name",
			"Parent name",
		],
		[
			"roll_no",
			"Student roll number",
		],
		[
			"std_id",
			"Student class",
		],
		[
			"mobile",
			"Student/parent mobile number",
		],
		[
			"email_id",
			"Student/parent email",
		],
		[
			"qualified_round_two",
			"1 if the student qualified for Round 2 in this subject, 0 if not. Fill it on every subject row. A blank cell changes nothing",
		],
		[
			"subject_id",
			"Subject number, see the Subjects sheet. Leave empty if you fill subject_name",
		],
		[
			"subject_name",
			"Subject name, see the Subjects sheet. Used when subject_id is empty",
		],
		[
			"academic_year",
			'Please enter Academic Year in this format: "2025-26" (AY-2025/26 also works)',
		],
		[
			"round_1_score",
			"Round 1 score",
		],
		[
			"round_1_rank",
			"Round 1 rank",
		],
		[
			"round_1_award",
			"Round 1 award",
		],
		[
			"round_1_topper",
			"Round 1 topper",
		],
		[
			"round_1_message",
			"Round 1 message",
		],
		[
			"round_2_score",
			"Round 2 score",
		],
		[
			"round_2_rank",
			"Round 2 rank",
		],
		[
			"round_2_award",
			"Round 2 award",
		],
		[
			"round_2_topper",
			"Round 2 topper",
		],
		[
			"round_2_message",
			"Round 2 message",
		],
	]

    for row_number, row in enumerate(
        instruction_rows,
        start=1,
    ):
        for column_number, value in enumerate(
            row,
            start=1,
        ):
            instructions.cell(
                row=row_number,
                column=column_number,
                value=value,
            )

    # ---------------------------------------------------------
    # Subject list
    # ---------------------------------------------------------

    subjects = workbook.create_sheet("Subjects")
    subjects.append(["subject_id", "subject_name"])

    for subject_id, subject_name in LEGACY_SUBJECT_IDS.items():
        subjects.append([int(subject_id), subject_name])

    # Little Champ subjects have no number, so they are filled by name.
    for subject_name in frappe.get_all("School Subject", filters={"little_champ": 1}, pluck="name", order_by="name"):
        subjects.append(["", subject_name])

    for cell in subjects[1]:
        cell.font = Font(bold=True)

    subjects.column_dimensions["A"].width = 14
    subjects.column_dimensions["B"].width = 50

    # ---------------------------------------------------------
    # Formatting
    # ---------------------------------------------------------

    instructions["A1"].font = Font(
        bold=True,
        size=14,
    )

    instructions["A3"].font = Font(
        bold=True
    )

    instructions["B3"].font = Font(
        bold=True
    )

    worksheet.freeze_panes = "A2"

    for column in worksheet.columns:
        max_length = 0

        column_letter = column[0].column_letter

        for cell in column:
            if cell.value:
                max_length = max(
                    max_length,
                    len(str(cell.value)),
                )

        worksheet.column_dimensions[
            column_letter
        ].width = min(
            max_length + 3,
            40,
        )

    instructions.column_dimensions[
        "A"
    ].width = 30

    instructions.column_dimensions[
        "B"
    ].width = 60

    # ---------------------------------------------------------
    # Return Excel File
    # ---------------------------------------------------------

    output = BytesIO()

    workbook.save(output)

    output.seek(0)

    frappe.response["filename"] = (
        "Result_Import_Template.xlsx"
    )

    frappe.response["filecontent"] = (
        output.getvalue()
    )

    frappe.response["type"] = "download"
