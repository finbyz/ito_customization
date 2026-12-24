# Copyright (c) 2026, FinByz Tech Pvt Ltd and contributors
# For license information, please see license.txt

import re
import secrets
import frappe
from ito_customization.ito_customization.academic_year import academic_year_filter, normalize_academic_year
from frappe.model.document import Document
from frappe.utils import flt, cint
from ito_customization.ito_customization.book_order_delivery_charge import (
	apply_delivery_charge,
	get_delivery_charge_rate,
)


# SECURITY FIX (#5): sane upper bound on any single book-order quantity so a
# guest-facing endpoint can't be handed a negative or absurdly large number.
MAX_BOOK_QTY_PER_LINE = 50

# How long a generated consent/registration token stays valid for.
TOKEN_VALIDITY_DAYS = 7
TOKEN_EXPIRY_FIELD = "custom_consent_token_expiry"
BOOK_ORDER_ITEM_CODE = "ITO-Olympiad Book Order"
BOOK_ORDER_ITEM_NAME = "Olympiad Book Order"


def get_token_expiry(application_deadline=None):
	"""
	Expiry for a student portal token. When the customer has an application
	deadline the link stays valid until the end of that day; otherwise it falls
	back to TOKEN_VALIDITY_DAYS from now.
	"""
	if application_deadline:
		deadline = frappe.utils.getdate(application_deadline)
		return frappe.utils.get_datetime(f"{deadline} 23:59:59")
	return frappe.utils.add_to_date(frappe.utils.now_datetime(), days=TOKEN_VALIDITY_DAYS)


# Student fee Item per programme (Item.custom_form_name). Until that Item exists, the ITO
# "Student Portal Registration" fee is charged.
STUDENT_PORTAL_FEE_FORMS = {
	"wof": "WOF Student Portal",
	"chitrakala": "Chitrakala Student Portal",
}


def get_student_portal_program(customer):
	"""The school's programme on the Student Portal.

	Same order as the hall tickets: Is Chitrakala, then Is WOF, then Is Little Champ, else ITO.
	"""
	flags = frappe.db.get_value(
		"Customer", customer, ["is_chitrakala", "custom_is_wof", "custom_is_little_champ"], as_dict=True
	) or frappe._dict()
	if cint(flags.is_chitrakala):
		return "chitrakala"
	if cint(flags.custom_is_wof):
		return "wof"
	if cint(flags.custom_is_little_champ):
		return "little_champ"
	return "ito"


def get_student_portal_fee(program):
	"""get_registration_fee() result for the programme's student fee."""
	from ito_customization.ito_customization.api import get_registration_fee

	form_name = STUDENT_PORTAL_FEE_FORMS.get(program)
	if form_name:
		fee_info = get_registration_fee(form_name)
		if fee_info and fee_info.get("success") and fee_info.get("item_code"):
			return fee_info
	return get_registration_fee("Student Portal Registration")


def get_program_exam_subjects(customer_doc, program):
	"""The exams a WOF or Chitrakala student can pick, in Yearly Exam Date order.

	WOF: the school's WOF Exams Summary -> Yearly Exam Date rows that are not Chitrakala.
	Chitrakala: the Yearly Exam Date that holds the school's Chitrakala rows (for_chitrakala = 1).
	Returns None for ITO and Little Champ, which keep their own subject list.
	"""
	if program not in ("wof", "chitrakala"):
		return None

	from ito_customization.ito_customization.doc_events.chitrakala_hall_ticket import (
		_exam_detail as chitrakala_exam_detail,
		competition_key,
	)
	from ito_customization.ito_customization.doc_events.wof_hall_ticket import (
		_fallback_exam_detail,
		_wof_summary,
	)

	academic_year = customer_doc.get("custom_current_academic_year")
	if program == "chitrakala":
		exam_detail = chitrakala_exam_detail(customer_doc.name, academic_year)
	else:
		summary = _wof_summary(customer_doc.name)
		exam_detail = (summary.exam_detail if summary else None) or _fallback_exam_detail(academic_year)
	if not exam_detail:
		return []

	subjects = []
	for row in frappe.get_all(
		"Yearly Exam Date CT",
		filters={"parent": exam_detail, "parenttype": "Yearly Exam Date"},
		fields=["subject", "for_chitrakala"],
		order_by="idx asc",
	):
		if not row.subject or row.subject in subjects:
			continue
		is_competition = bool(cint(row.for_chitrakala))
		if program == "chitrakala" and not is_competition:
			continue
		# A WOF exam is never a Chitrakala competition, even on a row not flagged as one.
		if program == "wof" and (is_competition or competition_key(row.subject)):
			continue
		subjects.append(row.subject)
	return subjects


def _get_book_order_item():
	"""
	Returns the single, admin-provisioned Item used for every book-order
	line (SO/SI/PE). Never creates an Item — guest-facing calls must not
	be able to insert master data. If missing, logs an error so an admin
	can create it; callers should treat a missing item as a hard failure.
	"""
	if frappe.db.exists("Item", BOOK_ORDER_ITEM_CODE):
		return BOOK_ORDER_ITEM_CODE

	frappe.log_error(
		f"Required Item '{BOOK_ORDER_ITEM_CODE}' does not exist. "
		f"Book order payments cannot proceed until an admin creates it.",
		"Student Portal Book Order - Missing Item"
	)
	return None

def _safe_qty(value):
	"""
	Clamp a client-supplied quantity to a safe, non-negative, bounded integer.
	Prevents negative quantities (used to reduce totals) and unbounded/huge
	quantities (used to overflow totals or abuse stock/pricing logic).
	"""
	try:
		qty = int(value or 0)
	except (TypeError, ValueError):
		return 0
	if qty < 0:
		return 0
	return min(qty, MAX_BOOK_QTY_PER_LINE)

def _resolve_customer_via_token(token=None, customer=None, school_code=None, check_expiry=True):
	"""
	Resolves a Customer for a guest or logged-in caller.

	Guests MUST supply a valid, non-expired consent token — customer/school_code
	alone are never sufficient for a guest, since both are discoverable via
	get_customer_info(). Logged-in callers may still resolve directly via
	customer/school_code (desk usage, trusted internal calls).

	A link expires with the Round 1 deadline. Round 2 passes check_expiry=False, since it has its own dates.

	Returns (customer_name, error_dict). customer_name is None on failure,
	in which case error_dict is a ready-to-return response payload.
	"""
	is_guest = frappe.session.user == "Guest"
	resolved_customer = None
	token_expired = False

	if token:
		# Escape LIKE metacharacters in the token itself to avoid
		# partial/wildcard matches.
		safe_token = re.sub(r'([%_\\])', r'\\\1', token)
		resolved_customer = (
			frappe.db.get_value("Customer", {"custom_consent_token": token}, "name")
			# Anchored: token= on the left; & or end-of-string on the right
			# so "abc" can never match a stored "abc123".
			or frappe.db.get_value("Customer", {"custom_url": ["like", f"%token={safe_token}&%"]}, "name")
			or frappe.db.get_value("Customer", {"custom_url": ["like", f"%token={safe_token}"]}, "name")
			or frappe.db.get_value("Customer", {"custom_student_registration_link": ["like", f"%token={safe_token}&%"]}, "name")
			or frappe.db.get_value("Customer", {"custom_student_registration_link": ["like", f"%token={safe_token}"]}, "name")
		)

		if check_expiry and resolved_customer and frappe.db.has_column("Customer", TOKEN_EXPIRY_FIELD):
			expiry_val = frappe.db.get_value("Customer", resolved_customer, TOKEN_EXPIRY_FIELD)
			if expiry_val and frappe.utils.now_datetime() > frappe.utils.get_datetime(expiry_val):
				resolved_customer = None
				token_expired = True

	elif is_guest:
		# No token from a guest -> never resolve via customer/school_code.
		resolved_customer = None

	else:
		if customer and frappe.db.exists("Customer", customer):
			resolved_customer = customer
		elif school_code:
			resolved_customer = (
				frappe.db.get_value("Customer", {"custom_school_code": school_code}, "name")
				or frappe.db.get_value("Customer", {"custom_ito_school_code": school_code}, "name")
				or frappe.db.get_value("Customer", {"name": school_code}, "name")
			)

	if not resolved_customer:
		if token_expired:
			return None, {
				"success": False,
				"expired": True,
				"error_type": "expired",
				"message": "This registration link has expired. Please request a new one from the school.",
			}
		if token:
			return None, {
				"success": False,
				"not_found": True,
				"error_type": "not_found",
				"message": "School Not Found / Invalid Access Token: The registration link is invalid or the token does not exist.",
			}
		return None, {
			"success": False,
			"not_found": True,
			"error_type": "not_found",
			"message": "School Not Found: Customer not found or access token missing/invalid",
		}

	# Validation: If school_code was provided (e.g. via URL query parameter),
	# it MUST match the customer resolved by the token.
	# If someone alters the URL (e.g. changing RJ0005 to RJ0003), reject immediately.
	if school_code:
		school_code_clean = str(school_code).strip().lower()
		valid_codes = {
			frappe.db.get_value("Customer", resolved_customer, "custom_school_code"),
			frappe.db.get_value("Customer", resolved_customer, "custom_ito_school_code"),
			resolved_customer,
		}
		clean_valid_codes = {str(c).strip().lower() for c in valid_codes if c}
		if school_code_clean not in clean_valid_codes:
			return None, {
				"success": False,
				"not_found": True,
				"error_type": "school_code_mismatch",
				"message": f"School Not Found / Invalid URL: School code '{school_code}' does not match this registration link.",
			}

	# Validation: If customer was provided, it MUST match the resolved customer.
	if customer:
		customer_clean = str(customer).strip().lower()
		if customer_clean != str(resolved_customer).strip().lower():
			return None, {
				"success": False,
				"not_found": True,
				"error_type": "customer_mismatch",
				"message": "School Not Found / Invalid URL: Customer does not match this registration link.",
			}

	return resolved_customer, None

