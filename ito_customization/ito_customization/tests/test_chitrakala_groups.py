import frappe
from frappe.tests import IntegrationTestCase

from ito_customization.ito_customization import chitrakala_student_list as csl
from ito_customization.patches import set_chitrakala_groups

COLOURING = {"name": "Colouring Competition", "abbr": "COLOURING", "code": "colouring_competition"}
SKETCHING = {"name": "Sketching Competition", "abbr": "SKETCHING", "code": "sketching_competition"}


class TestChitrakalaGroups(IntegrationTestCase):
	def setUp(self):
		frappe.db.set_value("Class", {"name": ["is", "set"]}, "chitrakala_group", "", update_modified=False)
		set_chitrakala_groups.execute()
		self.refresh()

	def tearDown(self):
		frappe.db.rollback()
		self.refresh()

	def refresh(self):
		# The groups are read once per request.
		frappe.local.request_cache.clear()

	def move(self, class_name, group):
		frappe.db.set_value("Class", class_name, "chitrakala_group", group)
		self.refresh()

	def errors(self, class_name, competition):
		rows = [["Student Name", "Class", COLOURING["abbr"], SKETCHING["abbr"]]]
		rows.append(["Asha", class_name, *("Yes" if c is competition else "No" for c in (COLOURING, SKETCHING))])
		return " ".join(csl.parse_chitrakala_sheet(rows, [COLOURING, SKETCHING])["rows"][0]["errors"])

	def test_starts_with_the_groups_that_were_in_the_code(self):
		self.assertEqual(
			[(g["label"], g["classes"]) for g in csl.get_group_list()],
			[
				("Group A", "Nursery, LKG, UKG"),
				("Group B", "Classes 1st-2nd"),
				("Group C", "Classes 3rd-5th"),
				("Group D", "Classes 6th-8th"),
				("Group E", "Classes 9th-12th"),
			],
		)

	def test_patch_keeps_groups_already_chosen(self):
		self.move("3", "Group B")
		set_chitrakala_groups.execute()
		self.refresh()
		self.assertEqual(csl.get_class_groups()["3"], "group_b")

	def test_counts_and_labels_follow_the_class(self):
		self.move("3", "Group B")
		counts = csl.matrix_counts([("3", ["Sketching Competition"]), ("4", ["Sketching Competition"])])
		self.assertEqual((counts["Sketching Competition"]["group_b"], counts["Sketching Competition"]["group_c"]), (1, 1))
		classes = {g["key"]: g["classes"] for g in csl.get_group_list()}
		self.assertEqual((classes["group_b"], classes["group_c"]), ("Classes 1st-3rd", "Classes 4th-5th"))

	def test_only_colouring_in_group_a(self):
		self.assertIn("Group A (Nursery, LKG, UKG) can only take COLOURING", self.errors("UKG", SKETCHING))
		self.assertEqual(self.errors("UKG", COLOURING), "")
		self.assertEqual(self.errors("1", SKETCHING), "")
		self.move("Senior KG", "Group B")
		self.assertEqual(self.errors("UKG", SKETCHING), "")
		self.move("1", "Group A")
		self.assertIn("can only take COLOURING", self.errors("1", SKETCHING))

	def test_class_without_a_group_cannot_take_part(self):
		self.move("12", "")
		self.assertIn("Class 12th cannot take part in Chitrakala", self.errors("12", SKETCHING))

	def test_describe_classes(self):
		self.assertEqual(csl.describe_classes(["Senior KG", "1", "2", "5", "11"]), "UKG, Classes 1st-2nd, 5th, 11th")
		self.assertEqual(csl.describe_classes([]), "")
