// Copyright (c) 2026, FinByz Tech Pvt Ltd and contributors
// For license information, please see license.txt

const MAPPING_API = "ito_customization.ito_customization.doc_events.whatsapp_mapping";

frappe.ui.form.on("Whatomate Template", {
	refresh(frm) {
		render_template_preview(frm);
		render_variable_guide(frm);
		render_mapping_summary(frm);
		if (frm.is_new()) return;
		if ((frm.doc.variables || []).length) {
			frm.add_custom_button(__("Map Variables"), () => open_mapping_editor(frm));
		}
		frm.add_custom_button(__("Preview with a Registration"), () => preview_with_registration(frm), __("More"));
		if (frm.doc.active) {
			frm.add_custom_button(__("Send to an Excel List"), () => ito_whatsapp.open_list_dialog(frm.doc.name), __("More"));
		}
		if (frappe.user.has_role(["System Manager", "ITO Event Manager"])) {
			frm.add_custom_button(__("Copy as New Template (add buttons)"), () => ito_whatsapp.open_template_builder(frm.doc.name), __("More"));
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

// Which forms have every variable mapped, at a glance.
function render_mapping_summary(frm) {
	const f = frm.fields_dict.mapping_summary;
	if (!f) return;
	const esc = frappe.utils.escape_html;
	const vars = (frm.doc.variables || []).map((v) => v.variable);
	if (!vars.length) return f.$wrapper.html(`<div class="text-muted small">${__("This template has no variables: nothing to map.")}</div>`);
	const by_form = {};
	(frm.doc.mappings || []).forEach((m) => (by_form[m.document_type] = by_form[m.document_type] || new Set()).add(m.variable));
	const jinja = new Set((frm.doc.variables || []).filter((v) => v.value).map((v) => v.variable));
	const forms = Object.keys(by_form);
	const rows = forms
		.map((form) => {
			const missing = vars.filter((v) => !by_form[form].has(v) && !jinja.has(v));
			return `<tr><td>${esc(__(form))}</td><td>${
				missing.length
					? `<span class="indicator-pill orange">${__("Missing {0}", [missing.map((v) => `{{${esc(v)}}}`).join(", ")])}</span>`
					: `<span class="indicator-pill green">${__("All mapped")}</span>`
			}</td></tr>`;
		})
		.join("");
	f.$wrapper.html(`
		<div class="text-muted small" style="margin-bottom:6px">${__("Use Map Variables (top of the form) to choose, for each form, the field that fills each variable.")}</div>
		${forms.length ? `<table class="table table-bordered table-sm" style="max-width:640px">${rows}</table>` : `<div class="text-muted small">${__("Not mapped for any form yet.")}</div>`}`);
}

function open_mapping_editor(frm, doctype) {
	if (frm.is_dirty()) return frappe.msgprint(__("Save first."));
	frappe.call({
		method: `${MAPPING_API}.get_mapping_editor`,
		args: { template: frm.doc.name, doctype: doctype || null },
		callback(r) {
			if (r.message) mapping_dialog(frm, r.message);
		},
	});
}

function mapping_dialog(frm, data) {
	const esc = frappe.utils.escape_html;
	const TEXT = "__text__";
	const EXPR = "__expr__";
	const d = new frappe.ui.Dialog({
		title: __("Map Variables: {0}", [frm.doc.template_name]),
		size: "extra-large",
		fields: [
			{
				fieldname: "doctype",
				fieldtype: "Select",
				label: __("Form"),
				options: data.forms,
				default: data.doctype,
				description: __("Forms come from Whatomate Settings > Send WhatsApp From, plus registrations."),
				onchange() {
					const dt = d.get_value("doctype");
					if (dt && dt !== data.doctype) {
						d.hide();
						open_mapping_editor(frm, dt);
					}
				},
			},
			{ fieldname: "col", fieldtype: "Column Break" },
			{
				fieldname: "record",
				fieldtype: "Link",
				label: __("Try with a Record"),
				options: data.doctype,
				description: __("Save, then pick a record to see the message filled from it."),
				onchange: () => try_record(),
			},
			{ fieldname: "sec", fieldtype: "Section Break" },
			{ fieldname: "rows", fieldtype: "HTML" },
			{ fieldname: "sec_try", fieldtype: "Section Break", label: __("Filled from the record"), hidden: 1 },
			{ fieldname: "tried", fieldtype: "HTML" },
		],
		primary_action_label: __("Save Mapping"),
		primary_action: () => save(),
	});

	const groups = {};
	data.fields.forEach((f) => (groups[f.group] = groups[f.group] || []).push(f));
	const field_opts = (selected) =>
		Object.entries(groups)
			.map(
				([group, list]) => `<optgroup label="${esc(__(group))}">${list
					.map((f) => {
						const value = f.expression ? `x:${f.value}` : `f:${f.value}`;
						return `<option value="${esc(value)}" ${value === selected ? "selected" : ""}>${esc(f.label)}</option>`;
					})
					.join("")}</optgroup>`
			)
			.join("");

	const current = (v) => {
		if ((v.value_type === "Field" || v.value_type === "PDF Link") && v.field) return `f:${v.field}`;
		if (v.value_type === "Fixed Text") return TEXT;
		if (v.value_type === "Expression") {
			const known = data.fields.find((f) => f.expression && f.value === (v.text || "").trim());
			return known ? `x:${known.value}` : EXPR;
		}
		return "";
	};

	d.fields_dict.rows.$wrapper.html(`
		<style>${ito_whatsapp.CSS}${ito_whatsapp.DOC_CSS}
			.ito-map td { vertical-align: middle; }
			.ito-map .ito-map-ctx { color: var(--text-muted); font-size: var(--text-sm); }
		</style>
		<table class="table table-bordered table-sm ito-map">
			<thead><tr><th style="width:90px">${__("Variable")}</th><th>${__("In the message")}</th><th style="width:40%">${__("Fill with")}</th><th>${__("Text")}</th></tr></thead>
			<tbody>${data.variables
				.map((v) => {
					const sel = current(v);
					const is_text = sel === TEXT || sel === EXPR;
					return `<tr data-var="${esc(v.variable)}">
						<td><b>{{${esc(v.variable)}}}</b>${v.suggested ? `<div><span class="indicator-pill blue">${__("Suggested")}</span></div>` : ""}</td>
						<td class="ito-map-ctx">${
							v.button
								? `${__("Button")} <b>${esc(v.button.text)}</b><div>${esc(v.button.url)}</div><div>${__("Fill with the part that replaces {{1}} at the end of the link.")}</div>`
								: v.context
									? `…${esc(v.context)} <b>{{${esc(v.variable)}}}</b>`
									: ""
						}${v.sample ? `<div>${__("e.g. {0}", [esc(v.sample)])}</div>` : ""}</td>
						<td><select class="form-control input-xs">
							<option value="">${__("— Not mapped —")}</option>
							${field_opts(sel)}
							<optgroup label="${esc(__("Other"))}">
								<option value="${TEXT}" ${sel === TEXT ? "selected" : ""}>${__("Fixed text...")}</option>
								${frappe.user.has_role("System Manager") || sel === EXPR ? `<option value="${EXPR}" ${sel === EXPR ? "selected" : ""}>${__("Expression (Jinja)...")}</option>` : ""}
							</optgroup>
						</select></td>
						<td><input class="form-control input-xs" value="${esc(is_text ? v.text || "" : "")}" style="${is_text ? "" : "display:none"}"></td>
					</tr>`;
				})
				.join("")}</tbody>
		</table>
		<div class="ito-wa-hint">${__("WhatsApp can only attach a file to templates that start with a document. For any other template, map a variable to a PDF link: each person gets a link to their own PDF, which opens without logging in for 90 days.")}</div>
		${data.variables.some((v) => v.jinja) ? `<div class="ito-wa-hint">${__("Variables left Not mapped use the template's Jinja column (Variables (advanced)) if it has a value.")}</div>` : ""}`);
	d.fields_dict.rows.$wrapper.find("select").on("change", function () {
		const v = this.value;
		$(this).closest("tr").find("input").toggle(v === TEXT || v === EXPR);
	});
	d.show();

	function rows() {
		const out = [];
		d.fields_dict.rows.$wrapper.find("tr[data-var]").each(function () {
			const variable = $(this).attr("data-var");
			const sel = $(this).find("select").val();
			const text = $(this).find("input").val();
			if (!sel) return;
			if (sel.startsWith("f:pdf:")) out.push({ variable, value_type: "PDF Link", field: sel.slice(2) });
			else if (sel.startsWith("f:")) out.push({ variable, value_type: "Field", field: sel.slice(2) });
			else if (sel.startsWith("x:")) out.push({ variable, value_type: "Expression", text: sel.slice(2) });
			else if (sel === TEXT) out.push({ variable, value_type: "Fixed Text", text });
			else if (sel === EXPR) out.push({ variable, value_type: "Expression", text });
		});
		return out;
	}

	function save(then) {
		frappe.call({
			method: `${MAPPING_API}.save_mappings`,
			args: { template: frm.doc.name, doctype: data.doctype, rows: rows() },
			freeze: true,
			callback(r) {
				if (r.exc) return;
				frm.reload_doc();
				if (then) return then();
				d.hide();
				frappe.show_alert({ message: __("Mapping saved for {0}", [__(data.doctype)]), indicator: "green" });
			},
		});
	}

	function try_record() {
		const name = d.get_value("record");
		if (!name) return;
		save(() =>
			frappe.call({
				method: `${MAPPING_API}.preview_mapping`,
				args: { template: frm.doc.name, doctype: data.doctype, name },
				callback(r) {
					if (!r.message) return;
					const missing = Object.entries(r.message.values).filter(([, t]) => !t).map(([v]) => `{{${v}}}`);
					d.set_df_property("sec_try", "hidden", 0);
					d.fields_dict.tried.$wrapper.html(`
						${missing.length ? `<div class="ito-wa-err">${__("Empty for this record: {0}", [missing.join(", ")])}</div>` : ""}
						${ito_whatsapp.bubble_html({ body: r.message.body }, !!missing.length)}`);
				},
			})
		);
	}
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
		<div class="text-muted small" style="margin:8px 0">${__("Use these in the Jinja column. Click one to copy it. Plain text also works.")}</div>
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