class StudentPortal(Document):
	def before_save(self):
		self.update_customer_details()

	def update_customer_details(self):
		if not self.school_name:
			return

		if not self.school_code:
			code = frappe.db.get_value(
				"Customer", self.school_name, "custom_school_code"
			) or frappe.db.get_value(
				"Customer", self.school_name, "custom_ito_school_code"
			)
			if code:
				self.school_code = code

		if not self.exam_list:
			details = get_customer_exam_details(self.school_name)
			for item in details.get("subjects", []):
				self.append("exam_list", {
					"school_subject": item.get("school_subject"),
					"abbr": item.get("abbr")
				})


@frappe.whitelist()
def generate_student_portal_token(customer):
	if not customer:
		frappe.throw("Customer is required")

	customer_doc = frappe.get_doc("Customer", customer)
	code = customer_doc.get("custom_school_code") or customer_doc.get("custom_ito_school_code") or customer_doc.name

	token = secrets.token_urlsafe(16)
	base_url = frappe.utils.get_url()
	full_url = f"{base_url}/student-portal?token={token}&school_code={code}"

	# Token expires at the end of the customer's application deadline; if no
	# deadline is set, falls back to TOKEN_VALIDITY_DAYS from now.
	expiry = get_token_expiry(customer_doc.get("custom_application_deadline"))
	expiry_str = frappe.utils.get_datetime_str(expiry)

	try:
		for field in ["custom_consent_token", "custom_student_registration_link", "custom_url", TOKEN_EXPIRY_FIELD]:
			if hasattr(customer_doc, field) or frappe.db.has_column("Customer", field):
				if field == "custom_consent_token":
					val = token
				elif field == TOKEN_EXPIRY_FIELD:
					val = expiry_str
				else:
					val = full_url
				frappe.db.set_value("Customer", customer, field, val, update_modified=False)
	except Exception as e:
		frappe.log_error(f"Error saving student portal token for {customer}: {e}")

	if not frappe.db.has_column("Customer", TOKEN_EXPIRY_FIELD):
		frappe.log_error(
			f"Customer.{TOKEN_EXPIRY_FIELD} column is missing — token expiry cannot be "
			f"enforced for {customer} until this custom field is added.",
			"Student Portal Token Expiry - Missing Field"
		)

	return {
		"token": token,
		"url": full_url,
		"expires_on": expiry_str
	}


def _get_customer_full_address(customer_doc):
	address_parts = []

	def _add_part(val):
		if val and str(val).strip():
			s = str(val).strip()
			if s not in address_parts and s != "-":
				address_parts.append(s)

	# 1. Check primary_address / customer_primary_address / Dynamic Link
	addr_name = customer_doc.get("customer_primary_address") or customer_doc.get("primary_address")
	if not addr_name:
		addr_links = frappe.get_all(
			"Dynamic Link",
			filters={"link_doctype": "Customer", "link_name": customer_doc.name, "parenttype": "Address"},
			pluck="parent"
		)
		if addr_links:
			addr_name = addr_links[0]

	if addr_name and frappe.db.exists("Address", addr_name):
		addr_doc = frappe.get_doc("Address", addr_name)
		for fld in ["address_line1", "address_line2", "custom_taluka", "custom_district", "city", "state", "pincode", "country"]:
			_add_part(addr_doc.get(fld))

	# 2. Check Customer direct custom fields
	for fld in ["custom_addreess", "custom_ito_address_detail", "custom_taluka", "custom_district", "custom_city", "custom_state", "custom_stateprovince", "custom_pincode", "custom_country"]:
		_add_part(customer_doc.get(fld))

	# 3. Check child tables custom_ito_address_details / custom_address_details
	child_tables = customer_doc.get("custom_ito_address_details") or customer_doc.get("custom_address_details") or []
	for row in child_tables:
		for fld in ["address_line1", "address_line2", "city", "state", "pincode"]:
			_add_part(getattr(row, fld, None))

	return ", ".join(address_parts) if address_parts else "-"


@frappe.whitelist(allow_guest=True)
def get_customer_info(query=None):
	if not query or len(query.strip()) < 3:
		return []

	# Escape LIKE metacharacters so user input like "%" or "_" is treated literally.
	safe_query = re.sub(r'([%_\\])', r'\\\1', query.strip())

	customers = frappe.get_all(
		"Customer",
		filters=[["docstatus", "=", 0], ["disabled", "=", 0]],
		or_filters=[
			["name", "like", f"%{safe_query}%"],
			["customer_name", "like", f"%{safe_query}%"],
			["custom_school_code", "like", f"%{safe_query}%"],
			["custom_ito_school_code", "like", f"%{safe_query}%"]
		],
		fields=["name", "customer_name", "custom_school_code", "custom_ito_school_code", "custom_city"],
		limit=10
	)
	return customers  # no address — that's disclosed only after actual selection


