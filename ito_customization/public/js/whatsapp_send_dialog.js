// Copyright (c) 2026, FinByz Tech Pvt Ltd and contributors
// For license information, please see license.txt

// Shared "Send WhatsApp" dialog, used on the ITO Event form, the Web Forms Registration form and list.
// Server side: ito_customization/doc_events/whatsapp_outputs.py

frappe.provide("ito_whatsapp");

ito_whatsapp.API = "ito_customization.ito_customization.doc_events.whatsapp_outputs";
ito_whatsapp.FOLLOWUP_API = "ito_customization.ito_customization.doc_events.whatsapp_followup";

// Values usable in a variable. Keep in step with event_context() / render_context() in event_outputs.py.
ito_whatsapp.PLACEHOLDERS = [
	["{{ doc.full_name }}", __("Full name")],
	["{{ doc.designation }}", __("Designation")],
	["{{ doc.school_name }}", __("School name")],
	["{{ doc.school_city }}", __("City")],
	["{{ doc.mobile_number }}", __("Mobile number")],
	["{{ event.event_name }}", __("Event name")],
	["{{ event.date_long }}", __("23 November 2026")],
	["{{ event.weekday }}", __("Monday")],
	["{{ event.time_display }}", __("10:00 AM – 1:00 PM")],
	["{{ event.venue_name }}", __("Venue name")],
	["{{ event.venue_address }}", __("Venue address")],
	["{{ event.venue_map_url }}", __("Google Maps link")],
	["{{ event.details.<key> }}", __("A row of the event's Extra Details")],
	["{{ page_url }}", __("Link to the online E-Pass page")],
	// Sends from Lead, Customer, Teacher, ... (Whatomate Settings > Send WhatsApp From)
	["{{ recipient_name }}", __("Other forms: name of the person chosen in the dialog")],
	["{{ first_name }}", __("Other forms: their first name")],
	["{{ title }}", __("Other forms: the record's title, e.g. the customer name")],
	["{{ sender }}", __("Other forms: name of the user sending it")],
	["{{ today }}", __("Other forms: today's date, e.g. 7 December 2026")],
];

ito_whatsapp.CSS = `
.ito-wa-bubble { background: #e7fcd6; color: #111; border-radius: 8px; padding: 10px 12px; max-width: 520px; box-shadow: 0 1px 1px rgba(0,0,0,.08); font-size: var(--text-md); }
.ito-wa-bubble > div { white-space: pre-wrap; }
.ito-wa-bubble .ito-wa-h { font-weight: 600; margin-bottom: 6px; }
.ito-wa-bubble .ito-wa-f { color: #667; font-size: var(--text-sm); margin-top: 6px; }
.ito-wa-var { background: #fff3c4; border-radius: 3px; padding: 0 2px; }
.ito-wa-meta { color: var(--text-muted); font-size: var(--text-sm); margin-bottom: 8px; }
.ito-wa-err { color: var(--red-600, #c53030); margin-bottom: 8px; }
.ito-wa-sum { display: flex; gap: 18px; flex-wrap: wrap; margin-bottom: 6px; }
.ito-wa-sum b { font-size: 18px; display: block; }
.ito-wa-sum .ok b { color: var(--green-600, #278f4f); }
.ito-wa-sum .warn b { color: var(--orange-600, #c05621); }
.ito-wa-mkt { background: var(--yellow-50, #fffbea); border: 1px solid var(--yellow-300, #f6e05e); border-radius: 6px; padding: 8px 10px; margin: 4px 0 8px; font-size: var(--text-sm); }
.ito-wa-acts { margin-top: 4px; display: flex; gap: 6px; flex-wrap: wrap; }
`;

// Meta may hold back or never deliver a MARKETING template (frequency limit, Meta test group).
ito_whatsapp.category_note = function (category) {
	if ((category || "").toUpperCase() !== "MARKETING") return "";
	return `<style>${ito_whatsapp.CSS}</style><div class="ito-wa-mkt">⚠️ ${__(
		"This is a <b>MARKETING</b> template, so delivery is not guaranteed. Meta holds it back for numbers that had many marketing messages lately, and never delivers it to some numbers. For confirmations, passes and reminders, use a <b>UTILITY</b> template."
	)}</div>`;
};

// Message bubble. Raw template text gets its {{variables}} highlighted.
ito_whatsapp.bubble_html = function ({ header, body, footer }, highlight) {
	const esc = frappe.utils.escape_html;
	const mark = (t) => {
		const safe = esc(t || "");
		return highlight ? safe.replace(/{{\s*([A-Za-z0-9_]+)\s*}}/g, '<span class="ito-wa-var">{{$1}}</span>') : safe;
	};
	return `<style>${ito_whatsapp.CSS}</style>
		<div class="ito-wa-bubble">
			${header ? `<div class="ito-wa-h">${mark(header)}</div>` : ""}
			<div>${mark(body)}</div>
			${footer ? `<div class="ito-wa-f">${mark(footer)}</div>` : ""}
		</div>`;
};

/**
 * opts.mode: "event" | "registration" | "bulk"
 * opts.event (event), opts.docname (registration), opts.names (bulk), opts.on_done(result)
 */
