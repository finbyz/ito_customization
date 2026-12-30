# -*- coding: utf-8 -*-
# Copyright (c) 2026, FinByz Tech Pvt Ltd and contributors

from functools import reduce
import frappe
from frappe.utils import strip_html
from ito_customization.ito_customization.academic_year import (
	DEFAULT_ACADEMIC_YEAR,
	academic_year_filter,
	normalize_academic_year,
)
from frappe import _, scrub
import json
import csv
import base64
import re
from frappe.utils import cint, flt
import io
from frappe.model.rename_doc import rename_doc as _rename_doc
from ito_customization.ito_customization.book_order_delivery_charge import (
	get_delivery_charge_rate,
)

# ==============================================================================
# SECTION 1: COMMON UTILITIES & HELPERS
# ==============================================================================

def ensure_subject_exists(subject_name):
	"""Create a School Subject if it doesn't exist"""
	if not frappe.db.exists("School Subject", subject_name):
		subject = frappe.new_doc("School Subject")
		subject.name = subject_name
		try:
			subject.insert(ignore_permissions=True)
		except frappe.DuplicateEntryError:
			pass


def _code_in_brackets(subject_name):
	"""The exam code at the end of a name: "Drawing Olympiad (IDO)" gives IDO."""
	match = re.search(r"\(([^()]+)\)\s*$", subject_name or "")
	return match.group(1).strip().upper() if match else ""


def get_subjects_by_code():
	"""{exam code: School Subject} of the ITO subjects, from their abbreviations."""
	return {
		row.abbr.strip().upper(): row.name
		for row in frappe.get_all(
			"School Subject",
			filters={"little_champ": 0, "abbr": ["is", "set"]},
			fields=["name", "abbr"],
			order_by="creation desc",
		)
	}


def canonical_subject(subject_name, subject_by_code=None):
	"""The School Subject for a name that may be written with its code: "Drawing Olympiad (IDO)" is
	International Drawing Olympiad. Without this, the short name was created as a second subject."""
	code = _code_in_brackets(subject_name)
	if not code:
		return subject_name
	return (get_subjects_by_code() if subject_by_code is None else subject_by_code).get(code) or subject_name


def resolve_school_subject_name(subject_key):
	"""
	Dynamically resolve any raw subject key/slug/code to the canonical School Subject name in ERPNext.
	1. Direct match in tabSchool Subject
	2. Match by exact 'abbr' in tabSchool Subject
	3. Dynamic lookup from database: match abbr in clean_key tokens
	4. Dynamic substring match between clean_key and clean School Subject name
	5. Fallback SQL LIKE search
	6. Auto-create School Subject dynamically if not found
	"""
	if not subject_key:
		return subject_key

	raw_key = canonical_subject(str(subject_key).strip())

	# 1. Direct match
	if frappe.db.exists("School Subject", raw_key):
		return raw_key

	clean_key = raw_key.lower().replace(" ", "_").strip("_")
	tokens = set(clean_key.split("_"))

	# 2. Match by exact abbr (case-insensitive)
	subj_by_abbr = frappe.db.get_value("School Subject", {"abbr": ["like", raw_key]}, "name")
	if subj_by_abbr:
		return subj_by_abbr

	# 3. Dynamic lookup against active School Subjects in DB
	all_subjects = frappe.get_all("School Subject", fields=["name", "abbr"])
	for s in all_subjects:
		s_name = (s.get("name") or "").strip()
		s_abbr = (s.get("abbr") or "").strip().lower()

		# Match abbr in tokens (e.g. 'ido' in ['drawing', 'olympiad', 'ido'])
		if s_abbr and s_abbr in tokens:
			return s_name

		clean_s_name = s_name.lower().replace(" ", "_")
		if clean_s_name and (clean_s_name in clean_key or clean_key in clean_s_name):
			return s_name

	# 4. Partial SQL match
	found = frappe.db.get_value("School Subject", {"name": ["like", f"%{raw_key}%"]}, "name")
	if found:
		return found

	# 5. Auto-create dynamically if completely new
	ensure_subject_exists(raw_key)
	return raw_key


# ==============================================================================
# SECTION 2: ITO REGISTRATION FORM APIS
# ==============================================================================

@frappe.whitelist()
def save_ito_registration(registration_data):
	try:
		data = json.loads(registration_data) if isinstance(registration_data, str) else registration_data
		frappe.log_error("Registration Data", json.dumps(data, indent=2))
		
		original_flag = frappe.flags.ignore_permissions
		frappe.flags.ignore_permissions = True
		
		try:
			# The student list is optional: students can also register through the Student Portal link.
			from ito_customization.ito_customization import school_student_list as ssl

			school_info = data.get("school_info", {})
			gstin = school_info.get("gst_no", "").strip().upper()
			if gstin and len(gstin) != 15:
				gstin = ""
			school_info["gst_no"] = gstin

			# FIX: Normalize school_code from both possible field names
			# Frontend might send 'ito_school_code' instead of 'school_code'
			if not school_info.get("school_code") and school_info.get("ito_school_code"):
				school_info["school_code"] = school_info.get("ito_school_code")

			# Create/update customer - saves to DB session
			customer = create_or_update_customer(school_info)
			customer_doc = frappe.get_doc("Customer", customer)
			if hasattr(customer_doc, "custom_registration_date"):
				customer_doc.custom_registration_date = frappe.utils.nowdate()
				customer_doc.save(ignore_permissions=True)
			
			# Create/update address - saves to DB session
			create_or_update_address(customer, school_info)

			# Create/update principal if provided
			if data.get("coordinators", {}).get("principal"):
				create_or_update_principal(data["coordinators"]["principal"], customer)

			# Create/update teachers - saves to DB session
			create_or_update_teachers(data.get("coordinators", {}), customer)

			# Save exams data. Student counts are derived from the school's student list on the server;
			# only teacher, WhatsApp and exam-date values are taken from the request.
			ssl.sync_exam_summary(customer, data.get("exams", {}))

			payment = data.get("payment") or {}
			if payment.get("mode") in ("dd", "neft", "cash", "upi"):
				from ito_customization.ito_customization.manual_registration_invoice import (
					create_or_update_manual_registration_invoice,
				)

				create_or_update_manual_registration_invoice(customer, payment)

			# NO explicit commit - let Frappe handle it
			return {"success": True, "customer": customer}

		finally:
			frappe.flags.ignore_permissions = original_flag
			
	except Exception as e:
		frappe.db.rollback()
		frappe.flags.ignore_permissions = False
		frappe.log_error(frappe.get_traceback(), "ITO Registration Error")
		return {"success": False, "message": str(e)}

@frappe.whitelist()
def save_registration_step():
	if frappe.session.user == "Guest":
		data = frappe.request.get_json() or {}
		return {"success": True, "step": cint(data.get("step"))}

	try:
		data = frappe.request.get_json() or {}
		step = cint(data.get("step"))
		original_flag = frappe.flags.ignore_permissions
		frappe.flags.ignore_permissions = True

		try:
			if step == 1:
				school_info = data.get("school_info", {})
				gstin = school_info.get("gst_no", "").strip().upper()
				if gstin and len(gstin) != 15:
					gstin = ""
				school_info["gst_no"] = gstin

				customer = frappe.cache().get_value(f"ito_customer_{frappe.session.user}")
				if not customer:
					customer = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
				
				if not customer:
					frappe.throw("Please save School Information first.")

				customer_doc = frappe.get_doc("Customer", customer)
				customer_doc.customer_name = school_info.get("school_name", customer_doc.customer_name)
				customer_doc.custom_ito_school_code = school_info.get("school_code", customer_doc.custom_ito_school_code)
				customer_doc.custom_board = school_info.get("board", customer_doc.custom_board)
				customer_doc.custom_student_strength = school_info.get("student_strength", customer_doc.custom_student_strength)
				customer_doc.mobile_no = school_info.get("school_phone1", customer_doc.mobile_no)
				customer_doc.email_id = school_info.get("school_email", customer_doc.email_id)
				customer_doc.gstin = school_info.get("gst_no", customer_doc.gstin)
				
				# Save customer - this persists to DB session
				customer_doc.save(ignore_permissions=True)

				# Save address - this persists to DB session
				create_or_update_address(customer, school_info)
				
				# Cache the customer name
				frappe.cache().set_value(f"ito_customer_{frappe.session.user}", customer)

			elif step == 2:
				customer = frappe.cache().get_value(f"ito_customer_{frappe.session.user}")
				if not customer and frappe.session.user != "Guest":
					customer = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
				if not customer:
					frappe.throw("Please save School Information first.")

				coordinators = data.get("coordinators", {})
				frappe.log_error(title="STEP 2 COORDINATORS", message=frappe.as_json(coordinators))
				
				# Save teachers - persists to DB session
				create_or_update_teachers(coordinators, customer)

			elif step == 3:
				customer = frappe.cache().get_value(f"ito_customer_{frappe.session.user}")
				if not customer and frappe.session.user != "Guest":
					customer = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
				if not customer:
					frappe.throw("Please save School Information first.")

				# Counts come from the saved student list; the request only supplies teacher details.
				from ito_customization.ito_customization import school_student_list as ssl

				ssl.sync_exam_summary(customer, data.get("exams", {}))

			elif step == 4:
				# Review has no data to save; the final submit persists the registration.
				pass

			elif step == 5:
				customer = frappe.cache().get_value(f"ito_customer_{frappe.session.user}")
				if not customer and frappe.session.user != "Guest":
					customer = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
				if not customer:
					frappe.throw("Please save School Information first.")

				payment = data.get("payment", {})
				mode = payment.get("mode")
				if mode in ("dd", "neft", "cash", "upi"):
					from ito_customization.ito_customization.manual_registration_invoice import (
						create_or_update_manual_registration_invoice,
					)

					invoice_name = create_or_update_manual_registration_invoice(customer, payment)
					frappe.get_doc("Customer", customer).add_comment(
						"Info",
						f"ITO Registration fee reported as paid via {mode}: "
						f"{frappe.as_json(payment.get('payment_details', {}))}. "
						f"Draft Sales Invoice: {invoice_name}",
					)

			else:
				frappe.throw(f"Invalid step: {step}")

			# NO explicit commit - let Frappe handle it
			# NO explicit rollback - let Frappe handle exceptions
			return {"success": True, "step": step}

		finally:
			frappe.flags.ignore_permissions = original_flag

	except Exception as e:
		# Reset flag but don't call rollback
		frappe.db.rollback()
		frappe.flags.ignore_permissions = False
		frappe.log_error(frappe.get_traceback(), "Save Registration Step Error")
		return {"success": False, "message": str(e)}


@frappe.whitelist()
def save_review_window_registration():
	"""
	Saves School Info (step 1) and Co-ordinator (step 2) changes submitted
	during the Review Window period.  Unlike save_registration_step() this
	endpoint intentionally does NOT enforce the application deadline so the
	school co-ordinator can still amend their details after the deadline has
	passed while the review window is open.
	"""
	if frappe.session.user == "Guest":
		return {"success": False, "message": "Authentication required"}

	try:
		data = frappe.request.get_json() or {}
		original_flag = frappe.flags.ignore_permissions
		frappe.flags.ignore_permissions = True

		try:
			customer = frappe.cache().get_value(f"ito_customer_{frappe.session.user}") or frappe.cache().get_value(f"wof_customer_{frappe.session.user}")
			if not customer:
				customer = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
			if not customer and data.get("school_info"):
				s_code = data["school_info"].get("school_code")
				if s_code:
					customer = frappe.db.get_value("Customer", {"custom_ito_school_code": s_code}) or frappe.db.get_value("Customer", {"custom_school_code": s_code})
				if not customer:
					s_name = data["school_info"].get("school_name")
					if s_name:
						customer = frappe.db.get_value("Customer", {"customer_name": s_name})
			if not customer:
				customer = frappe.db.get_value("Customer", {"custom_is_wof": 1}, "name")

			if not customer:
				return {"success": False, "message": "No linked customer found for this user."}

			# ------------------------------------------------------------------
			# Validate that the review window is actually open on the server
			# side so this endpoint cannot be abused after the window closes.
			# ------------------------------------------------------------------
			from ito_customization.ito_customization import school_student_list as ssl

			if not ssl.is_review_window_open(ssl.get_school_details(customer)):
				return {
					"success": False,
					"message": "The review window is not open. Changes cannot be saved.",
				}

			# ---- Step 1: School Info ------------------------------------------
			school_info = data.get("school_info")
			if school_info:
				gstin = (school_info.get("gst_no") or "").strip().upper()
				if gstin and len(gstin) != 15:
					gstin = ""
				school_info["gst_no"] = gstin

				customer_doc = frappe.get_doc("Customer", customer)
				customer_doc.customer_name = school_info.get("school_name", customer_doc.customer_name)
				if hasattr(customer_doc, "custom_ito_school_code"):
					customer_doc.custom_ito_school_code = school_info.get("school_code", customer_doc.custom_ito_school_code)
				if hasattr(customer_doc, "custom_school_code") and school_info.get("school_code"):
					customer_doc.custom_school_code = school_info.get("school_code", customer_doc.custom_school_code)
				customer_doc.custom_board = school_info.get("board", customer_doc.custom_board)
				customer_doc.custom_student_strength = school_info.get("student_strength", customer_doc.custom_student_strength)
				customer_doc.mobile_no = school_info.get("school_phone1", customer_doc.mobile_no)
				customer_doc.email_id = school_info.get("school_email", customer_doc.email_id)
				customer_doc.gstin = school_info.get("gst_no", customer_doc.gstin)
				customer_doc.save(ignore_permissions=True)

				create_or_update_address(customer, school_info)
				frappe.cache().set_value(f"ito_customer_{frappe.session.user}", customer)
				frappe.cache().set_value(f"wof_customer_{frappe.session.user}", customer)

			# ---- Step 2: Co-ordinators ----------------------------------------
			coordinators = data.get("coordinators")
			if coordinators:
				is_wof = frappe.db.get_value("Customer", customer, "custom_is_wof")
				if is_wof:
					create_or_update_wof_coordinators(coordinators, customer)
				else:
					principal = coordinators.get("principal") or coordinators.get("head_master_principal")
					if principal:
						create_or_update_principal(principal, customer)
					create_or_update_teachers(coordinators, customer)

			# ---- Step 3: Exams (class / teacher / whatsapp only — student count locked) ----
			exams_data = data.get("exams")
			if exams_data:
				if ssl.get_fee_basis(customer)["has_list"]:
					ssl.sync_exam_summary(customer, exams_data)
					exams_data = None
			if exams_data:
				es_name = frappe.db.get_value("Exams Summary", {"customer": customer})
				if es_name:
					es_doc = frappe.get_doc("Exams Summary", es_name)

					# Dynamically resolve subjects from customer's Yearly Exam Date / School Subject
					customer_ay = frappe.db.get_value("Customer", customer, "custom_current_academic_year")
					is_lc = frappe.db.get_value("Customer", customer, "custom_is_little_champ") or 0
					dyn_subjects = get_subjects_for_year(customer_ay, is_lc, customer_name=customer)

					subject_lookup = {}
					for sub in dyn_subjects:
						s_name = sub.get("name") or sub.get("title")
						if s_name:
							subject_lookup[s_name.strip().lower()] = s_name
						for k in (sub.get("abbr"), sub.get("shortName"), sub.get("code")):
							if k:
								subject_lookup[k.strip().lower()] = s_name

					# Also include any subjects already present in the existing doc
					for row in es_doc.exam_summary:
						if row.subject:
							subject_lookup[row.subject.strip().lower()] = row.subject

					# Build a lookup of existing rows by subject so we can
					# preserve student counts from the DB.
					existing_by_subject: dict = {}
					for row in es_doc.exam_summary:
						subj = row.subject
						existing_by_subject.setdefault(subj, []).append(row)

					es_doc.exam_summary = []

					for subject_code, rows in exams_data.items():
						subject_name = subject_lookup.get(str(subject_code).strip().lower())
						if not subject_name:
							if frappe.db.exists("School Subject", subject_code):
								subject_name = subject_code
							else:
								abbr_match = frappe.db.get_value("School Subject", {"abbr": subject_code}, "name")
								subject_name = abbr_match if abbr_match else subject_code

						existing_rows = existing_by_subject.get(subject_name) or existing_by_subject.get(subject_code, [])
						for idx, row in enumerate(rows):
							# Preserve the student count from the existing DB row
							existing_students = (
								existing_rows[idx].no_of_students
								if idx < len(existing_rows)
								else 0
							)
							slot_date = (
								row.get("slot_date")
								or (getattr(existing_rows[idx], "slot_date", None) if idx < len(existing_rows) else None)
								or None
							)
							es_doc.append("exam_summary", {
								"subject": subject_name,
								"class": row.get("class"),
								"teacher_name": row.get("teacher_name"),
								"whatsapp_no": row.get("whatsapp"),
								"no_of_students": existing_students,
								"slot_date": slot_date,
							})

					es_doc.save(ignore_permissions=True)

			return {"success": True}

		finally:
			frappe.flags.ignore_permissions = original_flag

	except Exception as e:
		frappe.flags.ignore_permissions = False
		frappe.log_error(frappe.get_traceback(), "Save Review Window Registration Error")
		return {"success": False, "message": str(e)}


def create_or_update_customer(school_info):
	school_name = school_info.get("school_name")
	if not school_name:
		frappe.throw("School Name is mandatory")

	existing = frappe.db.exists("Customer", {"customer_name": school_name})
	if existing:
		customer = frappe.get_doc("Customer", existing)
	else:
		customer = frappe.new_doc("Customer")
		customer.customer_name = school_name

	# Keep the type an existing school has.
	if not customer.customer_type:
		customer.customer_type = "School" if frappe.db.exists("Customer Type", "School") else "Company"

	if hasattr(customer, "email_id"):
		customer.email_id = school_info.get("school_email")

	# FIX: Handle both 'school_code' and 'ito_school_code'
	school_code = school_info.get("school_code") or school_info.get("ito_school_code")
	if school_code:
		customer.custom_ito_school_code = school_code

	if hasattr(customer, "mobile_no"):
		customer.mobile_no = school_info.get("school_phone1")

	if hasattr(customer, "gstin"):
		customer.gstin = school_info.get("gst_no")

	if hasattr(customer, "custom_board"):
		customer.custom_board = school_info.get("board")

	customer.custom_student_strength = cint(school_info.get("student_strength") or 0)
	
	# Remove this duplicate line since we handle it above
	# if hasattr(customer, "custom_ito_school_code"):
	#     customer.custom_ito_school_code = school_info.get("ito_school_code")

	if hasattr(customer, "custom_customer_category"):
		customer.custom_customer_category = "School Customer"

	if hasattr(customer, "custom_taluka"):
		customer.custom_taluka = school_info.get("taluka")

	if hasattr(customer, "custom_district"):
		customer.custom_district = school_info.get("district")

	if customer.is_new():
		customer.insert(ignore_permissions=True)
	else:
		customer.save(ignore_permissions=True)

	return customer.name


def create_or_update_address(customer_name, school_info):
	address_name = frappe.db.exists("Address", {"address_title": customer_name})
	
	if address_name:
		address = frappe.get_doc("Address", address_name)
	else:
		address = frappe.new_doc("Address")
		address.address_title = customer_name
		address.address_type = "Billing"
		address.append("links", {
			"link_doctype": "Customer",
			"link_name": customer_name
		})

	address.address_line1 = school_info.get("school_address")
	address.city = school_info.get("city")
	address.state = school_info.get("state")
	address.pincode = school_info.get("pincode")
	address.country = "India"

	if hasattr(address, "custom_taluka"):
		address.custom_taluka = school_info.get("taluka")
	if hasattr(address, "custom_district"):
		address.custom_district = school_info.get("district")

	if address.is_new():
		address.insert(ignore_permissions=True)
	else:
		address.save(ignore_permissions=True)


def create_or_update_principal(principal, customer_name):
	"""
	Keeps history: appends new email/phone rows instead of replacing.
	Marks new ones as primary, old ones as non-primary.
	"""
	if not principal.get("name"):
		return

	# Step 1: Find existing Principal contact for this customer
	existing = frappe.db.sql("""
		SELECT c.name 
		FROM `tabContact` c
		JOIN `tabDynamic Link` l ON l.parent = c.name
		WHERE c.designation = 'Principal'
		AND l.link_doctype = 'Customer'
		AND l.link_name = %s
		LIMIT 1
	""", (customer_name,), as_dict=True)
	
	contact_name = existing[0].name if existing else None

	if contact_name:
		contact = frappe.get_doc("Contact", contact_name)
	else:
		contact = frappe.new_doc("Contact")

	contact.first_name = principal.get("name")
	contact.designation = "Principal"
	contact.company_name = customer_name
	contact.is_primary_contact = 1

	# Step 2: Handle Email — add NEW row, mark old as non-primary
	email = principal.get("email")
	if email:
		email_exists = any(row.email_id == email for row in contact.email_ids)
		if not email_exists:
			for row in contact.email_ids:
				row.is_primary = 0
			contact.append("email_ids", {
				"email_id": email,
				"is_primary": 1
			})

	# Step 3: Handle Mobile — add NEW row, mark old as non-primary
	mobile = principal.get("mobile")
	if mobile:
		phone_exists = any(row.phone == mobile for row in contact.phone_nos)
		if not phone_exists:
			for row in contact.phone_nos:
				row.is_primary_mobile_no = 0
			contact.append("phone_nos", {
				"phone": mobile,
				"is_primary_mobile_no": 1
			})

	# Step 4: Ensure customer link
	has_link = any(
		link.link_doctype == "Customer" and link.link_name == customer_name
		for link in contact.get("links", [])
	)
	if not has_link:
		contact.append("links", {
			"link_doctype": "Customer",
			"link_name": customer_name
		})

	# Step 5: Save contact
	if contact.is_new():
		contact.insert(ignore_permissions=True)
	else:
		contact.save(ignore_permissions=True)

	# Step 6: Set as customer's primary contact using doc method instead of db.set_value
	customer = frappe.get_doc("Customer", customer_name)
	customer.customer_primary_contact = contact.name
	customer.save(ignore_permissions=True)

	return contact.name


# def create_or_update_teachers(coordinators, customer_name):
# 	customer = frappe.get_doc("Customer", customer_name)

# 	subject_map = {
# 		"iso": "Science Olympiad (ISO)",
# 		"imo": "Maths Olympiad (IMO)",
# 		"eio": "English Olympiad (EIO)",
# 		"gkio": "General Knowledge Olympiad (GKIO)",
# 		"ico": "Computer Olympiad (ICO)",
# 		"ido": "Drawing Olympiad (IDO)",
# 		"neso": "Essay Olympiad (NESO)",
# 		"nsso": "Social Studies Olympiad (NSSO)",
# 		"nho": "Hindi Olympiad (NHO)",
# 		"nlro": "Logical Reasoning Olympiad (NLRO)",
# 		"cio": "Commerce Olympiad (CIO)"
# 	}

# 	ensure_subject_exists("Principal")
# 	for subject_name in subject_map.values():
# 		ensure_subject_exists(subject_name)

# 	# Clean existing child table rows in database for this customer
# 	frappe.db.delete("Teachers Details", {"parent": customer.name})
# 	customer.set("custom_school_teacher_details", [])

# 	processed_teacher_names = set()

# 	for role_key, coordinator in coordinators.items():
# 		if not coordinator.get("name"):
# 			continue

# 		role_text = coordinator.get("role", "").strip()
# 		subject = None

# 		if "principal" in role_text.lower() or "principal" in role_key.lower():
# 			subject = "Principal"
# 		elif "overall" in role_text.lower() or "overall" in role_key.lower():
# 			subject = "Overall Coordinator"
# 		else:
# 			for code, sub_name in subject_map.items():
# 				if f"({code.upper()})" in role_text:
# 					subject = sub_name
# 					break
# 			if not subject and role_text.endswith(" In-charge"):
# 				subject = role_text[:-10].strip()
# 			if not subject:
# 				subject = subject_map.get(role_key)

# 		if not subject:
# 			subject = role_text or "Other"

# 		ensure_subject_exists(subject)

# 		teacher_email = (coordinator.get("email") or "").strip().lower()
# 		teacher_name = None

# 		# If Email ID is same then it should update the current record
# 		# if teacher_email:
# 		# 	teacher_name = frappe.db.get_value("Teacher", {"email_id": teacher_email})

# 		if teacher_email:
# 			teacher_name = frappe.db.get_value("Teacher", {
# 				"email_id": teacher_email,
# 				"customer_reference": customer.name
# 			})

# 		# Fallback: check by name1 and customer_reference if not found by email
# 		if not teacher_name and coordinator.get("name"):
# 			teacher_name = frappe.db.get_value("Teacher", {
# 				"name1": coordinator.get("name"),
# 				"customer_reference": customer.name
# 			})

# 		if teacher_name:
# 			teacher = frappe.get_doc("Teacher", teacher_name)
# 		else:
# 			# If different / not found, create new one
# 			teacher = frappe.new_doc("Teacher")

# 		teacher.name1 = coordinator.get("name")
# 		teacher.phone_number = coordinator.get("mobile")
# 		teacher.email_id = coordinator.get("email")
# 		teacher.date_of_birth = coordinator.get("dob") or getattr(teacher, "date_of_birth", None) or "2000-01-01"
# 		teacher.subject = subject
# 		teacher.status = "Active"
# 		teacher.experience = "Experienced"
# 		teacher.customer_reference = customer.name
# 		teacher.school_name = customer.name

# 		if teacher.is_new():
# 			teacher.insert(ignore_permissions=True)
# 		else:
# 			teacher.save(ignore_permissions=True)
		
# 		new_docname = (teacher.name1 or "").strip()
# 		if new_docname and teacher.name != new_docname:
# 			if frappe.db.exists("Teacher", new_docname):
# 				new_docname = f"{new_docname}-{teacher.name[-4:]}"
# 			if teacher.name != new_docname:
# 				frappe.rename_doc("Teacher", teacher.name, new_docname, force=True, ignore_permissions=True)
# 			teacher = frappe.get_doc("Teacher", new_docname)


# 		if teacher.name in processed_teacher_names:
# 			continue
# 		processed_teacher_names.add(teacher.name)

# 		# Ensure no orphaned Teachers Details record exists with this name before append
# 		# if frappe.db.exists("Teachers Details", teacher.name):
# 		# 	frappe.db.delete("Teachers Details", {"name": teacher.name})

# 		frappe.db.delete("Teachers Details", {"name1": teacher.name})

# 		customer.append("custom_school_teacher_details", {
# 			"name1": teacher.name,
# 			"date_of_birth": teacher.date_of_birth,
# 			"phone_number": teacher.phone_number,
# 			"status": teacher.status,
# 			"email_id": teacher.email_id,
# 			"subject": teacher.subject,
# 			"experience": teacher.experience
# 		})

# 	customer.save(ignore_permissions=True)


def _find_school_teacher(customer, email, name):
	"""The Teacher a sheet or form row refers to, or None to create one.

	1. Same email at this school (customer_reference or school_name).
	2. Same email on a Teacher that has no school yet.
	3. Same name at this school.
	A Teacher with this email at another school is never taken over.
	"""
	if email:
		for field in ("customer_reference", "school_name"):
			found = frappe.db.get_value("Teacher", {"email_id": email, field: customer})
			if found:
				return found
		for row in frappe.get_all("Teacher", {"email_id": email}, ["name", "customer_reference", "school_name"]):
			if not row.customer_reference and not row.school_name:
				return row.name
	if name:
		for field in ("customer_reference", "school_name"):
			found = frappe.db.get_value("Teacher", {"name1": name, field: customer})
			if found:
				return found
	return None


def _same_teacher_name(a, b):
	"""True when two Teacher names differ only in case or spacing."""
	return " ".join((a or "").split()).casefold() == " ".join((b or "").split()).casefold()


def _email_owner_elsewhere(email, teacher_name):
	"""Another Teacher (name, school) already using this email, or None."""
	if not email:
		return None
	return frappe.db.get_value(
		"Teacher",
		{"email_id": email, "name": ["!=", teacher_name or ""]},
		["name", "school_name"],
		as_dict=True,
	)


