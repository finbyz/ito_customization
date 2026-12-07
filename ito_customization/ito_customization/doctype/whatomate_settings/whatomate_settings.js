// Copyright (c) 2026, FinByz Tech Pvt Ltd and contributors
// For license information, please see license.txt

const WHATOMATE_API = "ito_customization.ito_customization.whatomate";

frappe.ui.form.on("Whatomate Settings", {
	refresh(frm) {
		frm.add_custom_button(__("Test Connection"), () => test_connection(frm));
		if (frm.doc.enabled) {
			frm.add_custom_button(__("Sync Templates"), () => sync_templates(frm));
			frm.add_custom_button(__("Templates"), () => frappe.set_route("List", "Whatomate Template"));
			frm.add_custom_button(__("Message Log"), () => frappe.set_route("List", "Whatomate Message Log"));
		}
		listen_for_sync(frm);
	},
});

function test_connection(frm) {
	if (frm.is_dirty()) {
		frappe.msgprint(__("Save first, so the test uses these values."));
		return;
	}
	frappe.call({
		method: `${WHATOMATE_API}.test_connection`,
		freeze: true,
		freeze_message: __("Calling Whatomate..."),
		callback(r) {
			const m = r.message;
			if (!m) return;
			const esc = frappe.utils.escape_html;
			if (!m.ok) {
				frappe.msgprint({ title: __("Connection failed"), indicator: "red", message: esc(m.error) });
				return;
			}
			frappe.msgprint({
				title: __("Connected"),
				indicator: "green",
				wide: true,
				message: `<p>${__("Whatomate answered. {0} approved template(s) on the first page. Raw response:", [m.count])}</p>
					<pre style="max-height:420px;overflow:auto;font-size:12px">${esc(JSON.stringify(m.response, null, 2))}</pre>`,
			});
		},
	});
}

function sync_templates(frm) {
	frappe.call({
		method: `${WHATOMATE_API}.sync_now`,
		callback(r) {
			if (!r.exc) frappe.show_alert({ message: __("Template sync started. This takes a few seconds."), indicator: "blue" });
		},
	});
}

function listen_for_sync(frm) {
	if (frm._sync_listener) return;
	frm._sync_listener = true;
	frappe.realtime.on("whatomate_sync_done", (data) => {
		frappe.show_alert({ message: data.message, indicator: data.indicator }, 10);
		if (cur_frm && cur_frm.doctype === "Whatomate Settings") cur_frm.reload_doc();
	});
}

frappe.ui.form.on("Whatomate Settings", {
	setup(frm) {
		frm.set_query("document_type", "enabled_doctypes", () => ({ filters: { istable: 0, issingle: 0 } }));
		frm.set_query("default_template", "enabled_doctypes", () => ({ filters: { active: 1, status: "APPROVED" } }));
		frm.set_query("print_format", "enabled_doctypes", (doc, cdt, cdn) => ({
			filters: { doc_type: locals[cdt][cdn].document_type, disabled: 0 },
		}));
	},
	after_save(frm) {
		// The WhatsApp buttons follow this table: refresh the list this browser uses without a reload.
		frappe.boot.whatsapp_doctypes = frm.doc.enabled
			? (frm.doc.enabled_doctypes || []).filter((r) => r.enabled).map((r) => r.document_type)
			: [];
		if (window.ito_whatsapp) ito_whatsapp.register_doctypes(frappe.boot.whatsapp_doctypes);
	},
});

frappe.ui.form.on("Whatomate Enabled DocType", {
	document_type(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (!row.document_type) return;
		frappe.call({
			method: "ito_customization.ito_customization.doc_events.whatsapp_documents.suggest_mobile_field",
			args: { doctype: row.document_type },
			callback(r) {
				const m = r.message;
				if (!m) return;
				frappe.model.set_value(cdt, cdn, "mobile_field", m.detected || "");
				const names = m.fields.map((f) => `${f.fieldname} (${f.label})`).join(", ");
				frappe.show_alert(
					{
						message: m.detected
							? __("Using {0} for the mobile number. Other phone fields: {1}", [m.detected, names || __("none")])
							: __("{0} has no phone field. Numbers will come from its linked Contacts.", [row.document_type]),
						indicator: m.detected ? "green" : "orange",
					},
					10
				);
			},
		});
	},
});
