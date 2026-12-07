// Copyright (c) 2026, FinByz Tech Pvt Ltd and contributors
// For license information, please see license.txt

frappe.ui.form.on("Whatomate Template", {
	refresh(frm) {
		render_template_preview(frm);
		render_variable_guide(frm);
		if (!frm.is_new()) {
			frm.add_custom_button(__("Preview with a Registration"), () => preview_with_registration(frm));
		}
	},
});

function render_template_preview(frm) {
	const f = frm.fields_dict.preview_html;
	if (!f) return;
	f.$wrapper.html(
		ito_whatsapp.bubble_html({ header: frm.doc.header_text, body: frm.doc.body, footer: frm.doc.footer }, true)
	);
}

function render_variable_guide(frm) {
	const f = frm.fields_dict.placeholder_guide;
	if (!f) return;
	const esc = frappe.utils.escape_html;
	const rows = ito_whatsapp.PLACEHOLDERS.map(
		([code, help]) => `<tr>
			<td style="width:45%"><code class="ito-ph" role="button" title="${esc(__("Click to copy"))}" style="cursor:pointer">${esc(code)}</code></td>
			<td class="text-muted">${esc(help)}</td>
		</tr>`
	).join("");
	f.$wrapper.html(`
		<div class="text-muted small" style="margin:8px 0">${__("Use these in Value. Click one to copy it. Plain text also works.")}</div>
		<table class="table table-bordered table-sm">${rows}</table>`);
	f.$wrapper.find(".ito-ph").on("click", (e) => frappe.utils.copy_to_clipboard($(e.currentTarget).text()));
}

function preview_with_registration(frm) {
	if (frm.is_dirty()) {
		frappe.msgprint(__("Save first, so the preview uses your latest values."));
		return;
	}
	const d = new frappe.ui.Dialog({
		title: __("Preview"),
		size: "large",
		fields: [
			{
				fieldname: "registration",
				fieldtype: "Link",
				label: __("Registration"),
				options: "Web Forms Registration",
				reqd: 1,
				get_query: () => ({ filters: { status: "Approve" } }),
			},
			{ fieldname: "result", fieldtype: "HTML" },
		],
		primary_action_label: __("Show Preview"),
		primary_action(values) {
			frappe.call({
				method: `${ito_whatsapp.API}.preview`,
				args: { template: frm.doc.name, docname: values.registration },
				callback(r) {
					const p = r.message;
					if (!p) return;
					const esc = frappe.utils.escape_html;
					d.fields_dict.result.$wrapper.html(`
						<div class="ito-wa-meta">${__("To {0}. Nothing is sent.", [esc(p.phone || __("no valid mobile"))])}</div>
						${p.error ? `<div class="ito-wa-err">${esc(p.error)}</div>` : ""}
						${ito_whatsapp.bubble_html(p, !!p.error)}`);
				},
			});
		},
	});
	d.show();
}
