// Copyright (c) 2026, FinByz Tech Pvt Ltd and contributors
// For license information, please see license.txt

frappe.listview_settings["Whatomate Template"] = {
	onload(listview) {
		if (!frappe.user.has_role(["System Manager", "ITO Event Manager"])) return;
		listview.page.add_inner_button(__("New WhatsApp Template"), () => ito_whatsapp.open_template_builder());
	},
};