def create_or_update_teachers(coordinators, customer_name, skipped=None):
	"""Create or update the school's teachers and rebuild its Teachers Details table.

	An unchanged teacher is not saved again. With `skipped` (a list), a teacher that cannot be saved,
	for example because another school's teacher has the email, is left out with a note in the list
	instead of stopping the whole import.
	"""
	from ito_customization.ito_customization.bulk_registration_import import is_server_error

	customer = frappe.get_doc("Customer", customer_name)

	subject_by_code = get_subjects_by_code()

	if skipped is None:
		# The portal path creates missing subjects. The bulk import (skipped given) never creates
		# masters: a School Subject needs an abbreviation, and creating one by name only fails.
		ensure_subject_exists("Principal")

	# Old rows are removed when customer.save() runs
	customer.set("custom_school_teacher_details", [])

	processed_teacher_names = set()

	for role_key, coordinator in coordinators.items():
		if not coordinator.get("name"):
			continue

		role_text = coordinator.get("role", "").strip()
		subject = None

		if "principal" in role_text.lower() or "principal" in role_key.lower():
			subject = "Principal"
		elif "overall" in role_text.lower() or "overall" in role_key.lower():
			subject = "Overall Coordinator"
		else:
			if role_text.endswith(" In-charge"):
				role_text = role_text[:-10].strip()
				subject = canonical_subject(role_text, subject_by_code)
			else:
				subject = subject_by_code.get(_code_in_brackets(role_text)) or subject_by_code.get(role_key.upper())

		if not subject:
			subject = role_text or "Other"

		if skipped is None:
			ensure_subject_exists(subject)
		elif not frappe.db.exists("School Subject", subject):
			skipped.append(
				f"{coordinator.get('name')} ({subject}): there is no School Subject {subject}, not saved"
			)
			continue

		teacher_email = (coordinator.get("email") or "").strip().lower()
		person = (coordinator.get("name") or "").strip()
		teacher_name = _find_school_teacher(customer.name, teacher_email, person)
		if teacher_name in processed_teacher_names and person and frappe.db.get_value("Teacher", teacher_name, "name1") != person:
			# One email given for two different people: never overwrite the teacher saved for the first role.
			teacher_name = None
		teacher = frappe.get_doc("Teacher", teacher_name) if teacher_name else frappe.new_doc("Teacher")

		values = {
			"name1": person,
			"phone_number": coordinator.get("mobile") or teacher.get("phone_number"),
			"email_id": teacher_email or teacher.get("email_id"),
			"date_of_birth": coordinator.get("dob") or teacher.get("date_of_birth") or "2000-01-01",
			"subject": subject,
			"status": "Active",
			"experience": "Experienced",
			"customer_reference": customer.name,
			"school_name": customer.name,
		}
		changed = teacher.is_new() or any(
			str(teacher.get(field) or "") != str(value or "") for field, value in values.items()
		)

		if changed:
			owner = _email_owner_elsewhere(values["email_id"], None if teacher.is_new() else teacher.name)
			if owner and skipped is not None:
				where = f" of {owner.school_name}" if owner.school_name and owner.school_name != customer.name else ""
				skipped.append(
					f"{person} ({subject}): email {values['email_id']} is already used by teacher {owner.name}{where}, not saved"
				)
				if teacher.is_new():
					continue
				changed = False  # keep the stored teacher as it is and still list it on the school

		if changed:
			teacher.update(values)
			try:
				frappe.db.savepoint("teacher_row")
				if teacher.is_new():
					teacher.insert(ignore_permissions=True)
				else:
					teacher.save(ignore_permissions=True)

				new_docname = (teacher.name1 or "").strip()
				# Names are compared without case: the database does the same, so "MORE X" and
				# "More X" are one record, and renaming between them would only add a suffix.
				if new_docname and not _same_teacher_name(teacher.name, new_docname):
					if frappe.db.exists("Teacher", new_docname):
						new_docname = f"{new_docname}-{teacher.name[-4:]}"
					if teacher.name != new_docname:
						old_docname = teacher.name
						_rename_doc(
							"Teacher", old_docname, new_docname,
							force=True, ignore_permissions=True
						)
						# The same teacher may already be listed for an earlier role in this run
						for row in customer.get("custom_school_teacher_details"):
							if row.name1 == old_docname:
								row.name1 = new_docname
						if old_docname in processed_teacher_names:
							processed_teacher_names.discard(old_docname)
							processed_teacher_names.add(new_docname)
					teacher = frappe.get_doc("Teacher", new_docname)
				frappe.db.release_savepoint("teacher_row")
			except Exception as e:
				if skipped is None or is_server_error(e):
					raise
				frappe.db.rollback(save_point="teacher_row")
				frappe.local.message_log = []
				skipped.append(f"{person} ({subject}): {strip_html(str(e))}, not saved")
				if not teacher_name:
					continue
				teacher = frappe.get_doc("Teacher", teacher_name)

		if teacher.name in processed_teacher_names:
			continue
		processed_teacher_names.add(teacher.name)

		# name1 on Teachers Details is Unique, so clear any row already linking to this teacher
		frappe.db.delete("Teachers Details", {"name1": teacher.name})

		customer.append("custom_school_teacher_details", {
			"name1": teacher.name,
			"date_of_birth": teacher.date_of_birth,
			"phone_number": teacher.phone_number,
			"status": teacher.status,
			"email_id": teacher.email_id,
			"subject": teacher.subject,
			"experience": teacher.experience
		})

	customer.save(ignore_permissions=True)


@frappe.whitelist()
def get_customer_from_session_user():
	if frappe.session.user == "Guest":
		return {}

	customer_name = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
	if not customer_name:
		return {}

	customer = frappe.get_doc("Customer", customer_name)

	# Address
	address = {}
	address_names = frappe.get_all("Dynamic Link",
		filters={"link_doctype": "Customer", "link_name": customer.name, "parenttype": "Address"},
		pluck="parent")

	if address_names:
		addr = frappe.get_doc("Address", address_names[0])
		address = {
			"address_line1": addr.address_line1,
			"address_line2": addr.address_line2,
			"city": addr.city,
			"county": getattr(addr, "county", ""),
			"state": addr.state,
			"custom_taluka": addr.custom_taluka,
			"custom_district": addr.custom_district,
			"country": addr.country,
			"pincode": addr.pincode,
			
		}

	# Contact
	contact_name = ""
	contact_email = ""
	contact_mobile = ""

	contact_doc = None
	if customer.customer_primary_contact and frappe.db.exists("Contact", customer.customer_primary_contact):
		contact_doc = frappe.get_doc("Contact", customer.customer_primary_contact)
	else:
		contact_names = frappe.get_all(
			"Dynamic Link",
			filters={"link_doctype": "Customer", "link_name": customer.name, "parenttype": "Contact"},
			pluck="parent"
		)
		if contact_names:
			contact_doc = frappe.get_doc("Contact", contact_names[0])

	if contact_doc:
		contact_name = contact_doc.get_full_name() if hasattr(contact_doc, "get_full_name") else getattr(contact_doc, "first_name", "")

		if getattr(contact_doc, "email_ids", None):
			primary_email = next((row.email_id for row in contact_doc.email_ids if getattr(row, "is_primary", False)), None)
			if not primary_email and len(contact_doc.email_ids) > 0:
				primary_email = contact_doc.email_ids[0].email_id
			contact_email = primary_email or ""

		if not contact_email:
			contact_email = getattr(contact_doc, "email_id", "") or ""

		if getattr(contact_doc, "phone_nos", None):
			primary_mobile = next((row.phone for row in contact_doc.phone_nos if getattr(row, "is_primary_mobile_no", False)), None)
			if not primary_mobile and len(contact_doc.phone_nos) > 0:
				primary_mobile = contact_doc.phone_nos[0].phone
			contact_mobile = primary_mobile or ""

		if not contact_mobile:
			contact_mobile = getattr(contact_doc, "mobile_no", "") or getattr(contact_doc, "phone", "") or ""

	# Check Customer fields for email fallback
	if not contact_email:
		contact_email = (
			customer.get("email_id")
			or customer.get("custom_school_email")
			or customer.get("custom_email")
			or customer.get("custom_email_id")
			or ""
		)

	# Check User session email fallback
	if not contact_email and frappe.session.user and frappe.session.user != "Guest":
		user_email = frappe.db.get_value("User", frappe.session.user, "email")
		if user_email and "@" in user_email:
			contact_email = user_email
		elif "@" in frappe.session.user:
			contact_email = frappe.session.user

	coordinators_data = {}
	for row in customer.custom_school_teacher_details:
		subject_key = frappe.scrub(row.subject or "")  # canonical snake_case key

		if subject_key == "principal":
			role_text = "👑 Head Master / Principal"
		elif subject_key == "overall_coordinator":
			role_text = "⭐ Overall Co-ordinator"
		else:
			role_text = f"{(row.subject or '').strip()} In-charge"

		coordinators_data[subject_key] = {
			"role": role_text,
			"name": row.name1,
			"mobile": row.phone_number,
			"email": row.email_id,
			"dob": str(row.date_of_birth) if row.date_of_birth else ""
		}

	# Exam Summaries
	exam_summaries_data = []
	is_little_champ = cint(customer.get("custom_is_little_champ") or 0)
	exam_documents = frappe.get_all(
		"Exams Summary",
		filters={"customer": customer.name},
		fields=["name", "is_little_champ", "exam_detail"],
		order_by="creation desc",
	)
	if is_little_champ:
		academic_year = customer.get("custom_current_academic_year") or ""
		if academic_year:
			academic_year = normalize_academic_year(academic_year)
		yearly_exam_dates = frappe.get_all(
			"Yearly Exam Date",
			filters={
				"academic_year": academic_year_filter(academic_year),
				"is_little_champ": 1,
				"docstatus": 1,
			},
			pluck="name",
		) if academic_year else []
		little_champ_subjects = [
			subject for subject in frappe.get_all(
				"Yearly Exam Date CT",
				filters={
					"parent": ["in", yearly_exam_dates],
					"parenttype": "Yearly Exam Date",
				},
				pluck="subject",
			) if subject
		] if yearly_exam_dates else []
		legacy_parents = set()
		if little_champ_subjects and exam_documents:
			legacy_rows = frappe.get_all(
				"Exam Summary CT",
				filters={
					"parent": ["in", [doc.name for doc in exam_documents]],
					"parenttype": "Exams Summary",
					"subject": ["in", little_champ_subjects],
				},
				fields=["parent"],
			)
			legacy_parents = {row.parent for row in legacy_rows}
		exams = [
			doc.name for doc in exam_documents
			if (doc.is_little_champ and doc.exam_detail in yearly_exam_dates)
			or doc.name in legacy_parents
		]
	else:
		exams = [doc.name for doc in exam_documents if not doc.is_little_champ]

	for exam_name in exams:
		es_doc = frappe.get_doc("Exams Summary", exam_name)

		if not es_doc.exam_detail:
			subject_map = {}
			for exam_row in es_doc.exam_summary:
				subject = exam_row.subject
				if subject not in subject_map:
					subject_map[subject] = {
						"exam_summary_name": es_doc.name,
						"yearly_exam_date": "",
						"academic_year": "",
						"subject": subject,
						"is_wof": cint(es_doc.get("is_wof") or 0),
						"target_dates": [],
						"rows": []
					}
				subject_map[subject]["rows"].append({
					"class": getattr(exam_row, "class", ""),
					"teacher_name": getattr(exam_row, "teacher_name", ""),
					"whatsapp_no": getattr(exam_row, "whatsapp_no", ""),
					"no_of_students": getattr(exam_row, "no_of_students", 0),
					"slot_date": str(exam_row.slot_date) if getattr(exam_row, "slot_date", None) else ""
				})
			exam_summaries_data.extend(subject_map.values())
			continue

		yearly_exam = frappe.get_doc("Yearly Exam Date", es_doc.exam_detail)
		subject_map = {}

		for row in yearly_exam.target_dates:
			subject_map[row.subject] = {
				"exam_summary_name": es_doc.name,
				"yearly_exam_date": yearly_exam.name,
				"academic_year": yearly_exam.academic_year,
				"subject": row.subject,
				"is_wof": cint(es_doc.get("is_wof") or 0),
				"for_chitrakala": getattr(row, "for_chitrakala", 0),
				"target_dates": [row.tg_date_1, row.tg_date_2, row.tg_date_3],
				"rows": []
			}

		for exam_row in es_doc.exam_summary:
			subject = exam_row.subject
			if subject not in subject_map:
				continue
			subject_map[subject]["rows"].append({
				"class": getattr(exam_row, "class", ""),
				"teacher_name": getattr(exam_row, "teacher_name", ""),
				"whatsapp_no": getattr(exam_row, "whatsapp_no", ""),
				"no_of_students": getattr(exam_row, "no_of_students", 0),
				"slot_date": str(exam_row.slot_date) if getattr(exam_row, "slot_date", None) else ""
			})

		exam_summaries_data.extend(subject_map.values())

	# If no specific Exams Summary assigned yet, fetch from active Yearly Exam Date
	if not exam_summaries_data:
		ay = customer.get("custom_current_academic_year")
		yed_filters = {"docstatus": 1, "is_little_champ": is_little_champ}
		if ay:
			normalized_ay = ay
			normalized_ay = normalize_academic_year(normalized_ay)
			yed_filters["academic_year"] = academic_year_filter(normalized_ay)

		yearly_exams = frappe.get_all("Yearly Exam Date", filters=yed_filters, fields=["name", "academic_year"], order_by="creation desc", limit=1)
		if not yearly_exams:
			# Fallback to any latest submitted Yearly Exam Date
			yearly_exams = frappe.get_all("Yearly Exam Date", filters={"docstatus": 1}, fields=["name", "academic_year"], order_by="creation desc", limit=1)

		if yearly_exams:
			yearly_exam = frappe.get_doc("Yearly Exam Date", yearly_exams[0].name)
			for row in yearly_exam.target_dates:
				exam_summaries_data.append({
					"exam_summary_name": "",
					"yearly_exam_date": yearly_exam.name,
					"academic_year": yearly_exam.academic_year,
					"subject": row.subject,
					"for_chitrakala": getattr(row, "for_chitrakala", 0),
					"target_dates": [row.tg_date_1, row.tg_date_2, row.tg_date_3],
					"rows": []
				})

	# Teachers
	teachers_data = []
	es_name = frappe.db.get_value("Exams Summary", {"customer": customer.name})
	if es_name:
		es_doc = frappe.get_doc("Exams Summary", es_name)
		for row in es_doc.exam_summary:
			teachers_data.append({
				"subject": row.subject,
				"class": getattr(row, "class", ""),
				"teacher_name": row.teacher_name,
				"whatsapp_no": row.whatsapp_no,
				"no_of_students": row.no_of_students,
				"slot_date": str(row.slot_date) if getattr(row, "slot_date", None) else ""
			})

	# Study Material Order
	books_selection = []
	books_order_submitted = False
	bs_name = frappe.db.get_value("Study Material Order", {"customer": customer.name, "round": ["!=", "Round 2"]})
	if bs_name:
		bs_doc = frappe.get_doc("Study Material Order", bs_name)
		books_order_submitted = bool(bs_doc.is_submitted)
		for row in bs_doc.select_books:
			books_selection.append({
				"subject": row.subject,
				"class_grade": row.class_grade,
				"practice_workbook_110": row.practice_workbook_110,
				"student_guide_220": row.student_guide_220,
				"prev_year_paper_160": row.prev_year_paper_160
			})

	# Competition Entry Matrix: Fetch latest record for customer
	from ito_customization.ito_customization.chitrakala_student_list import get_group_list

	latest_cem_name = frappe.db.get_value(
		"Competition Entry Matrix",
		{"customer": customer.name},
		"name",
		order_by="creation desc"
	)
	competition_entry_matrix_rows = []
	entry_matrix = None
	if latest_cem_name:
		cem_doc = frappe.get_doc("Competition Entry Matrix", latest_cem_name)
		entry_matrix = {
			"group_a": {},
			"group_b": {},
			"group_c": {},
			"group_d": {},
			"group_e": {},
		}
		for row in cem_doc.entry_matrix:
			competition_entry_matrix_rows.append({
				"subject": row.subject,
				"group_a": row.group_a or 0,
				"group_b": row.group_b or 0,
				"group_c": row.group_c or 0,
				"group_d": row.group_d or 0,
				"group_e": row.group_e or 0,
			})
			subj_key = frappe.scrub(row.subject)
			entry_matrix["group_a"][subj_key] = row.group_a or 0
			entry_matrix["group_b"][subj_key] = row.group_b or 0
			entry_matrix["group_c"][subj_key] = row.group_c or 0
			entry_matrix["group_d"][subj_key] = row.group_d or 0
			entry_matrix["group_e"][subj_key] = row.group_e or 0
	else:
		entry_matrix = frappe.cache().get_value(f"wof_entry_matrix_{customer.name}")

	lc_reg_fee = get_registration_fee("Little Champ Registration")
	ito_reg_fee = get_registration_fee("ITO Registration")
	wof_reg_fee = get_registration_fee("WOF Olympiad")
	if not wof_reg_fee or not wof_reg_fee.get("rate_inr"):
		wof_fallback = get_registration_fee("WOF Registration")
		if wof_fallback and wof_fallback.get("rate_inr"):
			wof_reg_fee = wof_fallback
	if customer.get("custom_retention") is not None and flt(customer.get("custom_retention")) > 0:
		wof_reg_fee["custom_retention"] = flt(customer.get("custom_retention"))

	from ito_customization.ito_customization import school_student_list as ssl

	return {
		"customer": customer.as_dict(),
		"address": address,
		"contact_name": contact_name,
		"contact_email": contact_email,
		"contact_mobile": contact_mobile,
		"application_deadline": customer.custom_application_deadline,
		"review_window_deadline": customer.get("custom_review_window_deadline"),
		# Little Champ: the later slot date, or the application deadline when no slot date is set.
		"registration_deadline": ssl.registration_deadline(ssl.get_school_details(customer.name)),
		"school_code": customer.custom_school_code,
		"registration_date_1": customer.custom_last_date_of_reg,
		"registration_date_2": customer.custom_last_date_of_reg_2,
		"coordinators": coordinators_data,
		"exam_summaries": exam_summaries_data,
		"entry_matrix": entry_matrix,
		"competition_entry_matrix_rows": competition_entry_matrix_rows,
		"latest_competition_entry_matrix": latest_cem_name,
		"chitrakala_groups": get_group_list(),
		"session_user": frappe.session.user,
		"teachers": teachers_data,
		"books_selection": books_selection,
		"books_order_submitted": books_order_submitted,
		"delivery_charge_rate": get_delivery_charge_rate(customer.name, "Olympiad Books"),
		"custom_is_little_champ": customer.get("custom_is_little_champ") or 0,
		"custom_registration_date": customer.get("custom_registration_date"),
		"registration_fee": lc_reg_fee if customer.get("custom_is_little_champ") else ito_reg_fee,
		"little_champ_registration_fee": lc_reg_fee,
		"ito_registration_fee": ito_reg_fee,
		"wof_registration_fee": wof_reg_fee,
	}


# ==============================================================================
# SECTION 3: LITTLE CHAMP REGISTRATION FORM APIS
# ==============================================================================

def _get_little_champ_exam_summary(customer_name):
	academic_year = (
		frappe.db.get_value("Customer", customer_name, "custom_current_academic_year")
		or DEFAULT_ACADEMIC_YEAR
	)
	academic_year = normalize_academic_year(academic_year)
	exam_dates = frappe.get_all(
		"Yearly Exam Date",
		filters={
			"academic_year": academic_year_filter(academic_year),
			"is_little_champ": 1,
			"docstatus": 1,
		},
		fields=["name"],
		order_by="creation desc",
		limit_page_length=1,
	)
	if not exam_dates:
		frappe.throw(f"No submitted Little Champ exam schedule found for {academic_year}.")

	exam_detail = exam_dates[0].name
	summary_names = frappe.get_all(
		"Exams Summary",
		filters={
			"customer": customer_name,
			"exam_detail": exam_detail,
			"is_little_champ": 1,
		},
		fields=["name"],
		order_by="creation desc",
		limit_page_length=1,
	)
	if summary_names:
		return frappe.get_doc("Exams Summary", summary_names[0].name)

	summary = frappe.new_doc("Exams Summary")
	summary.customer = customer_name
	summary.exam_detail = exam_detail
	summary.is_little_champ = 1
	return summary


@frappe.whitelist()
def save_little_champ_registration(registration_data):
	original_ignore_permissions = frappe.flags.ignore_permissions
	frappe.db.savepoint("little_champ_registration_submit")
	try:
		# This portal route uses Guest API access. Its Customer/contact/address
		# persistence is scoped to the submitted Little Champ registration, so
		# bypass permissions only while persisting the records.
		frappe.flags.ignore_permissions = True
		data = json.loads(registration_data) if isinstance(registration_data, str) else registration_data

		# Create/update customer - saves to DB session
		customer = create_or_update_customer(data.get("school_info", {}))
		
		# Update customer with Little Champ specific fields
		customer_doc = frappe.get_doc("Customer", customer)
		customer_doc.custom_is_little_champ = 1
		
		# FIX: Handle both 'school_code' and 'ito_school_code' from frontend
		school_code = data.get("school_info", {}).get("school_code") or data.get("school_info", {}).get("ito_school_code")
		if school_code:
			customer_doc.custom_school_code = school_code
			
		customer_doc.custom_taluka = data.get("school_info", {}).get("taluka")
		customer_doc.custom_district = data.get("school_info", {}).get("district")
		customer_doc.save(ignore_permissions=True)

		# Update contact if exists
		if customer_doc.customer_primary_contact:
			contact = frappe.get_doc("Contact", customer_doc.customer_primary_contact)
			school_info = data.get("school_info", {})
			contact.mobile_no = school_info.get("phone_no")
			contact.custom_whatsapp_no = school_info.get("whatsapp_no")
			contact.save(ignore_permissions=True)

		# Create/update address - saves to DB session
		create_or_update_address(customer_doc.name, data.get("school_info", {}))

		# Process coordinators
		coordinators_data = data.get("coordinators", {})
		for role_key, coord_data in coordinators_data.items():
			role_text = coord_data.get("role", role_key).strip().lower()
			if "principal" in role_text or "head master" in role_text:
				create_or_update_principal(coord_data, customer_doc.name)

		# Create/update teachers - saves to DB session
		create_or_update_little_champ_teachers(coordinators_data, customer_doc.name)

		# Save exams data. Student counts are derived from the school's student list on the server;
		# only teacher, WhatsApp and exam-date values are taken from the request.
		from ito_customization.ito_customization import school_student_list as ssl

		exams_data = ssl.exams_from_little_champ_payload(data.get("exams", {}))
		if exams_data or ssl.get_fee_basis(customer_doc.name)["has_list"]:
			ssl.sync_exam_summary(customer_doc.name, exams_data)

		# Marks the registration as submitted. A new student list clears it, so the school pays the
		# updated fee and submits again.
		frappe.db.set_value("Customer", customer_doc.name, "custom_registration_date", frappe.utils.nowdate())

		payment = data.get("payment") or {}
		if payment.get("mode") in ("dd", "neft", "cash", "upi"):
			from ito_customization.ito_customization.manual_registration_invoice import (
				create_or_update_manual_registration_invoice,
			)

			create_or_update_manual_registration_invoice(
				customer_doc.name, payment, form_name="Little Champ Registration"
			)

		# NO explicit commit - let Frappe handle it
		# NO explicit rollback - let Frappe handle exceptions
		return {"success": True, "customer": customer_doc.name}

	except Exception as e:
		frappe.db.rollback(save_point="little_champ_registration_submit")
		frappe.log_error(frappe.get_traceback(), "Little Champ Registration Error")
		return {"success": False, "message": str(e)}
	finally:
		frappe.flags.ignore_permissions = original_ignore_permissions


def create_or_update_little_champ_teachers(coordinators, customer_name):
	customer = frappe.get_doc("Customer", customer_name)

	# Clean existing child table rows in database for this customer
	frappe.db.delete("Teachers Details", {"parent": customer.name})
	customer.set("custom_school_teacher_details", [])

	processed_teacher_names = set()

	for role, coordinator in coordinators.items():
		if not coordinator.get("name"):
			continue

		role_lower = role.strip().lower()
		if role_lower in ["head master / principal", "principal"]:
			subject = "Principal"
		elif role_lower in ["overall co-ordinator", "overall coordinator"]:
			subject = "Overall Coordinator"
		else:
			subject = role.replace(" In-charge", "").strip()

		teacher_email = (coordinator.get("email") or "").strip().lower()
		teacher_name = None

		# If Email ID is same then it should update the current record
		if teacher_email:
			teacher_name = frappe.db.get_value("Teacher", {"email_id": teacher_email})

		# Fallback: check by name1 and customer_reference if not found by email
		if not teacher_name and coordinator.get("name"):
			teacher_name = frappe.db.get_value("Teacher", {
				"name1": coordinator.get("name"),
				"customer_reference": customer.name
			})

		if teacher_name:
			teacher = frappe.get_doc("Teacher", teacher_name)
		else:
			# If different / not found, create new one
			teacher = frappe.new_doc("Teacher")

		teacher.name1 = coordinator.get("name")
		teacher.phone_number = coordinator.get("mobile")
		teacher.email_id = coordinator.get("email")
		teacher.date_of_birth = coordinator.get("dob") or getattr(teacher, "date_of_birth", None) or "2000-01-01"
		teacher.subject = subject
		teacher.status = "Active"
		teacher.experience = "Experienced"
		teacher.customer_reference = customer.name
		teacher.school_name = customer.name

		if teacher.is_new():
			teacher.insert(ignore_permissions=True)
		else:
			teacher.save(ignore_permissions=True)
	
		if teacher.name in processed_teacher_names:
			continue
		processed_teacher_names.add(teacher.name)

		if frappe.db.exists("Teachers Details", teacher.name):
			frappe.db.delete("Teachers Details", {"name": teacher.name})

		customer.append("custom_school_teacher_details", {
			"name1": teacher.name,
			"date_of_birth": teacher.date_of_birth,
			"phone_number": teacher.phone_number,
			"status": teacher.status,
			"email_id": teacher.email_id,
			"subject": teacher.subject,
			"experience": teacher.experience
		})

	customer.save(ignore_permissions=True)


@frappe.whitelist()
def save_little_champ_step():
	data = frappe.request.get_json() or {}
	step = cint(data.get("step"))

	try:
		original_flag = frappe.flags.ignore_permissions
		frappe.flags.ignore_permissions = True

		try:
			if step == 1:
				school_info = data.get("school_info", {})
				
				# FIX: Handle both 'school_code' and 'ito_school_code' from frontend
				if not school_info.get("school_code") and school_info.get("ito_school_code"):
					school_info["school_code"] = school_info.get("ito_school_code")
				
				customer = create_or_update_customer(school_info)
				customer_doc = frappe.get_doc("Customer", customer)
				customer_doc.custom_is_little_champ = 1
				customer_doc.custom_school_code = school_info.get("school_code")
				customer_doc.custom_taluka = school_info.get("taluka")
				customer_doc.custom_district = school_info.get("district")
				customer_doc.save(ignore_permissions=True)

				if customer_doc.customer_primary_contact:
					contact = frappe.get_doc("Contact", customer_doc.customer_primary_contact)
					contact.mobile_no = school_info.get("phone_no")
					contact.custom_whatsapp_no = school_info.get("whatsapp_no")
					contact.save(ignore_permissions=True)

				create_or_update_address(customer_doc.name, school_info)
				frappe.cache().set_value(f"little_champ_customer_{frappe.session.user}", customer_doc.name)

				# NO explicit commit - let Frappe handle it
				return {"success": True, "step": 1, "customer": customer_doc.name}

			elif step == 2:
				customer = frappe.cache().get_value(f"little_champ_customer_{frappe.session.user}")
				if not customer:
					customer = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
				if not customer:
					frappe.throw("Please save School Information first.")

				coordinators_data = data.get("coordinators", {})
				for role_key, coord_data in coordinators_data.items():
					role_text = coord_data.get("role", role_key).strip().lower()
					if "principal" in role_text or "head master" in role_text:
						create_or_update_principal(coord_data, customer)

				create_or_update_little_champ_teachers(coordinators_data, customer)

				# NO explicit commit - let Frappe handle it
				return {"success": True, "step": 2}

			elif step == 3:
				customer = frappe.cache().get_value(f"little_champ_customer_{frappe.session.user}")
				if not customer:
					customer = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
				if not customer:
					frappe.throw("Please save School Information first.")

				# Counts come from the saved student list; the request only supplies teacher details.
				from ito_customization.ito_customization import school_student_list as ssl

				exams_data = ssl.exams_from_little_champ_payload(data.get("exams", {}))
				if exams_data or ssl.get_fee_basis(customer)["has_list"]:
					ssl.sync_exam_summary(customer, exams_data)

				# NO explicit commit - let Frappe handle it
				return {"success": True, "step": 3}

			else:
				frappe.throw(f"Invalid step {step}")

		finally:
			frappe.flags.ignore_permissions = original_flag

	except Exception as e:
		# NO explicit rollback - let Frappe handle exceptions
		frappe.log_error(frappe.get_traceback(), "Little Champ Step Save Error")
		return {"success": False, "message": str(e)}