@frappe.whitelist(allow_guest=True)
def get_customer_exam_details(customer=None, school_code=None, token=None, class_grade=None):
	customer, err = _resolve_customer_via_token(token=token, customer=customer, school_code=school_code)
	if err:
		err["subjects"] = []
		return err

	customer_doc = frappe.get_doc("Customer", customer)
	code = customer_doc.get("custom_school_code") or customer_doc.get("custom_ito_school_code") or customer_doc.name
	address = _get_customer_full_address(customer_doc)
	program = get_student_portal_program(customer_doc.name)
	is_lc = program == "little_champ"

	if not class_grade:
		class_grade = "Nursery" if is_lc else "6"

	# WOF and Chitrakala schools list only their own exams.
	program_subjects = get_program_exam_subjects(customer_doc, program)
	subjects = list(program_subjects or [])
	seen = set(subjects)

	# 1. Fetch from Exams Summary linked to customer (ITO and Little Champ)
	exams_summaries = [] if program_subjects is not None else frappe.get_all(
		"Exams Summary",
		filters={"customer": customer},
		fields=["name", "exam_detail"]
	)

	for es in exams_summaries:
		es_doc = frappe.get_doc("Exams Summary", es.name)
		for row in getattr(es_doc, "exam_summary", []):
			if getattr(row, "subject", None) and row.subject not in seen:
				seen.add(row.subject)
				subjects.append(row.subject)

		if es.exam_detail and frappe.db.exists("Yearly Exam Date", es.exam_detail):
			yed_doc = frappe.get_doc("Yearly Exam Date", es.exam_detail)
			for row in getattr(yed_doc, "target_dates", []):
				if getattr(row, "subject", None) and row.subject not in seen:
					seen.add(row.subject)
					subjects.append(row.subject)

	# 2. Fallback to active/latest Yearly Exam Date if no subjects found in Exams Summary
	if not subjects and program_subjects is None:
		ay = customer_doc.get("custom_current_academic_year")
		yed_filters = {"docstatus": 1}
		if ay:
			normalized_ay = normalize_academic_year(ay)
			yed_filters["academic_year"] = academic_year_filter(normalized_ay)

		yearly_exams = frappe.get_all(
			"Yearly Exam Date",
			filters=yed_filters,
			fields=["name"],
			order_by="creation desc",
			limit=1
		)
		if not yearly_exams:
			yearly_exams = frappe.get_all(
				"Yearly Exam Date",
				filters={"docstatus": 1},
				fields=["name"],
				order_by="creation desc",
				limit=1
			)
		if yearly_exams:
			yed_doc = frappe.get_doc("Yearly Exam Date", yearly_exams[0].name)
			for row in getattr(yed_doc, "target_dates", []):
				if getattr(row, "subject", None) and row.subject not in seen:
					seen.add(row.subject)
					subjects.append(row.subject)

	if not subjects and is_lc:
		lc_subs = frappe.get_all("School Subject", filters={"name": ["like", "%Little Champ%"]}, fields=["name"])
		for s in lc_subs:
			if s.name not in seen:
				seen.add(s.name)
				subjects.append(s.name)

	subject_details = []
	for subj in subjects:
		abbr = frappe.db.get_value("School Subject", subj, "abbr") or ""
		subject_details.append({
			"school_subject": subj,
			"abbr": abbr,
			"tb_price": get_book_unit_price(subj, class_grade, "tb"),
			"wb_price": get_book_unit_price(subj, class_grade, "wb"),
			"guide_price": get_book_unit_price(subj, class_grade, "guide"),
			"pyqp_price": get_book_unit_price(subj, class_grade, "pyqp"),
		})

	fee_info = get_student_portal_fee(program)
	registration_fee_rate = flt(fee_info.get("rate_inr") or fee_info.get("rate_usd") or 150) if fee_info and fee_info.get("success") else 150.0

	raw_expiry = customer_doc.get(TOKEN_EXPIRY_FIELD) or customer_doc.get("custom_consent_token_expiry")
	if not raw_expiry and frappe.db.has_column("Customer", TOKEN_EXPIRY_FIELD):
		raw_expiry = frappe.db.get_value("Customer", customer_doc.name, TOKEN_EXPIRY_FIELD)

	expiry_str = None
	if raw_expiry:
		try:
			expiry_str = frappe.utils.get_datetime_str(raw_expiry)
		except Exception:
			expiry_str = str(raw_expiry)

	return {
		"success": True,
		"customer": customer_doc.name,
		"customer_name": customer_doc.customer_name,
		"school_code": code,
		"address": address,
		"subjects": subject_details,
		"registration_fee_rate": registration_fee_rate,
		"delivery_charge_rate": get_delivery_charge_rate(customer, "Olympiad Books"),
		"is_little_champ": is_lc,
		# "ito" | "little_champ" | "wof" | "chitrakala": names the portal and hides books for Chitrakala.
		"program": program,
		"books_enabled": program != "chitrakala",
		"custom_consent_token_expiry": expiry_str
	}


@frappe.whitelist(allow_guest=True)
def check_student_already_registered(email_id, token=None):
	if not email_id or not str(email_id).strip():
		return {"registered": False}

	clean_email = str(email_id).strip().lower()
	school = None
	if token:
		school, error = _resolve_customer_via_token(token=token)
		if error:
			return {"registered": False}

	exists = _get_student_portal_registered_student_by_email(clean_email, school)
	roll_no = exists[0].get("roll_no") if exists else None
	if not exists:
		filters = {"email_id": ["like", clean_email]}
		if school:
			filters["school_name"] = school
		exists = frappe.get_all(
			"Student Portal",
			filters=filters,
			fields=["name"],
			limit_page_length=1,
		)

	return {
		"registered": bool(exists),
		"name": exists[0].name if exists else None,
		"roll_no": roll_no,
		"message": "Registration is only allowed once! You can order books. Contact support if you have any queries." if exists else ""
	}


class IgnorePermissionsContext:
	def __enter__(self):
		self.orig_has_permission = frappe.has_permission
		self.orig_permissions_has_permission = getattr(frappe, "permissions", None) and getattr(frappe.permissions, "has_permission", None)
		self.orig_ignore = frappe.flags.ignore_permissions
		self.orig_ignore_account = getattr(frappe.flags, "ignore_account_permission", False)

		def custom_has_permission(doctype=None, ptype="read", doc=None, user=None, *args, **kwargs):
			if doctype in ("Account", "Sales Invoice", "Payment Entry", "Customer", "Item", "Company", "Student Portal", "Registered Students", "Study Material Order", "Item Price"):
				return True
			return self.orig_has_permission(doctype, ptype=ptype, doc=doc, user=user, *args, **kwargs)

		def custom_perm_has_permission(doctype=None, ptype="read", doc=None, user=None, throw=False, *args, **kwargs):
			if doctype in ("Account", "Sales Invoice", "Payment Entry", "Customer", "Item", "Company", "Student Portal", "Registered Students", "Study Material Order", "Item Price"):
				return True
			if self.orig_permissions_has_permission:
				return self.orig_permissions_has_permission(doctype, ptype=ptype, doc=doc, user=user, throw=throw, *args, **kwargs)
			return True

		frappe.has_permission = custom_has_permission
		if hasattr(frappe, "permissions"):
			frappe.permissions.has_permission = custom_perm_has_permission

		frappe.flags.ignore_permissions = True
		frappe.flags.ignore_account_permission = True
		return self

	def __exit__(self, exc_type, exc_val, exc_tb):
		frappe.has_permission = self.orig_has_permission
		if self.orig_permissions_has_permission and hasattr(frappe, "permissions"):
			frappe.permissions.has_permission = self.orig_permissions_has_permission

		frappe.flags.ignore_permissions = self.orig_ignore
		frappe.flags.ignore_account_permission = self.orig_ignore_account


def _submit_pending_draft_invoice(customer):
	"""
	Look for an existing DRAFT (docstatus=0) Sales Invoice already sitting
	against this customer. Returns the draft doc or None.
	"""
	if not customer:
		return None

	draft_name = frappe.db.get_value(
		"Sales Invoice",
		{"customer": customer, "docstatus": 0, "custom_round": ["!=", "Round 2"]},
		"name",
		order_by="creation desc"
	)
	if not draft_name:
		return None

	try:
		si = frappe.get_doc("Sales Invoice", draft_name)
		si.flags.ignore_permissions = True
		si.flags.ignore_mandatory = True
		return si
	except Exception:
		frappe.log_error(
			frappe.get_traceback(),
			"Student Portal - Failed to retrieve pending draft Sales Invoice"
		)
		return None


