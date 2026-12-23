from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from ito_customization.ito_customization import api
from ito_customization.patches import merge_duplicate_subjects as merge

OLD, NEW = "Drawing Olympiad (IDO)", "International Drawing Olympiad"


class TestSchoolSubjects(IntegrationTestCase):
	def setUp(self):
		commit = patch.object(frappe.db, "commit")
		commit.start()
		self.addCleanup(commit.stop)
		frappe.set_user("Administrator")
		self.suffix = frappe.generate_hash(length=6)

	def tearDown(self):
		frappe.db.rollback()
		frappe.clear_cache()

	def make_school(self):
		school = frappe.get_doc({"doctype": "Customer", "customer_name": f"Subject School {self.suffix}"})
		school.flags.ignore_mandatory = True
		return school.insert(ignore_permissions=True).name

	def coordinator(self, person, role):
		return {"name": f"{person} {self.suffix}", "role": role, "email": f"{person}-{self.suffix}@example.com".lower()}

	def test_registration_uses_the_existing_subjects(self):
		before = set(frappe.get_all("School Subject", pluck="name"))
		school = self.make_school()
		roles = {
			"ido": self.coordinator("Asha", ""),
			"a": self.coordinator("Ravi", "Hindi Olympiad (NHO) In-charge"),
			"b": self.coordinator("Meena", "International Computer Olympiad In-charge"),
			"c": self.coordinator("Omar", "Science Olympiad (ISO)"),
			"principal": self.coordinator("Lata", "Principal"),
		}
		api.create_or_update_teachers(roles, school)
		saved = frappe.get_all("Teachers Details", filters={"parent": school}, pluck="subject")
		self.assertCountEqual(
			saved,
			[NEW, "National Hindi Olympiad", "International Computer Olympiad", "International Science Olympiad", "Principal"],
		)
		api.create_or_update_wof_coordinators({"x": self.coordinator("Zara", f"{OLD} In-charge")}, school)
		self.assertEqual(frappe.get_all("Teachers Details", filters={"parent": school}, pluck="subject"), [NEW])
		self.assertEqual(set(frappe.get_all("School Subject", pluck="name")), before)

	def make_duplicate(self, **schedule_values):
		if not frappe.db.exists("School Subject", OLD):
			frappe.get_doc({"doctype": "School Subject", "__newname": OLD}).insert(ignore_permissions=True)
		schedule = frappe.new_doc("Yearly Exam Date")
		schedule.name = f"ED-{self.suffix}"
		schedule.flags.name_set = True
		schedule.db_insert()
		for idx, (subject, values) in enumerate([(NEW, {"tg_date_1": "2026-10-07"}), (OLD, schedule_values)], start=1):
			row = frappe.new_doc("Yearly Exam Date CT")
			row.update(
				{"parent": schedule.name, "parenttype": "Yearly Exam Date", "parentfield": "target_dates"}
				| {"idx": idx, "subject": subject, **values}
			)
			row.db_insert()
		return schedule.name

	def test_merge_keeps_the_dated_schedule_row(self):
		schedule = self.make_duplicate()
		merge.execute()
		self.assertFalse(frappe.db.exists("School Subject", OLD))
		rows = frappe.get_all("Yearly Exam Date CT", filters={"parent": schedule}, fields=["subject", "tg_date_1"])
		self.assertEqual([(r.subject, str(r.tg_date_1)) for r in rows], [(NEW, "2026-10-07")])
		merge.execute()  # running it again changes nothing

	def test_merge_leaves_a_subject_it_cannot_merge_safely(self):
		self.make_duplicate(tg_date_1="2026-12-01")
		merge.execute()
		self.assertTrue(frappe.db.exists("School Subject", OLD))