# ==============================================================================
# SECTION 4: WOF REGISTRATION & ENTRY MATRIX FORM APIS
# ==============================================================================

@frappe.whitelist()
def save_wof_registration(registration_data):
	original_ignore_permissions = frappe.flags.ignore_permissions
	try:
		frappe.flags.ignore_permissions = True
		data = json.loads(registration_data) if isinstance(registration_data, str) else registration_data

		school_info = data.get("school_info", {})
		gstin = school_info.get("gst_no", "").strip().upper()
		if gstin and len(gstin) != 15:
			gstin = ""
		school_info["gst_no"] = gstin

		if not school_info.get("school_code") and school_info.get("ito_school_code"):
			school_info["school_code"] = school_info.get("ito_school_code")

		customer = create_or_update_customer(school_info)
		customer_doc = frappe.get_doc("Customer", customer)
		if hasattr(customer_doc, "custom_is_wof"):
			customer_doc.custom_is_wof = 1
		if hasattr(customer_doc, "custom_registration_date"):
			customer_doc.custom_registration_date = frappe.utils.nowdate()
		customer_doc.save(ignore_permissions=True)

		create_or_update_address(customer, school_info)

		coordinators_data = data.get("coordinators", {})
		principal = coordinators_data.get("principal") or coordinators_data.get("head_master_principal")
		if principal:
			create_or_update_principal(principal, customer)

		create_or_update_teachers(coordinators_data, customer)

		entry_matrix = data.get("entry_matrix")
		# An additional lot's matrix holds only its new students (what the lot pays for). The school's
		# own Entry Matrix and Exams Summary keep counting every student, so they are rebuilt from
		# the whole Chitrakala list, which already includes the lot's students.
		school_matrix = entry_matrix
		if data.get("new_lot_id"):
			from ito_customization.ito_customization import chitrakala_student_list, school_student_list

			school = frappe._dict(name=customer)
			school.academic_year = school_student_list.resolve_academic_year(
				frappe.db.get_value("Customer", customer, "custom_current_academic_year")
			)
			school_matrix = chitrakala_student_list.school_entry_matrix(school)
		if school_matrix:
			save_competition_entry_matrix_record(customer, school_matrix, is_submitted=True)
			sync_wof_entry_matrix_to_exams_summary(customer, school_matrix)

		payment = dict(data.get("payment") or {})
		from ito_customization.ito_customization import wof_registration_payment as wof
		payment["total_students"] = wof._count_matrix_students(entry_matrix)
		mode = payment.get("mode")
		invoice_name = None
		if mode in ("dd", "neft", "cash", "upi"):
			from ito_customization.ito_customization.manual_registration_invoice import (
				create_or_update_manual_registration_invoice,
			)

			invoice_name = create_or_update_manual_registration_invoice(
				customer, payment, form_name="WOF Registration"
			)
			customer_doc.add_comment(
				"Info",
				f"WOF Registration fee reported as paid via {mode}: {frappe.as_json(payment.get('payment_details', {}))}. Draft Sales Invoice: {invoice_name}",
			)

		return {"success": True, "customer": customer, "sales_invoice": invoice_name}

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "WOF Registration Error")
		return {"success": False, "message": str(e)}
	finally:
		frappe.flags.ignore_permissions = original_ignore_permissions


# MATRIX-KEY-FIX start (remove this function and the two marked calls to undo)
def _add_form_comp_keys(subject_lookup, subjects):
	"""Also map each subject by the key the portal form builds for it.

	The form (normalizeCompKey) turns every character that is not a-z or 0-9
	into "_", so "Commerce Olympiad (CIO)" becomes "commerce_olympiad__cio_".
	frappe.scrub only changes spaces and hyphens, so without this the server
	cannot find those subjects and the matrix save fails.
	"""
	for s in subjects:
		subject_lookup.setdefault(re.sub(r"[^a-z0-9]", "_", s.lower()), s)
# MATRIX-KEY-FIX end


def save_competition_entry_matrix_record(customer, entry_matrix, is_submitted=False):
	if not customer or not entry_matrix:
		return None

	frappe.cache().set_value(f"wof_entry_matrix_{customer}", entry_matrix)

	# Fetch all school subjects for exact matching
	all_school_subjects = frappe.get_all("School Subject", pluck="name")
	subject_lookup = {frappe.scrub(s): s for s in all_school_subjects}
	for s in all_school_subjects:
		subject_lookup[s.lower()] = s
		subject_lookup[s] = s
	# MATRIX-KEY-FIX start (remove this block to undo)
	_add_form_comp_keys(subject_lookup, all_school_subjects)
	# MATRIX-KEY-FIX end

	alias_map = {
		"colouring": "Colouring Competition",
		"colouring_competition": "Colouring Competition",
		"handwriting": "Handwriting Competition",
		"handwriting_competition": "Handwriting Competition",
		"sketching": "Sketching Competition",
		"sketching_competition": "Sketching Competition",
		"cartoon": "Cartoon Making",
		"cartoon_making": "Cartoon Making",
		"caricature": "Caricature (Cartoon)",
		"caricature_cartoon": "Caricature (Cartoon)",
		"greeting": "Greeting Card Making",
		"greeting_card_making": "Greeting Card Making",
	}

	# Collect all distinct subject keys from entry_matrix
	subjects_keys = []
	for g_data in entry_matrix.values():
		if isinstance(g_data, dict):
			for k in g_data.keys():
				if k not in subjects_keys:
					subjects_keys.append(k)

	resolved_subjects = {}
	for key in subjects_keys:
		target_subject = alias_map.get(key) or subject_lookup.get(key) or subject_lookup.get(key.lower()) or subject_lookup.get(frappe.scrub(key)) or key

		# Ensure School Subject exists in DB
		if target_subject not in all_school_subjects and not frappe.db.exists("School Subject", target_subject):
			try:
				subj_doc = frappe.get_doc({"doctype": "School Subject", "subject_name": target_subject})
				subj_doc.insert(ignore_permissions=True)
				all_school_subjects.append(target_subject)
			except Exception:
				pass

		ga = cint(entry_matrix.get("group_a", {}).get(key, 0))
		gb = cint(entry_matrix.get("group_b", {}).get(key, 0))
		gc = cint(entry_matrix.get("group_c", {}).get(key, 0))
		gd = cint(entry_matrix.get("group_d", {}).get(key, 0))
		ge = cint(entry_matrix.get("group_e", {}).get(key, 0))

		if target_subject not in resolved_subjects:
			resolved_subjects[target_subject] = {
				"subject": target_subject,
				"group_a": ga,
				"group_b": gb,
				"group_c": gc,
				"group_d": gd,
				"group_e": ge,
			}
		else:
			resolved_subjects[target_subject]["group_a"] = max(resolved_subjects[target_subject]["group_a"], ga)
			resolved_subjects[target_subject]["group_b"] = max(resolved_subjects[target_subject]["group_b"], gb)
			resolved_subjects[target_subject]["group_c"] = max(resolved_subjects[target_subject]["group_c"], gc)
			resolved_subjects[target_subject]["group_d"] = max(resolved_subjects[target_subject]["group_d"], gd)
			resolved_subjects[target_subject]["group_e"] = max(resolved_subjects[target_subject]["group_e"], ge)

	# Find existing unsubmitted record for this customer
	existing_cem_name = frappe.db.get_value(
		"Competition Entry Matrix",
		{"customer": customer, "is_submitted": 0},
		"name",
		order_by="creation desc"
	)

	if existing_cem_name:
		cem_doc = frappe.get_doc("Competition Entry Matrix", existing_cem_name)
		cem_doc.set("entry_matrix", [])
	else:
		cem_doc = frappe.new_doc("Competition Entry Matrix")
		cem_doc.customer = customer

	if hasattr(cem_doc, "is_submitted"):
		cem_doc.is_submitted = 1 if is_submitted else 0

	for row_data in resolved_subjects.values():
		cem_doc.append("entry_matrix", row_data)

	if existing_cem_name:
		cem_doc.save(ignore_permissions=True)
	else:
		cem_doc.insert(ignore_permissions=True)

	return cem_doc.name


def sync_wof_entry_matrix_to_exams_summary(customer, entry_matrix):
	if not customer or not entry_matrix:
		return

	es_name = frappe.db.get_value(
		"Exams Summary",
		{"customer": customer, "is_little_champ": 0, "is_wof": 0},
	)
	if not es_name:
		# The school's year first (any spelling), then the newest submitted schedule as before.
		yed_filters = {"docstatus": 1, "is_little_champ": 0}
		academic_year = frappe.db.get_value("Customer", customer, "custom_current_academic_year")
		if academic_year:
			yed_filters["academic_year"] = academic_year_filter(academic_year)
		yed_name = frappe.db.get_value(
			"Yearly Exam Date", yed_filters, "name", order_by="creation desc"
		) or frappe.db.get_value("Yearly Exam Date", {"docstatus": 1}, "name", order_by="creation desc")
		if yed_name:
			es_doc = frappe.new_doc("Exams Summary")
			es_doc.customer = customer
			es_doc.exam_detail = yed_name
			es_doc.is_little_champ = 0
			es_doc.is_wof = 0
			es_doc.insert(ignore_permissions=True)
			es_name = es_doc.name

	if es_name:
		es_doc = frappe.get_doc("Exams Summary", es_name)
		es_doc.is_little_champ = 0
		es_doc.is_wof = 0
		es_doc.exam_summary = []

		group_labels = {
			"group_a": "Group A",
			"group_b": "Group B",
			"group_c": "Group C",
			"group_d": "Group D",
			"group_e": "Group E",
		}
		chitrakala_subject_aliases = {
			"colouring": "Colouring Competition",
			"colouring_competition": "Colouring Competition",
			"handwriting": "Handwriting Competition",
			"handwriting_competition": "Handwriting Competition",
			"sketching": "Sketching Competition",
			"sketching_competition": "Sketching Competition",
			"cartoon": "Cartoon Making",
			"cartoon_making": "Cartoon Making",
			"caricature": "Caricature (Cartoon)",
			"caricature_cartoon": "Caricature (Cartoon)",
			"greeting": "Greeting Card Making",
			"greeting_card_making": "Greeting Card Making",
		}
		school_subjects = frappe.get_all("School Subject", pluck="name")
		subject_lookup = {frappe.scrub(subject): subject for subject in school_subjects}
		# MATRIX-KEY-FIX start (remove this block to undo)
		_add_form_comp_keys(subject_lookup, school_subjects)
		# MATRIX-KEY-FIX end

		for group_key, comp_dict in entry_matrix.items():
			if not isinstance(comp_dict, dict):
				continue
			group_label = group_labels.get(group_key, group_key)
			for comp_key, count in comp_dict.items():
				if count and cint(count) > 0:
					es_doc.append("exam_summary", {
						"subject": chitrakala_subject_aliases.get(
							frappe.scrub(comp_key), subject_lookup.get(frappe.scrub(comp_key), comp_key)
						),
						"class": group_label,
						"no_of_students": cint(count),
						"form_type": "WOF Registration"
					})
		es_doc.save(ignore_permissions=True)


@frappe.whitelist()
def save_wof_step():
	data = frappe.request.get_json() or {}
	step = cint(data.get("step"))

	try:
		original_flag = frappe.flags.ignore_permissions
		frappe.flags.ignore_permissions = True

		try:
			if step == 1:
				school_info = data.get("school_info", {})
				if not school_info.get("school_code") and school_info.get("ito_school_code"):
					school_info["school_code"] = school_info.get("ito_school_code")

				customer = create_or_update_customer(school_info)
				customer_doc = frappe.get_doc("Customer", customer)
				if hasattr(customer_doc, "custom_is_wof"):
					customer_doc.custom_is_wof = 1
				customer_doc.save(ignore_permissions=True)

				create_or_update_address(customer_doc.name, school_info)
				frappe.cache().set_value(f"wof_customer_{frappe.session.user}", customer_doc.name)
				frappe.cache().set_value(f"ito_customer_{frappe.session.user}", customer_doc.name)
				return {"success": True, "step": 1, "customer": customer_doc.name}

			elif step == 2:
				customer = frappe.cache().get_value(f"wof_customer_{frappe.session.user}") or frappe.cache().get_value(f"ito_customer_{frappe.session.user}")
				if not customer:
					customer = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
				if not customer:
					frappe.throw("Please save School Information first.")

				coordinators_data = data.get("coordinators", {})
				principal = coordinators_data.get("principal") or coordinators_data.get("head_master_principal")
				if principal:
					create_or_update_principal(principal, customer)

				create_or_update_teachers(coordinators_data, customer)
				return {"success": True, "step": 2}

			elif step == 3:
				customer = frappe.cache().get_value(f"wof_customer_{frappe.session.user}") or frappe.cache().get_value(f"ito_customer_{frappe.session.user}")
				if not customer:
					customer = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
				if not customer:
					frappe.throw("Please save School Information first.")

				entry_matrix = data.get("entry_matrix")
				if entry_matrix:
					save_competition_entry_matrix_record(customer, entry_matrix)
					sync_wof_entry_matrix_to_exams_summary(customer, entry_matrix)

				return {"success": True, "step": 3}

			elif step == 4 or step == 5:
				customer = frappe.cache().get_value(f"wof_customer_{frappe.session.user}") or frappe.cache().get_value(f"ito_customer_{frappe.session.user}")
				if not customer:
					customer = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
				if not customer:
					frappe.throw("Please save School Information first.")

				payment = data.get("payment", {})
				mode = payment.get("mode")
				if mode in ("dd", "neft", "cash", "upi"):
					from ito_customization.ito_customization.manual_registration_invoice import (
						create_or_update_manual_registration_invoice,
					)

					invoice_name = create_or_update_manual_registration_invoice(
						customer, payment, form_name="WOF Registration"
					)
					frappe.get_doc("Customer", customer).add_comment(
						"Info",
						f"WOF Registration fee reported as paid via {mode}: {frappe.as_json(payment.get('payment_details', {}))}. Draft Sales Invoice: {invoice_name}",
					)
				return {"success": True, "step": step}

			else:
				frappe.throw(f"Invalid step {step}")

		finally:
			frappe.flags.ignore_permissions = original_flag

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "WOF Step Save Error")
		return {"success": False, "message": str(e)}


# ==============================================================================
# SECTION 5: DYNAMIC SUBJECT RESOLUTION & TEMPLATE APIS
# ==============================================================================

def get_subjects_for_year(
	academic_year=None,
	is_little_champ=0,
	customer_name=None,
	for_chitrakala=0,
	for_wof_olympiad=0,
):
	"""
	Fetch subjects from Yearly Exam Date.
	Primary source: If customer has a linked Exams Summary -> exam_detail (Yearly Exam Date).
	Fallback: Query Yearly Exam Date by academic year and is_little_champ flag.
	Filter by for_chitrakala flag: if for_chitrakala=1, returns only subjects marked for Chitrakala;
	if for_chitrakala=0, excludes subjects marked for Chitrakala.
	Use for_wof_olympiad=1 to load the separate WOF Olympiad schedule.
	"""
	yed_name = None

	# 1. Try fetching from linked Exams Summary -> exam_detail for current customer
	if not customer_name and frappe.session and frappe.session.user != "Guest":
		customer_name = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")

	if customer_name:
		summary_filters = {
			"customer": customer_name,
			"is_little_champ": cint(is_little_champ or 0),
		}
		if frappe.db.has_column("Exams Summary", "is_wof"):
			summary_filters["is_wof"] = cint(for_wof_olympiad or 0)
		es_list = frappe.get_all("Exams Summary",
			filters=summary_filters,
			fields=["name", "exam_detail"],
			order_by="creation desc")

		for es in es_list:
			if es.exam_detail and frappe.db.exists("Yearly Exam Date", es.exam_detail):
				yed_name = es.exam_detail
				break

	# 2. Fallback to academic year query if no customer exam_detail found
	if not yed_name:
		if not academic_year:
			return []

		# Normalize academic year format
		academic_year = normalize_academic_year(academic_year)

		# CRITICAL: Convert to integer
		is_little_champ = int(is_little_champ or 0)

		# Check if parent doctype has is_little_champ field
		has_parent_lc_field = frappe.db.has_column("Yearly Exam Date", "is_little_champ")

		# Build filters for parent document
		filters = {
			"academic_year": academic_year_filter(academic_year),
			"docstatus": 1  # ← ONLY fetch SUBMITTED documents
		}
		if has_parent_lc_field:
			filters["is_little_champ"] = is_little_champ

		# Find Yearly Exam Date for this academic year AND type
		yed = frappe.get_all("Yearly Exam Date",
			filters=filters,
			fields=["name", "creation"],
			order_by="creation desc",
			limit=1)

		if yed:
			yed_name = yed[0].name

	if not yed_name:
		frappe.log_error(
			f"No Yearly Exam Date found for customer={customer_name}, academic_year={academic_year} (is_little_champ={is_little_champ})", 
			"Subject Fetch"
		)
		return []

	# Check if child doctype has for_chitrakala field
	has_chitrakala_col = frappe.db.has_column("Yearly Exam Date CT", "for_chitrakala")

	target_fields = ["subject", "school_subject", "idx"]
	if has_chitrakala_col:
		target_fields.append("for_chitrakala")

	# Fetch subjects from this document's child table
	target_dates = frappe.get_all("Yearly Exam Date CT",
		filters={"parent": yed_name},
		fields=target_fields,
		order_by="idx asc")

	# Filter by for_chitrakala flag if column exists
	for_chitrakala = int(for_chitrakala or 0)
	if has_chitrakala_col:
		if for_chitrakala == 1:
			target_dates = [r for r in target_dates if getattr(r, "for_chitrakala", 0) == 1]
		else:
			target_dates = [r for r in target_dates if getattr(r, "for_chitrakala", 0) != 1]

	# Batch fetch 'abbr' from School Subject doctype for all target subjects
	subject_names = list(set(r.subject for r in target_dates if r.subject))
	abbr_map = {}
	if subject_names:
		try:
			subjects_db = frappe.get_all("School Subject",
				filters={"name": ["in", subject_names]},
				fields=["name", "abbr"])
			for s in subjects_db:
				if s.name and s.abbr:
					abbr_map[s.name] = s.abbr.strip()
		except Exception:
			pass

	subjects = []
	for row in target_dates:
		if not row.subject:
			continue

		abbr = abbr_map.get(row.subject) or row.school_subject or derive_short_name(row.subject)
		short_name = (abbr or row.school_subject or derive_short_name(row.subject)).strip()
		safe_code = short_name.lower().replace(" ", "_").replace("-", "_").replace("(", "").replace(")", "")[:20]

		subjects.append({
			"code": safe_code,
			"abbr": short_name.upper(),
			"name": row.subject,
			"shortName": short_name.upper(),
			"title": row.subject,
			"isDefaultFree": "Logical Reasoning" in row.subject or "NLRO" in short_name.upper(),
			"for_chitrakala": getattr(row, "for_chitrakala", 0)
		})

	return subjects


def derive_short_name(subject_name):
	"""
	Fallback: Derive short name from subject name if school_subject is empty.
	"""
	if not subject_name:
		return ""
	
	# Extract text in parentheses
	import re
	match = re.search(r'\(([^)]+)\)', subject_name)
	if match:
		return match.group(1)
	
	# Or take first letters of each word
	words = subject_name.split()
	if len(words) > 1:
		return ''.join(w[0].upper() for w in words if w)
	
	return subject_name[:10].upper()


# ==================== 1. FETCH SUBJECTS API (Regular) ====================

@frappe.whitelist()
def get_bulk_subjects_for_year(
	academic_year=None,
	is_little_champ=0,
	for_chitrakala=0,
	for_wof_olympiad=0,
):
	try:
		customer_name = frappe.db.get_value("Portal User",
			{"user": frappe.session.user}, "parent")

		if not academic_year:
			if customer_name:
				academic_year = frappe.db.get_value("Customer", customer_name,
					"custom_current_academic_year") or DEFAULT_ACADEMIC_YEAR
			else:
				academic_year = DEFAULT_ACADEMIC_YEAR

		subjects = get_subjects_for_year(
			academic_year,
			is_little_champ=is_little_champ,
			customer_name=customer_name,
			for_chitrakala=for_chitrakala,
			for_wof_olympiad=for_wof_olympiad,
		)

		return {
			"success": True,
			"subjects": subjects,
			"academic_year": academic_year
		}

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Get Bulk Subjects Error")
		return {"success": False, "message": str(e), "subjects": []}


# ==================== 2. FETCH SUBJECTS API (Chitrakala) ====================

@frappe.whitelist()
def get_chitrakala_subjects_for_year(academic_year=None):
	try:
		customer_name = frappe.db.get_value("Portal User",
			{"user": frappe.session.user}, "parent")

		if not academic_year:
			if customer_name:
				academic_year = frappe.db.get_value("Customer", customer_name,
					"custom_current_academic_year") or DEFAULT_ACADEMIC_YEAR
			else:
				academic_year = DEFAULT_ACADEMIC_YEAR

		subjects = get_subjects_for_year(
			academic_year,
			is_little_champ=0,
			customer_name=customer_name,
			for_chitrakala=1
		)

		return {
			"success": True,
			"subjects": subjects,
			"academic_year": academic_year
		}

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Get Chitrakala Subjects Error")
		return {"success": False, "message": str(e), "subjects": []}


# ==================== 3. FETCH SUBJECTS API (Little Champ) ====================

@frappe.whitelist()
def get_little_champ_subjects_for_year(academic_year=None):
	try:
		customer_name = frappe.db.get_value("Portal User",
			{"user": frappe.session.user}, "parent")

		if not academic_year:
			if customer_name:
				academic_year = frappe.db.get_value("Customer", customer_name,
					"custom_current_academic_year") or DEFAULT_ACADEMIC_YEAR
			else:
				academic_year = DEFAULT_ACADEMIC_YEAR

		subjects = get_subjects_for_year(academic_year, is_little_champ=1, customer_name=customer_name, for_chitrakala=0)

		return {
			"success": True,
			"subjects": subjects,
			"academic_year": academic_year
		}

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Get Little Champ Subjects Error")
		return {"success": False, "message": str(e), "subjects": []}


# ==================== 3. DOWNLOAD TEMPLATE (Regular) ====================

@frappe.whitelist()
def download_bulk_student_template():
	try:
		data = frappe.request.args or {}
		academic_year = data.get("academic_year", "")
		is_little_champ = int(data.get("is_little_champ", 0))

		if not academic_year:
			customer_name = frappe.db.get_value("Portal User",
				{"user": frappe.session.user}, "parent")
			if customer_name:
				academic_year = frappe.db.get_value("Customer", customer_name,
					"custom_current_academic_year") or DEFAULT_ACADEMIC_YEAR
			else:
				academic_year = DEFAULT_ACADEMIC_YEAR

		subjects = get_subjects_for_year(academic_year, is_little_champ)

		if not subjects:
			return {"success": False, "message": "No subjects configured for this academic year"}

		buffer = io.StringIO()
		writer = csv.writer(buffer)

		headers = ["Sr. No.", "Student Name", "Mobile No."]
		for sub in subjects:
			headers.append(sub["shortName"])

		writer.writerow(headers)

		demo_row = ["001", "Demo Data", "+91 1234567890"]
		for sub in subjects:
			demo_row.append("1")
		writer.writerow(demo_row)

		for i in range(2, 11):
			empty_row = [str(i).zfill(3), "", ""]
			for _ in subjects:
				empty_row.append("0")
			writer.writerow(empty_row)

		csv_content = buffer.getvalue()
		buffer.close()

		filename = f"ITO_BulkStudent_Template_{frappe.utils.today()}.csv"

		frappe.local.response.filename = filename
		frappe.local.response.filecontent = csv_content
		frappe.local.response.type = "download"
		frappe.local.response.content_type = "text/csv; charset=utf-8"

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Bulk Student Template Download Error")
		return {"success": False, "message": str(e)}


# ==================== 4. DOWNLOAD TEMPLATE (Little Champ) ====================

@frappe.whitelist()
def download_little_champ_template():
	try:
		data = frappe.request.args or {}
		academic_year = data.get("academic_year", "")

		if not academic_year:
			customer_name = frappe.db.get_value("Portal User",
				{"user": frappe.session.user}, "parent")
			if customer_name:
				academic_year = frappe.db.get_value("Customer", customer_name,
					"custom_current_academic_year") or DEFAULT_ACADEMIC_YEAR
			else:
				academic_year = DEFAULT_ACADEMIC_YEAR

		subjects = get_subjects_for_year(academic_year, is_little_champ=1)

		if not subjects:
			return {"success": False, "message": "No subjects configured for this academic year"}

		buffer = io.StringIO()
		writer = csv.writer(buffer)

		headers = ["Sr. No.", "Student Name", "Mobile No."]
		for sub in subjects:
			headers.append(sub["shortName"])

		writer.writerow(headers)

		demo_row = ["001", "Demo Data", "+91 1234567890"]
		for sub in subjects:
			demo_row.append("1")
		writer.writerow(demo_row)

		for i in range(2, 11):
			empty_row = [str(i).zfill(3), "", ""]
			for _ in subjects:
				empty_row.append("0")
			writer.writerow(empty_row)

		csv_content = buffer.getvalue()
		buffer.close()

		filename = f"ITO_LittleChamp_Template_{frappe.utils.today()}.csv"

		frappe.local.response.filename = filename
		frappe.local.response.filecontent = csv_content
		frappe.local.response.type = "download"
		frappe.local.response.content_type = "text/csv; charset=utf-8"

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Little Champ Template Download Error")
		return {"success": False, "message": str(e)}


# ==================== 5. UPLOAD TEMPLATE (Regular) ====================

