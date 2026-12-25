import base64
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from ito_customization.ito_customization import school_student_list as ssl

SUBJECTS = [
    {"name": "National Hindi Olympiad", "abbr": "NHO"},
    {"name": "International Drawing Olympiad", "abbr": "IDO"},
    {"name": "International Computer Olympiad", "abbr": "ICO"},
    {"name": "Commerce International Olympiad", "abbr": "CIO"},
    {"name": "National Social Studies Olympiad", "abbr": "NSSO"},
]
HEADER = "Sr. No.,Student Name,Class,Mobile No.,NHO,IDO,ICO,CIO,NSSO"


def encode(*lines: str) -> str:
    return base64.b64encode("\n".join(lines).encode()).decode()


def parse(*lines: str) -> dict:
    return ssl.parse_student_sheet(ssl.read_sheet(encode(*lines), "list.csv"), SUBJECTS)


class TestParseStudentSheet(IntegrationTestCase):
    def test_mixed_classes_and_multiple_subjects_are_one_row(self):
        result = parse(
            HEADER,
            "1,Asha Rao,5,9876543210,Yes,Yes,Yes,No,No",
            "2,Ravi Kumar,Class 12,,1,0,0,0,0",
            "3,Meena Das,8th,,0,1,0,0,1",
        )
        self.assertEqual(result["errors"], [])
        self.assertEqual([r["class"] for r in result["rows"]], ["5", "12", "8"])
        self.assertEqual(result["rows"][0]["subjects"], ["NHO", "IDO", "ICO"])
        self.assertTrue(all(not r["errors"] for r in result["rows"]))
        self.assertEqual(result["rows"][0]["student_name"], "ASHA RAO")

    def test_missing_required_columns(self):
        result = parse("Sr. No.,Student Name,NHO", "1,Asha,Yes")
        self.assertTrue(any("Class" in e for e in result["errors"]))

    def test_no_subject_columns(self):
        result = parse("Student Name,Class,Phone", "Asha,5,1")
        self.assertTrue(any("No subject columns" in e for e in result["errors"]))

    def test_row_errors(self):
        result = parse(
            HEADER,
            "1,Bad Class,13,,Yes,No,No,No,No",
            "2,Zero Class,0,,Yes,No,No,No,No",
            "3,No Subject,5,,No,No,No,No,No",
            "4,,5,,Yes,No,No,No,No",
            "5,Bad Cell,5,,maybe,No,No,No,No",
            "6,Bad Mobile,5,abc,Yes,No,No,No,No",
        )
        errors = [" ".join(r["errors"]) for r in result["rows"]]
        self.assertIn("Class must be a number from 1 to 12", errors[0])
        self.assertIn("Class must be a number from 1 to 12", errors[1])
        self.assertIn("at least one subject", errors[2])
        self.assertIn("name is missing", errors[3])
        self.assertIn("use Yes/No or 1/0", errors[4])
        self.assertIn("Mobile number", errors[5])

    def test_duplicate_students_flagged_but_same_name_in_other_class_allowed(self):
        result = parse(
            HEADER,
            "1,Asha Rao,5,9876543210,Yes,No,No,No,No",
            "2,asha  rao,5,98765 43210,No,Yes,No,No,No",
            "3,Asha Rao,6,9876543210,Yes,No,No,No,No",
        )
        self.assertEqual(result["rows"][0]["errors"], [])
        self.assertIn("Duplicate of row 2", result["rows"][1]["errors"][0])
        self.assertEqual(result["rows"][2]["errors"], [])

    def test_blank_rows_are_skipped_and_unknown_columns_warned(self):
        result = parse(HEADER + ",Notes", "1,Asha,5,,Yes,No,No,No,No,hello", ",,,,,,,,,", "")
        self.assertEqual(len(result["rows"]), 1)
        self.assertTrue(any("Notes" in w for w in result["warnings"]))


