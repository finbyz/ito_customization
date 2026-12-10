import frappe
from frappe.tests import UnitTestCase

from ito_customization.ito_customization import bulk_registration_import as importer


class TestBulkRegistrationBilling(UnitTestCase):
	def test_payment_columns_are_read(self):
		self.assertEqual(importer._column_spec("TRANSACTION DETAILS", "MODE OF PAYMENT", None), ("payment", "mode"))
		self.assertEqual(importer._column_spec("TRANSACTION DETAILS", "DD/UTR NO.", None), ("payment", "reference"))
		self.assertIsNone(importer._column_spec("TRANSACTION DETAILS", "DELIVERY CHARGE", None))

	def test_payment_value_is_stored_and_dropped(self):
		record = importer._empty_record(5)
		importer._put_value(record, ("payment", "mode"), "UPI")
		self.assertEqual(record["payment"]["mode"], "UPI")
		importer._drop_value(record, ("payment", "mode"))
		self.assertNotIn("mode", record["payment"])

	def test_read_payment(self):
		pay = importer._read_payment(
			{"mode": "UTR", "bank": "SBI", "reference": "123", "amount": "1,95,440", "status": "CONFIREMED", "date": ""}
		)
		self.assertEqual((pay.mode, pay.reference, pay.amount, pay.confirmed), ("neft", "123", 195440, True))
		self.assertIsNone(pay.date)

	def test_not_confirmed_and_bad_amount(self):
		pay = importer._read_payment({"mode": "UPI", "amount": "abc", "status": "NOT CONFIRMED"})
		self.assertFalse(pay.confirmed)
		self.assertIsNone(pay.amount)
