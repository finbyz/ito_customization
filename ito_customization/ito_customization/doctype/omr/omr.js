// Copyright (c) 2026, FinByz Tech Pvt Ltd and contributors
// For license information, please see license.txt

const omrScanMethod = "ito_customization.ito_customization.omr_scan";

frappe.ui.form.on("OMR", {
	refresh(frm) {
		if (frm.is_new()) return;
		frm.add_custom_button(__("Scan OMR Sheets"), () => uploadOmrSheets(frm)).addClass("btn-primary");
		if (frm.doc.sheets_to_review) {
			frm.add_custom_button(__("Review {0} Sheet(s)", [frm.doc.sheets_to_review]), () => {
				frappe.set_route("List", "OMR Sheet", { omr: frm.doc.name, status: "Needs Review" });
			});
		}
		// A scan keeps running when the page is closed; show it again when the user comes back.
		followOmrScan(frm, { silentWhenIdle: true });
	},
});

function uploadOmrSheets(frm) {
	const missing = ["school", "round", "academic_year"].filter((field) => !frm.doc[field]);
	if (missing.length) {
		frappe.msgprint(__("Set {0} before scanning.", [
			missing.map((field) => __(frappe.meta.get_label("OMR", field))).join(", "),
		]));
		return;
	}
	if (frm.is_dirty()) {
		frappe.msgprint(__("Save the OMR before scanning."));
		return;
	}
	new frappe.ui.FileUploader({
		doctype: frm.doctype,
		docname: frm.doc.name,
		allow_multiple: false,
		make_attachments_public: 0,
		allow_toggle_private: false,
		allow_web_link: false,
		restrictions: { allowed_file_types: ["image/jpeg", "image/png", "image/webp", "application/pdf"] },
		on_success(file) {
			frappe.call({
				method: `${omrScanMethod}.start_scan`,
				args: { omr: frm.doc.name, file_name: file.name },
				freeze: true,
				freeze_message: __("Starting the scan..."),
			}).then(() => followOmrScan(frm));
		},
	});
}

async function followOmrScan(frm, { silentWhenIdle = false } = {}) {
	const name = frm.doc.name;
	if (frm.omr_scan_followed === name) return;
	frm.omr_scan_followed = name;
	const active = (state) => ["queued", "processing"].includes(state.status);
	try {
		let state = await omrScanStatus(name);
		if (silentWhenIdle && !active(state)) return;
		while (active(state)) {
			if (cur_frm !== frm || frm.doc.name !== name) return; // the user moved on; the scan goes on
			frm.dashboard.show_progress(
				__("Scanning OMR sheets"),
				Math.max(3, (100 * Math.max(0, state.page - 1)) / state.pages),
				__("Reading page {0} of {1}, {2} sheet(s) saved", [Math.max(1, state.page), state.pages, state.created])
			);
			await new Promise((resolve) => setTimeout(resolve, 3000));
			state = await omrScanStatus(name);
		}
		frm.dashboard.hide_progress();
		if (cur_frm === frm && frm.doc.name === name) {
			frm.omr_scan_followed = null;
			showOmrScanResult(state);
			frm.reload_doc();
		}
	} finally {
		if (frm.omr_scan_followed === name) frm.omr_scan_followed = null;
	}
}

async function omrScanStatus(name) {
	const response = await frappe.call({
		method: `${omrScanMethod}.get_scan_status`, args: { omr: name }, type: "GET",
	});
	return response.message || { status: "none" };
}

function showOmrScanResult(state) {
	const lines = [
		__("{0} sheet(s) saved, {1} to review.", [state.created || 0, state.to_review || 0]),
	];
	if (state.cost) lines.push(__("Estimated AI cost of this scan: ₹{0}", [state.cost.toFixed(2)]));
	if (state.skipped) lines.push(__("{0} page(s) were already scanned before and skipped.", [state.skipped]));
	if (state.message) lines.push(`<b>${frappe.utils.escape_html(state.message)}</b>`);
	(state.warnings || []).forEach((warning) => lines.push(frappe.utils.escape_html(warning)));
	frappe.msgprint({
		title: state.status === "failed" ? __("Scan Stopped") : __("Scan Finished"),
		message: lines.join("<br>"),
		indicator: state.status === "failed" ? "red" : (state.warnings || []).length || state.to_review ? "orange" : "green",
	});
}