@frappe.whitelist()
def upload_bulk_student_template():
	try:
		data = frappe.request.get_json() or {}
		filedata = data.get('filedata', '')
		filename = data.get('filename', 'template.csv')

		customer_name = frappe.db.get_value("Portal User",
			{"user": frappe.session.user}, "parent")
		if customer_name:
			academic_year = frappe.db.get_value("Customer", customer_name,
				"custom_current_academic_year") or DEFAULT_ACADEMIC_YEAR
		else:
			academic_year = DEFAULT_ACADEMIC_YEAR

		if not filedata:
			return {"success": False, "message": "No file data provided"}

		if ',' in filedata:
			filedata = filedata.split(',')[1]

		try:
			decoded = base64.b64decode(filedata)
			file_content = decoded.decode('utf-8')
		except Exception:
			return {"success": False, "message": "Invalid file format. Please upload a valid CSV file."}

		subjects = get_subjects_for_year(academic_year, is_little_champ=0)
		if not subjects:
			return {"success": False, "message": "No subjects configured for this academic year"}

		buffer = io.StringIO(file_content)
		reader = csv.reader(buffer)
		rows = list(reader)

		if len(rows) < 2:
			return {"success": False, "message": "Invalid CSV format. File is too short."}

		normalized_headers = [str(header or "").strip().lower() for header in rows[0]]

		def get_column_index(*names):
			for name in names:
				normalized_name = name.strip().lower()
				if normalized_name in normalized_headers:
					return normalized_headers.index(normalized_name)
			return None

		roll_index = get_column_index("roll no.", "roll no", "roll_no")
		serial_index = get_column_index("sr. no.", "sr no", "serial", "s.no.", "s.no")
		name_index = get_column_index("student name", "student_name")
		mobile_index = get_column_index("mobile no.", "mobile no", "mobile")

		if name_index is None:
			frappe.throw(_("CSV must contain a Student Name column"))

		subject_cols = []
		for i, h in enumerate(rows[0]):
			norm_h = h.strip().upper()
			for sub in subjects:
				if norm_h == sub["shortName"].upper() or norm_h == sub["name"].upper() or norm_h == sub.get("code", "").upper():
					subject_cols.append({
						"col_index": i,
						"code": sub["code"],
						"shortName": sub["shortName"]
					})
					break

		students = []

		for idx, row in enumerate(rows[1:], start=2):
			if not row or not any(cell.strip() for cell in row):
				continue

			student_name = row[name_index].strip() if len(row) > name_index else ""
			if not student_name or student_name.lower() in ['student name', 'demo data']:
				continue

			serial_number = row[serial_index].strip() if serial_index is not None and len(row) > serial_index else ""
			mobile = row[mobile_index].strip() if mobile_index is not None and len(row) > mobile_index else ""
			roll_no = row[roll_index].strip() if roll_index is not None and len(row) > roll_index else ""

			def parse_subject(val):
				if val is None or val == "":
					return False
				return str(val).strip() == "1"

			subjects_dict = {}
			for sc in subject_cols:
				val = row[sc["col_index"]] if len(row) > sc["col_index"] else "0"
				subjects_dict[sc["code"]] = parse_subject(val)

			checked_count = sum(subjects_dict.values())
			free_slots = checked_count // 4
			paid_count = checked_count - free_slots

			student = {
				"serialNum": serial_number.zfill(3) if serial_number.isdigit() else str(len(students) + 1).zfill(3),
				"student_name": student_name.upper(),
				"mobile": mobile,
				"roll_no": roll_no,
				"subjects": subjects_dict,
				"paidCount": paid_count,
				"freeCount": free_slots,
			}

			students.append(student)

		buffer.close()

		if not students:
			return {"success": False, "message": "No valid student data found in the uploaded file"}

		return {
			"success": True,
			"message": f"Successfully parsed {len(students)} students",
			"students": students,
		}

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Bulk Student Template Upload Error")
		return {"success": False, "message": str(e)}


# ==================== 6. UPLOAD TEMPLATE (Little Champ) ====================

@frappe.whitelist()
def upload_little_champ_template():
	try:
		data = frappe.request.get_json() or {}
		filedata = data.get('filedata', '')
		filename = data.get('filename', 'template.csv')

		customer_name = frappe.db.get_value("Portal User",
			{"user": frappe.session.user}, "parent")
		if customer_name:
			academic_year = frappe.db.get_value("Customer", customer_name,
				"custom_current_academic_year") or DEFAULT_ACADEMIC_YEAR
		else:
			academic_year = DEFAULT_ACADEMIC_YEAR

		if not filedata:
			return {"success": False, "message": "No file data provided"}

		if ',' in filedata:
			filedata = filedata.split(',')[1]

		try:
			decoded = base64.b64decode(filedata)
			file_content = decoded.decode('utf-8')
		except Exception:
			return {"success": False, "message": "Invalid file format. Please upload a valid CSV file."}

		subjects = get_subjects_for_year(academic_year, is_little_champ=1)
		if not subjects:
			return {"success": False, "message": "No subjects configured for this academic year"}

		buffer = io.StringIO(file_content)
		reader = csv.reader(buffer)
		rows = list(reader)

		if len(rows) < 2:
			return {"success": False, "message": "Invalid CSV format. File is too short."}

		normalized_headers = [str(header or "").strip().lower() for header in rows[0]]

		def get_column_index(*names):
			for name in names:
				normalized_name = name.strip().lower()
				if normalized_name in normalized_headers:
					return normalized_headers.index(normalized_name)
			return None

		roll_index = get_column_index("roll no.", "roll no", "roll_no")
		serial_index = get_column_index("sr. no.", "sr no", "serial", "s.no.", "s.no")
		name_index = get_column_index("student name", "student_name")
		mobile_index = get_column_index("mobile no.", "mobile no", "mobile")

		if name_index is None:
			frappe.throw(_("CSV must contain a Student Name column"))

		subject_cols = []
		for i, h in enumerate(rows[0]):
			norm_h = h.strip().upper()
			for sub in subjects:
				if norm_h == sub["shortName"].upper() or norm_h == sub["name"].upper() or norm_h == sub.get("code", "").upper():
					subject_cols.append({
						"col_index": i,
						"code": sub["code"],
						"shortName": sub["shortName"]
					})
					break

		students = []

		for idx, row in enumerate(rows[1:], start=2):
			if not row or not any(cell.strip() for cell in row):
				continue

			student_name = row[name_index].strip() if len(row) > name_index else ""
			if not student_name or student_name.lower() in ['student name', 'demo data']:
				continue

			serial_number = row[serial_index].strip() if serial_index is not None and len(row) > serial_index else ""
			mobile = row[mobile_index].strip() if mobile_index is not None and len(row) > mobile_index else ""
			roll_no = row[roll_index].strip() if roll_index is not None and len(row) > roll_index else ""

			def parse_subject(val):
				if val is None or val == "":
					return False
				return str(val).strip() == "1"

			subjects_dict = {}
			for sc in subject_cols:
				val = row[sc["col_index"]] if len(row) > sc["col_index"] else "0"
				subjects_dict[sc["code"]] = parse_subject(val)

			checked_count = sum(subjects_dict.values())
			free_slots = checked_count // 4
			paid_count = checked_count - free_slots

			student = {
				"serialNum": serial_number.zfill(3) if serial_number.isdigit() else str(len(students) + 1).zfill(3),
				"student_name": student_name.upper(),
				"mobile": mobile,
				"roll_no": roll_no,
				"subjects": subjects_dict,
				"paidCount": paid_count,
				"freeCount": free_slots,
			}

			students.append(student)

		buffer.close()

		if not students:
			return {"success": False, "message": "No valid student data found in the uploaded file"}

		return {
			"success": True,
			"message": f"Successfully parsed {len(students)} students",
			"students": students,
		}

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Little Champ Template Upload Error")
		return {"success": False, "message": str(e)}



# ==================== 7. SAVE BULK STUDENT LIST (Regular) ====================

@frappe.whitelist()
def save_bulk_student_list():
	try:
		data = frappe.request.get_json() or {}
		payload = json.loads(data.get("data", "{}")) if isinstance(data.get("data"), str) else data.get("data", {})

		if not isinstance(payload, dict):
			frappe.throw(_("Invalid student-list payload"))

		school_info = payload.get("school_info")
		students = payload.get("students")

		if not isinstance(school_info, dict):
			frappe.throw(_("School information must be an object"))

		if not isinstance(students, list) or not students:
			frappe.throw(_("At least one student is required"))

		selected_class = school_info.get("selected_class")
		if not isinstance(selected_class, str) or not selected_class.strip():
			frappe.throw(_("Class is required"))
		selected_class = selected_class.strip()

		customer_name = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
		if not customer_name:
			frappe.throw(_("Customer not found"))

		ito_code = frappe.db.get_value("Customer", customer_name, "custom_ito_school_code")
		if not isinstance(ito_code, str) or not ito_code.strip():
			frappe.throw(_("ITO School Code is required before registering students"))
		ito_code = ito_code.strip().upper()

		duplicate_customer = frappe.db.get_value(
			"Customer",
			{
				"custom_ito_school_code": ito_code,
				"name": ["!=", customer_name],
			},
			"name",
		)
		if duplicate_customer:
			frappe.throw(_(f"ITO School Code {ito_code} is already assigned to another school"))

		raw_year = school_info.get("academic_year", "")
		if not raw_year:
			raw_year = frappe.db.get_value("Customer", customer_name, "custom_current_academic_year") or "2026-27"

		academic_year = normalize_academic_year(raw_year)

		if not frappe.db.exists("School Academic Year", academic_year):
			existing = frappe.db.get_value("School Academic Year", {}, "name", order_by="creation desc")
			if existing:
				academic_year = existing

		dynamic_subjects = get_subjects_for_year(academic_year, 0, customer_name=customer_name)

		# Build lookup: normalized abbr/code/name -> real subject dict.
		subject_lookup = {}
		for sub in dynamic_subjects:
			s_abbr = (sub.get("abbr") or sub.get("shortName") or sub.get("code") or "").strip()
			s_code = (sub.get("code") or "").strip()
			s_name = (sub.get("name") or "").strip()

			for key in (s_abbr, s_code, s_name):
				if key:
					subject_lookup[key.strip().lower()] = sub

		original_flag = frappe.flags.ignore_permissions
		frappe.flags.ignore_permissions = True

		try:
			bsl_name = frappe.db.get_value("Bulk Student List", {
				"customer": customer_name,
				"academic_year": academic_year_filter(academic_year),
				"for_student": 1,
			}, "name", order_by="creation desc")

			def is_same_class(c1, c2):
				c1_str = str(c1 or "").strip().lower()
				c2_str = str(c2 or "").strip().lower()
				if not c1_str or not c2_str:
					return False
				if c1_str == c2_str:
					return True
				return c1_str.replace("class", "").strip() == c2_str.replace("class", "").strip()

			if bsl_name:
				bsl = frappe.get_doc("Bulk Student List", bsl_name)
				if selected_class:
					remaining_rows = [
						row for row in (bsl.student_list or [])
						if not is_same_class(row.get("class"), selected_class)
					]
					bsl.set("student_list", remaining_rows)
				else:
					bsl.set("student_list", [])
			else:
				bsl = frappe.new_doc("Bulk Student List")
				bsl.customer = customer_name
				bsl.academic_year = academic_year

			bsl.for_little_champ = 0
			bsl.for_wof_list = 0
			bsl.for_wof_olympiad = 0
			bsl.for_student = 1

			school_name = (
				frappe.db.get_value("Customer", customer_name, "customer_name")
				or school_info.get("school_name")
				or ""
			).strip()

			target_class = str(selected_class).strip()
			clean_class = str(selected_class).lower().replace("class", "").strip()
			if frappe.db.exists("Class", target_class):
				pass
			elif frappe.db.exists("Class", clean_class):
				target_class = clean_class
			else:
				found_c = frappe.db.get_value("Class", {"class": clean_class}, "name")
				if found_c:
					target_class = found_c

			has_registered_students_doctype = frappe.db.exists("DocType", "Registered Students")

			submitted_students = []

			for student in students:
				student_name = (student.get("student_name") or "").strip().upper()
				submitted_roll = (student.get("roll_no") or "").strip()
				submitted_mobile = (student.get("mobile") or "").strip()
				row_id = student.get("row_id")
				if not isinstance(row_id, str) or not row_id.strip():
					frappe.throw(_("Every student row must contain a row ID"))
				row_id = row_id.strip()

				subj_data = student.get("subjects", {})
				if not student_name or not isinstance(subj_data, dict):
					continue

				student_registered_subjects = []
				for sub_key, sub_val in subj_data.items():
					is_checked = bool(sub_val) and str(sub_val).lower() not in ("false", "0", "")
					if not is_checked:
						continue
					matched = subject_lookup.get(str(sub_key).strip().lower())
					if not matched:
						frappe.log_error(
							f"Rejected unknown subject '{sub_key}' for student '{student_name}' "
							f"(customer={customer_name}, academic_year={academic_year})",
							"Bulk Student List - Invalid Subject"
						)
						continue
					subject_name = matched.get("name")
					subject_abbr = matched.get("abbr") or matched.get("shortName") or matched.get("code") or ""
					if not subject_name or not frappe.db.exists("School Subject", subject_name):
						continue

					bsl.append("student_list", {
						"student_name": student_name,
						"school_subject": subject_name,
						"abbr": subject_abbr,
						"check_ptxn": 1,
						"class": selected_class,
						"mobile_number": submitted_mobile,
					})
					student_registered_subjects.append({"name": subject_name, "abbr": subject_abbr})

				if student_registered_subjects:
					submitted_students.append({
						"row_id": row_id,
						"student_name": student_name,
						"roll_no": submitted_roll,
						"mobile": submitted_mobile,
						"subjects": student_registered_subjects,
					})

			saved_roll_numbers: dict = {}
			if has_registered_students_doctype and submitted_students:
				active_records = frappe.get_all(
					"Registered Students",
					filters={
						"school": customer_name,
						"class": target_class,
						"not_registered": 0,
					},
					fields=["name", "student_name", "roll_no", "mobile_number"],
				)
				records_by_roll = {record.roll_no: record for record in active_records if record.roll_no}
				records_by_name = {}
				for record in active_records:
					normalized_name = (record.student_name or "").strip().upper()
					if not normalized_name:
						continue
					records_by_name.setdefault(normalized_name, []).append(record)

				matched_existing_names = set()
				items_to_process = []

				for item in submitted_students:
					sname = item["student_name"]
					sroll = item["roll_no"]
					smobile = item["mobile"]

					record = None
					if sroll:
						record = records_by_roll.get(sroll)
					else:
						name_matches = records_by_name.get(sname, [])
						if len(name_matches) == 1:
							record = name_matches[0]
						elif len(name_matches) > 1:
							frappe.throw(_(f"Multiple active students are named {sname}. A roll number is required."))

					if record:
						matched_existing_names.add(record["name"])
						stored_mobile = (record.get("mobile_number") or "").strip()
						if stored_mobile and smobile and stored_mobile != smobile:
							items_to_process.append({"type": "mobile_changed", "item": item, "old_rec": record})
						else:
							items_to_process.append({"type": "update", "item": item, "rec": record})
					else:
						items_to_process.append({"type": "new", "item": item})

				for proc in items_to_process:
					itype = proc["type"]
					item = proc["item"]
					sname = item["student_name"]
					smobile = item["mobile"]
					ssubjects = item["subjects"]

					if itype == "mobile_changed":
						old_rec = proc["old_rec"]

						replacement = frappe.new_doc("Registered Students")
						replacement.student_name = sname
						replacement.mobile_number = smobile
						replacement.school = customer_name
						replacement.full_name = school_name
						replacement.ito_school_code = ito_code
						replacement.set("class", target_class)
						replacement.set("subjects_registered", [])
						for sub in ssubjects:
							replacement.append("subjects_registered", {
								"subject": sub["name"],
								"abbr": sub["abbr"],
							})
						replacement.insert(ignore_permissions=True)

						old_doc = frappe.get_doc("Registered Students", old_rec["name"])
						old_doc.not_registered = 1
						old_doc.save(ignore_permissions=True)

					elif itype == "update":
						rec = proc["rec"]
						rs_doc = frappe.get_doc("Registered Students", rec["name"])
						rs_doc.not_registered = 0
						rs_doc.student_name = sname
						rs_doc.mobile_number = smobile
						rs_doc.school = customer_name
						rs_doc.full_name = school_name
						rs_doc.ito_school_code = ito_code
						rs_doc.set("class", target_class)
						rs_doc.set("subjects_registered", [])
						for sub in ssubjects:
							rs_doc.append("subjects_registered", {
								"subject": sub["name"],
								"abbr": sub["abbr"],
							})
						rs_doc.save(ignore_permissions=True)
						saved_roll_numbers[item["row_id"]] = rs_doc.roll_no

					else:  # "new"
						rs_doc = frappe.new_doc("Registered Students")
						if item["roll_no"]:
							rs_doc.roll_no = item["roll_no"]
						rs_doc.student_name = sname
						rs_doc.mobile_number = smobile
						rs_doc.school = customer_name
						rs_doc.full_name = school_name
						rs_doc.ito_school_code = ito_code
						rs_doc.set("class", target_class)
						rs_doc.set("subjects_registered", [])
						for sub in ssubjects:
							rs_doc.append("subjects_registered", {
								"subject": sub["name"],
								"abbr": sub["abbr"],
							})
						rs_doc.insert(ignore_permissions=True)
						if rs_doc.roll_no:
							saved_roll_numbers[item["row_id"]] = rs_doc.roll_no

				for r in active_records:
					if r["name"] not in matched_existing_names:
						old_doc = frappe.get_doc("Registered Students", r["name"])
						old_doc.not_registered = 1
						old_doc.save(ignore_permissions=True)

			if bsl.is_new():
				bsl.insert(ignore_permissions=True)
			else:
				bsl.save(ignore_permissions=True)

			if selected_class:
				frappe.cache().set_value(f"bulk_student_draft_{customer_name}_{academic_year}_{selected_class}", payload)
				frappe.cache().set_value(f"bulk_student_draft_{customer_name}_{raw_year}_{selected_class}", payload)
			frappe.cache().delete_value(f"bulk_student_draft_{customer_name}_{academic_year}")
			frappe.cache().delete_value(f"bulk_student_draft_{customer_name}_{raw_year}")

			return {"success": True, "name": bsl.name, "roll_numbers": saved_roll_numbers}

		finally:
			frappe.flags.ignore_permissions = original_flag

	except Exception:
		frappe.log_error(frappe.get_traceback(), "Bulk Student List Save Error")
		raise


def _get_little_champ_registration_subject_counts(customer_name, academic_year):
	exam_dates = frappe.get_all(
		"Yearly Exam Date",
		filters={
			"academic_year": academic_year_filter(academic_year),
			"is_little_champ": 1,
			"docstatus": 1,
		},
		fields=["name"],
	)
	if not exam_dates:
		return {}

	exam_date_names = [row.name for row in exam_dates]
	yearly_subject_codes = {
		row.subject: row.school_subject
		for row in frappe.get_all(
			"Yearly Exam Date CT",
			filters={"parent": ["in", exam_date_names], "parenttype": "Yearly Exam Date"},
			fields=["subject", "school_subject"],
		)
		if row.subject
	}
	if not yearly_subject_codes:
		return {}

	summaries = frappe.get_all(
		"Exams Summary",
		filters={"customer": customer_name, "exam_detail": ["in", exam_date_names]},
		fields=["name"],
		order_by="creation desc",
		limit_page_length=1,
	)
	if summaries:
		summary_names = [summaries[0].name]
	else:
		legacy_summaries = frappe.get_all(
			"Exams Summary",
			filters={"customer": customer_name},
			fields=["name"],
			order_by="creation desc",
		)
		if not legacy_summaries:
			return {}
		candidate_names = [summary.name for summary in legacy_summaries]
		legacy_rows = frappe.get_all(
			"Exam Summary CT",
			filters={
				"parent": ["in", candidate_names],
				"parenttype": "Exams Summary",
				"subject": ["in", list(yearly_subject_codes)],
			},
			fields=["parent"],
		)
		if not legacy_rows:
			return {}
		legacy_parent_names = {row.parent for row in legacy_rows}
		summary_names = [
			name for name in candidate_names if name in legacy_parent_names
		][:1]

	rows = frappe.get_all(
		"Exam Summary CT",
		filters={"parent": summary_names[0], "parenttype": "Exams Summary"},
		fields=["class", "subject", "no_of_students"],
	)
	subject_names = list({row.subject for row in rows if row.subject})
	subject_abbreviations = {}
	if subject_names:
		subject_abbreviations = {
			subject.name: subject.abbr
			for subject in frappe.get_all(
				"School Subject",
				filters={"name": ["in", subject_names]},
				fields=["name", "abbr"],
			)
		}

	counts_by_class = {}
	for row in rows:
		if row.subject not in yearly_subject_codes:
			continue
		class_name = str(row.get("class") or "").strip()
		class_match = re.search(r"\d+", class_name)
		class_key = class_match.group(0) if class_match else class_name.lower()
		if not class_key or not row.subject:
			continue

		abbreviation = (
			subject_abbreviations.get(row.subject)
			or yearly_subject_codes.get(row.subject)
			or derive_short_name(row.subject)
			or row.subject
		).strip()
		subject_code = (
			abbreviation.lower()
			.replace(" ", "_")
			.replace("-", "_")
			.replace("(", "")
			.replace(")", "")[:20]
		)
		student_count = max(cint(row.no_of_students), 0)
		if not subject_code or not student_count:
			continue

		class_counts = counts_by_class.setdefault(class_key, {})
		class_counts[subject_code] = class_counts.get(subject_code, 0) + student_count

	return counts_by_class


def _get_ito_registration_subject_counts(customer_name, academic_year):
	if cint(frappe.db.get_value("Customer", customer_name, "custom_is_wof")):
		return {}

	exam_dates = frappe.get_all(
		"Yearly Exam Date",
		filters={
			"academic_year": academic_year_filter(academic_year),
			"is_little_champ": 0,
			"docstatus": 1,
		},
		pluck="name",
	)
	if not exam_dates:
		return {}

	summaries = frappe.get_all(
		"Exams Summary",
		filters={
			"customer": customer_name,
			"exam_detail": ["in", exam_dates],
			"is_little_champ": 0,
			"is_wof": 0,
		},
		fields=["name", "exam_detail"],
		order_by="creation desc",
		limit_page_length=1,
	)
	if not summaries:
		return {}

	summary = summaries[0]
	yearly_subject_codes = {
		row.subject: row.school_subject
		for row in frappe.get_all(
			"Yearly Exam Date CT",
			filters={"parent": summary.exam_detail},
			fields=["subject", "school_subject"],
		)
		if row.subject
	}
	rows = frappe.get_all(
		"Exam Summary CT",
		filters={"parent": summary.name, "parenttype": "Exams Summary"},
		fields=["class", "subject", "no_of_students"],
	)
	subject_names = list({row.subject for row in rows if row.subject})
	subject_abbreviations = {}
	if subject_names:
		subject_abbreviations = {
			subject.name: subject.abbr
			for subject in frappe.get_all(
				"School Subject",
				filters={"name": ["in", subject_names]},
				fields=["name", "abbr"],
			)
		}

	counts_by_class = {}
	for row in rows:
		class_name = str(row.get("class") or "").strip()
		class_match = re.search(r"\d+", class_name)
		class_key = class_match.group(0) if class_match else class_name.lower()
		if not class_key or not row.subject:
			continue

		abbreviation = (
			subject_abbreviations.get(row.subject)
			or yearly_subject_codes.get(row.subject)
			or derive_short_name(row.subject)
			or row.subject
		).strip()
		subject_code = (
			abbreviation.lower()
			.replace(" ", "_")
			.replace("-", "_")
			.replace("(", "")
			.replace(")", "")[:20]
		)
		student_count = max(cint(row.no_of_students), 0)
		if not subject_code or not student_count:
			continue

		class_counts = counts_by_class.setdefault(class_key, {})
		class_counts[subject_code] = class_counts.get(subject_code, 0) + student_count

	return counts_by_class


def _get_wof_olympiad_registration_subject_counts(customer_name, academic_year=None):
	customer_year = frappe.db.get_value(
		"Customer", customer_name, "custom_current_academic_year"
	)
	academic_year = customer_year or academic_year or DEFAULT_ACADEMIC_YEAR
	academic_year = normalize_academic_year(academic_year)

	exam_dates = frappe.get_all(
		"Yearly Exam Date",
		filters={
			"academic_year": academic_year_filter(academic_year),
			"is_little_champ": 0,
			"docstatus": 1,
		},
		pluck="name",
	)
	if not exam_dates:
		return {}

	summaries = frappe.get_all(
		"Exams Summary",
		filters={
			"customer": customer_name,
			"exam_detail": ["in", exam_dates],
			"is_little_champ": 0,
			"is_wof": 1,
		},
		fields=["name", "exam_detail"],
		order_by="creation desc",
		limit_page_length=1,
	)
	if not summaries and cint(frappe.db.get_value("Customer", customer_name, "custom_is_wof")):
		summaries = frappe.get_all(
			"Exams Summary",
			filters={
				"customer": customer_name,
				"exam_detail": ["in", exam_dates],
				"is_little_champ": 0,
				"is_wof": 0,
			},
			fields=["name", "exam_detail"],
			order_by="creation desc",
			limit_page_length=1,
		)
	if not summaries:
		return {}

	registered_subjects = get_subjects_for_year(
		academic_year,
		is_little_champ=0,
		customer_name=customer_name,
		for_wof_olympiad=1,
	)
	subject_codes = {}
	for subject in registered_subjects:
		code = subject.get("code")
		if not code:
			continue
		for key in (subject.get("name"), subject.get("abbr"), subject.get("shortName")):
			if key:
				subject_codes[str(key).strip().lower()] = code

	if not subject_codes:
		return {}

	rows = frappe.get_all(
		"Exam Summary CT",
		filters={"parent": summaries[0].name, "parenttype": "Exams Summary"},
		fields=["class", "subject", "no_of_students"],
	)
	counts_by_class = {}
	for row in rows:
		subject_code = subject_codes.get(str(row.subject or "").strip().lower())
		class_match = re.search(r"\d+", str(row.get("class") or ""))
		if not subject_code or not class_match:
			continue

		class_number = int(class_match.group(0))
		if not 1 <= class_number <= 12:
			continue
		suffix = "th" if 10 <= class_number % 100 <= 20 else {
			1: "st",
			2: "nd",
			3: "rd",
		}.get(class_number % 10, "th")
		class_key = f"{class_number}{suffix}"
		student_count = max(cint(row.no_of_students), 0)
		if student_count:
			class_counts = counts_by_class.setdefault(class_key, {})
			class_counts[subject_code] = class_counts.get(subject_code, 0) + student_count

	return counts_by_class


@frappe.whitelist()
def get_bulk_student_list(academic_year=None, selected_class=None):
	try:
		customer_name = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
		if not customer_name:
			return {"success": False, "message": "Customer not found", "data": None}

		if not academic_year:
			raw_year = frappe.db.get_value("Customer", customer_name, "custom_current_academic_year") or "2026-27"
			academic_year = normalize_academic_year(raw_year)
		else:
			raw_year = academic_year

		registration_subject_counts = _get_ito_registration_subject_counts(
			customer_name, academic_year
		)

		def is_same_class(c1, c2):
			c1_str = str(c1 or "").strip().lower()
			c2_str = str(c2 or "").strip().lower()
			if not c1_str or not c2_str:
				return False
			if c1_str == c2_str:
				return True
			return c1_str.replace("class", "").strip() == c2_str.replace("class", "").strip()

		# 1. Try cache
		saved_data = None
		if selected_class:
			saved_data = frappe.cache().get_value(f"bulk_student_draft_{customer_name}_{academic_year}_{selected_class}")
			if not saved_data:
				saved_data = frappe.cache().get_value(f"bulk_student_draft_{customer_name}_{raw_year}_{selected_class}")
		else:
			saved_data = frappe.cache().get_value(f"bulk_student_draft_{customer_name}_{academic_year}")
			if not saved_data:
				saved_data = frappe.cache().get_value(f"bulk_student_draft_{customer_name}_{raw_year}")

		if saved_data:
			if isinstance(saved_data, str):
				try:
					saved_data = json.loads(saved_data)
				except Exception:
					pass
			if isinstance(saved_data, dict) and saved_data.get("students"):
				saved_data["registration_subject_counts"] = registration_subject_counts
				return {"success": True, "data": saved_data}

		# 2. Reconstruct from Bulk Student List child table (primary DB source)
		bsl_name = frappe.db.get_value("Bulk Student List", {
			"customer": customer_name,
			"academic_year": academic_year_filter(academic_year),
			"for_student": 1,
		}, "name", order_by="creation desc")

		if not bsl_name:
			bsl_name = frappe.db.get_value("Bulk Student List", {
				"customer": customer_name,
				"for_student": 1,
			}, "name", order_by="creation desc")

		if bsl_name:
			bsl = frappe.get_doc("Bulk Student List", bsl_name)

			def to_safe_code(s):
				return s.lower().replace(" ", "_").replace("-", "_").replace("(", "").replace(")", "")[:20]

			students_map = {}
			for row in bsl.student_list:
				s_name = (row.student_name or "").strip().upper()
				if not s_name:
					continue
				row_class = row.get("class") or ""
				if selected_class and not is_same_class(row_class, selected_class):
					continue
				student_key = f"{row_class}_{s_name}" if not selected_class else s_name
				if student_key not in students_map:
					students_map[student_key] = {
						"serial_num": f"{len(students_map)+1:03d}",
						"student_name": s_name,
						"class": row_class,
						"mobile": row.get("mobile_number") or "",
						"subjects": {},
						"paid_count": 0,
						"free_count": 0,
					}
				if row.abbr:
					safe_key = to_safe_code(row.abbr)
					students_map[student_key]["subjects"][safe_key] = True

			if students_map:
				students_list = list(students_map.values())
				for st in students_list:
					cnt = len([k for k, v in st["subjects"].items() if v])
					free_s = cnt // 4
					st["free_count"] = free_s
					st["paid_count"] = cnt - free_s

				# Enrich with roll_no from Registered Students (class-aware)
				if frappe.db.exists("DocType", "Registered Students"):
					try:
						registered_students = frappe.get_all(
							"Registered Students",
							filters={"school": customer_name, "not_registered": 0},
							fields=["student_name", "roll_no", "class"],
						)
						roll_number_by_student = {}
						for record in registered_students:
							s_name = (record.student_name or "").strip().upper()
							s_class = str(record.get("class") or "").strip()
							if s_name and s_class:
								roll_number_by_student[(s_class, s_name)] = record.roll_no or ""

						for st in students_list:
							s_name = (st.get("student_name") or "").strip().upper()
							s_class = str(st.get("class") or "").strip()
							roll_no = roll_number_by_student.get((s_class, s_name))
							if roll_no:
								st["roll_no"] = roll_no
					except Exception:
						frappe.log_error(frappe.get_traceback(), "Get Bulk Student List - Roll No Enrich Error")

				school_doc = frappe.get_doc("Customer", customer_name)
				return {
					"success": True,
					"data": {
						"school_info": {
							"school_name": school_doc.customer_name or "",
							"ito_school_code": school_doc.custom_ito_school_code or "",
							"selected_class": "",
							"academic_year": bsl.academic_year or academic_year,
						},
						"students": students_list,
						"registration_subject_counts": registration_subject_counts,
					}
				}

		if registration_subject_counts:
			school_doc = frappe.get_doc("Customer", customer_name)
			return {
				"success": True,
				"data": {
					"school_info": {
						"school_name": school_doc.customer_name or "",
						"ito_school_code": school_doc.custom_ito_school_code or "",
						"selected_class": "",
						"academic_year": academic_year,
					},
					"students": [],
					"registration_subject_counts": registration_subject_counts,
				},
			}

		return {"success": True, "data": None}
	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Get Bulk Student List Error")
		return {"success": False, "message": str(e), "data": None}



