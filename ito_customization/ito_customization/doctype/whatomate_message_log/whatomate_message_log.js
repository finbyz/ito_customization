// Copyright (c) 2026, FinByz Tech Pvt Ltd and contributors
// For license information, please see license.txt

frappe.ui.form.on("Whatomate Message Log", {
	refresh(frm) {
		const doc = frm.doc;
		if (["Sent", "Delivered"].includes(doc.status)) {
			frm.add_custom_button(__("Check WhatsApp Status"), () =>
				frappe.call({
					method: "ito_customization.ito_customization.doc_events.whatsapp_outputs.check_status",
					args: { names: [doc.name] },
					freeze: true,
					callback: () => frm.reload_doc(),
				})
			);
		}
		if (doc.status !== "Failed" || !window.ito_whatsapp || !ito_whatsapp.followup_state) return;

		// Say plainly what happened and what to do, above the form.
		if (doc.error) frm.set_intro(frappe.utils.escape_html(doc.error.split("\n\n")[0]), doc.meta_block ? "orange" : "red");

		const st = ito_whatsapp.followup_state(doc);
		const reload = () => frm.reload_doc();
		if (st.can_retry) frm.add_custom_button(__("Retry Now"), () => ito_whatsapp.retry(doc.name, reload));
		if (doc.status === "Failed" && doc.params) {
			frm.add_custom_button(__("Send by Email Instead"), () => ito_whatsapp.email_instead(doc.name, reload));
		}
	},
});
