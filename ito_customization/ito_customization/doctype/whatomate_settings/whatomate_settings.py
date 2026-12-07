# Copyright (c) 2026, FinByz Tech Pvt Ltd and contributors
# For license information, please see license.txt

import re

from frappe.model.document import Document

from ito_customization.ito_customization.doc_events import whatsapp_documents


class WhatomateSettings(Document):
	def validate(self):
		self.base_url = (self.base_url or "").strip().rstrip("/")
		self.account_name = (self.account_name or "").strip()
		self.default_country_code = re.sub(r"\D", "", self.default_country_code or "")
		whatsapp_documents.validate_settings(self)

	def on_update(self):
		whatsapp_documents.clear_cache()