# ==================== 8. SAVE & GET LITTLE CHAMP BULK ====================


@frappe.whitelist()
def save_little_champ_bulk():
	try:
		data = frappe.request.get_json() or {}
		payload = json.loads(data.get("data", "{}")) if isinstance(data.get("data"), str) else data.get("data", {})

		school_info = payload.get("school_info", {})
		students = payload.get("students", [])

		if not students:
			return {"success": False, "message": "No students provided"}

		customer_name = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
		if not customer_name:
			return {"success": False, "message": "Customer not found"}

		raw_year = school_info.get("academic_year", "")
		if not raw_year:
			raw_year = frappe.db.get_value("Customer", customer_name, "custom_current_academic_year") or "2026-27"

		academic_year = normalize_academic_year(raw_year)

		if not frappe.db.exists("School Academic Year", academic_year):
			existing = frappe.db.get_value("School Academic Year", {}, "name", order_by="creation desc")
			if existing:
				academic_year = existing

		dynamic_subjects = get_subjects_for_year(academic_year, is_little_champ=1, customer_name=customer_name)

		subject_lookup = {}
		for sub in dynamic_subjects:
			s_abbr = (sub.get("abbr") or sub.get("shortName") or sub.get("code") or "").strip()
			s_code = (sub.get("code") or "").strip()
			s_name = (sub.get("name") or "").strip()

			for key in (s_abbr, s_code, s_name):
				if key:
					subject_lookup[key.strip().lower()] = sub

		original_flag = frappe.flags.ignore_permissions
		frappe.flags.ignore_permissions = True

		try:
			bsl_name = frappe.db.get_value("Bulk Student List", {
				"customer": customer_name,
				"academic_year": academic_year_filter(academic_year),
				"for_little_champ": 1,
			}, "name", order_by="creation desc")

			selected_class = str(school_info.get("selected_class") or "").strip()

			def is_same_class(c1, c2):
				c1_str = str(c1 or "").strip().lower()
				c2_str = str(c2 or "").strip().lower()
				if not c1_str or not c2_str:
					return False
				if c1_str == c2_str:
					return True
				return c1_str.replace("class", "").strip() == c2_str.replace("class", "").strip()

			if bsl_name:
				bsl = frappe.get_doc("Bulk Student List", bsl_name)
				# Only remove rows belonging to selected_class, retaining other classes
				if selected_class:
					remaining_rows = [
						row for row in (bsl.little_champ_list or [])
						if not is_same_class(row.get("class"), selected_class)
					]
					bsl.set("little_champ_list", remaining_rows)
				else:
					bsl.set("little_champ_list", [])
			else:
				bsl = frappe.new_doc("Bulk Student List")
				bsl.customer = customer_name
				bsl.academic_year = academic_year

			bsl.for_little_champ = 1
			bsl.for_student = 0
			bsl.for_wof_list = 0
			bsl.for_wof_olympiad = 0
			bsl.is_submitted = 1

			# Pre-fetch school info for Registered Students master mapping
			school_name = (
				frappe.db.get_value("Customer", customer_name, "customer_name")
				or school_info.get("school_name")
				or ""
			).strip()
			ito_code = (
				frappe.db.get_value("Customer", customer_name, "custom_school_code")
				or frappe.db.get_value("Customer", customer_name, "custom_lc_school_code")
				or frappe.db.get_value("Customer", customer_name, "custom_ito_school_code")
				or school_info.get("lc_school_code")
				or school_info.get("ito_school_code")
				or ""
			).strip()

			target_class = str(selected_class).strip()
			clean_class = str(selected_class).lower().replace("class", "").strip()
			if frappe.db.exists("Class", target_class):
				pass
			elif frappe.db.exists("Class", clean_class):
				target_class = clean_class
			else:
				found_c = frappe.db.get_value("Class", {"class": clean_class}, "name")
				if found_c:
					target_class = found_c

			has_registered_students_doctype = frappe.db.exists("DocType", "Registered Students")

			# ── Parse submitted students list ──────────────────────────────────────────
			submitted_students = []

			for student in students:
				student_name = (student.get("student_name") or "").strip().upper()
				submitted_roll = (student.get("roll_no") or "").strip()
				submitted_mobile = (student.get("mobile") or "").strip()
				subj_data = student.get("subjects", {})
				if not student_name or not isinstance(subj_data, dict):
					continue

				student_registered_subjects = []
				for sub_key, sub_val in subj_data.items():
					is_checked = bool(sub_val) and str(sub_val).lower() not in ("false", "0", "")
					if not is_checked:
						continue

					matched = subject_lookup.get(str(sub_key).strip().lower())
					if not matched:
						frappe.log_error(
							f"Rejected unknown subject '{sub_key}' for student '{student_name}' "
							f"(customer={customer_name}, academic_year={academic_year})",
							"Little Champ Bulk - Invalid Subject"
						)
						continue

					subject_name = matched.get("name")
					subject_abbr = matched.get("abbr") or matched.get("shortName") or matched.get("code") or ""

					if not subject_name or not frappe.db.exists("School Subject", subject_name):
						continue

					# Append to BSL little_champ_list child table
					bsl.append("little_champ_list", {
						"student_name": student_name,
						"school_subject": subject_name,
						"abbr": subject_abbr,
						"check_ptxn": 1,
						"class": selected_class,
						"mobile_number": submitted_mobile,
					})
					student_registered_subjects.append({"name": subject_name, "abbr": subject_abbr})

				if student_registered_subjects:
					submitted_students.append({
						"student_name": student_name,
						"roll_no": submitted_roll,
						"mobile": submitted_mobile,
						"subjects": student_registered_subjects,
					})

			# ── Sync Registered Students with mobile-change detection ─────────────────
			saved_roll_numbers: dict = {}  # student_name -> roll_no (returned to frontend)
			if has_registered_students_doctype and submitted_students:
				try:
					# Fetch ALL existing Registered Students for this customer + class
					existing_records = frappe.db.get_all(
						"Registered Students",
						filters={"school": customer_name, "class": target_class},
						fields=["name", "student_name", "roll_no", "not_registered", "mobile_number"],
					)

					# Build lookups: roll_no -> record, student_name (upper) -> record
					existing_by_roll: dict = {}
					existing_by_name: dict = {}
					for r in existing_records:
						rno = (r.get("roll_no") or "").strip()
						sn = (r.get("student_name") or "").strip().upper()
						if rno:
							existing_by_roll[rno] = r
						if sn and sn not in existing_by_name:
							existing_by_name[sn] = r

					# Match submitted students with existing records
					matched_existing_names = set()
					items_to_process = []

					for item in submitted_students:
						sname = item["student_name"]
						sroll = item["roll_no"]
						smobile = item["mobile"]

						rec = None
						if sroll and sroll in existing_by_roll:
							rec = existing_by_roll[sroll]
						elif sname in existing_by_name and existing_by_name[sname]["name"] not in matched_existing_names:
							rec = existing_by_name[sname]

						if rec:
							matched_existing_names.add(rec["name"])
							stored_mobile = (rec.get("mobile_number") or "").strip()
							# Trigger replacement ONLY when BOTH mobiles exist and differ
							if stored_mobile and smobile and stored_mobile != smobile:
								items_to_process.append({"type": "mobile_changed", "item": item, "old_rec": rec})
							else:
								items_to_process.append({"type": "update", "item": item, "rec": rec})
						else:
							items_to_process.append({"type": "new", "item": item})

					# Process each item
					for proc in items_to_process:
						itype = proc["type"]
						item = proc["item"]
						sname = item["student_name"]
						smobile = item["mobile"]
						ssubjects = item["subjects"]

						try:
							if itype == "mobile_changed":
								old_rec = proc["old_rec"]
								old_doc = frappe.get_doc("Registered Students", old_rec["name"])
								old_doc.not_registered = 1
								old_doc.save(ignore_permissions=True)

								rs_doc = frappe.new_doc("Registered Students")
								rs_doc.student_name = sname
								rs_doc.mobile_number = smobile
								rs_doc.school = customer_name
								rs_doc.full_name = school_name
								rs_doc.ito_school_code = ito_code
								rs_doc.set("class", target_class)

							elif itype == "update":
								rec = proc["rec"]
								rs_doc = frappe.get_doc("Registered Students", rec["name"])
								rs_doc.not_registered = 0
								rs_doc.student_name = sname  # Update name if changed
								rs_doc.mobile_number = smobile
								rs_doc.school = customer_name
								rs_doc.full_name = school_name
								rs_doc.ito_school_code = ito_code
								rs_doc.set("class", target_class)

							else:  # "new"
								rs_doc = frappe.new_doc("Registered Students")
								if item["roll_no"]:
									rs_doc.roll_no = item["roll_no"]
								rs_doc.student_name = sname
								rs_doc.mobile_number = smobile
								rs_doc.school = customer_name
								rs_doc.full_name = school_name
								rs_doc.ito_school_code = ito_code
								rs_doc.set("class", target_class)

							# Sync subjects child table
							rs_doc.set("subjects_registered", [])
							for sub in ssubjects:
								rs_doc.append("subjects_registered", {
									"subject": sub["name"],
									"abbr": sub["abbr"],
								})

							if rs_doc.is_new():
								rs_doc.insert(ignore_permissions=True)
							else:
								rs_doc.save(ignore_permissions=True)

							if itype != "mobile_changed" and rs_doc.roll_no:
								saved_roll_numbers[sname] = rs_doc.roll_no

						except Exception:
							frappe.log_error(frappe.get_traceback(), "Registered Students Sync Error (Little Champ)")

					# Retire active records that were not matched by any submitted student
					for r in existing_records:
						if r["name"] not in matched_existing_names and not r.get("not_registered"):
							try:
								old_doc = frappe.get_doc("Registered Students", r["name"])
								old_doc.not_registered = 1
								old_doc.save(ignore_permissions=True)
							except Exception:
								frappe.log_error(frappe.get_traceback(), "Registered Students Retire Error (Little Champ)")

				except Exception:
					frappe.log_error(frappe.get_traceback(), "Registered Students Sync Block Error (Little Champ)")

			if bsl.is_new():
				bsl.insert(ignore_permissions=True)
			else:
				bsl.save(ignore_permissions=True)

			# Cache the payload per class for quick loading
			if selected_class:
				frappe.cache().set_value(f"little_champ_bulk_draft_{customer_name}_{academic_year}_{selected_class}", payload)
				frappe.cache().set_value(f"little_champ_bulk_draft_{customer_name}_{raw_year}_{selected_class}", payload)
			# Remove un-scoped cache so it doesn't mask other saved classes
			frappe.cache().delete_value(f"little_champ_bulk_draft_{customer_name}_{academic_year}")
			frappe.cache().delete_value(f"little_champ_bulk_draft_{customer_name}_{raw_year}")

			return {"success": True, "name": bsl.name, "roll_numbers": saved_roll_numbers}

		finally:
			frappe.flags.ignore_permissions = original_flag

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Little Champ Bulk Save Error")
		return {"success": False, "message": str(e)}


@frappe.whitelist()
def get_little_champ_bulk(academic_year=None, selected_class=None):
	try:
		customer_name = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
		if not customer_name:
			return {"success": False, "message": "Customer not found", "data": None}

		if not academic_year:
			raw_year = frappe.db.get_value("Customer", customer_name, "custom_current_academic_year") or "2026-27"
			academic_year = normalize_academic_year(raw_year)
		else:
			raw_year = academic_year

		registration_subject_counts = _get_little_champ_registration_subject_counts(
			customer_name, academic_year
		)

		def is_same_class(c1, c2):
			c1_str = str(c1 or "").strip().lower()
			c2_str = str(c2 or "").strip().lower()
			if not c1_str or not c2_str:
				return False
			if c1_str == c2_str:
				return True
			return c1_str.replace("class", "").strip() == c2_str.replace("class", "").strip()

		# 1. Try cache
		saved_data = None
		if selected_class:
			saved_data = frappe.cache().get_value(f"little_champ_bulk_draft_{customer_name}_{academic_year}_{selected_class}")
			if not saved_data:
				saved_data = frappe.cache().get_value(f"little_champ_bulk_draft_{customer_name}_{raw_year}_{selected_class}")
		else:
			saved_data = frappe.cache().get_value(f"little_champ_bulk_draft_{customer_name}_{academic_year}")
			if not saved_data:
				saved_data = frappe.cache().get_value(f"little_champ_bulk_draft_{customer_name}_{raw_year}")

		if saved_data:
			if isinstance(saved_data, str):
				try:
					saved_data = json.loads(saved_data)
				except Exception:
					pass
			if isinstance(saved_data, dict) and saved_data.get("students"):
				saved_data["registration_subject_counts"] = registration_subject_counts
				return {"success": True, "data": saved_data}

		# 2. Reconstruct from Bulk Student List child table (primary DB source)
		bsl_name = frappe.db.get_value("Bulk Student List", {
			"customer": customer_name,
			"academic_year": academic_year_filter(academic_year),
			"for_little_champ": 1,
		}, "name", order_by="creation desc")

		if not bsl_name:
			bsl_name = frappe.db.get_value("Bulk Student List", {
				"customer": customer_name,
				"for_little_champ": 1,
			}, "name", order_by="creation desc")

		if bsl_name:
			bsl = frappe.get_doc("Bulk Student List", bsl_name)

			def to_safe_code(s):
				return s.lower().replace(" ", "_").replace("-", "_").replace("(", "").replace(")", "")[:20]

			student_rows = bsl.little_champ_list or bsl.student_list or []
			students_map = {}
			for row in student_rows:
				s_name = (row.student_name or "").strip().upper()
				if not s_name:
					continue
				row_class = row.get("class") or ""
				if selected_class and not is_same_class(row_class, selected_class):
					continue
				student_key = f"{row_class}_{s_name}" if not selected_class else s_name
				if student_key not in students_map:
					students_map[student_key] = {
						"serial_num": f"{len(students_map)+1:03d}",
						"student_name": s_name,
						"class": row_class,
						"mobile": row.get("mobile_number") or "",
						"subjects": {},
						"paid_count": 0,
						"free_count": 0,
					}
				if row.abbr:
					safe_key = to_safe_code(row.abbr)
					students_map[student_key]["subjects"][safe_key] = True

			if students_map:
				students_list = list(students_map.values())
				for st in students_list:
					cnt = len([k for k, v in st["subjects"].items() if v])
					free_s = cnt // 4
					st["free_count"] = free_s
					st["paid_count"] = cnt - free_s

				# Enrich with roll_no from Registered Students
				if frappe.db.exists("DocType", "Registered Students"):
					try:
						rs_records = frappe.db.get_all(
							"Registered Students",
							filters={"school": customer_name, "not_registered": 0},
							fields=["student_name", "roll_no", "class"],
						)
						rs_roll_map = {}
						for r in rs_records:
							sn = (r.get("student_name") or "").strip().upper()
							if sn:
								rs_roll_map[sn] = r.get("roll_no") or ""
						for st in students_list:
							sn = (st.get("student_name") or "").strip().upper()
							if sn in rs_roll_map:
								st["roll_no"] = rs_roll_map[sn]
					except Exception:
						frappe.log_error(frappe.get_traceback(), "Get Little Champ Bulk - Roll No Enrich Error")

				school_doc = frappe.get_doc("Customer", customer_name)
				lc_code = school_doc.custom_school_code or school_doc.custom_lc_school_code or school_doc.custom_ito_school_code or ""
				return {
					"success": True,
					"data": {
						"school_info": {
							"school_name": school_doc.customer_name or "",
							"lc_school_code": lc_code,
							"selected_class": "",
							"academic_year": bsl.academic_year or academic_year,
						},
						"students": students_list,
						"registration_subject_counts": registration_subject_counts,
					}
				}

		if registration_subject_counts:
			school_doc = frappe.get_doc("Customer", customer_name)
			lc_code = (
				school_doc.custom_school_code
				or school_doc.custom_lc_school_code
				or school_doc.custom_ito_school_code
				or ""
			)
			return {
				"success": True,
				"data": {
					"school_info": {
						"school_name": school_doc.customer_name or "",
						"lc_school_code": lc_code,
						"selected_class": "",
						"academic_year": academic_year,
					},
					"students": [],
					"registration_subject_counts": registration_subject_counts,
				},
			}

		return {"success": True, "data": None}
	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Get Little Champ Bulk Error")
		return {"success": False, "message": str(e), "data": None}




# ==============================================================================
# SECTION 6: PARENT CONSENT FORM APIS
# ==============================================================================

@frappe.whitelist()
def save_parent_consent(data):
	try:
		payload = json.loads(data) if isinstance(data, str) else data
		
		student_profile = payload.get("student_profile", {})
		is_little_champ = payload.get("is_little_champ", False)
		selections = payload.get("selections", [])
		payment = payload.get("payment", {})
		token = payload.get("token")
		
		import uuid
		book_order_token = str(uuid.uuid4())

		# 1. Map fields
		# Resolve via the consent token first (same lookup as get_school_by_token) -
		# more reliable than matching on customer_name, which can collide/mismatch
		# on case or whitespace.
		school_name = student_profile.get("school_name")
		customer = None
		if token:
			customer = frappe.db.get_value("Customer", {"custom_consent_token": token}, "name")
		if not customer and school_name:
			customer = frappe.db.get_value("Customer", {"customer_name": school_name})

		# 1a. Recompute the fee server-side - never trust the client's
		# total_amount, which can be stale (e.g. per-subject pricing hadn't
		# finished loading in the browser yet) as well as manipulated. This
		# mirrors initiate_parent_consent_payment's calculation exactly.
		from ito_customization.ito_customization.parent_consent_payment import (
			_compute_grand_total,
		)

		selected_class = payload.get("selected_class") or student_profile.get("class_grade")
		total_amount = _compute_grand_total(school_name, selected_class, selections)
		sales_invoice = payment.get("sales_invoice")
		payment_entry = payment.get("payment_entry")

		# 1b. If fees are due, require a confirmed payment covering that amount
		# before finalizing the consent - the frontend already gates the submit
		# button on this, this is the server-side backstop.
		if total_amount > 0:
			if not sales_invoice:
				frappe.throw(_("Please complete the payment before submitting."))
			invoice = frappe.db.get_value(
				"Sales Invoice", sales_invoice, ["outstanding_amount", "grand_total"], as_dict=True
			)
			if not invoice or flt(invoice.outstanding_amount) > 0:
				frappe.throw(_("Payment has not been confirmed for this consent yet."))
			if flt(invoice.grand_total) < total_amount - 1:
				frappe.throw(
					_("The paid amount does not cover the current fee total. Please retry payment.")
				)

		gender_map = {
			"male": "Boy",
			"female": "Girl"
		}
		gender = gender_map.get(student_profile.get("gender"), student_profile.get("gender"))
		
		# 2. Create Parent Consent doc
		pc_doc = frappe.new_doc("Parent Consent Registration")
		pc_doc.customer = customer
		pc_doc.is_little_champ = 1 if is_little_champ else 0
		pc_doc.student_name = student_profile.get("student_name")
		pc_doc.gender = gender
		# Fieldname in parent_consent.json is "class" (reserved word in Python),
		# so it must be set via pc_doc.set(...) rather than attribute access.
		pc_doc.set("class", student_profile.get("class_grade"))
		pc_doc.section = student_profile.get("section")
		pc_doc.parent_name = student_profile.get("parent_name")
		pc_doc.email = student_profile.get("parent_email")
		pc_doc.city = student_profile.get("city")
		pc_doc.mobile_no = student_profile.get("parent_mobile")
		pc_doc.total_amount = total_amount
		pc_doc.sales_invoice = sales_invoice
		pc_doc.payment_entry = payment_entry
		pc_doc.book_order_token = book_order_token

		# 3. Populate Book Order Selection child table
		for sel in selections:
			sub_code = sel.get("subject_code")
			subject_name = sub_code

			# Resolve School Subject
			if not frappe.db.exists("School Subject", sub_code):
				found_sub = frappe.db.get_value(
					"School Subject",
					{"name": ["like", f"%({sub_code})%"]},
					"name"
				)
				if found_sub:
					subject_name = found_sub

			# pc_doc.append("book_order_selection", {
			# 	"subject": subject_name,
			# 	"workbook": 1 if sel.get("wb") else 0,
			# 	"student_guide": 1 if sel.get("sg") else 0,
			# 	"past_paper": 1 if sel.get("yp") else 0,
			# 	"text_book": 1 if sel.get("tb") else 0,
			# })

		pc_doc.insert(ignore_permissions=True)
		
		return {"success": True, "message": "Parent Consent registered successfully", "docname": pc_doc.name, "book_order_token": book_order_token}
		
	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Save Parent Consent Error")
		return {"success": False, "message": str(e)}


def map_abbr_to_wof_list_field(abbr):
	"""
	Maps subject abbr or code to exact column in 'WOF List' doctype.
	"""
	if not abbr:
		return None

	key = str(abbr).strip().upper().replace(" ", "_").replace("-", "_")
	key_lower = key.lower()

	# Standard WOF List fields
	abbr_mapping = {
		# Chitrakala subjects (full names & UI labels)
		"COLOURING": "colouring",
		"COLORING": "colouring",
		"DRAWING": "colouring",
		"HANDWRITING": "handwriting",
		"SKETCHING": "sketching",
		"CARTOON": "cartoon",
		"CARICATURE": "caricature",
		"GREETING": "greeting_card",
		"GREETING_CARD": "greeting_card",
		"CARD": "greeting_card",
		"COLOURING_COMPETITION": "colouring",
		"COLORING_COMPETITION": "colouring",
		"DRAWING_COMPETITION": "colouring",
		"HANDWRITING_COMPETITION": "handwriting",
		"SKETCHING_COMPETITION": "sketching",
		"CARTOON_MAKING": "cartoon",
		"CARTOON_COMPETITION": "cartoon",
		"CARICATURE_(CARTOON)": "caricature",
		"CARICATURE_CARTOON": "caricature",
		"CARICATURE_COMPETITION": "caricature",
		"GREETING_CARD_MAKING": "greeting_card",
		"GREETING_CARD_COMPETITION": "greeting_card",
		# Chitrakala subjects (abbreviated codes from School Subject)
		"HWC": "handwriting",
		"CLR": "colouring",
		"COL": "colouring",
		"SKT": "sketching",
		"CTN": "cartoon",
		"CRC": "caricature",
		"GC": "greeting_card",
		"GRD": "greeting_card",
		# Olympiad subjects
		"ISO": "iso",
		"IMO": "imo",
		"IEO": "ieo",
		"IABO": "iabo",
		"ISBO": "isbo",
		"WGKO": "wgko",
		"WAIO": "waio",
		"WFLO": "wflo",
		"WIHO": "wiho",
	}

	if key in abbr_mapping:
		return abbr_mapping[key]
	
	if key_lower in abbr_mapping.values():
		return key_lower

	# Keyword checks if abbr format varies slightly
	if "COLOUR" in key or "COLOR" in key or "DRAW" in key:
		return "colouring"
	if "HANDWRIT" in key or "WRITE" in key or "WRITING" in key:
		return "handwriting"
	if "SKETCH" in key:
		return "sketching"
	if "CARICATURE" in key:
		return "caricature"
	if "CARTOON" in key:
		return "cartoon"
	if "GREETING" in key or "CARD" in key:
		return "greeting_card"

	if frappe.db.has_column("WOF List", key_lower):
		return key_lower

	return None


def map_subject_to_wof_list_field(sub_code):
	return map_abbr_to_wof_list_field(sub_code)


# Mapping from frontend display class names to ERP Class doctype names
_FRONTEND_TO_ERP_CLASS = {
	"nursery": "Nursery",
	"lkg": "Junior KG",
	"junior kg": "Junior KG",
	"pre-kg": "Junior KG",
	"ukg": "Senior KG",
	"senior kg": "Senior KG",
	"kg": "Senior KG",
	"1st": "1",
	"2nd": "2",
	"3rd": "3",
	"4th": "4",
	"5th": "5",
	"6th": "6",
	"7th": "7",
	"8th": "8",
	"9th": "9",
	"10th": "10",
	"11th": "11",
	"12th": "12",
}


def map_class_to_erp(class_grade):
	"""Convert a frontend class name (e.g. '1st', 'LKG') to the ERP Class doctype name."""
	if not class_grade:
		return class_grade
	lower = str(class_grade).strip().lower()
	# Direct mapping first
	if lower in _FRONTEND_TO_ERP_CLASS:
		return _FRONTEND_TO_ERP_CLASS[lower]
	# Already a plain number (e.g. "1", "12")
	if lower.isdigit():
		return lower
	# If the value itself exists as a Class in ERP, use it as-is
	if frappe.db.exists("Class", class_grade.strip()):
		return class_grade.strip()
	# Try stripping ordinal suffix (st/nd/rd/th) to get the number
	import re
	m = re.match(r"^(\d+)(st|nd|rd|th)$", lower)
	if m:
		return m.group(1)
	return class_grade.strip()


@frappe.whitelist()
def save_wof_student_list():
	original_flag = frappe.flags.ignore_permissions
	try:
		frappe.flags.ignore_permissions = True
		data = frappe.request.get_json() or {}
		payload = json.loads(data.get("data", "{}")) if isinstance(data.get("data"), str) else data.get("data", {})

		school_info = payload.get("school_info", {})

		customer_name = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
		if not customer_name:
			school_code = school_info.get("school_code")
			if school_code:
				customer_name = frappe.db.get_value("Customer", {"custom_ito_school_code": school_code})
		if not customer_name:
			customer_name = frappe.db.get_value("Customer", {"custom_is_wof": 1}, "name")

		if not customer_name:
			return {"success": False, "message": "Customer not found"}

		return _save_chitrakala_rosters(customer_name, payload)

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Save WOF Student List Error")
		return {"success": False, "message": str(e)}
	finally:
		frappe.flags.ignore_permissions = original_flag