def create_payment_entry_for_student_portal_registration(doc, exam_count):
    with IgnorePermissionsContext():
        try:
            if not exam_count or exam_count <= 0:
                return None, None

            customer = doc.school_name
            if not customer and doc.school_code:
                customer = (
                    frappe.db.get_value("Customer", {"custom_school_code": doc.school_code}, "name")
                    or frappe.db.get_value("Customer", {"custom_ito_school_code": doc.school_code}, "name")
                    or frappe.db.get_value("Customer", {"name": doc.school_code}, "name")
                )

            if not customer or not frappe.db.exists("Customer", customer):
                return None, None

            fee_info = get_student_portal_fee(get_student_portal_program(customer))
            item_code = fee_info.get("item_code") if fee_info and fee_info.get("success") else None
            rate = flt(fee_info.get("rate_inr") or fee_info.get("rate_usd") or 150) if fee_info and fee_info.get("success") else 150.0

            company = frappe.db.get_single_value("Global Defaults", "default_company") or "Indian Talent Olympiad"
            if not frappe.db.exists("Company", company):
                companies = frappe.get_all("Company", limit=1)
                if companies:
                    company = companies[0].name

            # 1. Sales Invoice — reuse a pending draft for this customer if one already exists
            draft_name = frappe.db.get_value("Sales Invoice", {"customer": customer, "company": company, "docstatus": 0, "custom_round": ["!=", "Round 2"]}, "name", order_by="creation desc")
            if draft_name:
                si = frappe.get_doc("Sales Invoice", draft_name)
                si.flags.ignore_permissions = True
                si.flags.ignore_mandatory = True
                si.set("items", [])
                si.append("items", {"item_code": item_code, "qty": exam_count, "rate": rate})
                si.calculate_taxes_and_totals()
                si.save(ignore_permissions=True)
            else:
                submitted_name = frappe.db.get_value("Sales Invoice", {"customer": customer, "company": company, "docstatus": 1, "custom_round": ["!=", "Round 2"]}, "name", order_by="creation desc")
                if submitted_name and flt(frappe.db.get_value("Sales Invoice", submitted_name, "outstanding_amount")) > 0:
                    si = frappe.get_doc("Sales Invoice", submitted_name)
                else:
                    si = frappe.new_doc("Sales Invoice")
                    si.customer = customer
                    si.company = company
                    si.append("items", {"item_code": item_code, "qty": exam_count, "rate": rate})
                    si.flags.ignore_permissions = True
                    si.flags.ignore_mandatory = True
                    si.insert(ignore_permissions=True)

            if si.docstatus == 0:
                si.flags.ignore_permissions = True
                si.flags.ignore_mandatory = True
                si.submit()

            # 2. Resolve accounts via direct DB — no permission check
            from erpnext.accounts.party import get_party_account
            receivable_account = get_party_account("Customer", customer, company)
            paid_to_account = (
                frappe.db.get_value("Company", company, "default_cash_account")
                or frappe.db.get_value("Company", company, "default_bank_account")
            )

            if not receivable_account or not paid_to_account:
                frappe.log_error(
                    f"Missing accounts for company {company} "
                    f"(receivable={receivable_account}, paid_to={paid_to_account})",
                    "Student Portal Payment Entry Error"
                )
                return si.name, None

            paid_from_currency, paid_from_type = frappe.db.get_value(
                "Account", receivable_account, ["account_currency", "account_type"]
            )
            paid_to_currency, paid_to_type = frappe.db.get_value(
                "Account", paid_to_account, ["account_currency", "account_type"]
            )
            company_currency = frappe.db.get_value("Company", company, "default_currency")

            # 3. Build Payment Entry with all account fields pre-populated
            pe = frappe.new_doc("Payment Entry")
            pe.payment_type = "Receive"
            pe.party_type = "Customer"
            pe.party = customer
            pe.company = company
            pe.posting_date = frappe.utils.today()
            pe.reference_date = frappe.utils.today()
            pe.reference_no = doc.name

            pe.paid_from = receivable_account
            pe.paid_from_account_currency = paid_from_currency or company_currency
            pe.paid_from_account_type = paid_from_type

            pe.paid_to = paid_to_account
            pe.paid_to_account_currency = paid_to_currency or company_currency
            pe.paid_to_account_type = paid_to_type

            pe.paid_amount = si.grand_total
            pe.received_amount = si.grand_total
            pe.source_exchange_rate = 1
            pe.target_exchange_rate = 1

            pe.remarks = (
                f"Payment for Student Portal Registration: "
                f"{doc.student_full_name} ({doc.name})"
            )

            pe.append("references", {
                "reference_doctype": "Sales Invoice",
                "reference_name": si.name,
                "total_amount": si.grand_total,
                "outstanding_amount": si.outstanding_amount,
                "allocated_amount": si.grand_total,
            })

            pe.flags.ignore_permissions = True
            pe.flags.ignore_mandatory = True
            pe.insert(ignore_permissions=True)
            pe.submit()

            return si.name, pe.name

        except Exception:
            frappe.log_error(frappe.get_traceback(), "Student Portal Payment Entry Error")
            return None, None


@frappe.whitelist(allow_guest=True)
def confirm_student_portal_payment(integration_request, razorpay_payment_id, razorpay_order_id, razorpay_signature):
	with IgnorePermissionsContext():
		from multi_company_razorpay.api import checkout_success
		result = checkout_success(
			integration_request=integration_request,
			razorpay_payment_id=razorpay_payment_id,
			razorpay_order_id=razorpay_order_id,
			razorpay_signature=razorpay_signature,
		)
		integration = frappe.get_doc("Integration Request", integration_request)
		data = frappe.parse_json(integration.data or "{}")
		transaction = frappe.get_doc("Razorpay Transaction", data["razorpay_transaction"])

		sp_name = None
		roll_no = None
		if transaction.status == "Completed" and data.get("registration_payload"):
			reg_data = frappe.parse_json(data["registration_payload"])
			registered_student = _save_student_portal_registered_student(reg_data)
			sp_name = registered_student.name
			roll_no = registered_student.roll_no

		return {
			"success": True,
			"paid": transaction.status == "Completed",
			"name": sp_name,
			"roll_no": roll_no,
			"payment_entry": transaction.payment_entry,
			"sales_invoice": transaction.reference_docname,
			"redirect_to": result.get("redirect_to"),
		}


def initiate_student_portal_registration_payment(registration_payload, exam_count):
	with IgnorePermissionsContext():
		try:
			if not exam_count or exam_count <= 0:
				return None, None

			if isinstance(registration_payload, dict):
				customer = registration_payload.get("school_name")
				school_code = registration_payload.get("school_code")
			else:
				customer = getattr(registration_payload, "school_name", None)
				school_code = getattr(registration_payload, "school_code", None)

			if not customer and school_code:
				customer = (
					frappe.db.get_value("Customer", {"custom_school_code": school_code}, "name")
					or frappe.db.get_value("Customer", {"custom_ito_school_code": school_code}, "name")
					or frappe.db.get_value("Customer", {"name": school_code}, "name")
				)

			if not customer or not frappe.db.exists("Customer", customer):
				return None, None

			fee_info = get_student_portal_fee(get_student_portal_program(customer))
			item_code = fee_info.get("item_code") if fee_info and fee_info.get("success") else None
			rate = flt(fee_info.get("rate_inr") or fee_info.get("rate_usd") or 150) if fee_info and fee_info.get("success") else 150.0

			if not item_code:
				item_code = frappe.db.get_value(
					"Item",
					{"custom_is_registration_item": 1, "disabled": 0},
					"name"
				) or "ITO-Student Portal Registration"

			company = "Indian Talent Olympiad"
			if not frappe.db.exists("Company", company):
				company = frappe.db.get_single_value("Global Defaults", "default_company") or "Indian Talent Olympiad"
				if not frappe.db.exists("Company", company):
					companies = frappe.get_all("Company", limit=1)
					if companies:
						company = companies[0].name

			amount = flt(exam_count * rate)

			# 1. Sales Invoice — reuse a draft invoice for this customer if one already exists
			draft_name = frappe.db.get_value("Sales Invoice", {"customer": customer, "company": company, "docstatus": 0, "custom_round": ["!=", "Round 2"]}, "name", order_by="creation desc")
			si = None
			if draft_name:
				si = frappe.get_doc("Sales Invoice", draft_name)
				si.flags.ignore_permissions = True
				si.flags.ignore_mandatory = True
				si.set("items", [])
				si.append("items", {"item_code": item_code, "qty": exam_count, "rate": rate})
				si.due_date = frappe.utils.today()
				si.calculate_taxes_and_totals()
				si.save(ignore_permissions=True)
			else:
				submitted_name = frappe.db.get_value("Sales Invoice", {"customer": customer, "company": company, "docstatus": 1, "custom_round": ["!=", "Round 2"]}, "name", order_by="creation desc")
				if submitted_name:
					sub_doc = frappe.get_doc("Sales Invoice", submitted_name)
					if abs(flt(sub_doc.grand_total) - amount) <= 0.01 and flt(sub_doc.outstanding_amount) > 0:
						si = sub_doc
					elif flt(sub_doc.outstanding_amount) > 0:
						try:
							sub_doc.flags.ignore_permissions = True
							sub_doc.cancel()
						except Exception:
							pass

				if not si:
					si = frappe.new_doc("Sales Invoice")
					si.customer = customer
					si.company = company
					si.due_date = frappe.utils.today()
					si.append("items", {"item_code": item_code, "qty": exam_count, "rate": rate})
					si.flags.ignore_permissions = True
					si.flags.ignore_mandatory = True
					si.insert(ignore_permissions=True)

			# 2. Initiate Razorpay Checkout Payload
			from multi_company_razorpay.api import create_payment_for_sales_invoice, get_checkout_context
			from urllib.parse import parse_qs, urlparse

			payload_json = frappe.as_json(registration_payload) if isinstance(registration_payload, dict) else None

			original_ignore = frappe.flags.ignore_permissions
			try:
				frappe.flags.ignore_permissions = True
				res = create_payment_for_sales_invoice(
					sales_invoice=si.name,
					amount=flt(si.outstanding_amount or si.grand_total),
					page=None,
					registration_payload=payload_json,
				)
			finally:
				frappe.flags.ignore_permissions = original_ignore

			if not res or not res.get("checkout_url"):
				return si.name, None

			checkout_token = parse_qs(urlparse(res["checkout_url"]).query).get("token", [None])[0]
			if not checkout_token:
				return si.name, None

			checkout_context = get_checkout_context(checkout_token)
			checkout_context["sales_invoice"] = si.name
			return si.name, checkout_context

		except Exception:
			frappe.log_error(frappe.get_traceback(), "Student Portal Payment Initiation Error")
			return None, None