ito_whatsapp.open_send_dialog = function (opts) {
	const is_event = opts.mode === "event";
	const sample_doc = opts.docname || (opts.names && opts.names[0]) || null;
	let details = null;

	const d = new frappe.ui.Dialog({
		title: __("Send WhatsApp Notification"),
		size: "extra-large",
		fields: [
			{
				fieldname: "template",
				fieldtype: "Link",
				label: __("WhatsApp Template"),
				options: "Whatomate Template",
				reqd: 1,
				get_query: () => ({ filters: { active: 1, status: "APPROVED" } }),
				onchange: () => load_template(),
			},
			{ fieldname: "col1", fieldtype: "Column Break" },
			{
				fieldname: "resend",
				fieldtype: "Check",
				label: __("Also send to people who already got this template"),
				hidden: !is_event,
				onchange: () => refresh_summary(),
			},
			{ fieldname: "summary", fieldtype: "HTML" },
			{ fieldname: "category_note", fieldtype: "HTML" },
			{
				fieldname: "pdf_output",
				fieldtype: "Select",
				label: __("PDF to Send"),
				hidden: 1,
				description: __("This template has a document header: each person gets their own copy of this PDF."),
			},
			{
				fieldname: "header_file",
				fieldtype: "Select",
				label: __("Image to Send"),
				hidden: 1,
				onchange: () => on_header_file_change(),
			},
			{ fieldname: "header_note", fieldtype: "HTML" },
			{
				fieldname: "sec_vars",
				fieldtype: "Section Break",
				label: __("Variables"),
				description: __("Each registration gets its own values, from the template's mapping. Type in Change only to send the same text to everyone in this send."),
			},
			{ fieldname: "unmapped_note", fieldtype: "HTML" },
			{
				fieldname: "variables",
				fieldtype: "Table",
				cannot_add_rows: true,
				cannot_delete_rows: true,
				in_place_edit: true,
				data: [],
				fields: [
					{ fieldname: "variable", fieldtype: "Data", label: __("Variable"), read_only: 1, in_list_view: 1, columns: 1 },
					{ fieldname: "source", fieldtype: "Data", label: __("Filled From"), read_only: 1, in_list_view: 1, columns: 4 },
					{ fieldname: "value", fieldtype: "Data", label: __("Change (optional)"), in_list_view: 1, columns: 5 },
				],
			},
			{ fieldname: "refresh_btn", fieldtype: "Button", label: __("Refresh Preview"), click: () => refresh_preview() },
			{ fieldname: "sec_prev", fieldtype: "Section Break", label: __("Preview") },
			{ fieldname: "preview", fieldtype: "HTML" },
		],
		primary_action_label: __("Send"),
		primary_action: () => confirm_send(),
	});
	d.fields_dict.preview.$wrapper.html(`<div class="text-muted small">${__("Pick a template.")}</div>`);
	d.show();

	function overrides() {
		const o = {};
		(d.fields_dict.variables.grid.get_data() || []).forEach((r) => (o[r.variable] = r.value || ""));
		return o;
	}

	function load_template() {
		const template = d.get_value("template");
		details = null;
		d.fields_dict.category_note.$wrapper.html("");
		if (!template) return;
		frappe.call({
			method: `${ito_whatsapp.API}.get_template_details`,
			args: { template },
			callback(r) {
				if (!r.message) return;
				details = r.message;
				d.fields_dict.category_note.$wrapper.html(ito_whatsapp.category_note(details.category));
				d.fields_dict.unmapped_note.$wrapper.html(
					details.unmapped && details.unmapped.length
						? `<div class="ito-wa-mkt">${__("Nothing fills {0} for registrations yet. Type it in Change, or map it on the template (Map Variables).", [
								details.unmapped.map((v) => `{{${v}}}`).join(", "),
							])}</div>`
						: ""
				);
				setup_header();
				const grid = d.fields_dict.variables;
				grid.df.data = details.variables.map((v) => ({ variable: v.variable, source: v.source || __("Nothing yet"), value: "" }));
				grid.grid.refresh();
				refresh_summary();
				refresh_preview();
			},
		});
	}

	let header_files = [];
	let header_event = null;
	let can_attach = false;
	const UPLOAD = "__upload__";
	const EXTS = { IMAGE: [".jpg", ".jpeg", ".png"], VIDEO: [".mp4", ".3gp"] };

	function setup_header() {
		const kind = details.header_type || "";
		const $note = d.fields_dict.header_note.$wrapper.empty();
		d.set_df_property("pdf_output", "hidden", kind !== "DOCUMENT");
		d.set_df_property("header_file", "hidden", !EXTS[kind]);
		if (EXTS[kind]) return load_header_files(kind);
		if (kind !== "DOCUMENT") return;
		frappe.call({
			method: `${ito_whatsapp.API}.get_pdf_outputs`,
			args: { event: is_event ? opts.event : null, docname: opts.docname || null },
			callback(r) {
				const outputs = r.message || [];
				d.set_df_property("pdf_output", "options", outputs);
				const preferred = [details.event_output, "E-Pass"].find((o) => o && outputs.includes(o));
				if (outputs.length) d.set_value("pdf_output", preferred || outputs[0]);
				else $note.html(`<div class="ito-wa-err">${__("This event has no output with a Print Format, so there is no PDF to send.")}</div>`);
			},
		});
	}

	function load_header_files(kind, select_url) {
		const is_image = kind === "IMAGE";
		d.set_df_property("header_file", "label", is_image ? __("Image to Send") : __("Video to Send"));
		d.set_df_property(
			"header_file",
			"description",
			is_image
				? __("This template starts with a picture. Everyone in this send gets the same image (JPG or PNG).")
				: __("This template starts with a video. Everyone in this send gets the same video (MP4).")
		);
		frappe.call({
			method: `${ito_whatsapp.API}.get_header_files`,
			args: { kind, event: is_event ? opts.event : null, docname: opts.docname || null },
			callback(r) {
				const m = r.message || {};
				header_event = m.event;
				can_attach = m.can_attach;
				const seen = new Set();
				// The template's own default file is chosen on purpose by whoever looks after the template.
				const fallback = details.header_file
					? [{ file_url: details.header_file, file_name: `${details.header_file.split("/").pop()} (${__("template default")})` }]
					: [];
				select_url = select_url || details.header_file || null;
				header_files = header_files.concat(fallback, m.files || []).filter((f) => !seen.has(f.file_url) && seen.add(f.file_url));
				const options = header_files
					.filter((f) => EXTS[kind].some((e) => (f.file_name || "").toLowerCase().endsWith(e)))
					.map((f) => ({ value: f.file_url, label: f.file_name }));
				// Always start empty: the user picks on purpose (a registration's own files, such as a profile photo,
				// are listed too and must never go out by default), and the upload window only opens when asked for.
				options.unshift({ value: "", label: is_image ? __("Choose an image...") : __("Choose a video...") });
				options.push({ value: UPLOAD, label: is_image ? __("Upload an image...") : __("Upload a video...") });
				d.set_df_property("header_file", "options", options);
				d.set_value("header_file", select_url || options[0].value);
			},
		});
	}

	function on_header_file_change() {
		const kind = details && details.header_type;
		if (d.get_value("header_file") !== UPLOAD) return details && refresh_preview();
		new frappe.ui.FileUploader({
			// Kept on the event, so the next send can pick it again.
			...(can_attach && header_event ? { doctype: "ITO Event", docname: header_event } : {}),
			folder: "Home/Attachments",
			restrictions: { allowed_file_types: EXTS[kind] },
			on_success(file) {
				header_files.unshift({ file_name: file.file_name, file_url: file.file_url });
				load_header_files(kind, file.file_url);
			},
		});
	}

	function header_file_label() {
		const url = d.get_value("header_file");
		const f = header_files.find((x) => x.file_url === url);
		const icon = details.header_type === "IMAGE" ? "🖼️" : "🎬";
		return f ? `${icon} ${f.file_name}` : `⚠️ ${__("No file chosen")}`;
	}

	function refresh_summary() {
		const $s = d.fields_dict.summary.$wrapper;
		if (!is_event) {
			const n = opts.mode === "bulk" ? opts.names.length : 1;
			$s.html(`<div class="ito-wa-meta">${__("{0} registration(s) selected. Only approved ones with a valid mobile number get the message.", [n])}</div>`);
			return;
		}
		frappe.call({
			method: `${ito_whatsapp.API}.get_event_audience`,
			args: { event: opts.event, template: d.get_value("template") || null, resend: d.get_value("resend") || 0 },
			callback(r) {
				const a = r.message;
				if (!a) return;
				d._will_send = a.will_send;
				$s.html(`<style>${ito_whatsapp.CSS}</style>
					<div class="ito-wa-sum">
						<div><b>${a.approved}</b>${__("Approved")}</div>
						<div class="ok"><b>${a.will_send}</b>${__("Will get it")}</div>
						<div class="warn"><b>${a.no_phone}</b>${__("No valid mobile")}</div>
						<div class="warn"><b>${a.already_sent}</b>${__("Already sent")}</div>
					</div>`);
			},
		});
	}

	function refresh_preview() {
		const $p = d.fields_dict.preview.$wrapper;
		const template = d.get_value("template");
		if (!template) return;
		frappe.call({
			method: `${ito_whatsapp.API}.preview`,
			args: { template, docname: sample_doc, event: is_event ? opts.event : null, overrides: overrides() },
			error() {
				if (details) $p.html(ito_whatsapp.bubble_html({ header: details.header_text, body: details.body, footer: details.footer }, true));
			},
			callback(r) {
				const p = r.message;
				if (!p) return;
				const esc = frappe.utils.escape_html;
				if (details && details.header_type === "DOCUMENT") p.header = `📄 ${d.get_value("pdf_output") || __("PDF")}`;
				if (details && EXTS[details.header_type]) p.header = header_file_label();
				$p.html(`
					<div class="ito-wa-meta">${__("As {0} ({1}) would get it. Nothing is sent.", [esc(p.full_name || p.docname), esc(p.phone || __("no valid mobile"))])}</div>
					${p.error ? `<div class="ito-wa-err">${esc(p.error)}</div>` : ""}
					${ito_whatsapp.bubble_html(p, !!p.error)}`);
			},
		});
	}

	function confirm_send() {
		const template = d.get_value("template");
		if (!template) return;
		const typed = overrides();
		const empty = ((details && details.unmapped) || []).filter((v) => !(typed[v] || "").trim());
		if (empty.length) {
			frappe.msgprint(__("Nothing fills {0}. Type it in Change, or map it on the template.", [empty.map((v) => `{{${v}}}`).join(", ")]));
			return;
		}
		const kind = details && details.header_type;
		const file = d.get_value("header_file");
		if (EXTS[kind] && (!file || file === UPLOAD)) {
			frappe.msgprint(kind === "IMAGE" ? __("Choose the image to send with this template.") : __("Choose the video to send with this template."));
			return;
		}
		const msg = is_event
			? __("Send this WhatsApp message to {0} approved registration(s) of {1}?", [d._will_send ?? "?", opts.event])
			: opts.mode === "bulk"
				? __("Send this WhatsApp message to {0} selected registration(s)?", [opts.names.length])
				: __("Send this WhatsApp message to {0}?", [opts.docname]);
		frappe.confirm(msg, () => send(template));
	}

	function send(template) {
		const kind = details && details.header_type;
		const args = {
			template,
			overrides: overrides(),
			pdf_output: kind === "DOCUMENT" ? d.get_value("pdf_output") || null : null,
			header_file: EXTS[kind] ? d.get_value("header_file") || null : null,
		};
		let method;
		if (is_event) {
			method = "send_for_event";
			Object.assign(args, { event: opts.event, resend: d.get_value("resend") || 0 });
		} else if (opts.mode === "bulk") {
			method = "bulk_send";
			args.names = opts.names;
		} else {
			method = "send_for_registration";
			args.docname = opts.docname;
		}
		frappe.call({
			method: `${ito_whatsapp.API}.${method}`,
			args,
			freeze: true,
			freeze_message: __("Queuing WhatsApp messages..."),
			callback(r) {
				if (r.exc) return;
				d.hide();
				const m = r.message;
				if (method === "send_for_registration") {
					frappe.show_alert({ message: __("WhatsApp message queued"), indicator: "green" });
				} else if (m && m.background) {
					frappe.show_alert({ message: __("Queuing {0} WhatsApp message(s) in the background. You'll see the result here.", [m.expected]), indicator: "blue" }, 8);
					frappe.realtime.off("whatsapp_event_send_done");
					frappe.realtime.on("whatsapp_event_send_done", (res) => {
						frappe.realtime.off("whatsapp_event_send_done");
						ito_whatsapp.show_result(res);
						opts.on_done && opts.on_done(res);
					});
					return;
				} else if (m) {
					ito_whatsapp.show_result(m);
				}
				opts.on_done && opts.on_done(m);
			},
		});
	}
};

