import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, getdate

from ito_customization.ito_customization.round_two import (
	BOOK_TYPES,
	LITTLE_CHAMP_BOOKS,
	OWN_BOOK,
	get_item_prices,
	get_subjects,
)


class Round2Settings(Document):
	def validate(self):
		self.validate_fee_item()
		self.validate_dates()
		self.validate_subjects()
		self.validate_books()

	def validate_fee_item(self):
		"""Round 2 payments are told apart by their item, so it cannot be a Round 1 item."""
		for item in (self.fee_item, self.lc_fee_item):
			form_name = item and frappe.db.get_value("Item", item, "custom_form_name")
			if form_name:
				frappe.throw(
					_("{0} is already the fee item of {1}. Create a separate Item for Round 2.").format(
						frappe.bold(item), form_name
					)
				)

	def validate_dates(self):
		for prefix, program in (("", _("ITO")), ("lc_", _("Little Champ"))):
			opens, deadline, review = (
				getdate(value) if value else None
				for value in (
					self.get(prefix + field)
					for field in ("registration_opens_on", "application_deadline", "review_window_deadline")
				)
			)
			# Without a deadline the registration would never close.
			if not deadline and self.get("lc_enabled" if prefix else "enabled"):
				frappe.throw(_("{0} Dates: set the Application Deadline to open Round 2.").format(program))
			if opens and deadline and opens > deadline:
				frappe.throw(
					_("{0} Dates: Registration Opens On must be on or before the Application Deadline.").format(program)
				)
			if deadline and review and review < deadline:
				frappe.throw(
					_("{0} Dates: Review Window Deadline must be on or after the Application Deadline.").format(program)
				)

	def validate_subjects(self):
		# The same exam can exist under two names, so compare the exam codes.
		for table, little_champ in (("subjects", False), ("lc_subjects", True)):
			seen, label = set(), self.meta.get_label(table)
			for row, subject in zip(self.get(table), get_subjects(self, little_champ), strict=True):
				if subject["abbr"] in seen:
					frappe.throw(_("{0}, row {1}: {2} is already in the list.").format(label, row.idx, subject["abbr"]))
				seen.add(subject["abbr"])
				is_lc_subject = bool(frappe.get_cached_value("School Subject", row.subject, "little_champ"))
				if is_lc_subject != little_champ:
					frappe.throw(
						_("{0}, row {1}: {2} belongs to the other subjects table.").format(label, row.idx, row.subject)
					)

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
			self.check_book_program(row)
			row.item_price = prices.get(row.item, 0)
			if row.book_type in own and not flt(row.item_price):
				without_price.append(_("Row {0}: {1}").format(row.idx, frappe.bold(row.item)))
		if without_price:
			frappe.throw(
				_("These books are disabled or have no selling price. Correct the Item, or add an Item Price.")
				+ "<br><br>"
				+ "<br>".join(without_price)
			)

	def check_book_program(self, row):
		"""Text Book and Work Book are Little Champ books, the other types are ITO books."""
		is_lc_book = row.book_type in {BOOK_TYPES[field][0] for field in LITTLE_CHAMP_BOOKS}
		for doctype, name in (("School Subject", row.subject), ("Class", row.get("class"))):
			if bool(frappe.get_cached_value(doctype, name, "little_champ")) != is_lc_book:
				frappe.throw(
					_("Round 2 Books, row {0}: there is no {1} for {2}.").format(row.idx, row.book_type, frappe.bold(name))
				)