def _get_valid_class_name(cval):
	if not cval:
		return None
	sval = str(cval).strip()
	if frappe.db.exists("Class", sval):
		return sval

	lc_map = {
		"Nursery": "Nursery",
		"Junior": "Junior KG",
		"Junior KG": "Junior KG",
		"Senior": "Senior KG",
		"Senior KG": "Senior KG",
	}
	if sval in lc_map and frappe.db.exists("Class", lc_map[sval]):
		return lc_map[sval]

	clean_val = sval.replace("Class", "").replace("class", "").strip()
	if frappe.db.exists("Class", clean_val):
		return clean_val
	all_cls = frappe.db.get_value("Class", {}, "name")
	return all_cls or sval


@frappe.whitelist(allow_guest=True)
def create_student_portal_entry(data):
	with IgnorePermissionsContext():
		if isinstance(data, str):
			data = frappe.parse_json(data)

		token = data.get("token")

		customer, err = _resolve_customer_via_token(
			token=token,
			customer=data.get("customer"),
			school_code=data.get("school_code"),
		)
		if err:
			return err

		customer_doc = frappe.get_doc("Customer", customer)
		school_code = (
			customer_doc.get("custom_school_code")
			or customer_doc.get("custom_ito_school_code")
			or customer_doc.name
		)

		student_name = (data.get("student_full_name") or "").strip()
		if not student_name:
			return {"success": False, "message": "Student name is required."}

		email = (data.get("email_id") or "").strip().lower()
		if not email or "@" not in email:
			return {"success": False, "message": "A valid email address is required."}

		valid_class = _get_valid_class_name(data.get("class") or data.get("class_grade")) or ""

		existing_student = _get_student_portal_registered_student_by_email(email)
		if not existing_student:
			existing_student = frappe.db.sql(
				"SELECT name FROM `tabStudent Portal` WHERE LOWER(email_id) = %s LIMIT 1",
				(email,),
				as_dict=True
			)
		if existing_student:
			return {
				"success": False,
				"already_registered": True,
				"name": existing_student[0].name,
				"roll_no": existing_student[0].get("roll_no"),
				"message": "Registration is only allowed once! You can order books. Contact support if you have any queries."
			}

		# WOF and Chitrakala students may only pick their programme's exams.
		allowed_subjects = get_program_exam_subjects(customer_doc, get_student_portal_program(customer))

		exam_list = []
		exam_count = 0
		for item in data.get("selected_exams", []):
			subject = item.get("school_subject")

			if not subject or not frappe.db.exists("School Subject", subject):
				frappe.log_error(
					f"Rejected unknown School Subject '{subject}' from guest exam selection payload",
					"Student Portal - Invalid Subject"
				)
				continue
			if allowed_subjects is not None and subject not in allowed_subjects:
				return {"success": False, "message": f"{subject} is not an exam offered for this school."}

			is_sel = 1 if item.get("selected") or item.get("check_ptxn") else 0
			if is_sel:
				exam_count += 1
			exam_list.append({
				"school_subject": subject,
				"abbr": frappe.db.get_value("School Subject", subject, "abbr") or item.get("abbr"),
				"check_ptxn": is_sel
			})

		registration_payload = {
			"school_name": customer,
			"school_code": school_code,
			"student_full_name": data.get("student_full_name"),
			"parent_full_name": data.get("parent_full_name"),
			"email_id": data.get("email_id"),
			"mobile_number": data.get("mobile_number"),
			"class": valid_class,
			"exam_list": exam_list,
		}

		si_name = None
		checkout_context = None
		doc_name = None
		roll_no = None

		if exam_count > 0:
			si_name, checkout_context = initiate_student_portal_registration_payment(registration_payload, exam_count)
		else:
			doc = _save_student_portal_registered_student(registration_payload)
			doc_name = doc.name
			roll_no = doc.roll_no

		return {
			"success": True,
			"name": doc_name,
			"roll_no": roll_no,
			"sales_invoice": si_name,
			"checkout": checkout_context
		}


def _normalize_student_value(value):
	return " ".join(str(value or "").casefold().split())


def _get_student_portal_registered_student_by_email(email, school=None):
	if not email:
		return None

	query = """
		SELECT name, roll_no
		FROM `tabRegistered Students`
		WHERE from_student_portal = 1 AND LOWER(email_id) = %s
	"""
	values = [email.strip().lower()]
	if school:
		query += " AND school = %s"
		values.append(school)

	return frappe.db.sql(query + " ORDER BY creation DESC LIMIT 1", values, as_dict=True)


def _save_student_portal_registered_student(registration_payload):
	school = registration_payload.get("school_name")
	student_name = registration_payload.get("student_full_name")
	class_name = registration_payload.get("class")
	email = str(registration_payload.get("email_id") or "").strip().lower()

	student = None
	if not student and email:
		existing = _get_student_portal_registered_student_by_email(email, school)
		if existing:
			student = frappe.get_doc("Registered Students", existing[0].name)

	if not student:
		student = frappe.new_doc("Registered Students")

	student.school = school
	student.student_name = student_name
	student.parent_name = registration_payload.get("parent_full_name")
	student.email_id = registration_payload.get("email_id")
	student.mobile_number = registration_payload.get("mobile_number")
	student.set("class", class_name)
	student.from_student_portal = 1
	student.registration_source = "Student Portal Link"

	for exam in registration_payload.get("exam_list") or []:
		subject = exam.get("school_subject")
		if not subject or not (exam.get("check_ptxn") or exam.get("selected")):
			continue
		if not any(row.subject == subject for row in student.get("subjects_registered") or []):
			student.append("subjects_registered", {
				"subject": subject,
				"abbr": exam.get("abbr"),
			})

	student.flags.ignore_permissions = True
	if student.is_new():
		school_doc = frappe.get_doc("Customer", school)
		student.ito_school_code = (
			school_doc.get("custom_ito_school_code")
			or school_doc.get("custom_school_code")
			or school_doc.name
		).strip().upper()
		student.full_name = school_doc.customer_name
		student.insert(ignore_permissions=True)
	else:
		student.save(ignore_permissions=True)
	return student


def _find_registered_student(school: str, roll_no: str, student_name: str, class_name: str):
	students = frappe.get_all(
		"Registered Students",
		filters={"roll_no": roll_no, "school": school, "not_registered": ("!=", 1)},
		fields=["name", "roll_no", "student_name", "class"],
		limit_page_length=2,
	)
	return next(
		(
			row for row in students
			if _normalize_student_value(row.student_name) == _normalize_student_value(student_name)
			and str(row.get("class") or "") == str(class_name or "")
		),
		None,
	)