ito_whatsapp.show_result = function ({ queued = [], skipped = [] }) {
	if (!skipped.length) {
		frappe.show_alert({ message: __("{0} WhatsApp message(s) queued", [queued.length]), indicator: "green" });
		return;
	}
	const esc = frappe.utils.escape_html;
	const rows = skipped
		.map(
			(s, i) => `<tr>
				<td>${i + 1}</td>
				<td><a href="/app/web-forms-registration/${encodeURIComponent(s.name)}" target="_blank" rel="noopener">${esc(s.name)}</a></td>
				<td>${esc(s.full_name || "")}</td>
				<td>${esc(s.mobile_number || "")}</td>
				<td>${esc(__(s.reason || ""))}</td>
			</tr>`
		)
		.join("");
	frappe.msgprint({
		title: __("{0} queued, {1} not sent", [queued.length, skipped.length]),
		indicator: queued.length ? "orange" : "red",
		wide: true,
		message: `<div style="max-height:380px;overflow:auto">
			<table class="table table-bordered table-sm" style="margin:0">
				<thead><tr><th>#</th><th>${__("Record")}</th><th>${__("Name")}</th><th>${__("Mobile")}</th><th>${__("Reason")}</th></tr></thead>
				<tbody>${rows}</tbody>
			</table></div>`,
	});
};


// ----------------------------------------------------------------------------
// Any document type listed in Whatomate Settings > Send WhatsApp From
// Server side: ito_customization/doc_events/whatsapp_documents.py
// ----------------------------------------------------------------------------

ito_whatsapp.DOC_API = "ito_customization.ito_customization.doc_events.whatsapp_documents";
ito_whatsapp._registered = new Set();

ito_whatsapp.register_doctypes = function (doctypes) {
	(doctypes || []).forEach((dt) => {
		if (ito_whatsapp._registered.has(dt)) return;
		ito_whatsapp._registered.add(dt);
		frappe.ui.form.on(dt, {
			refresh(frm) {
				ito_whatsapp.add_form_buttons(frm);
			},
		});
	});
};

ito_whatsapp.add_form_buttons = function (frm) {
	// Turned off in settings since this page loaded: no button.
	if (frm.is_new() || !(frappe.boot.whatsapp_doctypes || []).includes(frm.doctype)) return;
	const group = __("WhatsApp");
	frm.add_custom_button(__("Send Message"), () => ito_whatsapp.open_document_dialog(frm), group);
	frm.add_custom_button(__("Message History"), () => ito_whatsapp.show_history(frm), group);
};

if (frappe.boot && frappe.boot.whatsapp_doctypes) {
	ito_whatsapp.register_doctypes(frappe.boot.whatsapp_doctypes);
} else {
	$(document).on("startup", () => ito_whatsapp.register_doctypes(frappe.boot.whatsapp_doctypes));
}

ito_whatsapp.DOC_CSS = `
.ito-wa-vars { display: grid; grid-template-columns: max-content 1fr; gap: 8px 12px; align-items: center; }
.ito-wa-vars label { margin: 0; font-weight: 600; white-space: nowrap; }
.ito-wa-vars input.ito-wa-empty { border-color: var(--orange-500, #ed8936); }
.ito-wa-hint { color: var(--text-muted); font-size: var(--text-sm); }
.ito-wa-status { display: inline-block; border-radius: 9px; padding: 0 8px; font-size: 12px; }
.ito-wa-status.Sent { background: var(--cyan-100, #e0f7fa); color: var(--cyan-800, #155e75); }
.ito-wa-status.Delivered, .ito-wa-status.Read { background: var(--green-100, #e6f6ec); color: var(--green-700, #22543d); }
.ito-wa-status.Queued { background: var(--blue-100, #e6f0ff); color: var(--blue-700, #2c5282); }
.ito-wa-status.Failed, .ito-wa-status.Skipped { background: var(--red-100, #fde8e8); color: var(--red-700, #9b2c2c); }
`;

ito_whatsapp.OTHER = "__other__";
ito_whatsapp.PDF = "__pdf__";
ito_whatsapp.UPLOAD = "__upload__";

ito_whatsapp.open_document_dialog = function (frm) {
	frappe.call({
		method: `${ito_whatsapp.DOC_API}.get_dialog_data`,
		args: { doctype: frm.doctype, name: frm.doc.name },
		freeze: true,
		callback(r) {
			if (r.message) ito_whatsapp._document_dialog(frm, r.message);
		},
	});
};