def _save_chitrakala_rosters(customer_name, payload, competitions=None, append=False):
	"""Save a Chitrakala student list for one school and return the result.

	payload is {"school_info": {...}, "rosters": {"<class>_<section>": {"class_grade", "section",
	"students": [...]}}, "totals": {...}}. The list replaces the school's Chitrakala Bulk Student List
	(for_wof_list = 1) and is synced to Registered Students. Used by save_wof_student_list (the old
	Student List page) and by the Entry Matrix upload of the Chitrakala registration form
	(chitrakala_student_list). competitions ({name, abbr}) overrides the subject lookup, so the
	upload saves exactly the competitions its Entry Matrix shows.
	append=True (a new lot) adds the students to the list instead of replacing it.
	The caller resolves the school and sets ignore_permissions; errors are raised to the caller.
	"""
	school_info = payload.get("school_info", {}) or {}
	rosters = payload.get("rosters", {}) or {}
	totals = payload.get("totals", {}) or {}

	raw_year = school_info.get("academic_year", "")
	if not raw_year:
		raw_year = frappe.db.get_value("Customer", customer_name, "custom_current_academic_year") or DEFAULT_ACADEMIC_YEAR

	academic_year = normalize_academic_year(raw_year)

	if not frappe.db.exists("School Academic Year", academic_year):
		existing = frappe.db.get_value("School Academic Year", {}, "name", order_by="creation desc")
		if existing:
			academic_year = existing

	school_name = (
		frappe.db.get_value("Customer", customer_name, "customer_name")
		or school_info.get("school_name")
		or ""
	).strip()

	ito_code = (
		frappe.db.get_value("Customer", customer_name, "custom_school_code")
		or frappe.db.get_value("Customer", customer_name, "custom_ito_school_code")
		or frappe.db.get_value("Customer", customer_name, "custom_lc_school_code")
		or school_info.get("school_code")
		or ""
	).strip().upper()

	bsl_name = frappe.db.get_value("Bulk Student List", {
		"customer": customer_name,
		"for_wof_list": 1,
		"is_submitted": 0
	}, "name", order_by="creation desc")

	if not bsl_name:
		bsl_name = frappe.db.get_value("Bulk Student List", {
			"customer": customer_name,
			"for_wof_list": 1,
		}, "name", order_by="creation desc")

	if bsl_name:
		bsl = frappe.get_doc("Bulk Student List", bsl_name)
		if not append:
			bsl.table_xxdu = []
	else:
		bsl = frappe.new_doc("Bulk Student List")
		bsl.customer = customer_name

	bsl.academic_year = academic_year
	bsl.for_wof_list = 1
	bsl.for_student = 0
	bsl.for_little_champ = 0
	bsl.is_submitted = 1

	if competitions is not None:
		dynamic_subjects = [{"name": c["name"], "abbr": c.get("abbr") or "", "code": c.get("code") or ""} for c in competitions]
	else:
		dynamic_subjects = get_subjects_for_year(academic_year, 0, customer_name=customer_name, for_chitrakala=1)

	subject_lookup = {}
	for sub in dynamic_subjects:
		s_abbr = (sub.get("abbr") or sub.get("shortName") or sub.get("code") or "").strip()
		s_code = (sub.get("code") or "").strip()
		s_name = (sub.get("name") or "").strip()

		for key in (s_abbr, s_code, s_name):
			if key:
				subject_lookup[key.strip().lower()] = sub

	has_registered_students_doctype = frappe.db.exists("DocType", "Registered Students")
	saved_roll_numbers = {}

	# Process each batch and its students
	for batch_key, batch_data in rosters.items():
		students = []
		raw_class = ""
		if isinstance(batch_data, dict):
			students = batch_data.get("students", [])
			raw_class = batch_data.get("class_grade") or batch_key.split('_')[0]
		elif isinstance(batch_data, list):
			students = batch_data
			raw_class = batch_key.split('_')[0]

		target_class = map_class_to_erp(raw_class)

		# Gather submitted students for this batch
		batch_submitted_students = []
		for st in students:
			student_name = (st.get("student_name") or st.get("name") or "").strip().upper()
			subs = st.get("subjects", {})
			if isinstance(subs, str):
				try:
					subs = json.loads(subs)
				except Exception:
					subs = {}

			if not student_name or not isinstance(subs, dict):
				continue

			submitted_roll = (st.get("roll_no") or "").strip()
			submitted_mobile = (st.get("mobile") or st.get("mobile_number") or st.get("parent_mobile") or "").strip()
			submitted_parent = (st.get("parentName") or st.get("parent_name") or "").strip()
			row_id = str(st.get("row_id") or st.get("id") or f"{batch_key}_{student_name}").strip()

			student_registered_subjects = []
			for sub_key, sub_val in subs.items():
				is_checked = bool(sub_val) and str(sub_val).lower() not in ("false", "0", "")
				if not is_checked:
					continue

				matched = subject_lookup.get(str(sub_key).strip().lower())
				if not matched:
					continue

				subject_name = matched.get("name")
				subject_abbr = matched.get("abbr") or matched.get("shortName") or matched.get("code") or ""

				if not subject_name or not frappe.db.exists("School Subject", subject_name):
					continue

				bsl.append("table_xxdu", {
					"student_name": student_name,
					"school_subject": subject_name,
					"abbr": subject_abbr,
					"check_ptxn": 1,
					"class": target_class,
					"mobile_number": submitted_mobile,
				})
				student_registered_subjects.append({"name": subject_name, "abbr": subject_abbr})

			if student_registered_subjects:
				batch_submitted_students.append({
					"row_id": row_id,
					"student_name": student_name,
					"roll_no": submitted_roll,
					"mobile": submitted_mobile,
					"parent_name": submitted_parent,
					"subjects": student_registered_subjects,
					"target_class": target_class,
				})

		# Synchronize with Registered Students for this batch's class
		if has_registered_students_doctype and batch_submitted_students:
			active_records = frappe.get_all(
				"Registered Students",
				filters={
					"school": customer_name,
					"class": target_class,
					"not_registered": 0,
					# Students from the WOF Olympiad upload (source "School") are a separate list:
					# never match them, or a Chitrakala save would overwrite their WOF subjects.
					"registration_source": ["is", "not set"],
				},
				fields=["name", "student_name", "roll_no", "mobile_number"],
			)
			records_by_roll = {record.roll_no: record for record in active_records if record.roll_no}
			records_by_name = {}
			for record in active_records:
				normalized_name = (record.student_name or "").strip().upper()
				if not normalized_name:
					continue
				records_by_name.setdefault(normalized_name, []).append(record)

			matched_existing_names = set()
			items_to_process = []

			for item in batch_submitted_students:
				sname = item["student_name"]
				sroll = item["roll_no"]
				smobile = item["mobile"]

				record = None
				if sroll:
					record = records_by_roll.get(sroll)
				elif append:
					# A new lot: the same name in the same class is the same student only when the
					# mobile also matches. Otherwise it is a new child, and the saved one is kept.
					from ito_customization.ito_customization.chitrakala_student_list import mobile_key

					record = next(
						(
							r for r in records_by_name.get(sname, [])
							if mobile_key(r.get("mobile_number")) == mobile_key(smobile)
						),
						None,
					)
				else:
					name_matches = records_by_name.get(sname, [])
					if len(name_matches) == 1:
						record = name_matches[0]
					elif len(name_matches) > 1:
						record = name_matches[0]

				if record:
					matched_existing_names.add(record["name"])
					stored_mobile = (record.get("mobile_number") or "").strip()
					if stored_mobile and smobile and stored_mobile != smobile:
						items_to_process.append({"type": "mobile_changed", "item": item, "old_rec": record})
					else:
						items_to_process.append({"type": "update", "item": item, "rec": record})
				else:
					items_to_process.append({"type": "new", "item": item})

			for proc in items_to_process:
				itype = proc["type"]
				item = proc["item"]
				sname = item["student_name"]
				smobile = item["mobile"]
				ssubjects = item["subjects"]
				sparent = item.get("parent_name") or ""
				item_cls = item["target_class"]

				if itype == "mobile_changed":
					old_rec = proc["old_rec"]

					replacement = frappe.new_doc("Registered Students")
					replacement.student_name = sname
					replacement.mobile_number = smobile
					if sparent:
						replacement.parent_name = sparent
					replacement.school = customer_name
					replacement.full_name = school_name
					replacement.ito_school_code = ito_code
					replacement.set("class", item_cls)
					replacement.custom_is_chitrakala = 1
					replacement.set("subjects_registered", [])
					for sub in ssubjects:
						replacement.append("subjects_registered", {
							"subject": sub["name"],
							"abbr": sub["abbr"],
						})
					replacement.insert(ignore_permissions=True)

					old_doc = frappe.get_doc("Registered Students", old_rec["name"])
					old_doc.not_registered = 1
					old_doc.save(ignore_permissions=True)

				elif itype == "update":
					rec = proc["rec"]
					rs_doc = frappe.get_doc("Registered Students", rec["name"])
					rs_doc.not_registered = 0
					rs_doc.student_name = sname
					rs_doc.mobile_number = smobile
					if sparent:
						rs_doc.parent_name = sparent
					rs_doc.school = customer_name
					rs_doc.full_name = school_name
					rs_doc.ito_school_code = ito_code
					rs_doc.set("class", item_cls)
					rs_doc.custom_is_chitrakala = 1
					rs_doc.set("subjects_registered", [])
					for sub in ssubjects:
						rs_doc.append("subjects_registered", {
							"subject": sub["name"],
							"abbr": sub["abbr"],
						})
					rs_doc.save(ignore_permissions=True)
					saved_roll_numbers[item["row_id"]] = rs_doc.roll_no

				else:  # "new"
					rs_doc = frappe.new_doc("Registered Students")
					if item["roll_no"]:
						rs_doc.roll_no = item["roll_no"]
					rs_doc.student_name = sname
					rs_doc.mobile_number = smobile
					if sparent:
						rs_doc.parent_name = sparent
					rs_doc.school = customer_name
					rs_doc.full_name = school_name
					rs_doc.ito_school_code = ito_code
					rs_doc.set("class", item_cls)
					rs_doc.custom_is_chitrakala = 1
					rs_doc.set("subjects_registered", [])
					for sub in ssubjects:
						rs_doc.append("subjects_registered", {
							"subject": sub["name"],
							"abbr": sub["abbr"],
						})
					rs_doc.insert(ignore_permissions=True)
					if rs_doc.roll_no:
						saved_roll_numbers[item["row_id"]] = rs_doc.roll_no

	if bsl.is_new():
		bsl.insert(ignore_permissions=True)
	else:
		bsl.save(ignore_permissions=True)

	# Cache the submitted payload while preserving any existing roll numbers.
	for b_key, b_val in rosters.items():
		b_students = b_val.get("students", []) if isinstance(b_val, dict) else b_val
		for st in b_students:
			st_id = str(st.get("row_id") or st.get("id") or f"{b_key}_{(st.get('student_name') or st.get('name') or '').strip().upper()}").strip()
			if st_id in saved_roll_numbers:
				st["roll_no"] = saved_roll_numbers[st_id]

	frappe.cache().set_value(f"wof_student_draft_{customer_name}_{academic_year}", payload)
	frappe.cache().set_value(f"wof_student_draft_{customer_name}_{raw_year}", payload)

	try:
		customer_doc = frappe.get_doc("Customer", customer_name)
		total_students = totals.get("total_students", len(bsl.table_xxdu))
		total_entries = totals.get("total_entries", 0)
		total_batches = totals.get("total_batches", len(rosters))
		customer_doc.add_comment(
			"Info",
			f"WOF Student List submitted: {total_students} students across {total_batches} batches with {total_entries} total competition entries ({academic_year})."
		)
	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "WOF Student List Add Comment Error")

	return {
		"success": True,
		"name": bsl.name,
		"message": "WOF Student list submitted and saved to Bulk Student List successfully",
		"roll_numbers": saved_roll_numbers,
		"totals": totals
	}


@frappe.whitelist()
def save_wof_student_draft():
	original_flag = frappe.flags.ignore_permissions
	try:
		frappe.flags.ignore_permissions = True
		data = frappe.request.get_json() or {}
		payload = json.loads(data.get("data", "{}")) if isinstance(data.get("data"), str) else data.get("data", {})

		school_info = payload.get("school_info", {})
		rosters = payload.get("rosters", {})
		customer_name = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
		if not customer_name:
			school_code = school_info.get("school_code")
			if school_code:
				customer_name = frappe.db.get_value("Customer", {"custom_ito_school_code": school_code})
		if not customer_name:
			customer_name = frappe.db.get_value("Customer", {"custom_is_wof": 1}, "name")

		if not customer_name:
			return {"success": False, "message": "Customer not found"}

		raw_year = school_info.get("academic_year", "")
		if not raw_year:
			raw_year = frappe.db.get_value("Customer", customer_name, "custom_current_academic_year") or DEFAULT_ACADEMIC_YEAR

		academic_year = normalize_academic_year(raw_year)

		if not frappe.db.exists("School Academic Year", academic_year):
			existing = frappe.db.get_value("School Academic Year", {}, "name", order_by="creation desc")
			if existing:
				academic_year = existing

		# Save or update unsubmitted draft in Bulk Student List doctype
		bsl_name = frappe.db.get_value("Bulk Student List", {
			"customer": customer_name,
			"for_wof_list": 1,
			"is_submitted": 0
		}, "name", order_by="creation desc")

		if bsl_name:
			bsl = frappe.get_doc("Bulk Student List", bsl_name)
			bsl.table_xxdu = []
		else:
			bsl = frappe.new_doc("Bulk Student List")
			bsl.customer = customer_name

		bsl.academic_year = academic_year
		bsl.for_wof_list = 1
		bsl.for_student = 0
		bsl.for_little_champ = 0
		bsl.is_submitted = 0

		# Fetch dynamic subjects configured for this customer (Chitrakala set)
		dynamic_subjects = get_subjects_for_year(academic_year, 0, customer_name=customer_name, for_chitrakala=1)

		subject_lookup = {}
		for sub in dynamic_subjects:
			s_abbr = (sub.get("abbr") or sub.get("shortName") or sub.get("code") or "").strip()
			s_code = (sub.get("code") or "").strip()
			s_name = (sub.get("name") or "").strip()

			for key in (s_abbr, s_code, s_name):
				if key:
					subject_lookup[key.strip().lower()] = sub

		for batch_key, batch_data in rosters.items():
			students = []
			raw_class = ""
			if isinstance(batch_data, dict):
				students = batch_data.get("students", [])
				raw_class = batch_data.get("class_grade") or batch_key.split('_')[0]
			elif isinstance(batch_data, list):
				students = batch_data
				raw_class = batch_key.split('_')[0]

			target_class = map_class_to_erp(raw_class)

			for st in students:
				student_name = (st.get("student_name") or st.get("name") or "").strip().upper()
				subs = st.get("subjects", {})
				if isinstance(subs, str):
					try:
						subs = json.loads(subs)
					except Exception:
						subs = {}

				if not student_name or not isinstance(subs, dict):
					continue

				for sub_key, sub_val in subs.items():
					is_checked = bool(sub_val) and str(sub_val).lower() not in ("false", "0", "")
					if not is_checked:
						continue

					matched = subject_lookup.get(str(sub_key).strip().lower())
					if not matched:
						continue

					subject_name = matched.get("name")
					subject_abbr = matched.get("abbr") or matched.get("shortName") or matched.get("code") or ""

					if not subject_name or not frappe.db.exists("School Subject", subject_name):
						continue

					bsl.append("table_xxdu", {
						"student_name": student_name,
						"school_subject": subject_name,
						"abbr": subject_abbr,
						"check_ptxn": 1,
						"class": target_class,
					})

		if bsl.is_new():
			bsl.insert(ignore_permissions=True)
		else:
			bsl.save(ignore_permissions=True)

		frappe.cache().set_value(f"wof_student_draft_{customer_name}_{academic_year}", payload)
		frappe.cache().set_value(f"wof_student_draft_{customer_name}_{raw_year}", payload)

		return {
			"success": True,
			"name": bsl.name,
			"message": "Draft saved to Bulk Student List successfully"
		}

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Save WOF Student Draft Error")
		return {"success": False, "message": str(e)}
	finally:
		frappe.flags.ignore_permissions = original_flag


@frappe.whitelist()
def get_wof_student_draft(academic_year=DEFAULT_ACADEMIC_YEAR):
	try:
		customer_name = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
		if not customer_name:
			return {"success": False, "message": "Customer not found", "data": None}

		registration_subject_counts = _get_chitrakala_registration_subject_counts(customer_name)
		saved_data = frappe.cache().get_value(f"wof_student_draft_{customer_name}_{academic_year}")
		if isinstance(saved_data, str):
			try:
				saved_data = json.loads(saved_data)
			except json.JSONDecodeError:
				frappe.log_error(
					f"Invalid cached Chitrakala student draft for customer {customer_name}",
					"Get WOF Student Draft Cache Error",
				)
				saved_data = None

		if not saved_data:
			# Fallback to DB query if Redis cache is empty
			bsl_name = frappe.db.get_value("Bulk Student List", {
				"customer": customer_name,
				"for_wof_list": 1
			}, "name", order_by="creation desc")

			if bsl_name:
				bsl = frappe.get_doc("Bulk Student List", bsl_name)
				rosters = {}
				for row in bsl.table_xxdu:
					row_class = row.get("class") or "1"
					key = f"{row_class}_A"
					if key not in rosters:
						rosters[key] = {
							"class_grade": row_class,
							"section": "A",
							"students": []
						}
					
					# Find or create student in roster
					s_name = (row.student_name or "").strip().upper()
					found_st = next((s for s in rosters[key]["students"] if (s.get("student_name") or s.get("name")) == s_name), None)
					if not found_st:
						found_st = {
							"id": f"row_{len(rosters[key]['students'])+1}",
							"student_name": s_name,
							"name": s_name,
							"parent_name": "",
							"parentName": "",
							"mobile": row.get("mobile_number") or "",
							"subjects": {}
						}
						rosters[key]["students"].append(found_st)
					if row.abbr:
						found_st["subjects"][row.abbr.lower()] = True

				saved_data = {
					"school_info": {
						"school_name": customer_name,
						"academic_year": bsl.academic_year
					},
					"rosters": rosters
				}

		if not isinstance(saved_data, dict):
			saved_data = {
				"school_info": {"school_name": customer_name, "academic_year": academic_year},
				"rosters": {},
			}
		saved_data["registration_subject_counts"] = registration_subject_counts

		if saved_data:
			# Enrich with roll_no from Registered Students (class-aware)
			if frappe.db.exists("DocType", "Registered Students"):
				try:
					registered_students = frappe.get_all(
						"Registered Students",
						filters={"school": customer_name, "not_registered": 0},
						fields=["student_name", "roll_no", "class", "mobile_number"],
					)
					roll_number_by_student = {}
					mobile_by_student = {}
					for record in registered_students:
						s_name = (record.student_name or "").strip().upper()
						s_class = str(record.get("class") or "").strip()
						if s_name and s_class:
							roll_number_by_student[(s_class, s_name)] = record.roll_no or ""
							if record.mobile_number:
								mobile_by_student[(s_class, s_name)] = str(record.mobile_number).strip()

					rosters_dict = saved_data.get("rosters") or {}
					for b_key, b_val in rosters_dict.items():
						b_class = ""
						if isinstance(b_val, dict):
							b_class = map_class_to_erp(b_val.get("class_grade") or b_key.split("_")[0])
							st_list = b_val.get("students", [])
						elif isinstance(b_val, list):
							b_class = map_class_to_erp(b_key.split("_")[0])
							st_list = b_val
						else:
							st_list = []

						for st in st_list:
							st_name = (st.get("student_name") or st.get("name") or "").strip().upper()
							r_no = roll_number_by_student.get((b_class, st_name))
							m_no = mobile_by_student.get((b_class, st_name))
							if not r_no:
								r_no = roll_number_by_student.get((str(b_class).zfill(2), st_name))
							if not m_no:
								m_no = mobile_by_student.get((str(b_class).zfill(2), st_name))
							if r_no:
								st["roll_no"] = r_no
							if m_no and not st.get("mobile"):
								st["mobile"] = m_no
				except Exception:
					frappe.log_error(frappe.get_traceback(), "Get WOF Student Draft - Roll No & Mobile Enrich Error")

		return {
			"success": True,
			"data": saved_data or None
		}

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Get WOF Student Draft Error")
		return {"success": False, "message": str(e), "data": None}


def _get_chitrakala_registration_subject_counts(customer_name):
	customer = frappe.get_doc("Customer", customer_name)
	academic_year = customer.get("custom_current_academic_year") or DEFAULT_ACADEMIC_YEAR
	academic_year = normalize_academic_year(academic_year)
	registered_subjects = {
		subject.get("name")
		for subject in get_subjects_for_year(
			academic_year,
			is_little_champ=0,
			customer_name=customer_name,
			for_chitrakala=1,
		)
		if subject.get("name")
	}
	if not registered_subjects:
		return {}

	matrix_name = frappe.db.get_value(
		"Competition Entry Matrix",
		{"customer": customer_name, "is_submitted": 1},
		"name",
		order_by="creation desc",
	)
	if not matrix_name:
		return {}

	from ito_customization.ito_customization.chitrakala_student_list import GROUPS, class_label, get_group_classes

	group_classes = {group: [class_label(name) for name in get_group_classes(group)] for group in GROUPS}
	counts_by_class = {}
	for row in frappe.get_all(
		"Entry Matrix CT",
		filters={"parent": matrix_name, "parenttype": "Competition Entry Matrix"},
		fields=["subject", *group_classes.keys()],
	):
		if row.subject not in registered_subjects:
			continue
		for group, classes in group_classes.items():
			student_count = max(cint(row.get(group)), 0)
			if not student_count:
				continue
			for class_name in classes:
				class_counts = counts_by_class.setdefault(class_name, {})
				class_counts[row.subject] = student_count

	return counts_by_class


# ==================== WOF OLYMPIAD STUDENT LIST APIS ====================

@frappe.whitelist()
def save_wof_olympiad_student_list():
	original_flag = frappe.flags.ignore_permissions
	try:
		frappe.flags.ignore_permissions = True
		data = frappe.request.get_json() or {}
		payload = json.loads(data.get("data", "{}")) if isinstance(data.get("data"), str) else data.get("data", {})

		school_info = payload.get("school_info", {})
		rosters = payload.get("rosters", {})
		totals = payload.get("totals", {})

		customer_name = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
		if not customer_name:
			school_code = school_info.get("school_code")
			if school_code:
				customer_name = frappe.db.get_value("Customer", {"custom_ito_school_code": school_code})
		if not customer_name:
			customer_name = frappe.db.get_value("Customer", {"custom_is_wof": 1}, "name")

		if not customer_name:
			return {"success": False, "message": "Customer not found"}

		ito_code = frappe.db.get_value("Customer", customer_name, "custom_ito_school_code")
		if not isinstance(ito_code, str) or not ito_code.strip():
			frappe.throw(_("ITO School Code is required before registering students"))
		ito_code = ito_code.strip().upper()

		school_name = (
			frappe.db.get_value("Customer", customer_name, "customer_name")
			or school_info.get("school_name")
			or ""
		).strip()

		raw_year = school_info.get("academic_year", "")
		if not raw_year:
			raw_year = frappe.db.get_value("Customer", customer_name, "custom_current_academic_year") or DEFAULT_ACADEMIC_YEAR

		academic_year = normalize_academic_year(raw_year)

		if not frappe.db.exists("School Academic Year", academic_year):
			existing = frappe.db.get_value("School Academic Year", {}, "name", order_by="creation desc")
			if existing:
				academic_year = existing

		# Find existing Bulk Student List for this customer or create new for WOF Olympiad
		bsl_name = frappe.db.get_value("Bulk Student List", {
			"customer": customer_name,
			"for_wof_olympiad": 1,
		}, "name", order_by="creation desc")

		if bsl_name:
			bsl = frappe.get_doc("Bulk Student List", bsl_name)
			bsl.table_cbbz = []
		else:
			bsl = frappe.new_doc("Bulk Student List")
			bsl.customer = customer_name

		bsl.academic_year = academic_year
		bsl.for_wof_olympiad = 1
		bsl.for_wof_list = 0
		bsl.for_student = 0
		bsl.for_little_champ = 0
		bsl.is_submitted = 1

		# Fetch dynamic subjects configured for this customer
		dynamic_subjects = get_subjects_for_year(academic_year, 0, customer_name=customer_name)

		subject_lookup = {}
		for sub in dynamic_subjects:
			s_abbr = (sub.get("abbr") or sub.get("shortName") or sub.get("code") or "").strip()
			s_code = (sub.get("code") or "").strip()
			s_name = (sub.get("name") or "").strip()

			for key in (s_abbr, s_code, s_name):
				if key:
					subject_lookup[key.strip().lower()] = sub

		has_registered_students_doctype = frappe.db.exists("DocType", "Registered Students")
		saved_roll_numbers: dict = {}

		# Append students to table_cbbz and synchronize with Registered Students per batch
		for batch_key, batch_data in rosters.items():
			students = []
			raw_class = ""
			if isinstance(batch_data, dict):
				students = batch_data.get("students", [])
				raw_class = batch_data.get("class_grade") or batch_key.split('_')[0]
			elif isinstance(batch_data, list):
				students = batch_data
				raw_class = batch_key.split('_')[0]

			target_class = map_class_to_erp(raw_class)

			# Gather submitted students for this batch
			batch_submitted_students = []
			for st in students:
				student_name = (st.get("student_name") or st.get("name") or "").strip().upper()
				subs = st.get("subjects", {})
				if isinstance(subs, str):
					try:
						subs = json.loads(subs)
					except Exception:
						subs = {}

				if not student_name or not isinstance(subs, dict):
					continue

				submitted_roll = (st.get("roll_no") or "").strip()
				submitted_mobile = (st.get("mobile") or st.get("mobile_number") or st.get("parent_mobile") or "").strip()
				row_id = str(st.get("row_id") or st.get("id") or f"{batch_key}_{student_name}").strip()

				student_registered_subjects = []
				for sub_key, sub_val in subs.items():
					is_checked = bool(sub_val) and str(sub_val).lower() not in ("false", "0", "")
					if not is_checked:
						continue

					matched = subject_lookup.get(str(sub_key).strip().lower())
					if not matched:
						continue

					subject_name = matched.get("name")
					subject_abbr = matched.get("abbr") or matched.get("shortName") or matched.get("code") or ""

					if not subject_name or not frappe.db.exists("School Subject", subject_name):
						continue

					bsl.append("table_cbbz", {
						"student_name": student_name,
						"school_subject": subject_name,
						"abbr": subject_abbr,
						"check_ptxn": 1,
						"class": target_class,
						"mobile_number": submitted_mobile,
					})
					student_registered_subjects.append({"name": subject_name, "abbr": subject_abbr})

				if student_registered_subjects:
					batch_submitted_students.append({
						"row_id": row_id,
						"student_name": student_name,
						"roll_no": submitted_roll,
						"mobile": submitted_mobile,
						"subjects": student_registered_subjects,
						"target_class": target_class,
					})

			# Synchronize with Registered Students for this batch's class
			if has_registered_students_doctype and batch_submitted_students:
				active_records = frappe.get_all(
					"Registered Students",
					filters={
						"school": customer_name,
						"class": target_class,
						"not_registered": 0,
					},
					fields=["name", "student_name", "roll_no", "mobile_number"],
				)
				records_by_roll = {record.roll_no: record for record in active_records if record.roll_no}
				records_by_name = {}
				for record in active_records:
					normalized_name = (record.student_name or "").strip().upper()
					if not normalized_name:
						continue
					records_by_name.setdefault(normalized_name, []).append(record)

				matched_existing_names = set()
				items_to_process = []

				for item in batch_submitted_students:
					sname = item["student_name"]
					sroll = item["roll_no"]
					smobile = item["mobile"]

					record = None
					if sroll:
						record = records_by_roll.get(sroll)
					else:
						name_matches = records_by_name.get(sname, [])
						if len(name_matches) == 1:
							record = name_matches[0]

					if record:
						matched_existing_names.add(record["name"])
						stored_mobile = (record.get("mobile_number") or "").strip()
						if stored_mobile and smobile and stored_mobile != smobile:
							items_to_process.append({"type": "mobile_changed", "item": item, "old_rec": record})
						else:
							items_to_process.append({"type": "update", "item": item, "rec": record})
					else:
						items_to_process.append({"type": "new", "item": item})

				for proc in items_to_process:
					itype = proc["type"]
					item = proc["item"]
					sname = item["student_name"]
					smobile = item["mobile"]
					ssubjects = item["subjects"]
					item_cls = item["target_class"]

					if itype == "mobile_changed":
						old_rec = proc["old_rec"]

						replacement = frappe.new_doc("Registered Students")
						replacement.student_name = sname
						replacement.mobile_number = smobile
						replacement.school = customer_name
						replacement.full_name = school_name
						replacement.ito_school_code = ito_code
						replacement.set("class", item_cls)
						replacement.custom_is_wof = 1
						replacement.set("subjects_registered", [])
						for sub in ssubjects:
							replacement.append("subjects_registered", {
								"subject": sub["name"],
								"abbr": sub["abbr"],
							})
						replacement.insert(ignore_permissions=True)

						old_doc = frappe.get_doc("Registered Students", old_rec["name"])
						old_doc.not_registered = 1
						old_doc.save(ignore_permissions=True)

					elif itype == "update":
						rec = proc["rec"]
						rs_doc = frappe.get_doc("Registered Students", rec["name"])
						rs_doc.not_registered = 0
						rs_doc.student_name = sname
						rs_doc.mobile_number = smobile
						rs_doc.school = customer_name
						rs_doc.full_name = school_name
						rs_doc.ito_school_code = ito_code
						rs_doc.set("class", item_cls)
						rs_doc.custom_is_wof = 1
						rs_doc.set("subjects_registered", [])
						for sub in ssubjects:
							rs_doc.append("subjects_registered", {
								"subject": sub["name"],
								"abbr": sub["abbr"],
							})
						rs_doc.save(ignore_permissions=True)
						saved_roll_numbers[item["row_id"]] = rs_doc.roll_no

					else:  # "new"
						rs_doc = frappe.new_doc("Registered Students")
						if item["roll_no"]:
							rs_doc.roll_no = item["roll_no"]
						rs_doc.student_name = sname
						rs_doc.mobile_number = smobile
						rs_doc.school = customer_name
						rs_doc.full_name = school_name
						rs_doc.ito_school_code = ito_code
						rs_doc.set("class", item_cls)
						rs_doc.custom_is_wof = 1
						rs_doc.set("subjects_registered", [])
						for sub in ssubjects:
							rs_doc.append("subjects_registered", {
								"subject": sub["name"],
								"abbr": sub["abbr"],
							})
						rs_doc.insert(ignore_permissions=True)
						if rs_doc.roll_no:
							saved_roll_numbers[item["row_id"]] = rs_doc.roll_no

		if bsl.is_new():
			bsl.insert(ignore_permissions=True)
		else:
			bsl.save(ignore_permissions=True)

		# Cache the submitted payload while preserving any existing roll numbers.
		for b_key, b_val in rosters.items():
			b_students = b_val.get("students", []) if isinstance(b_val, dict) else b_val
			for st in b_students:
				st_id = str(st.get("row_id") or st.get("id") or f"{b_key}_{(st.get('student_name') or st.get('name') or '').strip().upper()}").strip()
				if st_id in saved_roll_numbers:
					st["roll_no"] = saved_roll_numbers[st_id]

		frappe.cache().set_value(f"wof_olympiad_student_draft_{customer_name}_{academic_year}", payload)
		frappe.cache().set_value(f"wof_olympiad_student_draft_{customer_name}_{raw_year}", payload)

		try:
			customer_doc = frappe.get_doc("Customer", customer_name)
			total_students = totals.get("total_students", len(bsl.table_cbbz))
			total_entries = totals.get("total_entries", 0)
			total_batches = totals.get("total_batches", len(rosters))
			customer_doc.add_comment(
				"Info",
				f"WOF Olympiad Student List submitted: {total_students} students across {total_batches} batches with {total_entries} total competition entries ({academic_year})."
			)
		except Exception as e:
			frappe.log_error(frappe.get_traceback(), "WOF Olympiad Add Comment Error")

		return {
			"success": True,
			"name": bsl.name,
			"message": "WOF Olympiad Student list submitted and saved to Bulk Student List successfully",
			"roll_numbers": saved_roll_numbers,
			"totals": totals
		}

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Save WOF Olympiad Student List Error")
		return {"success": False, "message": str(e)}
	finally:
		frappe.flags.ignore_permissions = original_flag