def _get_public_student_hall_ticket_student(token: str, roll_no: str, student_portal: str):
	"""Match a public registration to its active Registered Students record."""
	if not all(isinstance(value, str) for value in (token, roll_no, student_portal)):
		return None, {"success": False, "message": "Invalid hall-ticket lookup details."}

	customer, error = _resolve_customer_via_token(token=token)
	if error:
		return None, error

	roll_no = str(roll_no or "").strip()
	if not roll_no:
		return None, {"success": False, "message": "Enter the student's roll number."}
	if not student_portal:
		return None, {"success": False, "message": "Submit the student registration before looking up a hall ticket."}

	if frappe.db.exists("Registered Students", student_portal):
		student = frappe.get_doc("Registered Students", student_portal)
		if not student.from_student_portal:
			return None, {"success": False, "message": "This registration does not belong to the school in this link."}
		if student.school != customer:
			return None, {"success": False, "message": "This registration does not belong to the school in this link."}
		if student.roll_no != roll_no:
			return None, {"success": False, "message": "No hall ticket matches this roll number, student, and class."}
		return student, None

	if not frappe.db.exists("Student Portal", student_portal):
		return None, {"success": False, "message": "Submit the student registration before looking up a hall ticket."}

	registration = frappe.get_doc("Student Portal", student_portal)
	if registration.school_name != customer:
		return None, {"success": False, "message": "This registration does not belong to the school in this link."}

	student_row = _find_registered_student(
		customer, roll_no, registration.student_full_name, registration.get("class")
	)
	if not student_row:
		return None, {
			"success": False,
			"message": "No hall ticket matches this roll number, student, and class.",
		}

	return frappe.get_doc("Registered Students", student_row.name), None


@frappe.whitelist(allow_guest=True)
def get_public_student_hall_ticket(roll_no: str, token: str, student_portal: str):
	"""Validate a roll number against the current public registration and school."""
	student, error = _get_public_student_hall_ticket_student(token, roll_no, student_portal)
	if error:
		return error

	return {
		"success": True,
		"roll_no": student.roll_no,
		"student_name": student.student_name,
		"class": student.get("class"),
	}


@frappe.whitelist(allow_guest=True)
def download_public_student_hall_ticket(roll_no: str, token: str, student_portal: str):
    """Render the matched public student's hall ticket as a PDF."""
    student, error = _get_public_student_hall_ticket_student(
        token, roll_no, student_portal
    )

    if error:
        frappe.throw(error.get("message") or "Unable to find this hall ticket.")

    _download_validated_hall_ticket(student.name)


def _download_validated_hall_ticket(student_name):
    from ito_customization.ito_customization.doc_events.hall_ticket import download_hall_ticket

    previous_ignore = getattr(frappe.flags, "ignore_print_permissions", False)
    # Token and school ownership were validated before this public PDF render.
    frappe.flags.ignore_print_permissions = True
    try:
        download_hall_ticket(student_name)
    finally:
        frappe.flags.ignore_print_permissions = previous_ignore



def get_book_item_and_price(subject_name, class_grade, book_type):
	"""
	Retrieves (item_code, item_price) from School Subject child tables.

	Returns (item_code, price) where price is the configured price, or
	(None, None) if no price is configured for this subject/class/book_type
	combination. Callers that need a non-zero fallback (e.g. Sales Invoice
	creation) should apply their own defaults.
	"""
	if not subject_name:
		return None, None

	found_sub = None
	if frappe.db.exists("School Subject", subject_name):
		found_sub = subject_name
	else:
		found_sub = frappe.db.get_value("School Subject", {"name": ["like", f"%{subject_name}%"]}, "name")

	if not found_sub:
		return None, None

	try:
		sub_doc = frappe.get_doc("School Subject", found_sub)
		field_map = {
			"tb": ["text_book"],
			"text_book": ["text_book"],
			"wb": ["practice_workbook_110", "work_book"],
			"work_book": ["work_book", "practice_workbook_110"],
			"practice_workbook_110": ["practice_workbook_110", "work_book"],
			"guide": ["student_guide_220"],
			"student_guide_220": ["student_guide_220"],
			"pyqp": ["prev_year_paper_160"],
			"prev_year_paper_160": ["prev_year_paper_160"],
		}
		parentfields = field_map.get(book_type, [])
		clean_cls = str(class_grade or "").replace("Class", "").replace("class", "").strip()

		# Rows that don't specify a class at all are class-agnostic — a single
		# dynamic price meant to apply to every class — and are a legitimate
		# fallback. Rows that DO specify a class are only usable when that
		# class matches the one requested; we must never borrow a different
		# class's price.
		classless_row = None

		for pf in parentfields:
			rows = getattr(sub_doc, pf, []) or []
			for r in rows:
				val_cls = r.get("class") or r.get("class_grade") or getattr(r, "class", None)

				if not val_cls:
					if classless_row is None:
						classless_row = r
					continue

				val_cls_str = str(val_cls).strip()
				val_cls_clean = val_cls_str.replace("Class", "").replace("class", "").strip()
				v1 = val_cls_str.lower()
				c1 = str(class_grade or "").strip().lower()
				v_clean = val_cls_clean.lower()
				c_clean = clean_cls.lower()

				if v1 == c1 or (c_clean and v_clean == c_clean) or (c1 and c1 in v1) or (v1 and v1 in c1):
					price = flt(r.get("item_price") or getattr(r, "item_price", 0))
					item_code = r.get("item") or getattr(r, "item", None)
					if price and price > 0:
						return item_code, price
					# Matched class but price is zero/missing — return None
					# so the caller knows it's not configured.
					return item_code, None

		# Class-agnostic row (no class set — one dynamic price for every class)
		if classless_row is not None:
			price = flt(classless_row.get("item_price") or getattr(classless_row, "item_price", 0))
			item_code = classless_row.get("item") or getattr(classless_row, "item", None)
			if price and price > 0:
				return item_code, price

	except Exception as e:
		frappe.log_error(f"Error in get_book_item_and_price: {e}")

	return None, None


def _get_book_fallback_price(book_type):
	"""Hardcoded fallback prices — used ONLY for Sales Invoice creation when
	no dynamic price is configured, never shown to the user on the frontend."""
	defaults = {
		"tb": 100.0, "text_book": 100.0,
		"wb": 110.0, "work_book": 110.0, "practice_workbook_110": 110.0,
		"guide": 220.0, "student_guide_220": 220.0,
		"pyqp": 160.0, "prev_year_paper_160": 160.0,
	}
	return defaults.get(book_type, 100.0)


def get_book_unit_price(subject_name, class_grade, book_type):
	"""
	Retrieves dynamic item_price from School Subject child tables.
	Returns None if no price is configured — the frontend should display
	'Price not set' in that case.
	"""
	_, price = get_book_item_and_price(subject_name, class_grade, book_type)
	return price