ito_whatsapp._document_dialog = function (frm, data) {
	const esc = frappe.utils.escape_html;
	const { OTHER, PDF, UPLOAD } = ito_whatsapp;
	let tpl = null; // prepare_template() result
	let edited = {}; // variables the user typed in, kept when the recipient changes
	let files = data.files.slice();

	const recipient_options = data.recipients.map((p, i) => ({
		value: String(i),
		label: `${p.name} · ${p.display}${p.source ? ` (${p.source})` : ""}`,
	}));
	recipient_options.push({ value: OTHER, label: __("Another number...") });

	const d = new frappe.ui.Dialog({
		title: __("Send WhatsApp to {0}", [data.title]),
		size: "large",
		fields: [
			{ fieldtype: "Section Break", label: __("1. Who gets it") },
			{
				fieldname: "recipient",
				fieldtype: "Select",
				label: __("Send To"),
				options: recipient_options,
				default: data.recipients.length ? "0" : OTHER,
				reqd: 1,
				onchange: () => on_recipient_change(),
			},
			{
				fieldname: "other_phone",
				fieldtype: "Data",
				label: __("Mobile Number"),
				depends_on: `eval:doc.recipient=="${OTHER}"`,
				description: __("10 digits for India, or the full number with the country code."),
			},
			{ fieldtype: "Section Break", label: __("2. Template") },
			{
				fieldname: "template",
				fieldtype: "Autocomplete",
				label: __("WhatsApp Template"),
				reqd: 1,
				options: data.templates.map((t) => ({
					value: t.name,
					label: `${t.display_name || t.template_name} (${t.language})`,
					description: [t.category, t.header_type && t.header_type !== "TEXT" ? __("{0} header", [t.header_type.toLowerCase()]) : ""].filter(Boolean).join(" · "),
				})),
				description: __("Only templates approved by Meta are listed. New ones appear within an hour of approval."),
				onchange: () => load_template(),
			},
			{ fieldname: "template_note", fieldtype: "HTML" },
			{ fieldtype: "Section Break", fieldname: "sec_header", label: __("Attachment"), hidden: 1 },
			{ fieldname: "header_choice", fieldtype: "Select", label: __("File to Send"), onchange: () => on_header_change() },
			{ fieldname: "header_hint", fieldtype: "HTML" },
			{ fieldtype: "Section Break", fieldname: "sec_vars", label: __("3. Fill in the message"), hidden: 1 },
			{ fieldname: "vars", fieldtype: "HTML" },
			{ fieldtype: "Section Break", label: __("4. Check before sending") },
			{ fieldname: "preview", fieldtype: "HTML" },
		],
		primary_action_label: __("Send WhatsApp"),
		primary_action: () => confirm_send(),
	});
	d.fields_dict.preview.$wrapper.html(`<div class="ito-wa-hint">${__("Pick a template to see the message.")}</div>`);
	d.show();
	if (!data.recipients.length) {
		frappe.show_alert({ message: __("This record has no valid mobile number. Type the number to send to."), indicator: "orange" }, 6);
	}
	if (data.default_template) d.set_value("template", data.default_template);

	function recipient() {
		const v = d.get_value("recipient");
		if (v === OTHER) return { phone: (d.get_value("other_phone") || "").trim(), name: data.title, display: d.get_value("other_phone") };
		return data.recipients[cint(v)];
	}

	function on_recipient_change() {
		if (tpl) load_template(true);
		render_preview();
	}

	function load_template(keep_edits) {
		const template = d.get_value("template");
		if (!template) return;
		if (!keep_edits) edited = {};
		frappe.call({
			method: `${ito_whatsapp.DOC_API}.prepare_template`,
			args: { doctype: frm.doctype, name: frm.doc.name, template, recipient_name: (recipient() || {}).name || null },
			callback(r) {
				if (!r.message || r.message.name !== d.get_value("template")) return;
				tpl = r.message;
				d.fields_dict.template_note.$wrapper.html(ito_whatsapp.category_note(tpl.category));
				tpl.variables.forEach((v) => {
					if (v.variable in edited) v.value = edited[v.variable];
				});
				render_vars();
				setup_header();
				render_preview();
			},
		});
	}

	function render_vars() {
		const $w = d.fields_dict.vars.$wrapper;
		d.set_df_property("sec_vars", "hidden", !tpl.variables.length);
		if (!tpl.variables.length) return $w.empty();
		$w.html(`<style>${ito_whatsapp.CSS}${ito_whatsapp.DOC_CSS}</style>
			<div class="ito-wa-hint" style="margin-bottom:8px">${__("Filled from this record where possible. Type over anything you want to change.")}</div>
			<div class="ito-wa-vars">
				${tpl.variables
					.map(
						(v) => `<label for="ito-wa-v-${esc(v.variable)}">{{${esc(v.variable)}}}${
							v.source ? `<div class="ito-wa-hint" style="font-weight:normal">${esc(v.source)}</div>` : ""
						}</label>
						<input id="ito-wa-v-${esc(v.variable)}" class="form-control" data-var="${esc(v.variable)}"
							value="${esc(v.value || "")}" placeholder="${esc(v.sample ? __("e.g. {0}", [v.sample]) : "")}">`
					)
					.join("")}
			</div>`);
		$w.find("input").on("input", function () {
			const name = $(this).attr("data-var");
			edited[name] = this.value;
			tpl.variables.find((v) => v.variable === name).value = this.value;
			$(this).toggleClass("ito-wa-empty", !this.value.trim());
			render_preview();
		});
		$w.find("input").each(function () {
			$(this).toggleClass("ito-wa-empty", !this.value.trim());
		});
	}

	function values() {
		const o = {};
		(tpl ? tpl.variables : []).forEach((v) => (o[v.variable] = (v.value || "").trim()));
		return o;
	}

	function setup_header() {
		const kind = tpl.header_type;
		const media = ["IMAGE", "DOCUMENT", "VIDEO"].includes(kind);
		d.set_df_property("sec_header", "hidden", !media);
		if (!media) return;
		const exts = { DOCUMENT: [".pdf"], IMAGE: [".jpg", ".jpeg", ".png"], VIDEO: [".mp4", ".3gp"] }[kind];
		const options = [];
		if (kind === "DOCUMENT" && data.attach_pdf) options.push({ value: PDF, label: __("PDF of this {0}", [__(frm.doctype)]) });
		files
			.filter((f) => exts.some((e) => (f.file_name || "").toLowerCase().endsWith(e)))
			.forEach((f) => options.push({ value: f.file_url, label: f.file_name }));
		// Nothing to pick yet: start empty, so the upload window only opens when the user asks for it.
		if (!options.length) options.push({ value: "", label: __("Choose a file...") });
		options.push({ value: UPLOAD, label: __("Upload a file...") });
		d.set_df_property("header_choice", "options", options);
		d.set_value("header_choice", options[0].value);
		const what = { DOCUMENT: __("a PDF"), IMAGE: __("an image (JPG or PNG)"), VIDEO: __("a video (MP4)") }[kind];
		d.fields_dict.header_hint.$wrapper.html(`<div class="ito-wa-hint">${__("This template starts with {0}. Pick the file to send.", [what])}</div>`);
	}

	function on_header_change() {
		if (d.get_value("header_choice") !== UPLOAD) return render_preview();
		new frappe.ui.FileUploader({
			doctype: frm.doctype,
			docname: frm.doc.name,
			folder: "Home/Attachments",
			on_success(file) {
				files.unshift({ file_name: file.file_name, file_url: file.file_url });
				setup_header();
				d.set_value("header_choice", file.file_url);
			},
		});
	}

	function header_label() {
		const v = d.get_value("header_choice");
		if (!tpl || !["IMAGE", "DOCUMENT", "VIDEO"].includes(tpl.header_type)) return null;
		if (v === PDF) return `📄 ${__("PDF of this {0}", [__(frm.doctype)])}`;
		if (!v || v === UPLOAD) return `⚠️ ${__("No file chosen")}`;
		const f = files.find((x) => x.file_url === v);
		return `${tpl.header_type === "DOCUMENT" ? "📄" : tpl.header_type === "IMAGE" ? "🖼️" : "🎬"} ${f ? f.file_name : v}`;
	}

	function render_preview() {
		const $p = d.fields_dict.preview.$wrapper;
		if (!tpl) return;
		const vals = values();
		const fill = (t) => (t || "").replace(/{{\s*([A-Za-z0-9_]+)\s*}}/g, (m, k) => vals[k] || m);
		const missing = tpl.variables.filter((v) => !vals[v.variable]).map((v) => `{{${v.variable}}}`);
		const to = recipient();
		$p.html(`
			<div class="ito-wa-meta">${to && to.phone ? __("To {0} ({1})", [esc(to.name || ""), esc(to.display || to.phone)]) : __("No number chosen yet")}</div>
			${missing.length ? `<div class="ito-wa-err">${__("Still empty: {0}", [missing.join(", ")])}</div>` : ""}
			${ito_whatsapp.bubble_html({ header: header_label() || fill(tpl.header_text), body: fill(tpl.body), footer: tpl.footer }, !!missing.length)}`);
	}

	function confirm_send() {
		const to = recipient();
		if (!tpl) return frappe.msgprint(__("Pick a template."));
		if (!to || !to.phone) return frappe.msgprint(__("Choose who gets the message, or type a mobile number."));
		const missing = tpl.variables.filter((v) => !(v.value || "").trim());
		if (missing.length) return frappe.msgprint(__("Fill in {0} first.", [missing.map((v) => `{{${v.variable}}}`).join(", ")]));
		const choice = d.get_value("header_choice");
		const media = ["IMAGE", "DOCUMENT", "VIDEO"].includes(tpl.header_type);
		if (media && (!choice || choice === UPLOAD)) return frappe.msgprint(__("Pick the file to send with this template."));

		frappe.confirm(__("Send {0} to {1} on {2}?", [`<b>${esc(tpl.template_name)}</b>`, esc(to.name || ""), esc(to.display || to.phone)]), () =>
			frappe.call({
				method: `${ito_whatsapp.DOC_API}.send_message`,
				args: {
					doctype: frm.doctype,
					name: frm.doc.name,
					template: tpl.name,
					phone: to.phone,
					recipient_name: to.name,
					values: values(),
					header_source: media ? (choice === PDF ? "Document PDF" : "File") : null,
					header_file: media && choice !== PDF ? choice : null,
				},
				freeze: true,
				freeze_message: __("Sending..."),
				callback(r) {
					if (r.exc || !r.message) return;
					d.hide();
					frappe.show_alert({ message: __("WhatsApp on its way to {0}. It shows in the timeline once sent.", [r.message.phone]), indicator: "green" }, 7);
				},
			})
		);
	}
};

ito_whatsapp.show_history = function (frm) {
	frappe.call({
		method: `${ito_whatsapp.DOC_API}.get_history`,
		args: { doctype: frm.doctype, name: frm.doc.name },
		callback(r) {
			const rows = r.message || [];
			const esc = frappe.utils.escape_html;
			const body = rows.length
				? `<table class="table table-bordered table-sm" style="margin:0">
					<thead><tr><th>${__("When")}</th><th>${__("To")}</th><th>${__("Template")}</th><th>${__("Status")}</th><th>${__("By")}</th></tr></thead>
					<tbody>${rows
						.map(
							(m) => `<tr>
								<td>${esc(frappe.datetime.str_to_user(m.sent_on || m.creation))}</td>
								<td>${esc(m.recipient_name || "")}<div class="ito-wa-hint">+${esc(m.phone || "")}</div></td>
								<td>${esc(m.template || "")}</td>
								<td><span class="ito-wa-status ${esc(m.status)}">${esc(__(m.status))}</span>
									${m.error ? `<div class="ito-wa-hint">${esc(m.error.split("\n\n")[0])}</div>` : ""}
									${ito_whatsapp.followup_buttons(m)}</td>
								<td>${esc(frappe.user.full_name(m.sent_by))}</td>
							</tr>`
						)
						.join("")}</tbody></table>`
				: `<div class="ito-wa-hint">${__("No WhatsApp messages sent from this record yet.")}</div>`;
			const dlg = frappe.msgprint({
				title: __("WhatsApp Messages: {0}", [frm.doc.name]),
				wide: true,
				message: `<style>${ito_whatsapp.CSS}${ito_whatsapp.DOC_CSS}</style><div style="max-height:420px;overflow:auto">${body}</div>`,
			});
			const again = () => {
				dlg.hide();
				ito_whatsapp.show_history(frm);
			};
			dlg.$wrapper.find("[data-wa-retry]").on("click", function () {
				ito_whatsapp.retry($(this).attr("data-wa-retry"), again);
			});
			dlg.$wrapper.find("[data-wa-email]").on("click", function () {
				ito_whatsapp.email_instead($(this).attr("data-wa-email"), again);
			});
		},
	});
};