class TestSchoolStudentList(IntegrationTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        frappe.set_user("Administrator")
        cls.users = []
        cls.schools = []
        for index in (1, 2):
            email = f"ssl-school-{index}@example.com"
            if not frappe.db.exists("User", email):
                frappe.get_doc(
                    {"doctype": "User", "email": email, "first_name": f"School{index}", "send_welcome_email": 0}
                ).insert(ignore_permissions=True)
            customer = frappe.get_doc(
                {
                    "doctype": "Customer",
                    "customer_name": f"SSL Test School {index}",
                    "customer_type": "School",
                    "custom_ito_school_code": f"SSLT{index}",
                    "custom_current_academic_year": "2026-27",
                }
            )
            customer.append("portal_users", {"user": email})
            customer.insert(ignore_permissions=True)
            cls.users.append(email)
            cls.schools.append(customer.name)

    def setUp(self):
        frappe.set_user("Administrator")
        for school in self.schools:
            frappe.db.delete("Student Name Change Log", {"school": school})
            for name in frappe.get_all("Registered Students", filters={"school": school}, pluck="name"):
                frappe.delete_doc("Registered Students", name, force=True, ignore_permissions=True)
            for name in frappe.get_all("Exams Summary", filters={"customer": school}, pluck="name"):
                frappe.delete_doc("Exams Summary", name, force=True, ignore_permissions=True)
            frappe.db.set_value("Customer", school, "custom_registration_date", None)
        frappe.set_user(self.users[0])
        patcher = patch.object(ssl, "get_subject_columns", return_value=SUBJECTS)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(frappe.set_user, "Administrator")

    def upload(self, *lines, replace=0, user=None):
        if user:
            frappe.set_user(user)
        return ssl.save_school_student_list(encode(*lines), "list.csv", replace)

    def make_link_student(self, school, name, class_name="5"):
        student = frappe.new_doc("Registered Students")
        student.student_name = name
        student.school = school
        student.set("class", class_name)
        student.academic_year = "2026-27"
        student.registration_source = ssl.SOURCE_LINK
        student.append("subjects_registered", {"subject": "National Hindi Olympiad", "abbr": "NHO"})
        student.insert(ignore_permissions=True)
        return student

    def test_upload_creates_one_record_per_student_with_all_subjects(self):
        result = self.upload(
            HEADER,
            "1,Asha Rao,5,,Yes,Yes,Yes,No,No",
            "2,Ravi Kumar,6,,Yes,No,No,No,No",
        )
        self.assertTrue(result["success"], result)
        students = frappe.get_all(
            "Registered Students",
            filters={"school": self.schools[0]},
            fields=["name", "class", "registration_source", "from_student_portal", "academic_year"],
        )
        self.assertEqual(len(students), 2)
        self.assertTrue(all(s.registration_source == "School" for s in students))
        asha = frappe.get_doc("Registered Students", {"school": self.schools[0], "student_name": "ASHA RAO"})
        self.assertEqual(sorted(r.abbr for r in asha.subjects_registered), ["ICO", "IDO", "NHO"])

    def test_invalid_file_saves_nothing(self):
        result = self.upload(HEADER, "1,Good,5,,Yes,No,No,No,No", "2,Bad,14,,Yes,No,No,No,No")
        self.assertFalse(result["success"])
        self.assertEqual(frappe.db.count("Registered Students", {"school": self.schools[0]}), 0)

    def test_same_name_students_can_both_be_saved(self):
        result = self.upload(HEADER, "1,Asha Rao,5,,Yes,No,No,No,No", "2,Asha Rao,6,,Yes,No,No,No,No")
        self.assertTrue(result["success"], result)
        self.assertEqual(frappe.db.count("Registered Students", {"school": self.schools[0]}), 2)

    def test_exam_summary_counts_are_derived_and_client_counts_ignored(self):
        self.upload(
            HEADER,
            "1,A One,5,,Yes,Yes,No,No,No",
            "2,B Two,5,,Yes,No,No,No,No",
            "3,C Three,6,,Yes,No,No,No,No",
        )
        # The browser claims 999 students and names a class that has none.
        ssl.sync_exam_summary(
            self.schools[0],
            {
                "National Hindi Olympiad": [
                    {"class": "5", "teacher_name": "Mrs Gupta", "whatsapp": "+91 9000000001", "students": "999"},
                    {"class": "11", "teacher_name": "Ghost", "whatsapp": "1", "students": "50"},
                ]
            },
        )
        doc = frappe.get_doc(
            "Exams Summary", {"customer": self.schools[0], "is_little_champ": 0, "is_wof": 0}
        )
        rows = {(r.get("class"), r.subject): r for r in doc.exam_summary}
        self.assertEqual(
            {key: row.no_of_students for key, row in rows.items()},
            {
                ("5", "National Hindi Olympiad"): 2,
                ("6", "National Hindi Olympiad"): 1,
                ("5", "International Drawing Olympiad"): 1,
            },
        )
        self.assertEqual(rows[("5", "National Hindi Olympiad")].teacher_name, "Mrs Gupta")
        self.assertEqual(rows[("5", "National Hindi Olympiad")].whatsapp_no, "+91 9000000001")
        self.assertNotIn(("11", "National Hindi Olympiad"), rows)

    def test_a_student_is_never_double_counted(self):
        self.upload(HEADER, "1,A One,5,,Yes,Yes,Yes,No,No")
        derived = ssl.derive_registration(ssl.get_session_school())
        self.assertEqual(derived["students"], 1)
        self.assertEqual(derived["entries"], 3)
        self.assertEqual(sorted(derived["counts"].values()), [1, 1, 1])

    def test_one_subject_in_four_is_free_per_student(self):
        self.upload(
            HEADER,
            "1,Three Subjects,5,,Yes,Yes,Yes,No,No",
            "2,Four Subjects,5,,Yes,Yes,Yes,Yes,No",
            "3,Five Subjects,6,,Yes,Yes,Yes,Yes,Yes",
            "4,One Subject,6,,Yes,No,No,No,No",
        )
        basis = ssl.get_fee_basis(self.schools[0])
        self.assertEqual(basis["students"], 4)
        self.assertEqual(basis["entries"], 3 + 4 + 5 + 1)
        self.assertEqual(basis["free"], 0 + 1 + 1 + 0)
        self.assertEqual(basis["paid"], 13 - 2)

    def test_fee_basis_ignores_link_students_and_other_schools(self):
        self.make_link_student(self.schools[0], "LINK STUDENT")
        self.assertFalse(ssl.get_fee_basis(self.schools[0])["has_list"])
        self.upload(HEADER, "1,Own,5,,Yes,No,No,No,No", user=self.users[1])
        self.assertFalse(ssl.get_fee_basis(self.schools[0])["has_list"])
        self.assertTrue(ssl.get_fee_basis(self.schools[1])["has_list"])

    def test_upload_adds_to_saved_list_and_skips_saved_students(self):
        self.upload(HEADER, "1,Old One,5,9876543210,Yes,No,No,No,No", "2,Old Two,5,,Yes,No,No,No,No")
        old = set(frappe.get_all("Registered Students", filters={"school": self.schools[0]}, pluck="name"))

        # the full list again (spacing, case and mobile format differ) plus one new student
        preview = ssl.preview_school_student_list(
            encode(HEADER, "1,old  one,5,98765 43210,Yes,No,No,No,No", "2,Old Two,5,,Yes,No,No,No,No", "3,New One,7,,Yes,No,No,No,No"),
            "list.csv",
        )
        self.assertEqual((preview["new_rows"], preview["already_saved_rows"], preview["existing_students"]), (1, 2, 2))
        result = self.upload(
            HEADER, "1,old  one,5,98765 43210,Yes,No,No,No,No", "2,Old Two,5,,Yes,No,No,No,No", "3,New One,7,,Yes,No,No,No,No"
        )
        self.assertTrue(result["success"], result)
        self.assertEqual((result["added"], result["skipped"], result["students"]), (1, 2, 3))
        names = set(frappe.get_all("Registered Students", filters={"school": self.schools[0]}, pluck="name"))
        # saved students are kept as they are, never removed and created again
        self.assertTrue(old < names)
        doc = frappe.get_doc("Exams Summary", {"customer": self.schools[0], "is_little_champ": 0, "is_wof": 0})
        self.assertEqual(sorted((r.get("class"), r.no_of_students) for r in doc.exam_summary), [("5", 2), ("7", 1)])

    def test_upload_of_only_saved_students_adds_nothing(self):
        self.upload(HEADER, "1,Own,5,,Yes,No,No,No,No")
        result = self.upload(HEADER, "1,Own,5,,Yes,No,No,No,No")
        self.assertFalse(result["success"])
        self.assertEqual(result["preview"]["new_rows"], 0)
        self.assertEqual(frappe.db.count("Registered Students", {"school": self.schools[0]}), 1)

    def test_same_name_in_another_class_is_a_new_student(self):
        self.upload(HEADER, "1,Asha Rao,5,,Yes,No,No,No,No")
        result = self.upload(HEADER, "1,Asha Rao,6,,Yes,No,No,No,No")
        self.assertTrue(result["success"], result)
        self.assertEqual(frappe.db.count("Registered Students", {"school": self.schools[0]}), 2)

    def test_upload_keeps_link_students(self):
        self.make_link_student(self.schools[0], "LINK STUDENT")
        self.upload(HEADER, "1,Own,5,,Yes,No,No,No,No")
        self.upload(HEADER, "1,Own Again,5,,Yes,No,No,No,No")
        self.assertTrue(frappe.db.exists("Registered Students", {"student_name": "LINK STUDENT", "not_registered": 0}))

    def open_review_window(self, school=None):
        today = frappe.utils.today()
        frappe.db.set_value(
            "Customer",
            school or self.schools[0],
            {
                "custom_application_deadline": frappe.utils.add_days(today, -1),
                "custom_review_window_deadline": frappe.utils.add_days(today, 3),
            },
        )
        self.addCleanup(
            frappe.db.set_value,
            "Customer",
            school or self.schools[0],
            {"custom_application_deadline": None, "custom_review_window_deadline": None},
        )

    def test_names_cannot_be_changed_outside_the_review_window(self):
        self.upload(HEADER, "1,Asha Rao,5,,Yes,No,No,No,No")
        student = frappe.get_all("Registered Students", filters={"school": self.schools[0]}, pluck="name")[0]
        self.assertFalse(ssl.get_school_student_list()["can_edit_names"])
        with self.assertRaises(frappe.ValidationError):
            ssl.update_student_name(student, "Asha Roy")

    def test_name_change_in_review_window_is_logged_each_time(self):
        self.upload(HEADER, "1,Asha Rao,5,,Yes,No,No,No,No")
        student = frappe.get_all("Registered Students", filters={"school": self.schools[0]}, pluck="name")[0]
        self.open_review_window()
        listing = ssl.get_school_student_list()
        self.assertTrue(listing["can_edit_names"])
        self.assertEqual(listing["students"][0]["name_changes"], 0)

        ssl.update_student_name(student, "  asha   roy ")
        result = ssl.update_student_name(student, "Asha Ray")
        self.assertEqual(result["name_changes"], 2)
        doc = frappe.get_doc("Registered Students", student)
        self.assertEqual(doc.student_name.upper(), "ASHA RAY")
        # only the name changed
        self.assertEqual((doc.get("class"), [r.abbr.upper() for r in doc.subjects_registered]), ("5", ["NHO"]))

        log = ssl.get_student_name_log(student)["entries"]
        self.assertEqual(
            [(e.old_name.upper(), e.new_name.upper()) for e in log],
            [("ASHA RAO", "ASHA ROY"), ("ASHA ROY", "ASHA RAY")],
        )
        self.assertEqual(ssl.get_school_student_list()["students"][0]["name_changes"], 2)

    def test_same_or_empty_name_is_refused(self):
        self.upload(HEADER, "1,Asha Rao,5,,Yes,No,No,No,No")
        student = frappe.get_all("Registered Students", filters={"school": self.schools[0]}, pluck="name")[0]
        self.open_review_window()
        for bad in ("asha  rao", "   "):
            with self.assertRaises(frappe.ValidationError):
                ssl.update_student_name(student, bad)
        self.assertEqual(frappe.db.count("Student Name Change Log", {"student": student}), 0)

    def test_school_cannot_rename_or_read_log_of_another_schools_student(self):
        self.upload(HEADER, "1,Other School Kid,5,,Yes,No,No,No,No", user=self.users[1])
        other = frappe.get_all("Registered Students", filters={"school": self.schools[1]}, pluck="name")[0]
        frappe.set_user(self.users[0])
        self.open_review_window()
        with self.assertRaises(frappe.PermissionError):
            ssl.update_student_name(other, "Changed")
        with self.assertRaises(frappe.PermissionError):
            ssl.get_student_name_log(other)

    def test_fee_due_is_only_what_earlier_payments_do_not_cover(self):
        from ito_customization.ito_customization import registration_payment as rp

        self.upload(HEADER, "1,One,5,,Yes,No,No,No,No", "2,Two,5,,Yes,No,No,No,No")
        self.upload(HEADER, "1,Three,5,,Yes,No,No,No,No", "2,Four,6,,Yes,No,No,No,No", "3,Five,6,,Yes,No,No,No,No")
        # two registrations were paid before the three new students were added
        with patch.object(rp, "_covered_fee_entries", return_value=2):
            self.assertEqual(rp.list_fee_due(self.schools[0], "Company", "Fee Item"), 3)
        with patch.object(rp, "_covered_fee_entries", return_value=5):
            self.assertEqual(rp.list_fee_due(self.schools[0], "Company", "Fee Item"), 0)
        self.assertIsNone(rp.list_fee_due(self.schools[1], "Company", "Fee Item"))

    def test_payments_before_the_list_was_uploaded_do_not_count(self):
        from ito_customization.ito_customization import registration_payment as rp

        self.assertIsNone(rp._list_started_on(self.schools[0]))
        self.assertEqual(rp._covered_fee_entries(self.schools[0], "Company", "Fee Item"), 0)
        self.upload(HEADER, "1,One,5,,Yes,No,No,No,No")
        first = frappe.db.get_value("Registered Students", {"school": self.schools[0]}, "creation")
        self.assertEqual(rp._list_started_on(self.schools[0]), first)

    def test_list_stays_editable_after_registration_is_submitted(self):
        self.upload(HEADER, "1,Own,5,,Yes,No,No,No,No")
        frappe.db.set_value("Customer", self.schools[0], "custom_registration_date", frappe.utils.today())
        result = self.upload(HEADER, "1,Other,5,,Yes,No,No,No,No", replace=1)
        self.assertTrue(result["success"], result)
        # a changed list reopens payment: the school must submit again
        self.assertFalse(frappe.db.get_value("Customer", self.schools[0], "custom_registration_date"))

    def test_list_is_locked_after_application_deadline(self):
        self.upload(HEADER, "1,Own,5,,Yes,No,No,No,No")
        frappe.db.set_value(
            "Customer", self.schools[0], "custom_application_deadline", frappe.utils.add_days(frappe.utils.today(), -1)
        )
        with self.assertRaises(frappe.ValidationError):
            self.upload(HEADER, "1,Other,5,,Yes,No,No,No,No", replace=1)

    def test_list_is_open_on_the_deadline_day(self):
        frappe.db.set_value("Customer", self.schools[0], "custom_application_deadline", frappe.utils.today())
        result = self.upload(HEADER, "1,Own,5,,Yes,No,No,No,No")
        self.assertTrue(result["success"], result)

    def test_view_lists_both_sources_scoped_to_the_session_school(self):
        self.upload(HEADER, "1,School Kid,5,,Yes,Yes,No,No,No", "2,Other Kid,6,,No,Yes,No,No,No")
        self.make_link_student(self.schools[0], "LINK KID", "5")
        self.upload(HEADER, "1,Foreign Kid,5,,Yes,No,No,No,No", user=self.users[1])
        frappe.set_user(self.users[0])

        everything = ssl.get_school_student_list()
        self.assertEqual(everything["totals"], {"school": 2, "link": 1, "not_recorded": 0, "total": 3})
        self.assertNotIn("FOREIGN KID", [s["student_name"].upper() for s in everything["students"]])
        labels = {s["student_name"].upper(): s["source_label"] for s in everything["students"]}
        self.assertEqual(labels["LINK KID"], "Paid individually via Link")
        self.assertEqual(labels["SCHOOL KID"], "Paid via School")

        self.assertEqual(ssl.get_school_student_list({"class": "5"})["shown"], 2)
        self.assertEqual(ssl.get_school_student_list({"subject": "IDO"})["shown"], 2)
        self.assertEqual(ssl.get_school_student_list({"source": "Student Portal Link"})["shown"], 1)
        # filters narrow the table, not the headline totals
        self.assertEqual(ssl.get_school_student_list({"class": "6"})["totals"]["total"], 3)

    def test_client_cannot_name_another_school(self):
        self.upload(HEADER, "1,Foreign Kid,5,,Yes,No,No,No,No", user=self.users[1])
        frappe.set_user(self.users[0])
        result = ssl.get_school_student_list({"school": self.schools[1]})
        self.assertEqual(result["totals"]["total"], 0)

    def test_guest_and_unlinked_users_are_refused(self):
        frappe.set_user("Guest")
        with self.assertRaises(frappe.PermissionError):
            ssl.get_school_student_list()
        frappe.set_user("Administrator")
        with self.assertRaises(frappe.PermissionError):
            ssl.get_school_student_list()

    def test_portal_link_source_keeps_legacy_flag_in_step(self):
        student = self.make_link_student(self.schools[0], "LINK KID")
        self.assertEqual(student.from_student_portal, 1)
        legacy = frappe.new_doc("Registered Students")
        legacy.student_name = "LEGACY LINK"
        legacy.school = self.schools[0]
        legacy.from_student_portal = 1
        legacy.insert(ignore_permissions=True)
        self.assertEqual(legacy.registration_source, "Student Portal Link")


LC_SUBJECTS = [{"name": "Little Champ Abacus Olympiad", "abbr": "LCAO"}]
LC_HEADER = "Sr. No.,Student Name,Class,Mobile No.,LCAO"


class TestLittleChampParse(IntegrationTestCase):
    def test_kg_class_spellings_are_accepted_and_numbers_rejected(self):
        rows = ssl.read_sheet(
            encode(LC_HEADER, "1,A,Nursery,,Yes", "2,B,LKG,,Yes", "3,C,Sr. KG,,Yes", "4,D,ukg,,Yes", "5,E,5,,Yes"),
            "list.csv",
        )
        result = ssl.parse_student_sheet(rows, LC_SUBJECTS, is_lc=True)
        self.assertEqual([r["class"] for r in result["rows"][:4]], ["Nursery", "Junior KG", "Senior KG", "Senior KG"])
        self.assertIn("Nursery, Junior KG or Senior KG", result["rows"][4]["errors"][0])

    def test_class_order_puts_kg_before_numbers(self):
        self.assertEqual(
            sorted(["5", "Senior KG", "Nursery", "12", "Junior KG"], key=ssl.class_sort_key),
            ["Nursery", "Junior KG", "Senior KG", "5", "12"],
        )


class TestLittleChampStudentList(IntegrationTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        frappe.set_user("Administrator")
        cls.user = "ssl-lc-school@example.com"
        if not frappe.db.exists("User", cls.user):
            frappe.get_doc(
                {"doctype": "User", "email": cls.user, "first_name": "LCSchool", "send_welcome_email": 0}
            ).insert(ignore_permissions=True)
        customer = frappe.get_doc(
            {
                "doctype": "Customer",
                "customer_name": "SSL Test LC School",
                "customer_type": "School",
                "custom_school_code": "SSLLC1",
                "custom_is_little_champ": 1,
                "custom_current_academic_year": "2026-27",
            }
        )
        customer.append("portal_users", {"user": cls.user})
        customer.insert(ignore_permissions=True)
        cls.school = customer.name

    def setUp(self):
        frappe.set_user("Administrator")
        for name in frappe.get_all("Registered Students", filters={"school": self.school}, pluck="name"):
            frappe.delete_doc("Registered Students", name, force=True, ignore_permissions=True)
        for name in frappe.get_all("Exams Summary", filters={"customer": self.school}, pluck="name"):
            frappe.delete_doc("Exams Summary", name, force=True, ignore_permissions=True)
        frappe.db.set_value(
            "Customer",
            self.school,
            {"custom_registration_date": None, "custom_last_date_of_reg": None, "custom_last_date_of_reg_2": None},
        )
        frappe.set_user(self.user)
        patcher = patch.object(ssl, "get_subject_columns", return_value=LC_SUBJECTS)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(frappe.set_user, "Administrator")

    def upload(self, *lines, replace=0):
        return ssl.save_school_student_list(encode(LC_HEADER, *lines), "list.csv", replace)

    def test_upload_builds_little_champ_summary_with_no_free_subjects(self):
        result = self.upload("1,Tiny,Nursery,,Yes", "2,Small,UKG,,Yes", "3,Other,Nursery,,Yes")
        self.assertTrue(result["success"], result)
        state = ssl.get_student_list_state()
        self.assertEqual((state["students"], state["entries"], state["free"], state["paid"]), (3, 3, 0, 3))

        doc = frappe.get_doc("Exams Summary", {"customer": self.school, "is_little_champ": 1})
        # the site's Case Format rule may re-case the class text, so compare without case
        self.assertEqual(
            [(r.get("class").lower(), r.no_of_students) for r in doc.exam_summary],
            [("nursery", 2), ("senior kg", 1)],
        )
        # teacher details typed on the exam step survive a later sync even though the stored class was re-cased
        ssl.sync_exam_summary(self.school, {"Little Champ Abacus Olympiad": [{"class": "Senior KG", "teacher_name": "Ms Rao", "whatsapp": "+91-9876543210"}]})
        ssl.sync_exam_summary(self.school, {})
        doc.reload()
        self.assertEqual([r.teacher_name for r in doc.exam_summary if r.get("class").lower() == "senior kg"], ["Ms Rao"])
        listed = ssl.get_school_student_list()
        self.assertEqual([s["class"] for s in listed["students"]], ["Nursery", "Nursery", "Senior KG"])

    def test_locked_only_after_both_slots_close(self):
        today = frappe.utils.today()
        frappe.db.set_value(
            "Customer",
            self.school,
            {
                "custom_last_date_of_reg": frappe.utils.add_days(today, -5),
                "custom_last_date_of_reg_2": today,
            },
        )
        self.assertTrue(self.upload("1,Tiny,Nursery,,Yes")["success"])
        frappe.db.set_value("Customer", self.school, "custom_last_date_of_reg_2", frappe.utils.add_days(today, -1))
        with self.assertRaises(frappe.ValidationError):
            self.upload("1,Other,Nursery,,Yes", replace=1)

    def set_dates(self, slot_1=None, slot_2=None, deadline=None, review=None):
        """Dates as days from today."""
        day = lambda n: None if n is None else frappe.utils.add_days(frappe.utils.today(), n)
        frappe.db.set_value(
            "Customer",
            self.school,
            {
                "custom_last_date_of_reg": day(slot_1),
                "custom_last_date_of_reg_2": day(slot_2),
                "custom_application_deadline": day(deadline),
                "custom_review_window_deadline": day(review),
            },
        )

    def test_names_can_be_corrected_in_the_review_window(self):
        self.addCleanup(self.set_dates)
        self.upload("1,Tiny,Nursery,,Yes")
        student = frappe.get_all("Registered Students", filters={"school": self.school}, pluck="name")[0]
        # still open, closed, and no review date
        for dates in ((-3, 1, None, 5), (-3, -2, None, -1), (-3, -2, None, None)):
            self.set_dates(*dates)
            self.assertFalse(ssl.get_school_student_list()["can_edit_names"], dates)
        # both slots, only one slot, only the application deadline; the last day counts
        for number, dates in enumerate(((-3, -1, None, 2), (-3, None, None, 0), (None, None, -1, 0))):
            self.set_dates(*dates)
            self.assertTrue(ssl.get_school_student_list()["can_edit_names"], dates)
            ssl.update_student_name(student, f"Tiny {chr(65 + number)}")
        self.assertEqual(ssl.get_school_student_list()["students"][0]["name_changes"], 3)

    def test_review_save_follows_the_review_window(self):
        from ito_customization.ito_customization import api

        self.addCleanup(self.set_dates)
        request = frappe._dict(get_json=lambda: {"school_info": {"school_name": "SSL Test LC School", "school_code": "SSLLC1"}})
        frappe.cache().delete_value(f"ito_customer_{self.user}")
        frappe.cache().delete_value(f"wof_customer_{self.user}")
        with patch.object(frappe.local, "request", request, create=True), patch.object(api, "create_or_update_address"):
            for dates, saved in (((-3, None, None, 0), True), ((-3, 1, None, 5), False), ((-3, -2, None, -1), False)):
                self.set_dates(*dates)
                self.assertEqual(api.save_review_window_registration()["success"], saved, dates)

    def test_roll_number_uses_the_little_champ_school_code(self):
        self.assertEqual(ssl.get_school_code(frappe.get_doc("Customer", self.school)), "SSLLC1")
        self.assertEqual(ssl.get_school_code({"custom_school_code": "ABC"}), "")

    def test_new_list_after_submit_reopens_registration(self):
        self.upload("1,Tiny,Nursery,,Yes")
        frappe.db.set_value("Customer", self.school, "custom_registration_date", frappe.utils.today())
        self.assertTrue(self.upload("1,Tiny,Nursery,,Yes", "2,Small,Junior KG,,Yes", replace=1)["success"])
        self.assertFalse(frappe.db.get_value("Customer", self.school, "custom_registration_date"))


class TestWofStudentList(IntegrationTestCase):
    """A WOF school uses the same list, with no free subjects and its own (is_wof) Exams Summary."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        frappe.set_user("Administrator")
        cls.user = "ssl-wof-school@example.com"
        if not frappe.db.exists("User", cls.user):
            frappe.get_doc(
                {"doctype": "User", "email": cls.user, "first_name": "WofSchool", "send_welcome_email": 0}
            ).insert(ignore_permissions=True)
        customer = frappe.get_doc(
            {
                "doctype": "Customer",
                "customer_name": "SSL Test WOF School",
                "customer_type": "School",
                "custom_ito_school_code": "SSLWOF1",
                "custom_is_wof": 1,
                "custom_current_academic_year": "2026-27",
            }
        )
        customer.append("portal_users", {"user": cls.user})
        customer.insert(ignore_permissions=True)
        cls.school = customer.name

    def setUp(self):
        frappe.set_user("Administrator")
        for name in frappe.get_all("Registered Students", filters={"school": self.school}, pluck="name"):
            frappe.delete_doc("Registered Students", name, force=True, ignore_permissions=True)
        for name in frappe.get_all("Exams Summary", filters={"customer": self.school}, pluck="name"):
            frappe.delete_doc("Exams Summary", name, force=True, ignore_permissions=True)
        frappe.db.set_value(
            "Customer",
            self.school,
            {"custom_registration_date": None, "custom_wof_registration_date": None, "custom_application_deadline": None},
        )
        frappe.set_user(self.user)
        patcher = patch.object(ssl, "get_subject_columns", return_value=SUBJECTS)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(frappe.set_user, "Administrator")

    def upload(self, *lines, replace=0):
        return ssl.save_school_student_list(encode(HEADER, *lines), "list.csv", replace)

    def test_upload_builds_wof_summary_with_no_free_subjects(self):
        result = self.upload("1,Asha,5,,Yes,Yes,Yes,Yes,No", "2,Ravi,5,,Yes,No,No,No,No")
        self.assertTrue(result["success"], result)
        state = ssl.get_student_list_state()
        self.assertEqual(state["program"], "wof")
        # four subjects for Asha would give one free subject on ITO; WOF has none
        self.assertEqual((state["students"], state["entries"], state["free"], state["paid"]), (2, 5, 0, 5))
        self.assertEqual(ssl.get_fee_basis(self.school)["paid"], 5)

        self.assertFalse(frappe.db.exists("Exams Summary", {"customer": self.school, "is_wof": 0}))
        doc = frappe.get_doc("Exams Summary", {"customer": self.school, "is_wof": 1})
        self.assertEqual(
            sorted((r.subject, r.get("class"), r.no_of_students) for r in doc.exam_summary)[0],
            ("Commerce International Olympiad", "5", 1),
        )
        self.assertEqual(sum(r.no_of_students for r in doc.exam_summary), 5)

    def test_wof_submit_counts_come_from_the_list(self):
        from ito_customization.ito_customization import api

        self.upload("1,Asha,5,,Yes,No,No,No,No")
        # the browser claims 999 students; the stored count still comes from the list
        result = api.save_wof_school_registration_step(
            3, frappe.as_json({"exams": {"National Hindi Olympiad": [{"class": "5", "students": "999", "teacher_name": "Mr Shah", "whatsapp": "+91-9876543210"}]}})
        )
        self.assertTrue(result["success"], result)
        self.assertEqual(result["customer"], self.school)
        doc = frappe.get_doc("Exams Summary", {"customer": self.school, "is_wof": 1})
        self.assertEqual([(r.no_of_students, r.teacher_name) for r in doc.exam_summary], [(1, "Mr Shah")])

    def test_new_list_reopens_wof_registration_but_not_chitrakala(self):
        self.upload("1,Asha,5,,Yes,No,No,No,No")
        today = frappe.utils.today()
        frappe.db.set_value(
            "Customer", self.school, {"custom_registration_date": today, "custom_wof_registration_date": today}
        )
        self.assertTrue(self.upload("1,Ravi,5,,Yes,No,No,No,No")["success"])
        self.assertFalse(frappe.db.get_value("Customer", self.school, "custom_wof_registration_date"))
        # custom_registration_date is shared with the Chitrakala form and stays
        self.assertTrue(frappe.db.get_value("Customer", self.school, "custom_registration_date"))

    def test_locked_after_application_deadline(self):
        frappe.db.set_value(
            "Customer", self.school, "custom_application_deadline", frappe.utils.add_days(frappe.utils.today(), -1)
        )
        with self.assertRaises(frappe.ValidationError):
            self.upload("1,Asha,5,,Yes,No,No,No,No")