def initiate_student_portal_book_order_payment(customer, grand_total, total_qty=1, doc_name=None, book_items=None):
	with IgnorePermissionsContext():
		try:
			if not grand_total or grand_total <= 0:
				return None, None

			# Customer resolution logic to ensure si.customer is a valid Customer in ERPNext
			cust_name = None
			if customer:
				if frappe.db.exists("Customer", customer):
					cust_name = customer
				else:
					cust_name = (
						frappe.db.get_value("Customer", {"custom_school_code": customer}, "name")
						or frappe.db.get_value("Customer", {"custom_ito_school_code": customer}, "name")
						or frappe.db.get_value("Customer", {"customer_name": customer}, "name")
					)

			if not cust_name and doc_name and frappe.db.exists("Student Portal", doc_name):
				sp = frappe.get_doc("Student Portal", doc_name)
				if sp.school_name and frappe.db.exists("Customer", sp.school_name):
					cust_name = sp.school_name
				elif sp.school_code:
					cust_name = (
						frappe.db.get_value("Customer", {"custom_school_code": sp.school_code}, "name")
						or frappe.db.get_value("Customer", {"custom_ito_school_code": sp.school_code}, "name")
					)

			if not cust_name:
				try:
					fallback_name = customer
					if not fallback_name and doc_name and frappe.db.exists("Student Portal", doc_name):
						fallback_name = frappe.db.get_value("Student Portal", doc_name, "student_full_name")

					cdoc = frappe.new_doc("Customer")
					cdoc.customer_name = fallback_name or "Student Portal Direct Customer"
					cdoc.customer_group = "Individual"
					cdoc.territory = "India"
					cdoc.flags.ignore_permissions = True
					cdoc.insert(ignore_permissions=True)
					cust_name = cdoc.name
				except Exception:
					pass

			customer = cust_name

			company = "Olympiad Books"
			if not frappe.db.exists("Company", company):
				company = frappe.db.get_single_value("Global Defaults", "default_company") or "Indian Talent Olympiad"

			# SECURITY FIX: never create the Item from a guest-facing call.
			# Only the fixed, admin-provisioned Item is ever used for book
			# order lines — no per-subject item_code, no on-the-fly Item
			# creation.
			book_order_item = _get_book_order_item()
			if not book_order_item:
				return None, None

			delivery_date = frappe.utils.add_days(frappe.utils.today(), 7)

			# 1. Build Item list — item_code is ALWAYS book_order_item;
			# only the rate varies by subject/class/book_type.
			items_added = []
			if book_items:
				for b in book_items:
					subj = b.get("subject")
					cls_g = b.get("class_grade") or ""
					tb = _safe_qty(b.get("text_book") or b.get("tb"))
					wb = _safe_qty(b.get("work_book") or b.get("practice_workbook_110") or b.get("wb"))
					guide = _safe_qty(b.get("student_guide_220") or b.get("guide"))
					pyqp = _safe_qty(b.get("prev_year_paper_160") or b.get("pyqp"))

					if tb > 0:
						price = get_book_unit_price(subj, cls_g, "tb")
						items_added.append({
							"item_code": book_order_item,
							"item_name": BOOK_ORDER_ITEM_NAME,
							"description": f"{subj} Text Book for {cls_g}",
							"qty": tb,
							"rate": price if price else _get_book_fallback_price("tb"),
							"gst_hsn_code": "490110",
							"delivery_date": delivery_date,
						})
					if wb > 0:
						price = get_book_unit_price(subj, cls_g, "wb")
						items_added.append({
							"item_code": book_order_item,
							"item_name": BOOK_ORDER_ITEM_NAME,
							"description": f"{subj} Work Book for {cls_g}",
							"qty": wb,
							"rate": price if price else _get_book_fallback_price("wb"),
							"gst_hsn_code": "490110",
							"delivery_date": delivery_date,
						})
					if guide > 0:
						price = get_book_unit_price(subj, cls_g, "guide")
						items_added.append({
							"item_code": book_order_item,
							"item_name": BOOK_ORDER_ITEM_NAME,
							"description": f"{subj} Student Guide for {cls_g}",
							"qty": guide,
							"rate": price if price else _get_book_fallback_price("guide"),
							"gst_hsn_code": "490110",
							"delivery_date": delivery_date,
						})
					if pyqp > 0:
						price = get_book_unit_price(subj, cls_g, "pyqp")
						items_added.append({
							"item_code": book_order_item,
							"item_name": BOOK_ORDER_ITEM_NAME,
							"description": f"{subj} Previous Year Question Papers for {cls_g}",
							"qty": pyqp,
							"rate": price if price else _get_book_fallback_price("pyqp"),
							"gst_hsn_code": "490110",
							"delivery_date": delivery_date,
						})

			if not items_added:
				final_qty = max(int(total_qty or 1), 1)
				rate = flt(grand_total) / final_qty
				items_added.append({
					"item_code": book_order_item,
					"qty": final_qty,
					"rate": rate,
					"gst_hsn_code": "490110",
					"delivery_date": delivery_date,
				})

			# 2. Create or Update Draft Sales Order (SO)
			draft_so_name = frappe.db.get_value("Sales Order", {"customer": customer, "company": company, "docstatus": 0, "custom_round": ["!=", "Round 2"]}, "name", order_by="creation desc")
			if draft_so_name:
				so = frappe.get_doc("Sales Order", draft_so_name)
				so.flags.ignore_permissions = True
				so.flags.ignore_mandatory = True
				so.set("items", [])
				for itm in items_added:
					so.append("items", dict(itm))
				so.delivery_date = delivery_date
			else:
				so = frappe.new_doc("Sales Order")
				so.customer = customer
				so.company = company
				so.transaction_date = frappe.utils.today()
				so.delivery_date = delivery_date
				so.currency = frappe.db.get_value("Customer", customer, "default_currency") or "INR"
				for itm in items_added:
					so.append("items", dict(itm))
				so.flags.ignore_permissions = True
				so.flags.ignore_mandatory = True

			delivery_charge_rate = get_delivery_charge_rate(customer, company)
			apply_delivery_charge(so, delivery_charge_rate, clear_existing_taxes=True)
			if so.is_new():
				so.insert(ignore_permissions=True)
			else:
				so.save(ignore_permissions=True)

			# 3. Create or Update Draft Sales Invoice (SI) referencing the Sales Order
			for sales_order_item, invoice_item in zip(so.items, items_added):
				invoice_item["sales_order"] = so.name
				invoice_item["so_detail"] = sales_order_item.name

			draft_si_name = frappe.db.get_value("Sales Invoice", {"customer": customer, "company": company, "docstatus": 0, "custom_round": ["!=", "Round 2"]}, "name", order_by="creation desc")
			if draft_si_name:
				si = frappe.get_doc("Sales Invoice", draft_si_name)
				si.flags.ignore_permissions = True
				si.flags.ignore_mandatory = True
				si.set("items", [])
				for itm in items_added:
					si.append("items", dict(itm))
				si.due_date = frappe.utils.nowdate()
				try:
					si.set_missing_values()
				except Exception:
					pass
				for sales_order_item, itm in zip(so.items, si.items):
					if not itm.gst_hsn_code:
						itm.gst_hsn_code = "490110"
					itm.sales_order = so.name
					itm.so_detail = sales_order_item.name
				apply_delivery_charge(si, delivery_charge_rate, clear_existing_taxes=True)
				si.save(ignore_permissions=True)
			else:
				si = frappe.new_doc("Sales Invoice")
				si.customer = customer
				si.company = company
				si.due_date = frappe.utils.nowdate()
				for itm in items_added:
					si.append("items", dict(itm))
				si.flags.ignore_permissions = True
				si.flags.ignore_mandatory = True
				try:
					si.set_missing_values()
				except Exception:
					pass
				for sales_order_item, itm in zip(so.items, si.items):
					if not itm.gst_hsn_code:
						itm.gst_hsn_code = "490110"
					itm.sales_order = so.name
					itm.so_detail = sales_order_item.name
				apply_delivery_charge(si, delivery_charge_rate, clear_existing_taxes=True)
				si.insert(ignore_permissions=True)

			# 4. Initiate Razorpay Checkout Payload for Olympiad Books
			from multi_company_razorpay.api import create_payment_for_sales_invoice, get_checkout_context
			from urllib.parse import parse_qs, urlparse

			original_ignore = frappe.flags.ignore_permissions
			try:
				frappe.flags.ignore_permissions = True
				res = create_payment_for_sales_invoice(
					sales_invoice=si.name,
					amount=flt(si.outstanding_amount or si.grand_total),
					page="Book Order"
				)
			finally:
				frappe.flags.ignore_permissions = original_ignore

			if not res or not res.get("checkout_url"):
				return si.name, None

			checkout_token = parse_qs(urlparse(res["checkout_url"]).query).get("token", [None])[0]
			if not checkout_token:
				return si.name, None

			checkout_context = get_checkout_context(checkout_token)
			checkout_context["sales_invoice"] = si.name
			checkout_context["sales_order"] = so.name
			return si.name, checkout_context

		except Exception:
			frappe.log_error(frappe.get_traceback(), "Student Portal Book Order Payment Initiation Error")
			return None, None