// ----------------------------------------------------------------------------
// A failed message: retry it, or send the same message by email.
// Server side: ito_customization/doc_events/whatsapp_followup.py
// ----------------------------------------------------------------------------

// What can be done with a failed log now (log: status, meta_block, retry_after, retried_as, emailed_to).
ito_whatsapp.followup_state = function (log) {
	const failed = log.status === "Failed";
	const waiting = log.retry_after && frappe.datetime.str_to_obj(log.retry_after) > new Date();
	return {
		can_retry: failed && !log.retried_as && log.meta_block !== "Meta experiment" && !waiting,
		retry_from: failed && !log.retried_as && waiting ? log.retry_after : null,
		can_email: failed && !log.emailed_to,
	};
};

ito_whatsapp.followup_buttons = function (log) {
	const esc = frappe.utils.escape_html;
	const st = ito_whatsapp.followup_state(log);
	const out = [];
	if (st.can_retry) out.push(`<button class="btn btn-xs btn-default" data-wa-retry="${esc(log.name)}">${__("Retry")}</button>`);
	if (st.retry_from) out.push(`<span class="ito-wa-hint">${__("Retry from {0}", [esc(frappe.datetime.str_to_user(st.retry_from))])}</span>`);
	if (st.can_email) out.push(`<button class="btn btn-xs btn-default" data-wa-email="${esc(log.name)}">${__("Send by Email")}</button>`);
	if (log.retried_as) out.push(`<span class="ito-wa-hint">${__("Retried as {0}", [esc(log.retried_as)])}</span>`);
	if (log.emailed_to) out.push(`<span class="ito-wa-hint">${__("Emailed to {0}", [esc(log.emailed_to)])}</span>`);
	return out.length ? `<div class="ito-wa-acts">${out.join("")}</div>` : "";
};

ito_whatsapp.retry = function (name, on_done) {
	frappe.confirm(__("Send this WhatsApp message again, exactly as before?"), () =>
		frappe.call({
			method: `${ito_whatsapp.FOLLOWUP_API}.retry_message`,
			args: { name },
			freeze: true,
			callback(r) {
				if (r.exc) return;
				frappe.show_alert({ message: __("Retry queued as {0}", [r.message]), indicator: "green" }, 6);
				on_done && on_done(r.message);
			},
		})
	);
};

ito_whatsapp.email_instead = function (name, on_done) {
	frappe.call({
		method: `${ito_whatsapp.FOLLOWUP_API}.get_email_fallback`,
		args: { name },
		freeze: true,
		callback(r) {
			if (r.exc || !r.message) return;
			const m = r.message;
			const d = new frappe.ui.Dialog({
				title: __("Send by Email Instead"),
				size: "large",
				fields: [
					{
						fieldname: "email",
						fieldtype: "Autocomplete",
						label: __("Send To"),
						options: m.emails,
						default: m.emails[0] || "",
						reqd: 1,
						description: m.emails.length ? "" : __("No email address on the record. Type one."),
					},
					{ fieldname: "subject", fieldtype: "Data", label: __("Subject"), default: m.subject, reqd: 1 },
					{ fieldname: "preview", fieldtype: "HTML" },
				],
				primary_action_label: __("Send Email"),
				primary_action(values) {
					frappe.call({
						method: `${ito_whatsapp.FOLLOWUP_API}.send_email_fallback`,
						args: { name, email: values.email, subject: values.subject },
						freeze: true,
						callback(res) {
							if (res.exc) return;
							d.hide();
							frappe.show_alert({ message: __("Email queued to {0}", [res.message]), indicator: "green" }, 6);
							on_done && on_done(res.message);
						},
					});
				},
			});
			const esc = frappe.utils.escape_html;
			d.fields_dict.preview.$wrapper.html(`
				${m.emailed_to ? `<div class="text-warning small" style="margin-bottom:6px">${__("Already emailed to {0}.", [esc(m.emailed_to)])}</div>` : ""}
				<div class="text-muted small" style="margin-bottom:6px">${__("Same text as the WhatsApp message.")}
					${m.attachment ? __("Attachment: {0}", [esc(m.attachment)]) : ""}</div>
				<div style="border:1px solid var(--border-color);border-radius:6px;padding:12px;max-height:320px;overflow:auto">${m.message}</div>`);
			d.show();
		},
	});
};

ito_whatsapp.show_followup_result = function (title, done, skipped) {
	const esc = frappe.utils.escape_html;
	frappe.msgprint({
		title,
		indicator: skipped.length ? "orange" : "green",
		message: `<p>${__("{0} done, {1} skipped.", [done.length, skipped.length])}</p>
			${skipped.length ? `<table class="table table-bordered table-sm"><tbody>${skipped
				.map((s) => `<tr><td>${esc(s.name)}</td><td>${esc(s.reason)}</td></tr>`)
				.join("")}</tbody></table>` : ""}`,
	});
};

// ----------------------------------------------------------------------------
// Bulk: one template to many records, from the list view of any form in Whatomate Settings,
// or to an uploaded Excel / CSV list. Both show a check table before anything is sent.
// Server side: whatsapp_documents.bulk_prepare / bulk_send, whatsapp_list_send.prepare_list / send_list
// ----------------------------------------------------------------------------

// "Send WhatsApp" in the Actions menu of every configured list (registrations have their own).
(function () {
	const ListView = frappe.views && frappe.views.ListView;
	if (!ListView || ListView.prototype._ito_whatsapp) return;
	ListView.prototype._ito_whatsapp = true;
	const original = ListView.prototype.get_actions_menu_items;
	ListView.prototype.get_actions_menu_items = function () {
		const items = original.apply(this, arguments);
		if ((frappe.boot.whatsapp_doctypes || []).includes(this.doctype)) {
			items.push({
				label: __("Send WhatsApp"),
				action: () => ito_whatsapp.open_bulk_dialog({ doctype: this.doctype, names: this.get_checked_items(true), listview: this }),
				standard: false,
			});
		}
		return items;
	};

	// A visible button too: the Actions menu only shows once a record is ticked.
	const head = ListView.prototype.setup_page_head;
	ListView.prototype.setup_page_head = function () {
		head.apply(this, arguments);
		if ((frappe.boot.whatsapp_doctypes || []).includes(this.doctype) && this.page) {
			this.page.add_inner_button(__("Send WhatsApp"), () => ito_whatsapp.bulk_from_list(this));
		}
	};
})();

// Ticked records, or (with none ticked) every record matching the list's filters.
ito_whatsapp.bulk_from_list = function (listview) {
	const doctype = listview.doctype;
	const ticked = listview.get_checked_items(true);
	if (ticked.length) return ito_whatsapp.open_bulk_dialog({ doctype, names: ticked, listview });
	const filters = listview.get_filters_for_args();
	frappe.db.count(doctype, { filters }).then((count) => {
		if (!count) return frappe.msgprint(__("No {0} match the current filters.", [__(doctype)]));
		if (count > 1000) {
			return frappe.msgprint(
				__("{0} {1} match the current filters. Narrow the filters to 1000 or fewer, or tick the records to send to.", [count, __(doctype)])
			);
		}
		frappe.confirm(
			__("No records are ticked. Send to all {0} {1} that match the current filters? You will see each person's message before anything is sent.", [count, __(doctype)]),
			() =>
				frappe.db.get_list(doctype, { filters, fields: ["name"], limit: 1000 }).then((rows) =>
					ito_whatsapp.open_bulk_dialog({ doctype, names: rows.map((r) => r.name), listview })
				)
		);
	});
};