@frappe.whitelist()
def save_wof_olympiad_student_draft():
	original_flag = frappe.flags.ignore_permissions
	try:
		frappe.flags.ignore_permissions = True
		data = frappe.request.get_json() or {}
		payload = json.loads(data.get("data", "{}")) if isinstance(data.get("data"), str) else data.get("data", {})

		school_info = payload.get("school_info", {})
		rosters = payload.get("rosters", {})
		customer_name = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
		if not customer_name:
			school_code = school_info.get("school_code")
			if school_code:
				customer_name = frappe.db.get_value("Customer", {"custom_ito_school_code": school_code})
		if not customer_name:
			customer_name = frappe.db.get_value("Customer", {"custom_is_wof": 1}, "name")

		if not customer_name:
			return {"success": False, "message": "Customer not found"}

		raw_year = school_info.get("academic_year", "")
		if not raw_year:
			raw_year = frappe.db.get_value("Customer", customer_name, "custom_current_academic_year") or DEFAULT_ACADEMIC_YEAR

		academic_year = normalize_academic_year(raw_year)

		if not frappe.db.exists("School Academic Year", academic_year):
			existing = frappe.db.get_value("School Academic Year", {}, "name", order_by="creation desc")
			if existing:
				academic_year = existing

		# Save or update unsubmitted draft in Bulk Student List doctype for WOF Olympiad
		bsl_name = frappe.db.get_value("Bulk Student List", {
			"customer": customer_name,
			"for_wof_olympiad": 1,
			"is_submitted": 0
		}, "name", order_by="creation desc")

		if bsl_name:
			bsl = frappe.get_doc("Bulk Student List", bsl_name)
			bsl.table_cbbz = []
		else:
			bsl = frappe.new_doc("Bulk Student List")
			bsl.customer = customer_name

		bsl.academic_year = academic_year
		bsl.for_wof_olympiad = 1
		bsl.for_wof_list = 0
		bsl.for_student = 0
		bsl.for_little_champ = 0
		bsl.is_submitted = 0

		# Fetch dynamic subjects configured for this customer
		dynamic_subjects = get_subjects_for_year(academic_year, 0, customer_name=customer_name)

		# Build lookup: normalized abbr/code/name -> real subject dict.
		# Driven entirely by the customer's actual configured subjects, so
		# any subject the school is configured for is recognized — nothing
		# is silently dropped just because it wasn't in a hardcoded map.
		subject_lookup = {}
		for sub in dynamic_subjects:
			s_abbr = (sub.get("abbr") or sub.get("shortName") or sub.get("code") or "").strip()
			s_code = (sub.get("code") or "").strip()
			s_name = (sub.get("name") or "").strip()

			for key in (s_abbr, s_code, s_name):
				if key:
					subject_lookup[key.strip().lower()] = sub

		# Append students to table_cbbz (Exam List CT, now with student_name, class, mobile_number)
		for batch_key, batch_data in rosters.items():
			students = []
			target_class = ""
			if isinstance(batch_data, dict):
				students = batch_data.get("students", [])
				target_class = map_class_to_erp(batch_data.get("class_grade") or batch_key.split('_')[0])
			elif isinstance(batch_data, list):
				students = batch_data
				target_class = map_class_to_erp(batch_key.split('_')[0])

			for st in students:
				student_name = (st.get("student_name") or st.get("name") or "").strip().upper()
				subs = st.get("subjects", {})
				if isinstance(subs, str):
					try:
						subs = json.loads(subs)
					except Exception:
						subs = {}

				if not student_name or not isinstance(subs, dict):
					continue

				submitted_mobile = (st.get("mobile") or st.get("mobile_number") or st.get("parent_mobile") or "").strip()

				for sub_key, sub_val in subs.items():
					is_checked = bool(sub_val) and str(sub_val).lower() not in ("false", "0", "")
					if not is_checked:
						continue

					matched = subject_lookup.get(str(sub_key).strip().lower())
					if not matched:
						frappe.log_error(
							f"Rejected unknown subject '{sub_key}' for student '{student_name}' "
							f"(customer={customer_name}, academic_year={academic_year})",
							"WOF Olympiad Draft - Invalid Subject"
						)
						continue

					subject_name = matched.get("name")
					subject_abbr = matched.get("abbr") or matched.get("shortName") or matched.get("code") or ""

					# Must be a real, existing School Subject record — never
					# trust the client-supplied name/abbr for storage.
					if not subject_name or not frappe.db.exists("School Subject", subject_name):
						continue

					bsl.append("table_cbbz", {
						"student_name": student_name,
						"school_subject": subject_name,
						"abbr": subject_abbr,
						"check_ptxn": 1,
						"class": target_class,
						"mobile_number": submitted_mobile,
					})

		if bsl.is_new():
			bsl.insert(ignore_permissions=True)
		else:
			bsl.save(ignore_permissions=True)

		# Cache draft in Redis
		try:
			cache_key = f"wof_olympiad_student_draft_{customer_name}_{academic_year}"
			frappe.cache().set_value(cache_key, json.dumps(payload))
		except Exception as e:
			frappe.log_error(frappe.get_traceback(), "Save WOF Olympiad Draft Cache Error")

		return {
			"success": True,
			"name": bsl.name,
			"message": "WOF Olympiad Student list draft saved to Bulk Student List successfully"
		}

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Save WOF Olympiad Student Draft Error")
		return {"success": False, "message": str(e)}
	finally:
		frappe.flags.ignore_permissions = original_flag


@frappe.whitelist()
def get_wof_olympiad_student_draft(academic_year=DEFAULT_ACADEMIC_YEAR):
	try:
		customer_name = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
		if not customer_name:
			customer_name = frappe.db.get_value("Customer", {"custom_is_wof": 1}, "name")

		if not customer_name:
			return {"success": False, "message": "Customer not found", "data": None}

		academic_year = (
			frappe.db.get_value("Customer", customer_name, "custom_current_academic_year")
			or academic_year
		)
		academic_year = normalize_academic_year(academic_year)
		registration_subject_counts = _get_wof_olympiad_registration_subject_counts(
			customer_name, academic_year
		)
		saved_data = frappe.cache().get_value(f"wof_olympiad_student_draft_{customer_name}_{academic_year}")
		if not saved_data:
			saved_data = frappe.cache().get_value(f"wof_olympiad_student_draft_{customer_name}_{DEFAULT_ACADEMIC_YEAR}")

		if not saved_data:
			# Fallback to database query for saved Bulk Student List with for_wof_olympiad=1
			bsl_name = frappe.db.get_value("Bulk Student List", {
				"customer": customer_name,
				"for_wof_olympiad": 1,
			}, "name", order_by="creation desc")

			if bsl_name:
				bsl = frappe.get_doc("Bulk Student List", bsl_name)
				rosters = {}
				for row in bsl.table_cbbz:
					row_class = row.get("class") or "1st"
					key = f"{row_class}_A"
					if key not in rosters:
						rosters[key] = {
							"class_grade": row_class,
							"section": "A",
							"offline_exam": 1,
							"online_exam": 0,
							"students": []
						}
					s_name = (row.student_name or row.get("name_of_student") or "").strip().upper()
					if not s_name:
						continue
					found_st = next((s for s in rosters[key]["students"] if (s.get("student_name") or s.get("name")) == s_name), None)
					if not found_st:
						found_st = {
							"id": f"row_{len(rosters[key]['students'])+1}",
							"student_name": s_name,
							"name": s_name,
							"mobile": row.get("mobile_number") or "",
							"subjects": {}
						}
						rosters[key]["students"].append(found_st)
					if row.abbr:
						found_st["subjects"][row.abbr.lower()] = True

				saved_data = {
					"school_info": {
						"school_name": customer_name,
						"academic_year": bsl.academic_year
					},
					"rosters": rosters
				}

		if isinstance(saved_data, str):
			try:
				saved_data = json.loads(saved_data)
			except json.JSONDecodeError:
				frappe.log_error(
					f"Invalid cached WOF Olympiad student draft for customer {customer_name}",
					"Get WOF Olympiad Student Draft Cache Error",
				)
				saved_data = None

		if not isinstance(saved_data, dict):
			if registration_subject_counts:
				saved_data = {
					"school_info": {
						"school_name": customer_name,
						"academic_year": academic_year,
					},
					"rosters": {},
				}
			else:
				return {"success": True, "data": None}

		saved_data["registration_subject_counts"] = registration_subject_counts

		# Enrich with roll_no and mobile from Registered Students (class-aware)
		if frappe.db.exists("DocType", "Registered Students"):
			try:
				registered_students = frappe.get_all(
					"Registered Students",
					filters={"school": customer_name, "not_registered": 0},
					fields=["student_name", "roll_no", "class", "mobile_number"],
				)
				roll_number_by_student = {}
				mobile_by_student = {}
				for record in registered_students:
					s_name = (record.student_name or "").strip().upper()
					s_class = str(record.get("class") or "").strip()
					if s_name and s_class:
						roll_number_by_student[(s_class, s_name)] = record.roll_no or ""
						if record.mobile_number:
							mobile_by_student[(s_class, s_name)] = str(record.mobile_number).strip()

				rosters_dict = saved_data.get("rosters") or {}
				for b_key, b_val in rosters_dict.items():
					if isinstance(b_val, dict):
						b_class = map_class_to_erp(b_val.get("class_grade") or b_key.split("_")[0])
						st_list = b_val.get("students", [])
					elif isinstance(b_val, list):
						b_class = map_class_to_erp(b_key.split("_")[0])
						st_list = b_val
					else:
						st_list = []
						b_class = ""

					for st in st_list:
						st_name = (st.get("student_name") or st.get("name") or "").strip().upper()
						r_no = roll_number_by_student.get((b_class, st_name))
						m_no = mobile_by_student.get((b_class, st_name))
						if not r_no:
							r_no = roll_number_by_student.get((str(b_class).zfill(2), st_name))
						if not m_no:
							m_no = mobile_by_student.get((str(b_class).zfill(2), st_name))
						if r_no:
							st["roll_no"] = r_no
						if m_no and not st.get("mobile"):
							st["mobile"] = m_no
			except Exception:
				frappe.log_error(frappe.get_traceback(), "Get WOF Olympiad Student Draft - Roll No & Mobile Enrich Error")

		return {"success": True, "data": saved_data}

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Get WOF Olympiad Student Draft Error")
		return {"success": False, "message": str(e), "data": None}


# ==================== WOF TEACHER ENTRY APIS ====================

HONORARIUM_SLABS_LIST = [
	{"label": "0 - 100", "amount": 0, "recognition": "Certificate of Appreciation"},
	{"label": "101 - 249", "amount": 1000, "recognition": "₹1,000 + Certificate"},
	{"label": "250 - 499", "amount": 2000, "recognition": "₹2,000 + Certificate"},
	{"label": "500 - 749", "amount": 3500, "recognition": "₹3,500 + Certificate"},
	{"label": "750 - 999", "amount": 5000, "recognition": "₹5,000 + Certificate"},
	{"label": "1,000 - 1,249", "amount": 7500, "recognition": "₹7,500 + Certificate"},
	{"label": "1,250 - 1,499", "amount": 10000, "recognition": "₹10,000 + Certificate"},
	{"label": "1,500 - 1,749", "amount": 13000, "recognition": "₹13,000 + Certificate"},
	{"label": "1,750 - 1,999", "amount": 15000, "recognition": "₹15,000 + Certificate"},
	{"label": "2,000 - 2,499", "amount": 20000, "recognition": "₹20,000 + Certificate"},
	{"label": "2,500 - 4,999", "amount": 25000, "recognition": "₹25,000 + Certificate"},
	{"label": "5,000 & Above", "amount": 30000, "recognition": "₹30,000 + Certificate"},
]


# ==============================================================================
# SECTION 8: WOF ART TEACHER & COORDINATOR ENTRY FORM APIS
# ==============================================================================

def ensure_state_exists(state_name):
	if not state_name:
		return None
	state_name = state_name.strip()
	if not frappe.db.exists("State", state_name):
		matched = frappe.db.get_value("State", {"name": ["like", state_name]})
		if matched:
			return matched
		try:
			s_doc = frappe.get_doc({"doctype": "State", "name": state_name})
			s_doc.insert(ignore_permissions=True)
			return s_doc.name
		except Exception:
			pass
	return state_name


def create_or_update_teacher_address(teacher_doc, teacher_info, customer_name):
	if not teacher_info:
		return None

	address_title = f"{teacher_doc.name1} - {customer_name}"
	address_name = frappe.db.get_value("Address", {"address_title": address_title})
	if not address_name:
		existing = frappe.db.sql("""
			SELECT parent FROM `tabDynamic Link`
			WHERE link_doctype = 'Teacher' AND link_name = %s
			LIMIT 1
		""", (teacher_doc.name,), as_dict=True)
		if existing:
			address_name = existing[0].parent

	if address_name:
		address = frappe.get_doc("Address", address_name)
	else:
		address = frappe.new_doc("Address")
		address.address_title = address_title
		address.address_type = "Personal"
		address.append("links", {
			"link_doctype": "Teacher",
			"link_name": teacher_doc.name
		})
		address.append("links", {
			"link_doctype": "Customer",
			"link_name": customer_name
		})

	address_line = (teacher_info.get("address") or "").strip()
	address.address_line1 = address_line if address_line else (teacher_info.get("city") or "Address")
	address.city = (teacher_info.get("city") or "").strip()

	state_val = (teacher_info.get("state") or "").strip()
	if state_val:
		state_val = ensure_state_exists(state_val)
		address.state = state_val

	address.pincode = (teacher_info.get("pincode") or "").strip()
	address.country = "India"
	address.phone = (teacher_info.get("mobile") or "").strip()
	address.email_id = (teacher_info.get("email") or "").strip()

	if hasattr(address, "custom_district") and teacher_info.get("district"):
		address.custom_district = (teacher_info.get("district") or "").strip()
	if hasattr(address, "custom_taluka") and teacher_info.get("taluka"):
		address.custom_taluka = (teacher_info.get("taluka") or "").strip()

	if address.is_new():
		address.insert(ignore_permissions=True)
	else:
		address.save(ignore_permissions=True)

	teacher_doc.new_address = address.name
	teacher_doc.save(ignore_permissions=True)
	return address.name


@frappe.whitelist()
def save_wof_teacher_entry():
	original_flag = frappe.flags.ignore_permissions
	try:
		frappe.flags.ignore_permissions = True
		data = frappe.request.get_json() or {}
		payload = json.loads(data.get("data", "{}")) if isinstance(data.get("data"), str) else data.get("data", {})

		teacher_info = payload.get("teacher_info", {})
		school_info = payload.get("school_info", {})
		financial_ledger = payload.get("financial_ledger", {})
		honorarium_slab = payload.get("honorarium_slab", {})
		form_date = payload.get("form_date") or frappe.utils.today()

		# Resolve Customer
		customer_name = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
		if not customer_name:
			school_code = school_info.get("school_code")
			if school_code:
				customer_name = frappe.db.get_value("Customer", {"custom_ito_school_code": school_code})

		if not customer_name:
			return {"success": False, "message": "Customer/School account not found for current session."}

		customer_doc = frappe.get_doc("Customer", customer_name)

		# Ensure School Subject exists
		ensure_subject_exists("Art Teacher / Coordinator")

		teacher_name = (teacher_info.get("name") or "").strip().upper()
		teacher_email = (teacher_info.get("email") or "").strip()
		if not teacher_name:
			return {"success": False, "message": "Art Teacher / Coordinator Name is required."}

		# Check existing Teacher by email_id ONLY (different email always creates a new teacher)
		existing_teacher_name = None
		if teacher_email:
			existing_teacher_name = frappe.db.get_value("Teacher", {"email_id": teacher_email})

		if existing_teacher_name:
			teacher_doc = frappe.get_doc("Teacher", existing_teacher_name)
		else:
			teacher_doc = frappe.new_doc("Teacher")

		full_address = ", ".join(filter(None, [
			(teacher_info.get("address") or "").strip(),
			(teacher_info.get("city") or "").strip(),
			(teacher_info.get("taluka") or "").strip(),
			(teacher_info.get("district") or "").strip(),
			(teacher_info.get("state") or "").strip(),
			(teacher_info.get("pincode") or "").strip()
		]))

		teacher_doc.name1 = teacher_name
		teacher_doc.date_of_birth = teacher_info.get("dob") or "1990-01-01"
		teacher_doc.phone_number = (teacher_info.get("mobile") or "").strip()
		teacher_doc.email_id = teacher_email
		teacher_doc.school_name = customer_doc.name
		teacher_doc.customer_reference = customer_doc.name
		teacher_doc.status = "Active"
		teacher_doc.experience = "Experienced"
		teacher_doc.subject = "Art Teacher / Coordinator"
		teacher_doc.address = full_address
		teacher_doc.wof_teacher = 1

		if teacher_doc.is_new():
			teacher_doc.insert(ignore_permissions=True)
		else:
			teacher_doc.save(ignore_permissions=True)

		# Create / update Address document for teacher and link
		create_or_update_teacher_address(teacher_doc, teacher_info, customer_doc.name)

		# Sync with Customer custom_school_teacher_details table
		existing_row = None
		for row in customer_doc.custom_school_teacher_details:
			if row.name1 == teacher_doc.name or (teacher_email and getattr(row, "email_id", "") == teacher_email):
				existing_row = row
				break

		if existing_row:
			existing_row.name1 = teacher_doc.name
			existing_row.date_of_birth = teacher_doc.date_of_birth
			existing_row.phone_number = teacher_doc.phone_number
			existing_row.status = teacher_doc.status
			existing_row.email_id = teacher_doc.email_id
			existing_row.subject = teacher_doc.subject
			existing_row.experience = teacher_doc.experience
		else:
			customer_doc.append("custom_school_teacher_details", {
				"name1": teacher_doc.name,
				"date_of_birth": teacher_doc.date_of_birth,
				"phone_number": teacher_doc.phone_number,
				"status": teacher_doc.status,
				"email_id": teacher_doc.email_id,
				"subject": teacher_doc.subject,
				"experience": teacher_doc.experience
			})
		customer_doc.save(ignore_permissions=True)

		# Check if an unsubmitted Teacher Entry exists (is_submitted == 0) to update, otherwise create new
		entry_doc = None
		entry_name_from_payload = payload.get("entry_name")
		if entry_name_from_payload and frappe.db.exists("Teacher Entry", entry_name_from_payload):
			cand = frappe.get_doc("Teacher Entry", entry_name_from_payload)
			if cand.is_submitted == 0:
				entry_doc = cand
				entry_doc.entries = []

		if not entry_doc:
			existing_entry_name = frappe.db.get_value("Teacher Entry", {
				"customer": customer_doc.name,
				"is_submitted": 0
			}, "name", order_by="creation desc")

			if existing_entry_name:
				entry_doc = frappe.get_doc("Teacher Entry", existing_entry_name)
				entry_doc.entries = []
			else:
				entry_doc = frappe.new_doc("Teacher Entry")
				entry_doc.customer = customer_doc.name

		entry_doc.customer_name = customer_doc.customer_name
		entry_doc.coordinator_name = teacher_doc.name
		entry_doc.city = (teacher_info.get("city") or "").strip()
		entry_doc.pin_code = (teacher_info.get("pincode") or "").strip()
		entry_doc.dob = teacher_doc.date_of_birth
		entry_doc.email_id = teacher_doc.email_id
		entry_doc.address = (teacher_info.get("address") or "").strip()

		state_val = (teacher_info.get("state") or "").strip()
		if state_val:
			state_val = ensure_state_exists(state_val)
			entry_doc.state = state_val

		entry_doc.district = (teacher_info.get("district") or "").strip()
		entry_doc.mobile = teacher_doc.phone_number
		entry_doc.no_of_students = cint(financial_ledger.get("studentCount") or 0)
		entry_doc.registration_amount = flt(financial_ledger.get("totalRegistrationAmount") or 0)
		entry_doc.amount_payable = flt(financial_ledger.get("totalPayableAmountToWof") or financial_ledger.get("amountPayableToWof") or 0)
		entry_doc.is_submitted = 1

		# Populate entries child table (Teacher Entry CT)
		selected_amount = honorarium_slab.get("amount")
		selected_label = honorarium_slab.get("label") or ""

		for slab in HONORARIUM_SLABS_LIST:
			is_selected = (slab["amount"] == selected_amount) or (slab["label"] == selected_label)
			entry_doc.append("entries", {
				"total_participants": slab["label"],
				"recognition_and_honorarium": slab["recognition"],
				"select": 1 if is_selected else 0
			})

		if entry_doc.is_new():
			entry_doc.insert(ignore_permissions=True)
		else:
			entry_doc.save(ignore_permissions=True)

		# Clear teacher draft cache
		raw_year = school_info.get("academic_year", DEFAULT_ACADEMIC_YEAR)
		try:
			frappe.cache().delete_value(f"wof_teacher_draft_{customer_name}_{raw_year}")
			frappe.cache().delete_value(f"wof_teacher_draft_{customer_name}_{DEFAULT_ACADEMIC_YEAR}")
		except Exception:
			pass

		# Log comment on customer
		try:
			customer_doc.add_comment(
				"Info",
				f"Teacher Entry submitted ({entry_doc.name}): Coordinator {teacher_doc.name1} ({teacher_doc.phone_number}), Students: {entry_doc.no_of_students}, Amount Payable: ₹{entry_doc.amount_payable}."
			)
		except Exception:
			pass

		return {
			"success": True,
			"message": "Art Teacher & Coordinator Entry Form submitted successfully!",
			"teacher_name": teacher_doc.name,
			"entry_name": entry_doc.name
		}

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Save WOF Teacher Entry Error")
		return {"success": False, "message": str(e)}
	finally:
		frappe.flags.ignore_permissions = original_flag