@frappe.whitelist(allow_guest=True)
def confirm_student_portal_book_order_payment(integration_request, razorpay_payment_id, razorpay_order_id, razorpay_signature):
	with IgnorePermissionsContext():
		from multi_company_razorpay.api import checkout_success
		result = checkout_success(
			integration_request=integration_request,
			razorpay_payment_id=razorpay_payment_id,
			razorpay_order_id=razorpay_order_id,
			razorpay_signature=razorpay_signature,
		)
		integration = frappe.get_doc("Integration Request", integration_request)
		data = frappe.parse_json(integration.data or "{}")
		transaction = frappe.get_doc("Razorpay Transaction", data["razorpay_transaction"])

		# SO -> SI -> PE: Submit Sales Order linked to this Sales Invoice
		sales_invoice_name = transaction.reference_docname
		sales_order_name = None
		if sales_invoice_name and frappe.db.exists("Sales Invoice", sales_invoice_name):
			si_doc = frappe.get_doc("Sales Invoice", sales_invoice_name)
			for item in si_doc.items:
				if item.sales_order and frappe.db.exists("Sales Order", item.sales_order):
					sales_order_name = item.sales_order
					so_doc = frappe.get_doc("Sales Order", sales_order_name)
					if so_doc.docstatus == 0:
						so_doc.flags.ignore_permissions = True
						so_doc.flags.ignore_mandatory = True
						so_doc.submit()
					break

		return {
			"success": True,
			"paid": transaction.status == "Completed",
			"sales_order": sales_order_name,
			"sales_invoice": transaction.reference_docname,
			"payment_entry": transaction.payment_entry,
			"redirect_to": result.get("redirect_to"),
		}


@frappe.whitelist(allow_guest=True)
def save_student_portal_book_order(data):
	with IgnorePermissionsContext():
		if isinstance(data, str):
			data = frappe.parse_json(data)

		token = data.get("token")

		customer, err = _resolve_customer_via_token(
			token=token,
			customer=data.get("customer") or data.get("school_name"),
			school_code=data.get("school_code"),
		)
		if err:
			return err

		if get_student_portal_program(customer) == "chitrakala":
			return {"success": False, "message": "Books cannot be ordered for Chitrakala competitions."}

		customer_doc = frappe.get_doc("Customer", customer)
		school_code = (
			customer_doc.get("custom_school_code")
			or customer_doc.get("custom_ito_school_code")
			or customer_doc.name
		)

		student_full_name = data.get("student_full_name")
		parent_full_name = data.get("parent_full_name")
		email_id = data.get("email_id")
		mobile_number = data.get("mobile_number")
		class_grade = _get_valid_class_name(data.get("class") or data.get("class_grade")) or ""
		book_items = data.get("book_items", [])

		# NOTE: the old "no customer/school_code, look up an existing
		# Student Portal record by email and borrow ITS school" fallback is
		# removed — the school is now always the token-resolved customer,
		# never inferred from an unrelated field.

		valid_book_items = []
		for item in book_items:
			subj = item.get("subject")
			if subj and frappe.db.exists("School Subject", subj):
				valid_book_items.append(item)
			elif subj:
				frappe.log_error(
					f"Rejected unknown School Subject '{subj}' from guest book order payload",
					"Student Portal Book Order - Invalid Subject"
				)
		book_items = valid_book_items

		# 1. Update or Create Student Portal Doc
		doc = None
		if email_id and str(email_id).strip():
			sp_name = frappe.db.sql(
				"SELECT name FROM `tabStudent Portal` WHERE LOWER(email_id) = %s ORDER BY creation DESC LIMIT 1",
				(str(email_id).strip().lower(),),
				as_dict=1
			)
			if sp_name:
				doc = frappe.get_doc("Student Portal", sp_name[0].name)

		if not doc:
			doc = frappe.new_doc("Student Portal")
			doc.school_name = customer
			doc.school_code = school_code
			doc.student_full_name = student_full_name
			doc.parent_full_name = parent_full_name
			doc.email_id = email_id
			doc.mobile_number = mobile_number
			doc.set("class", class_grade)
		else:
			# An existing Student Portal record was found by email — but it
			# must belong to the SAME token-resolved school, or a guest
			# could reuse someone else's email to reattribute an order.
			if doc.school_name and doc.school_name != customer:
				return {
					"success": False,
					"message": "This email is already registered under a different school.",
				}
			doc.school_name = customer
			doc.school_code = school_code

		if book_items:
			doc.set("books_selected", [])
			for item in book_items:
				tb = _safe_qty(item.get("text_book") or item.get("tb"))
				wb = _safe_qty(item.get("work_book") or item.get("practice_workbook_110") or item.get("wb"))
				guide = _safe_qty(item.get("student_guide_220") or item.get("guide"))
				pyqp = _safe_qty(item.get("prev_year_paper_160") or item.get("pyqp"))
				if tb or wb or guide or pyqp:
					doc.append("books_selected", {
						"subject": item.get("subject"),
						"class_grade": _get_valid_class_name(item.get("class_grade") or class_grade) or class_grade,
						"text_book": tb,
						"work_book": wb,
						"practice_workbook_110": wb,
						"student_guide_220": guide,
						"prev_year_paper_160": pyqp,
					})

		doc.flags.ignore_permissions = True
		if doc.is_new():
			doc.insert(ignore_permissions=True)
		else:
			doc.save(ignore_permissions=True)

		# 2. ALSO Update or Create Study Material Order Doc for Customer in ERPNext backend
		bs_name = frappe.db.get_value("Study Material Order", {"round": ["!=", "Round 2"], "customer": customer, "is_submitted": 0}) or frappe.db.get_value("Study Material Order", {"round": ["!=", "Round 2"], "customer": customer})
		if bs_name:
			bs_doc = frappe.get_doc("Study Material Order", bs_name)
		else:
			bs_doc = frappe.new_doc("Study Material Order")
			bs_doc.customer = customer
			bs_doc.order_date = frappe.utils.today()

		for item in book_items:
			tb = _safe_qty(item.get("text_book") or item.get("tb"))
			wb = _safe_qty(item.get("work_book") or item.get("practice_workbook_110") or item.get("wb"))
			guide = _safe_qty(item.get("student_guide_220") or item.get("guide"))
			pyqp = _safe_qty(item.get("prev_year_paper_160") or item.get("pyqp"))
			if tb or wb or guide or pyqp:
				bs_doc.append("select_books", {
					"subject": item.get("subject"),
					"class_grade": _get_valid_class_name(item.get("class_grade") or class_grade) or class_grade,
					"text_book": tb,
					"work_book": wb,
					"practice_workbook_110": wb,
					"student_guide_220": guide,
					"prev_year_paper_160": pyqp,
				})

		bs_doc.flags.ignore_permissions = True
		if bs_doc.is_new():
			bs_doc.insert(ignore_permissions=True)
		else:
			bs_doc.save(ignore_permissions=True)

		# 3. Calculate total quantity & dynamic grand total for books according to class
		total_qty = 0
		calculated_total = 0.0

		for b in book_items:
			subj = b.get("subject")
			cls_g = b.get("class_grade") or class_grade
			tb = _safe_qty(b.get("text_book") or b.get("tb"))
			wb = _safe_qty(b.get("work_book") or b.get("practice_workbook_110") or b.get("wb"))
			guide = _safe_qty(b.get("student_guide_220") or b.get("guide"))
			pyqp = _safe_qty(b.get("prev_year_paper_160") or b.get("pyqp"))

			if tb:
				total_qty += tb
				calculated_total += tb * (get_book_unit_price(subj, cls_g, "tb") or _get_book_fallback_price("tb"))
			if wb:
				total_qty += wb
				calculated_total += wb * (get_book_unit_price(subj, cls_g, "wb") or _get_book_fallback_price("wb"))
			if guide:
				total_qty += guide
				calculated_total += guide * (get_book_unit_price(subj, cls_g, "guide") or _get_book_fallback_price("guide"))
			if pyqp:
				total_qty += pyqp
				calculated_total += pyqp * (get_book_unit_price(subj, cls_g, "pyqp") or _get_book_fallback_price("pyqp"))

		grand_total = flt(calculated_total)  # server-authoritative; client value never used

		si_name = None
		checkout_context = None
		if grand_total > 0:
			si_name, checkout_context = initiate_student_portal_book_order_payment(
				customer, grand_total, total_qty=total_qty, doc_name=doc.name, book_items=book_items
			)

		return {
			"success": True,
			"name": doc.name,
			"sales_invoice": si_name,
			"checkout": checkout_context,
			"message": "Book order saved successfully!"
		}