ito_whatsapp.BULK_CSS = `
.ito-wa-check { max-height: 340px; overflow: auto; border: 1px solid var(--border-color); border-radius: 6px; }
.ito-wa-check table { margin: 0; font-size: var(--text-sm); }
.ito-wa-check th { position: sticky; top: 0; background: var(--subtle-fg, #f8f8f8); z-index: 1; white-space: nowrap; }
.ito-wa-check td.ito-wa-miss { background: var(--orange-50, #fff5eb); }
.ito-wa-check tr.ito-wa-skip td { color: var(--text-muted); }
`;

// The check table: one row per person, a column per variable, and why a row is skipped.
ito_whatsapp.check_table_html = function ({ variables, rows, ready, label_of }) {
	const esc = frappe.utils.escape_html;
	const skipped = rows.length - ready;
	const head = variables.map((v) => `<th>{{${esc(v.variable)}}}${v.source ? `<div class="ito-wa-hint">${esc(v.source)}</div>` : ""}</th>`).join("");
	const body = rows
		.map((r) => {
			const cells = variables
				.map((v) => {
					const t = (r.values || {})[v.variable] || "";
					return `<td class="${t ? "" : "ito-wa-miss"}">${esc(t) || "—"}</td>`;
				})
				.join("");
			return `<tr class="${r.reason ? "ito-wa-skip" : ""}">
				<td>${r.reason ? "⚠️" : "✅"}</td>
				<td>${label_of(r)}</td>
				<td style="white-space:nowrap">${esc(r.display || "")}</td>
				${cells}
				<td>${esc(r.reason || "")}</td></tr>`;
		})
		.join("");
	return `<style>${ito_whatsapp.CSS}${ito_whatsapp.BULK_CSS}</style>
		<div class="ito-wa-sum">
			<div class="ok"><b>${ready}</b>${__("Will get it")}</div>
			<div class="warn"><b>${skipped}</b>${__("Skipped")}</div>
		</div>
		<div class="ito-wa-check"><table class="table table-bordered table-sm">
			<thead><tr><th></th><th>${__("Who")}</th><th>${__("Mobile")}</th>${head}<th>${__("Skipped because")}</th></tr></thead>
			<tbody>${body}</tbody></table></div>`;
};

// Template picker options, shared by the bulk dialogs.
ito_whatsapp.template_options = function (templates) {
	return templates.map((t) => ({
		value: t.name,
		label: `${t.display_name || t.template_name} (${t.language})`,
		description: [t.category, t.header_type && t.header_type !== "TEXT" ? __("{0} header", [t.header_type.toLowerCase()]) : ""].filter(Boolean).join(" · "),
	}));
};

ito_whatsapp.load_templates = function (callback) {
	frappe.db
		.get_list("Whatomate Template", {
			filters: { active: 1, status: "APPROVED" },
			fields: ["name", "template_name", "display_name", "language", "category", "header_type"],
			order_by: "template_name asc",
			limit: 0,
		})
		.then(callback);
};

// Run a bulk send and show what happened; large sends report back over realtime.
ito_whatsapp.run_bulk = function ({ method, args, d, on_done }) {
	frappe.call({
		method,
		args,
		freeze: true,
		freeze_message: __("Queuing WhatsApp messages..."),
		callback(r) {
			if (r.exc || !r.message) return;
			d.hide();
			const m = r.message;
			if (m.background) {
				frappe.show_alert({ message: __("Queuing {0} WhatsApp message(s) in the background. You'll see the result here.", [m.expected]), indicator: "blue" }, 8);
				frappe.realtime.off("whatsapp_bulk_send_done");
				frappe.realtime.on("whatsapp_bulk_send_done", (res) => {
					frappe.realtime.off("whatsapp_bulk_send_done");
					ito_whatsapp.show_result(res);
					on_done && on_done(res);
				});
				return;
			}
			ito_whatsapp.show_result(m);
			on_done && on_done(m);
		},
	});
};

ito_whatsapp.open_bulk_dialog = function ({ doctype, names, listview }) {
	if (!names || !names.length) return frappe.msgprint(__("Select the records to send to first."));
	const esc = frappe.utils.escape_html;
	const PDF = "__pdf__";
	const UPLOAD = "__upload__";
	const EXTS = { DOCUMENT: [".pdf"], IMAGE: [".jpg", ".jpeg", ".png"], VIDEO: [".mp4", ".3gp"] };
	let check = null; // bulk_prepare() result
	let uploaded = [];

	const d = new frappe.ui.Dialog({
		title: __("Send WhatsApp to {0} {1}", [names.length, __(doctype)]),
		size: "extra-large",
		fields: [
			{ fieldname: "template", fieldtype: "Autocomplete", label: __("WhatsApp Template"), reqd: 1, onchange: () => load() },
			{ fieldname: "template_note", fieldtype: "HTML" },
			{ fieldname: "col1", fieldtype: "Column Break" },
			{ fieldname: "header_choice", fieldtype: "Select", label: __("Attachment"), hidden: 1, onchange: () => on_header_change() },
			{
				fieldname: "skip_sent",
				fieldtype: "Check",
				label: __("Skip records that already got this template"),
				default: 1,
				onchange: () => load(),
			},
			{ fieldname: "sec_same", fieldtype: "Section Break", label: __("Same text for everyone (optional)"), collapsible: 1, hidden: 1 },
			{ fieldname: "same", fieldtype: "HTML" },
			{ fieldname: "sec_check", fieldtype: "Section Break", label: __("Check before sending") },
			{ fieldname: "check", fieldtype: "HTML" },
		],
		primary_action_label: __("Send"),
		primary_action: () => confirm_send(),
	});
	d.fields_dict.check.$wrapper.html(`<div class="ito-wa-hint">${__("Pick a template to see what each person gets.")}</div>`);
	ito_whatsapp.load_templates((templates) => d.set_df_property("template", "options", ito_whatsapp.template_options(templates)));
	d.show();

	function same_values() {
		const o = {};
		d.fields_dict.same.$wrapper.find("input[data-var]").each(function () {
			if (this.value.trim()) o[$(this).attr("data-var")] = this.value.trim();
		});
		return o;
	}

	const reload = frappe.utils.debounce(() => load(true), 500);

	function load(keep_same) {
		const template = d.get_value("template");
		if (!template) return;
		frappe.call({
			method: `${ito_whatsapp.DOC_API}.bulk_prepare`,
			args: { doctype, names, template, overrides: keep_same ? same_values() : {}, skip_sent: d.get_value("skip_sent") ? 1 : 0 },
			callback(r) {
				if (!r.message || d.get_value("template") !== template) return;
				const first = !check || check._template !== template;
				check = r.message;
				check._template = template;
				d.fields_dict.template_note.$wrapper.html(ito_whatsapp.category_note(check.category));
				if (first) {
					render_same();
					setup_header();
				}
				render_check();
			},
		});
	}

	function render_same() {
		const $w = d.fields_dict.same.$wrapper;
		d.set_df_property("sec_same", "hidden", !check.variables.length);
		$w.html(`<style>${ito_whatsapp.CSS}${ito_whatsapp.DOC_CSS}</style>
			<div class="ito-wa-hint" style="margin-bottom:8px">${__("Leave empty to use each record's own value. Anything typed here goes to everyone in this send.")}</div>
			<div class="ito-wa-vars">${check.variables
				.map(
					(v) => `<label>{{${esc(v.variable)}}}<div class="ito-wa-hint" style="font-weight:normal">${esc(v.source || __("Not mapped"))}</div></label>
						<input class="form-control" data-var="${esc(v.variable)}">`
				)
				.join("")}</div>`);
		$w.find("input").on("input", reload);
	}

	function render_check() {
		let note = "";
		if (check.unmapped.length) {
			note = `<div class="ito-wa-mkt">${__("Nothing fills {0} on {1}. Map it on the template (Map Variables), or type it above for everyone.", [
				check.unmapped.map((v) => `{{${esc(v)}}}`).join(", "),
				esc(__(doctype)),
			])}</div>`;
		}
		d.fields_dict.check.$wrapper.html(
			note +
				ito_whatsapp.check_table_html({
					variables: check.variables,
					rows: check.rows,
					ready: check.ready,
					label_of: (r) => `<a href="/app/${frappe.router.slug(doctype)}/${encodeURIComponent(r.name)}" target="_blank">${esc(r.title || r.name)}</a>`,
				})
		);
		d.set_primary_action(__("Send to {0}", [check.ready]), () => confirm_send());
	}

	function setup_header() {
		const kind = check.header_type;
		const media = !!EXTS[kind];
		d.set_df_property("header_choice", "hidden", !media);
		if (!media) return;
		const options = [{ value: "", label: __("Choose...") }];
		if (kind === "DOCUMENT" && check.attach_pdf) options.push({ value: PDF, label: __("Each record's own PDF") });
		if (check.header_file) options.push({ value: check.header_file, label: `${check.header_file.split("/").pop()} (${__("template default")})` });
		uploaded.forEach((f) => options.push({ value: f.file_url, label: f.file_name }));
		options.push({ value: UPLOAD, label: __("Upload a file...") });
		d.set_df_property("header_choice", "options", options);
		const preferred = kind === "DOCUMENT" && check.document_header === "PDF of the record" && check.attach_pdf ? PDF : check.header_file || "";
		d.set_value("header_choice", preferred);
		d.set_df_property(
			"header_choice",
			"description",
			{ DOCUMENT: __("This template starts with a PDF."), IMAGE: __("This template starts with an image. Everyone gets the same one."), VIDEO: __("This template starts with a video. Everyone gets the same one.") }[kind]
		);
	}

	function on_header_change() {
		if (d.get_value("header_choice") !== UPLOAD) return;
		new frappe.ui.FileUploader({
			folder: "Home/Attachments",
			restrictions: { allowed_file_types: EXTS[check.header_type] },
			on_success(file) {
				uploaded.unshift({ file_name: file.file_name, file_url: file.file_url });
				setup_header();
				d.set_value("header_choice", file.file_url);
			},
		});
	}

	function confirm_send() {
		if (!check) return frappe.msgprint(__("Pick a template."));
		if (!check.ready) return frappe.msgprint(__("Nobody in this selection can get this message. See Skipped because."));
		const choice = d.get_value("header_choice");
		if (EXTS[check.header_type] && (!choice || choice === UPLOAD)) return frappe.msgprint(__("Choose the attachment to send."));
		frappe.confirm(__("Send this WhatsApp message to {0} {1}? {2} will be skipped.", [check.ready, __(doctype), check.rows.length - check.ready]), () =>
			ito_whatsapp.run_bulk({
				method: `${ito_whatsapp.DOC_API}.bulk_send`,
				args: {
					doctype,
					names,
					template: d.get_value("template"),
					overrides: same_values(),
					header_source: EXTS[check.header_type] ? (choice === PDF ? "Document PDF" : "File") : null,
					header_file: EXTS[check.header_type] && choice !== PDF ? choice : null,
					skip_sent: d.get_value("skip_sent") ? 1 : 0,
				},
				d,
				on_done: () => listview && listview.clear_checked_items && listview.clear_checked_items(),
			})
		);
	}
};

