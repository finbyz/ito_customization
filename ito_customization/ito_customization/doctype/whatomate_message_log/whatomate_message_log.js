// Copyright (c) 2026, FinByz Tech Pvt Ltd and contributors
// For license information, please see license.txt

frappe.ui.form.on("Whatomate Message Log", {
	refresh(frm) {
		if (!["Sent", "Delivered"].includes(frm.doc.status)) return;
		frm.add_custom_button(__("Check WhatsApp Status"), () =>
			frappe.call({
				method: "ito_customization.ito_customization.doc_events.whatsapp_outputs.check_status",
				args: { names: [frm.doc.name] },
				freeze: true,
				callback: () => frm.reload_doc(),
			})
		);
	},
});
