import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, getdate

from ito_customization.ito_customization.round_two import BOOK_TYPES, OWN_BOOK, get_item_prices, get_subjects


class Round2Settings(Document):
	def validate(self):
		self.validate_fee_item()
		self.validate_dates()
		self.validate_subjects()
		self.validate_books()

	def validate_fee_item(self):
		"""Round 2 payments are told apart by their item, so it cannot be a Round 1 item."""
		if not self.fee_item:
			return
		form_name = frappe.db.get_value("Item", self.fee_item, "custom_form_name")
		if form_name:
			frappe.throw(
				_("{0} is already the fee item of {1}. Create a separate Item for Round 2.").format(
					frappe.bold(self.fee_item), form_name
				)
			)

	def validate_dates(self):
		opens, deadline, review = (
			getdate(value) if value else None
			for value in (self.registration_opens_on, self.application_deadline, self.review_window_deadline)
		)
		if opens and deadline and opens > deadline:
			frappe.throw(_("Registration Opens On must be on or before the Application Deadline."))
		if deadline and review and review < deadline:
			frappe.throw(_("Review Window Deadline must be on or after the Application Deadline."))

	def validate_subjects(self):
		# The same exam can exist under two names, so compare the exam codes.
		seen = set()
		for row, subject in zip(self.subjects, get_subjects(self), strict=True):
			if subject["abbr"] in seen:
				frappe.throw(_("Row {0}: {1} is already in the list.").format(row.idx, subject["abbr"]))
			seen.add(subject["abbr"])

	def validate_books(self):
		"""One book per type, subject and class, each with a price: a book without one would be sold for nothing."""
		prices = get_item_prices([row.item for row in self.books if row.item])
		own = {label for label, setting in BOOK_TYPES.values() if self.get(setting) == OWN_BOOK}
		seen, without_price = set(), []
		for row in self.books:
			key = (row.book_type, row.subject, row.get("class"))
			if key in seen:
				frappe.throw(
					_("Round 2 Books, row {0}: {1}, {2}, class {3} is already in the list.").format(row.idx, *key)
				)
			seen.add(key)
			row.item_price = prices.get(row.item, 0)
			if row.book_type in own and not flt(row.item_price):
				without_price.append(_("Row {0}: {1}").format(row.idx, frappe.bold(row.item)))
		if without_price:
			frappe.throw(
				_("These books are disabled or have no selling price. Correct the Item, or add an Item Price.")
				+ "<br><br>"
				+ "<br>".join(without_price)
			)