// Send a template to an uploaded Excel / CSV list (people who are not in ERP).
ito_whatsapp.LIST_API = "ito_customization.ito_customization.doc_events.whatsapp_list_send";

ito_whatsapp.open_list_dialog = function (template) {
	const esc = frappe.utils.escape_html;
	let check = null;
	let file_url = null;
	const d = new frappe.ui.Dialog({
		title: __("Send WhatsApp to an Excel List"),
		size: "extra-large",
		fields: [
			{ fieldname: "template", fieldtype: "Autocomplete", label: __("WhatsApp Template"), reqd: 1, default: template, onchange: () => load() },
			{ fieldname: "template_note", fieldtype: "HTML" },
			{ fieldname: "col1", fieldtype: "Column Break" },
			{ fieldname: "steps", fieldtype: "HTML" },
			{ fieldname: "sec_check", fieldtype: "Section Break", label: __("Check before sending") },
			{ fieldname: "check", fieldtype: "HTML" },
		],
		primary_action_label: __("Send"),
		primary_action: () => confirm_send(),
	});
	ito_whatsapp.load_templates((templates) => {
		d.set_df_property("template", "options", ito_whatsapp.template_options(templates));
		if (template) d.set_value("template", template);
	});
	d.fields_dict.steps.$wrapper.html(`<style>${ito_whatsapp.CSS}${ito_whatsapp.DOC_CSS}</style>
		<div class="ito-wa-hint" style="margin-bottom:8px">${__("For people who are not in ERP. For leads, customers or registrations, use Send WhatsApp in their list instead: their details fill in by themselves.")}</div>
		<div style="display:flex;gap:8px;flex-wrap:wrap">
			<button class="btn btn-default btn-sm" data-act="sample">1. ${__("Download Sample Sheet")}</button>
			<button class="btn btn-primary btn-sm" data-act="upload">2. ${__("Upload Filled Sheet")}</button>
		</div>
		<div class="ito-wa-hint ito-wa-file" style="margin-top:6px"></div>`);
	d.fields_dict.steps.$wrapper.find("[data-act=sample]").on("click", () => {
		const t = d.get_value("template");
		if (!t) return frappe.msgprint(__("Pick a template first."));
		window.open(`/api/method/${ito_whatsapp.LIST_API}.download_sample?template=${encodeURIComponent(t)}`);
	});
	d.fields_dict.steps.$wrapper.find("[data-act=upload]").on("click", () => {
		const t = d.get_value("template");
		if (!t) return frappe.msgprint(__("Pick a template first."));
		new frappe.ui.FileUploader({
			doctype: "Whatomate Template",
			docname: t,
			folder: "Home/Attachments",
			make_attachments_public: false,
			restrictions: { allowed_file_types: [".xlsx", ".csv"] },
			on_success(file) {
				file_url = file.file_url;
				d.fields_dict.steps.$wrapper.find(".ito-wa-file").text(__("Using {0}", [file.file_name]));
				load();
			},
		});
	});
	d.fields_dict.check.$wrapper.html(`<div class="ito-wa-hint">${__("Upload the sheet to see what each person gets.")}</div>`);
	d.show();

	function load() {
		const template = d.get_value("template");
		frappe.db.get_value("Whatomate Template", template, "category").then((r) =>
			d.fields_dict.template_note.$wrapper.html(ito_whatsapp.category_note(r.message && r.message.category))
		);
		if (!template || !file_url) return;
		frappe.call({
			method: `${ito_whatsapp.LIST_API}.prepare_list`,
			args: { template, file_url },
			freeze: true,
			callback(r) {
				if (!r.message) return;
				check = r.message;
				const note = check.missing_columns.length
					? `<div class="ito-wa-mkt">${__("The sheet has no column for {0}. Add a column headed with it, e.g. {1}.", [
							check.missing_columns.map((v) => `{{${esc(v)}}}`).join(", "),
							`{{${esc(check.missing_columns[0])}}}`,
						])}</div>`
					: "";
				d.fields_dict.check.$wrapper.html(
					note +
						ito_whatsapp.check_table_html({
							variables: check.variables.map((v) => ({ variable: v })),
							rows: check.rows,
							ready: check.ready,
							label_of: (r) => `${__("Row {0}", [r.row])}${r.name ? ` · ${esc(r.name)}` : ""}`,
						})
				);
				d.set_primary_action(__("Send to {0}", [check.ready]), () => confirm_send());
			},
		});
	}

	function confirm_send() {
		if (!check || !file_url) return frappe.msgprint(__("Upload the filled sheet first."));
		if (!check.ready) return frappe.msgprint(__("No row of the sheet can be sent. See Skipped because."));
		frappe.confirm(__("Send this WhatsApp message to {0} people on the list? {1} row(s) will be skipped.", [check.ready, check.rows.length - check.ready]), () =>
			ito_whatsapp.run_bulk({ method: `${ito_whatsapp.LIST_API}.send_list`, args: { template: d.get_value("template"), file_url }, d })
		);
	}
};

// ----------------------------------------------------------------------------
// New template (or a copy of one) with buttons, submitted to Meta through Whatomate.
// Server side: ito_customization/doc_events/whatsapp_template_builder.py
// ----------------------------------------------------------------------------

ito_whatsapp.BUILDER_API = "ito_customization.ito_customization.doc_events.whatsapp_template_builder";

ito_whatsapp.open_template_builder = function (copy_of) {
	frappe.call({
		method: `${ito_whatsapp.BUILDER_API}.get_builder_defaults`,
		args: { template: copy_of || null },
		callback(r) {
			if (r.message) ito_whatsapp._template_builder(r.message, copy_of);
		},
	});
};