@frappe.whitelist()
def save_wof_teacher_draft():
	original_flag = frappe.flags.ignore_permissions
	try:
		frappe.flags.ignore_permissions = True
		data = frappe.request.get_json() or {}
		payload = json.loads(data.get("data", "{}")) if isinstance(data.get("data"), str) else data.get("data", {})

		teacher_info = payload.get("teacher_info", {})
		school_info = payload.get("school_info", {})
		financial_ledger = payload.get("financial_ledger", {})
		honorarium_slab = payload.get("honorarium_slab", {})
		form_date = payload.get("form_date") or frappe.utils.today()

		customer_name = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
		if not customer_name:
			school_code = school_info.get("school_code")
			if school_code:
				customer_name = frappe.db.get_value("Customer", {"custom_ito_school_code": school_code})

		if not customer_name:
			return {"success": False, "message": "Customer not found"}

		customer_doc = frappe.get_doc("Customer", customer_name)
		raw_year = school_info.get("academic_year", DEFAULT_ACADEMIC_YEAR)

		teacher_name = (teacher_info.get("name") or "").strip().upper()
		teacher_email = (teacher_info.get("email") or "").strip()
		teacher_doc = None
		if teacher_name:
			ensure_subject_exists("Art Teacher / Coordinator")
			# Check existing Teacher by email_id ONLY
			existing_teacher_name = None
			if teacher_email:
				existing_teacher_name = frappe.db.get_value("Teacher", {"email_id": teacher_email})

			if existing_teacher_name:
				teacher_doc = frappe.get_doc("Teacher", existing_teacher_name)
			else:
				teacher_doc = frappe.new_doc("Teacher")

			full_address = ", ".join(filter(None, [
				(teacher_info.get("address") or "").strip(),
				(teacher_info.get("city") or "").strip(),
				(teacher_info.get("taluka") or "").strip(),
				(teacher_info.get("district") or "").strip(),
				(teacher_info.get("state") or "").strip(),
				(teacher_info.get("pincode") or "").strip()
			]))

			teacher_doc.name1 = teacher_name
			teacher_doc.date_of_birth = teacher_info.get("dob") or "1990-01-01"
			teacher_doc.phone_number = (teacher_info.get("mobile") or "").strip()
			teacher_doc.email_id = teacher_email
			teacher_doc.school_name = customer_doc.name
			teacher_doc.customer_reference = customer_doc.name
			teacher_doc.status = "Active"
			teacher_doc.experience = "Experienced"
			teacher_doc.subject = "Art Teacher / Coordinator"
			teacher_doc.address = full_address
			teacher_doc.wof_teacher = 1

			if teacher_doc.is_new():
				teacher_doc.insert(ignore_permissions=True)
			else:
				teacher_doc.save(ignore_permissions=True)

			# Create / update Address document for teacher and link
			create_or_update_teacher_address(teacher_doc, teacher_info, customer_doc.name)

			# Sync with Customer custom_school_teacher_details table
			existing_row = None
			for row in customer_doc.custom_school_teacher_details:
				if row.name1 == teacher_doc.name:
					existing_row = row
					break

			if existing_row:
				existing_row.date_of_birth = teacher_doc.date_of_birth
				existing_row.phone_number = teacher_doc.phone_number
				existing_row.status = teacher_doc.status
				existing_row.email_id = teacher_doc.email_id
				existing_row.subject = teacher_doc.subject
				existing_row.experience = teacher_doc.experience
			else:
				customer_doc.append("custom_school_teacher_details", {
					"name1": teacher_doc.name,
					"date_of_birth": teacher_doc.date_of_birth,
					"phone_number": teacher_doc.phone_number,
					"status": teacher_doc.status,
					"email_id": teacher_doc.email_id,
					"subject": teacher_doc.subject,
					"experience": teacher_doc.experience
				})
			customer_doc.save(ignore_permissions=True)

		# Save or update unsubmitted draft in Teacher Entry doctype
		existing_entry_name = frappe.db.get_value("Teacher Entry", {
			"customer": customer_doc.name,
			"is_submitted": 0
		}, "name", order_by="creation desc")

		if existing_entry_name:
			entry_doc = frappe.get_doc("Teacher Entry", existing_entry_name)
			entry_doc.entries = []
		else:
			entry_doc = frappe.new_doc("Teacher Entry")
			entry_doc.customer = customer_doc.name

		entry_doc.customer_name = customer_doc.customer_name
		if teacher_doc:
			entry_doc.coordinator_name = teacher_doc.name
		entry_doc.city = (teacher_info.get("city") or "").strip()
		entry_doc.pin_code = (teacher_info.get("pincode") or "").strip()
		entry_doc.dob = teacher_info.get("dob") or (teacher_doc.date_of_birth if teacher_doc else None)
		entry_doc.email_id = (teacher_info.get("email") or "").strip() or (teacher_doc.email_id if teacher_doc else None)
		entry_doc.address = (teacher_info.get("address") or "").strip()

		state_val = (teacher_info.get("state") or "").strip()
		if state_val:
			state_val = ensure_state_exists(state_val)
			entry_doc.state = state_val

		entry_doc.district = (teacher_info.get("district") or "").strip()
		entry_doc.mobile = (teacher_info.get("mobile") or "").strip() or (teacher_doc.phone_number if teacher_doc else None)
		entry_doc.no_of_students = cint(financial_ledger.get("studentCount") or 0)
		entry_doc.registration_amount = flt(financial_ledger.get("totalRegistrationAmount") or 0)
		entry_doc.amount_payable = flt(financial_ledger.get("totalPayableAmountToWof") or financial_ledger.get("amountPayableToWof") or 0)
		entry_doc.is_submitted = 0

		# Populate entries child table (Teacher Entry CT)
		selected_amount = honorarium_slab.get("amount")
		selected_label = honorarium_slab.get("label") or ""

		for slab in HONORARIUM_SLABS_LIST:
			is_selected = (slab["amount"] == selected_amount) or (slab["label"] == selected_label)
			entry_doc.append("entries", {
				"total_participants": slab["label"],
				"recognition_and_honorarium": slab["recognition"],
				"select": 1 if is_selected else 0
			})

		if entry_doc.is_new():
			entry_doc.insert(ignore_permissions=True)
		else:
			entry_doc.save(ignore_permissions=True)

		frappe.cache().set_value(f"wof_teacher_draft_{customer_name}_{raw_year}", payload)
		frappe.cache().set_value(f"wof_teacher_draft_{customer_name}_{DEFAULT_ACADEMIC_YEAR}", payload)

		return {
			"success": True,
			"name": entry_doc.name,
			"message": "Teacher entry draft saved successfully"
		}

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Save WOF Teacher Draft Error")
		return {"success": False, "message": str(e)}
	finally:
		frappe.flags.ignore_permissions = original_flag


@frappe.whitelist()
def get_wof_teacher_draft(academic_year=DEFAULT_ACADEMIC_YEAR):
	try:
		customer_name = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
		if not customer_name:
			return {"success": False, "message": "Customer not found", "data": None}

		# 1. Check Redis cache first
		cached_draft = frappe.cache().get_value(f"wof_teacher_draft_{customer_name}_{academic_year}")
		if not cached_draft:
			cached_draft = frappe.cache().get_value(f"wof_teacher_draft_{customer_name}_{DEFAULT_ACADEMIC_YEAR}")
		if cached_draft:
			return {
				"success": True,
				"data": cached_draft
			}

		# 2. Check Teacher Entry doctype for unsubmitted draft record
		draft_entry_name = frappe.db.get_value("Teacher Entry", {
			"customer": customer_name,
			"is_submitted": 0
		}, "name", order_by="creation desc")

		if not draft_entry_name:
			return {
				"success": True,
				"data": None
			}

		te = frappe.get_doc("Teacher Entry", draft_entry_name)

		# Resolve coordinator name and address safely
		teacher_name = te.get("coordinator_name") or ""
		teacher_address = te.get("address") or ""
		teacher_mobile = te.get("mobile") or ""
		teacher_email = te.get("email_id") or ""
		teacher_dob = str(te.get("dob")) if te.get("dob") else ""

		if teacher_name and frappe.db.exists("Teacher", teacher_name):
			t_doc = frappe.get_doc("Teacher", teacher_name)
			if t_doc.get("name1"):
				teacher_name = t_doc.get("name1")
			if t_doc.get("phone_number"):
				teacher_mobile = t_doc.get("phone_number")
			if t_doc.get("email_id"):
				teacher_email = t_doc.get("email_id")
			if t_doc.get("date_of_birth"):
				teacher_dob = str(t_doc.get("date_of_birth"))
			if t_doc.get("address"):
				teacher_address = t_doc.get("address")
			elif t_doc.get("new_address") and frappe.db.exists("Address", t_doc.get("new_address")):
				addr_line = frappe.db.get_value("Address", t_doc.get("new_address"), "address_line1")
				if addr_line:
					teacher_address = addr_line

		# If teacher_address is an Address DocName, extract address_line1
		if teacher_address and frappe.db.exists("Address", teacher_address):
			addr_line = frappe.db.get_value("Address", teacher_address, "address_line1")
			if addr_line:
				teacher_address = addr_line

		selected_slab_amount = 0
		selected_slab_label = ""
		selected_slab_rec = ""

		for e in te.entries:
			if e.select:
				selected_slab_label = e.total_participants or ""
				selected_slab_rec = e.recognition_and_honorarium or ""
				# Find matching amount from HONORARIUM_SLABS_LIST
				for slab in HONORARIUM_SLABS_LIST:
					if slab["label"] == selected_slab_label:
						selected_slab_amount = slab["amount"]
						break
				break

		reconstructed = {
			"entry_name": te.name,
			"teacher_info": {
				"name": teacher_name,
				"address": teacher_address,
				"city": te.city or "",
				"state": te.state or "",
				"taluka": "",
				"district": te.district or "",
				"pincode": te.pin_code or "",
				"mobile": teacher_mobile,
				"dob": teacher_dob,
				"email": teacher_email,
			},
			"school_info": {
				"academic_year": academic_year,
			},
			"honorarium_slab": {
				"amount": selected_slab_amount,
				"label": selected_slab_label,
				"recognition": selected_slab_rec,
			},
			"financial_ledger": {
				"studentCount": te.no_of_students or 0,
				"totalRegistrationAmount": te.registration_amount or 0,
				"amountPayableToWof": te.amount_payable or 0,
				"honorariumAmount": selected_slab_amount,
				"totalPayableAmountToWof": te.amount_payable or 0,
			}
		}

		return {
			"success": True,
			"data": reconstructed
		}

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Get WOF Teacher Draft Error")
		return {"success": False, "message": str(e), "data": None}


# ==================== DYNAMIC REGISTRATION FEE API ====================

@frappe.whitelist(allow_guest=True)
def get_registration_fee(form_name="Little Champ Registration"):
	"""
	Fetch dynamic registration fee strictly from Item where custom_is_registration_item=1 and custom_form_name=form_name.
	Returns rate_inr and rate_usd from the corresponding Item Price or Item standard_rate.
	"""
	try:
		item = frappe.db.get_value(
			"Item",
			{"custom_is_registration_item": 1, "custom_form_name": form_name, "disabled": 0},
			["name", "item_code", "item_name", "standard_rate"],
			as_dict=True
		)

		if not item and form_name == "WOF Olympiad":
			item = frappe.db.get_value(
				"Item",
				{"name": "ITO-WOF Olympiad Fee", "disabled": 0},
				["name", "item_code", "item_name", "standard_rate"],
				as_dict=True
			)

		if not item and form_name in ["WOF Registration", "Chitrakala Registration"]:
			item = frappe.db.get_value(
				"Item",
				{"name": "ITO-WOF Registration Fee", "disabled": 0},
				["name", "item_code", "item_name", "standard_rate"],
				as_dict=True
			)

		if not item and form_name == "Student Portal Registration":
			item = frappe.db.get_value(
				"Item",
				{"item_name": ["like", "%Student Portal Registration%"], "disabled": 0},
				["name", "item_code", "item_name", "standard_rate"],
				as_dict=True
			)

		rate_inr = None
		rate_usd = None
		custom_retention = 0.0
		item_code = ""
		item_name = ""

		if item:
			item_code = item.get("name") or item.get("item_code")
			item_name = item.get("item_name") or item_code

			try:
				ret_val = frappe.db.get_value("Item", item_code, "custom_retention")
				if ret_val is not None and ret_val != "":
					custom_retention = flt(ret_val)
			except Exception:
				pass

			# Fetch active Item Price for INR and USD
			prices = frappe.get_all(
				"Item Price",
				filters={"item_code": item_code, "selling": 1},
				fields=["price_list_rate", "currency"],
				order_by="modified desc"
			)
			for p in prices:
				if p.currency == "INR" and rate_inr is None:
					rate_inr = flt(p.price_list_rate)
				elif p.currency == "USD" and rate_usd is None:
					rate_usd = flt(p.price_list_rate)

			if rate_inr is None:
				any_inr = frappe.db.get_value("Item Price", {"item_code": item_code, "currency": "INR"}, "price_list_rate", order_by="modified desc")
				if any_inr is not None:
					rate_inr = flt(any_inr)

			if rate_inr is None:
				any_price = frappe.db.get_value("Item Price", {"item_code": item_code}, "price_list_rate", order_by="modified desc")
				if any_price is not None:
					rate_inr = flt(any_price)

			if rate_usd is None:
				any_usd = frappe.db.get_value("Item Price", {"item_code": item_code, "currency": "USD"}, "price_list_rate", order_by="modified desc")
				if any_usd is not None:
					rate_usd = flt(any_usd)

			if rate_inr is None and item.get("standard_rate") and flt(item.get("standard_rate")) > 0:
				rate_inr = flt(item.get("standard_rate"))

		return {
			"success": True,
			"item_code": item_code,
			"item_name": item_name,
			"rate_inr": flt(rate_inr) if rate_inr is not None else 0.0,
			"rate_usd": flt(rate_usd) if rate_usd is not None else 0.0,
			"custom_retention": flt(custom_retention),
		}

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Get Registration Fee Error")
		return {
			"success": False,
			"message": str(e),
			"rate_inr": 0.0,
			"rate_usd": 0.0,
			"custom_retention": 0.0
		}


# ==============================================================================
# SECTION 9: WOF SCHOOL REGISTRATION FORM APIS
# ==============================================================================

@frappe.whitelist()
def save_wof_school_registration(registration_data=None):
	original_ignore_permissions = frappe.flags.ignore_permissions
	try:
		frappe.flags.ignore_permissions = True
		if not registration_data:
			json_data = frappe.request.get_json() or {}
			registration_data = json_data.get("data") or json_data

		data = json.loads(registration_data) if isinstance(registration_data, str) else registration_data

		school_info = data.get("school_info", {})
		gstin = (school_info.get("gst_no") or "").strip().upper()
		if gstin and len(gstin) != 15:
			gstin = ""
		school_info["gst_no"] = gstin

		if not school_info.get("school_code") and school_info.get("ito_school_code"):
			school_info["school_code"] = school_info.get("ito_school_code")

		customer = create_or_update_customer(school_info)
		customer_doc = frappe.get_doc("Customer", customer)
		if hasattr(customer_doc, "custom_is_wof"):
			customer_doc.custom_is_wof = 1
		if hasattr(customer_doc, "custom_registration_date"):
			customer_doc.custom_registration_date = frappe.utils.nowdate()
		customer_doc.save(ignore_permissions=True)
		frappe.db.set_value("Customer", customer, {
			"custom_is_wof": 1,
			"custom_registration_date": frappe.utils.nowdate(),
			# The WOF form's own submitted marker; custom_registration_date is shared with Chitrakala.
			"custom_wof_registration_date": frappe.utils.nowdate(),
		}, update_modified=False)

		create_or_update_address(customer, school_info)

		coordinators_data = data.get("coordinators", {})
		principal = coordinators_data.get("principal") or coordinators_data.get("head_master_principal")
		if principal:
			create_or_update_principal(principal, customer)

		# Create/update teachers with WOF flag
		create_or_update_wof_coordinators(coordinators_data, customer)

		# WOF Exam summary rows: counts come from the saved student list, the browser only supplies
		# teacher name, WhatsApp number and exam date.
		from ito_customization.ito_customization import school_student_list as ssl

		exams_data = data.get("exams", {})
		if exams_data or ssl.get_fee_basis(customer)["has_list"]:
			ssl.sync_exam_summary(customer, exams_data)

		# Payment comment
		payment = dict(data.get("payment") or {})
		payment["total_students"] = _count_wof_registration_students(exams_data)
		mode = payment.get("mode")
		if mode in ("dd", "neft", "cash", "upi"):
			from ito_customization.ito_customization.manual_registration_invoice import (
				create_or_update_manual_registration_invoice,
			)

			invoice_name = create_or_update_manual_registration_invoice(
				customer, payment, form_name="WOF Olympiad"
			)
			customer_doc.add_comment(
				"Info",
				f"WOF School Registration fee reported via {mode}: Total Students: {payment.get('total_students')}, Workbooks: {payment.get('total_workbooks')}, Grand Total: {payment.get('grand_total_payable')}. Draft Sales Invoice: {invoice_name}"
			)

		# Clear cache
		raw_year = data.get("academic_year", DEFAULT_ACADEMIC_YEAR)
		try:
			frappe.cache().delete_value(f"wof_school_reg_draft_{customer}_{raw_year}")
			frappe.cache().delete_value(f"wof_school_reg_draft_{customer}_{DEFAULT_ACADEMIC_YEAR}")
		except Exception:
			pass

		return {"success": True, "customer": customer}

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "WOF School Registration Error")
		return {"success": False, "message": str(e)}
	finally:
		frappe.flags.ignore_permissions = original_ignore_permissions


def create_or_update_wof_coordinators(coordinators, customer_name):
	customer = frappe.get_doc("Customer", customer_name)

	ensure_subject_exists("Principal")
	ensure_subject_exists("Overall Coordinator")

	# Clean existing child table rows in database for this customer
	frappe.db.delete("Teachers Details", {"parent": customer.name})
	customer.set("custom_school_teacher_details", [])

	processed_teacher_names = set()

	for role_key, coordinator in coordinators.items():
		if not coordinator.get("name"):
			continue

		role_text = (coordinator.get("role") or "").strip()
		subject = None

		if "principal" in role_text.lower() or "principal" in role_key.lower():
			subject = "Principal"
		elif "overall" in role_text.lower() or "overall" in role_key.lower():
			subject = "Overall Coordinator"
		elif coordinator.get("subject"):
			subject = coordinator.get("subject")
		elif role_text.endswith(" In-charge"):
			subject = role_text[:-10].strip()
		elif role_text.endswith(" Coordinator"):
			subject = role_text[:-12].strip()
		else:
			subject = role_text

		subject = canonical_subject(subject)
		if subject and not frappe.db.exists("School Subject", subject):
			ensure_subject_exists(subject)

		teacher_name = frappe.db.get_value("Teacher", {
			"name1": coordinator.get("name"),
			"customer_reference": customer.name
		})
		if not teacher_name and coordinator.get("email"):
			teacher_name = frappe.db.get_value("Teacher", {
				"email_id": coordinator.get("email").strip().lower()
			})

		if teacher_name:
			teacher = frappe.get_doc("Teacher", teacher_name)
		else:
			teacher = frappe.new_doc("Teacher")

		teacher.name1 = (coordinator.get("name") or "").strip()
		teacher.phone_number = (coordinator.get("mobile") or "").strip()
		teacher.email_id = (coordinator.get("email") or "").strip().lower()
		teacher.date_of_birth = coordinator.get("dob") or "1990-01-01"
		teacher.subject = subject or "Other"
		teacher.status = "Active"
		teacher.experience = "Experienced"
		teacher.customer_reference = customer.name
		teacher.school_name = customer.name
		teacher.wof_teacher = 1

		if teacher.is_new():
			teacher.insert(ignore_permissions=True)
		else:
			teacher.save(ignore_permissions=True)

		if teacher.name in processed_teacher_names:
			continue
		processed_teacher_names.add(teacher.name)

		# Ensure no orphaned Teachers Details record exists with this name before append
		if frappe.db.exists("Teachers Details", teacher.name):
			frappe.db.delete("Teachers Details", {"name": teacher.name})

		customer.append("custom_school_teacher_details", {
			"name1": teacher.name,
			"date_of_birth": teacher.date_of_birth,
			"phone_number": teacher.phone_number,
			"status": teacher.status,
			"email_id": teacher.email_id,
			"subject": teacher.subject,
			"experience": teacher.experience
		})

	customer.save(ignore_permissions=True)


def _count_wof_registration_students(exams_data):
	total_students = 0
	for subject_data in (exams_data or {}).values():
		if isinstance(subject_data, list):
			total_students += sum(cint(row.get("students") or 0) for row in subject_data)
		elif isinstance(subject_data, dict):
			rows = subject_data.get("rows") or {}
			total_students += sum(
				cint(row.get("students") or 0) for row in rows.values() if isinstance(row, dict)
			)
	return total_students


def save_wof_exams_summary(customer, exams_data):
	academic_year = frappe.db.get_value(
		"Customer", customer, "custom_current_academic_year"
	)
	if academic_year:
		academic_year = normalize_academic_year(academic_year)
	yed_filters = {"docstatus": 1, "is_little_champ": 0}
	if academic_year:
		yed_filters["academic_year"] = academic_year_filter(academic_year)
	yed_name = frappe.db.get_value(
		"Yearly Exam Date", yed_filters, "name", order_by="creation desc"
	)
	if not yed_name:
		yed_name = (
			frappe.db.get_value("Yearly Exam Date", {"docstatus": 1}, "name", order_by="creation desc")
			or frappe.db.get_value("Yearly Exam Date", {}, "name", order_by="creation desc")
		)

	es_name = frappe.db.get_value(
		"Exams Summary",
		{"customer": customer, "is_little_champ": 0, "is_wof": 1},
	)
	if not es_name:
		es_doc = frappe.new_doc("Exams Summary")
		es_doc.naming_series = "ES-.#####."
		es_doc.customer = customer
		es_doc.is_little_champ = 0
		es_doc.is_wof = 1
		if yed_name:
			es_doc.exam_detail = yed_name
		else:
			# Fallback: create a dummy Yearly Exam Date if none exists
			yed_doc = frappe.new_doc("Yearly Exam Date")
			yed_doc.academic_year = normalize_academic_year()
			yed_doc.insert(ignore_permissions=True)
			es_doc.exam_detail = yed_doc.name
		es_doc.insert(ignore_permissions=True)
		es_name = es_doc.name

	if es_name:
		es_doc = frappe.get_doc("Exams Summary", es_name)
		es_doc.is_little_champ = 0
		es_doc.is_wof = 1
		if yed_name:
			es_doc.exam_detail = yed_name
		es_doc.exam_summary = []

		for subj_key, subj_val in exams_data.items():
			resolved_subj = resolve_school_subject_name(subj_key)
			if isinstance(subj_val, list):
				for row in subj_val:
					num_students = cint(row.get("students") or 0)
					if num_students > 0 or row.get("teacher_name") or row.get("class"):
						es_doc.append("exam_summary", {
							"subject": resolved_subj,
							"class": str(row.get("class") or ""),
							"teacher_name": row.get("teacher_name") or "",
							"whatsapp_no": row.get("whatsapp") or "",
							"no_of_students": num_students,
							"slot_date": row.get("slot_date") or ""
						})
			elif isinstance(subj_val, dict):
				raw_name = subj_val.get("name") or subj_key
				resolved_subj_dict = resolve_school_subject_name(raw_name)
				rows_dict = subj_val.get("rows") or {}
				slot_date = subj_val.get("selected_date") or ""
				for cls_key, row in rows_dict.items():
					num_students = cint(row.get("students") or 0)
					if num_students > 0 or row.get("teacher_name"):
						es_doc.append("exam_summary", {
							"subject": resolved_subj_dict,
							"class": cls_key,
							"teacher_name": row.get("teacher_name") or "",
							"whatsapp_no": row.get("whatsapp") or "",
							"no_of_students": num_students,
							"slot_date": slot_date
						})

		es_doc.save(ignore_permissions=True)


@frappe.whitelist()
def save_wof_school_registration_step(step=None, data=None):
	original_flag = frappe.flags.ignore_permissions
	try:
		frappe.flags.ignore_permissions = True
		if not data:
			json_data = frappe.request.get_json() or {}
			step = step or json_data.get("step")
			data = json_data.get("data") or json_data

		payload = json.loads(data) if isinstance(data, str) else data
		step = cint(step or payload.get("step", 1))

		school_info = payload.get("school_info", {})
		gstin = (school_info.get("gst_no") or "").strip().upper()
		if gstin and len(gstin) != 15:
			gstin = ""
		school_info["gst_no"] = gstin

		customer = frappe.cache().get_value(f"wof_customer_{frappe.session.user}")
		if not customer and frappe.session.user != "Guest":
			customer = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")

		if not customer and school_info.get("school_name"):
			customer = create_or_update_customer(school_info)

		if step == 1:
			if customer:
				customer_doc = frappe.get_doc("Customer", customer)
				customer_doc.customer_name = school_info.get("school_name", customer_doc.customer_name)
				customer_doc.custom_ito_school_code = school_info.get("school_code", customer_doc.custom_ito_school_code)
				customer_doc.custom_board = school_info.get("board", customer_doc.custom_board)
				customer_doc.custom_student_strength = school_info.get("student_strength", customer_doc.custom_student_strength)
				customer_doc.mobile_no = school_info.get("school_phone1", customer_doc.mobile_no)
				customer_doc.email_id = school_info.get("school_email", customer_doc.email_id)
				customer_doc.gstin = school_info.get("gst_no", customer_doc.gstin)
				if hasattr(customer_doc, "custom_is_wof"):
					customer_doc.custom_is_wof = 1
				customer_doc.save(ignore_permissions=True)
				create_or_update_address(customer, school_info)
				frappe.cache().set_value(f"wof_customer_{frappe.session.user}", customer)

		elif step == 2:
			if not customer:
				customer = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
			if customer:
				coordinators = payload.get("coordinators", {})
				principal = coordinators.get("principal") or coordinators.get("head_master_principal")
				if principal:
					create_or_update_principal(principal, customer)
				create_or_update_wof_coordinators(coordinators, customer)

		elif step == 3:
			if not customer:
				customer = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
			if customer:
				from ito_customization.ito_customization import school_student_list as ssl

				exams_data = payload.get("exams", {})
				if exams_data or ssl.get_fee_basis(customer)["has_list"]:
					ssl.sync_exam_summary(customer, exams_data)

		elif step == 4:
			if not customer:
				customer = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
			if customer:
				payment = dict(payload.get("payment") or {})
				payment["total_students"] = _count_wof_registration_students(
					payload.get("exams", {})
				)
				mode = payment.get("mode")
				if mode in ("dd", "neft", "cash", "upi"):
					from ito_customization.ito_customization.manual_registration_invoice import (
						create_or_update_manual_registration_invoice,
					)

					invoice_name = create_or_update_manual_registration_invoice(
						customer, payment, form_name="WOF Olympiad"
					)
					customer_doc = frappe.get_doc("Customer", customer)
					customer_doc.add_comment(
						"Info",
						f"WOF School Registration fee reported via {mode}: Total Students: {payment.get('total_students')}, Workbooks: {payment.get('total_workbooks')}, Grand Total: {payment.get('grand_total_payable')}. Draft Sales Invoice: {invoice_name}"
					)

		# Also update the draft cache in background
		if customer:
			raw_year = payload.get("academic_year", DEFAULT_ACADEMIC_YEAR)
			frappe.cache().set_value(f"wof_school_reg_draft_{customer}_{raw_year}", payload)
			frappe.cache().set_value(f"wof_school_reg_draft_{customer}_{DEFAULT_ACADEMIC_YEAR}", payload)

		return {"success": True, "step": step, "customer": customer}

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Save WOF School Registration Step Error")
		return {"success": False, "message": str(e)}
	finally:
		frappe.flags.ignore_permissions = original_flag


@frappe.whitelist()
def save_wof_school_registration_draft():
	original_flag = frappe.flags.ignore_permissions
	try:
		frappe.flags.ignore_permissions = True
		data = frappe.request.get_json() or {}
		payload = json.loads(data.get("data", "{}")) if isinstance(data.get("data"), str) else data.get("data", {})

		school_info = payload.get("school_info", {})
		customer_name = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
		if not customer_name:
			school_code = school_info.get("school_code")
			if school_code:
				customer_name = frappe.db.get_value("Customer", {"custom_ito_school_code": school_code})

		if not customer_name:
			return {"success": False, "message": "Customer not found"}

		raw_year = payload.get("academic_year", DEFAULT_ACADEMIC_YEAR)
		frappe.cache().set_value(f"wof_school_reg_draft_{customer_name}_{raw_year}", payload)
		frappe.cache().set_value(f"wof_school_reg_draft_{customer_name}_{DEFAULT_ACADEMIC_YEAR}", payload)

		return {"success": True, "message": "Draft saved successfully"}
	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Save WOF School Reg Draft Error")
		return {"success": False, "message": str(e)}
	finally:
		frappe.flags.ignore_permissions = original_flag


@frappe.whitelist(  )
def get_wof_school_registration_draft(academic_year=DEFAULT_ACADEMIC_YEAR):
	try:
		customer_name = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
		if not customer_name:
			return {"success": False, "message": "Customer not found", "data": None}

		cached_draft = frappe.cache().get_value(f"wof_school_reg_draft_{customer_name}_{academic_year}")
		if not cached_draft:
			cached_draft = frappe.cache().get_value(f"wof_school_reg_draft_{customer_name}_{DEFAULT_ACADEMIC_YEAR}")

		return {"success": True, "data": cached_draft}
	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "Get WOF School Reg Draft Error")
		return {"success": False, "message": str(e), "data": None}