ito_whatsapp._template_builder = function (defaults, copy_of) {
	const esc = frappe.utils.escape_html;
	const t = defaults.template || {};
	const HEADERS = { None: "NONE", Text: "TEXT", "Document (PDF)": "DOCUMENT", Image: "IMAGE" };
	const header_label = Object.keys(HEADERS).find((k) => HEADERS[k] === (t.header_type || "NONE")) || "None";

	const d = new frappe.ui.Dialog({
		title: copy_of ? __("Copy as New Template") : __("New WhatsApp Template"),
		size: "extra-large",
		fields: [
			{
				fieldtype: "HTML",
				options: `<div class="ito-wa-hint" style="margin-bottom:8px">${__(
					"The template is created in Whatomate and sent to Meta for approval (usually minutes, at most a day). It appears in ERP once approved. An approved template cannot be changed in place, so a change is made as a new template."
				)}</div>`,
			},
			{ fieldname: "name", fieldtype: "Data", label: __("Template Name"), reqd: 1, default: t.name || "", description: __("Lowercase letters, digits and _ only, e.g. bengaluru_event_epass.") },
			{ fieldname: "language", fieldtype: "Data", label: __("Language"), default: t.language || "en" },
			{ fieldname: "c1", fieldtype: "Column Break" },
			{
				fieldname: "category",
				fieldtype: "Select",
				label: __("Category"),
				options: defaults.categories,
				default: t.category || "UTILITY",
				description: __("UTILITY for confirmations, passes and reminders: delivered reliably. MARKETING is limited by Meta."),
				onchange: () => preview(),
			},
			{ fieldname: "header_type", fieldtype: "Select", label: __("Header"), options: Object.keys(HEADERS), default: header_label, onchange: () => preview() },
			{ fieldname: "header_text", fieldtype: "Data", label: __("Header Text"), default: t.header_text || "", depends_on: 'eval:doc.header_type=="Text"', onchange: () => refresh_samples() },
			{
				fieldname: "header_sample",
				fieldtype: "Attach",
				label: __("Sample File for Meta"),
				depends_on: 'eval:["Document (PDF)","Image"].includes(doc.header_type)',
				description: __("Meta looks at this when approving. Each send attaches the real file."),
			},
			{ fieldname: "s_body", fieldtype: "Section Break", label: __("Message") },
			{
				fieldname: "body",
				fieldtype: "Text",
				label: __("Message Text"),
				reqd: 1,
				default: t.body || "",
				description: __("Use {{1}}, {{2}}, ... where each person's details go. *bold*, _italic_ work as in WhatsApp."),
				onchange: () => refresh_samples(),
			},
			{ fieldname: "footer", fieldtype: "Data", label: __("Footer (optional)"), default: t.footer || "", onchange: () => preview() },
			{ fieldname: "c2", fieldtype: "Column Break" },
			{
				fieldname: "samples",
				fieldtype: "Table",
				label: __("Examples for Meta"),
				cannot_add_rows: true,
				cannot_delete_rows: true,
				in_place_edit: true,
				data: t.samples || [],
				fields: [
					{ fieldname: "variable", fieldtype: "Data", label: __("Variable"), read_only: 1, in_list_view: 1, columns: 3 },
					{ fieldname: "sample", fieldtype: "Data", label: __("Example"), in_list_view: 1, columns: 7 },
				],
			},
			{ fieldname: "s_btn", fieldtype: "Section Break", label: __("Buttons") },
			{
				fieldname: "buttons",
				fieldtype: "Table",
				in_place_edit: true,
				data: t.buttons || [],
				fields: [
					{
						fieldname: "type",
						fieldtype: "Select",
						label: __("Type"),
						options: ["Download E-Pass", "Link", "Quick Reply", "Call"],
						default: "Download E-Pass",
						in_list_view: 1,
						columns: 2,
					},
					{ fieldname: "text", fieldtype: "Data", label: __("Button Text"), in_list_view: 1, columns: 2 },
					{ fieldname: "url", fieldtype: "Data", label: __("Link"), in_list_view: 1, columns: 3 },
					{ fieldname: "sample", fieldtype: "Data", label: __("Example of {{1}}"), in_list_view: 1, columns: 1 },
					{ fieldname: "phone_number", fieldtype: "Data", label: __("Phone"), in_list_view: 1, columns: 2 },
				],
			},
			{
				fieldtype: "HTML",
				options: `<div class="ito-wa-hint">${__(
					"Download E-Pass: each person's button opens their own E-Pass PDF ({0}). Link: a fixed link, or one ending in {1} that changes per person. Quick Reply: a reply button. Call: calls the number.",
					[esc(defaults.epass_url), "{{1}}"]
				)}</div>`,
			},
			{ fieldname: "s_prev", fieldtype: "Section Break", label: __("Preview") },
			{ fieldname: "preview", fieldtype: "HTML" },
			{ fieldname: "submit", fieldtype: "Check", label: __("Send to Meta for approval now"), default: 1 },
		],
		primary_action_label: __("Create Template"),
		primary_action: () => create(),
	});
	d.show();
	refresh_samples();
	d.fields_dict.buttons.grid.wrapper.on("change", "select, input", () => setTimeout(preview, 50));

	function variables() {
		const text = `${d.get_value("header_type") === "Text" ? d.get_value("header_text") || "" : ""}\n${d.get_value("body") || ""}`;
		const seen = [];
		(text.match(/{{\s*([A-Za-z0-9_]+)\s*}}/g) || []).forEach((m) => {
			const v = m.replace(/[{}\s]/g, "");
			if (!seen.includes(v)) seen.push(v);
		});
		return seen;
	}

	// Examples typed so far (seeded from the copied template), kept when the text changes.
	const examples = {};
	(t.samples || []).forEach((r) => (examples[r.variable] = r.sample));

	function refresh_samples() {
		const grid = d.fields_dict.samples;
		(grid.grid.get_data() || []).forEach((r) => {
			if (r.sample) examples[r.variable] = r.sample;
		});
		grid.df.data = variables().map((v) => ({ variable: v, sample: examples[v] || "" }));
		grid.grid.refresh();
		preview();
	}

	function buttons() {
		return (d.fields_dict.buttons.grid.get_data() || []).map((b) => {
			const row = { type: b.type || "Quick Reply", text: b.text || "", url: b.url || "", sample: b.sample || "", phone_number: b.phone_number || "" };
			if (row.type === "Download E-Pass" && !row.text) row.text = __("Download E-Pass");
			return row;
		});
	}

	function preview() {
		const header = d.get_value("header_type");
		const head =
			header === "Text" ? d.get_value("header_text") : header === "Document (PDF)" ? `📄 ${__("PDF")}` : header === "Image" ? `🖼️ ${__("Image")}` : "";
		const btns = buttons()
			.map((b) => {
				const icon = { "Download E-Pass": "🔗", Link: "🔗", Call: "📞" }[b.type] || "↩️";
				return `<div style="background:#fff;border-radius:6px;margin-top:4px;padding:6px;text-align:center;color:#1a73e8">${icon} ${esc(b.text || __("(button text)"))}</div>`;
			})
			.join("");
		d.fields_dict.preview.$wrapper.html(
			`${ito_whatsapp.category_note(d.get_value("category"))}
			<div style="max-width:520px">${ito_whatsapp.bubble_html({ header: head, body: d.get_value("body"), footer: d.get_value("footer") }, true)}${btns}</div>`
		);
	}

	function create() {
		const values = d.get_values();
		if (!values) return;
		const data = {
			name: values.name,
			language: values.language,
			category: values.category,
			header_type: HEADERS[values.header_type],
			header_text: values.header_text,
			header_sample: values.header_sample,
			body: values.body,
			footer: values.footer,
			samples: d.fields_dict.samples.grid.get_data(),
			buttons: buttons(),
		};
		frappe.confirm(
			values.submit
				? __("Create {0} in Whatomate and send it to Meta for approval?", [`<b>${esc(values.name)}</b>`])
				: __("Create {0} in Whatomate as a draft (not sent to Meta)?", [`<b>${esc(values.name)}</b>`]),
			() =>
				frappe.call({
					method: `${ito_whatsapp.BUILDER_API}.create_template`,
					args: { data, submit: values.submit ? 1 : 0 },
					freeze: true,
					freeze_message: __("Creating template..."),
					callback(r) {
						if (r.exc || !r.message) return;
						d.hide();
						const m = r.message;
						frappe.msgprint({
							title: m.error ? __("Template saved as a draft") : __("Template created"),
							indicator: m.error ? "orange" : "green",
							message: m.error
								? esc(m.error)
								: m.submitted
									? __("{0} was sent to Meta (status {1}). It shows here after approval, usually within minutes. Use Sync Templates in Whatomate Settings to fetch it sooner, then Map Variables.", [`<b>${esc(m.name)}</b>`, esc(m.status)])
									: __("{0} is saved in Whatomate as a draft. Submit it from Whatomate when ready.", [`<b>${esc(m.name)}</b>`]),
						});
					},
				})
		);
	}
};
