// Copyright (c) 2026, FinByz Tech Pvt Ltd and contributors
// For license information, please see license.txt

const registrationScanMethod = "ito_customization.ito_customization.registration_scan";
const registrationApprovalMethod = "ito_customization.ito_customization.registration_approval";

frappe.ui.form.on("School Registration Scan", {
	setup(frm) {
		frm.set_query("customer", () => ({
			filters: { custom_customer_category: "School Customer", custom_is_little_champ: 0, custom_is_wof: 0 },
		}));
		frm.set_query("exam_schedule", () => ({ filters: { docstatus: 1, is_little_champ: 0 } }));
		["teachers", "classes", "subjects"].forEach((table) => {
			frm.set_query(table === "teachers" ? "role" : "subject", table, () => ({ filters: { little_champ: 0 } }));
		});
	},

	refresh(frm) {
		showRegistrationForm(frm);
		frm.set_df_property("changes", "cannot_add_rows", true);
		frm.set_df_property("changes", "cannot_delete_rows", true);
		if (frm.is_new()) {
			frm.disable_save();
			frm.add_custom_button(__("Scan Registration Form"), () => ito.scan_registration_form()).addClass("btn-primary");
			return;
		}
		if (frm.doc.status === "Approved") {
			frm.disable_form();
			if (!frm.doc.sales_invoice && frappe.model.can_create("Sales Invoice")) {
				frm.add_custom_button(__("Create Draft Invoice"), () => createRegistrationInvoice(frm)).addClass("btn-primary");
			}
			if (frm.doc.book_reading && !frm.doc.study_material_order && frm.perm[0]?.write) {
				frm.add_custom_button(__("Create Study Material Order"), () => createRegistrationBookOrder(frm));
			}
			return;
		}
		if (frm.perm[0]?.write) {
			frm.add_custom_button(frm.doc.scan_file ? __("Scan Again") : __("Scan Registration Form"), () => {
				if (!frm.doc.scan_file) return ito.scan_registration_form({ scan: frm.doc.name });
				frappe.confirm(__("Reading the form again replaces everything that was corrected here. Continue?"), () =>
					ito.scan_registration_form({ scan: frm.doc.name })
				);
			});
			if (frm.doc.status === "To Review") {
				frm.add_custom_button(__("Approve and Update School"), () => approveRegistration(frm)).addClass("btn-primary");
			}
		}
		// A scan keeps running when the page is closed; show it again when the user comes back.
		followRegistrationScan(frm);
	},
});

async function approveRegistration(frm) {
	if (frm.is_dirty()) await frm.save();
	const doc = frm.doc;
	const escape = frappe.utils.escape_html;
	const lines = [];
	if (doc.customer) {
		const ticked = (doc.changes || []).filter((row) => row.use_form);
		lines.push(__("School {0} will be updated.", [`<b>${escape(`${doc.customer} ${doc.customer_name || ""}`)}</b>`]));
		if (ticked.length) lines.push(__("Changed details: {0}.", [escape(ticked.map((row) => row.field_label).join(", "))]));
	} else {
		lines.push(`<b>${__("A new school {0} will be created.", [escape(doc.form_school_name || "")])}</b>`);
	}
	const teachers = (doc.teachers || []).filter((row) => row.save_teacher && row.teacher_name).length;
	lines.push(__("{0} teacher(s) and {1} registrations in {2} subject(s) will be saved.", [teachers, doc.total_students, (doc.subjects || []).filter((row) => row.students).length]));
	if (doc.create_book_order && doc.book_reading) lines.push(__("A Study Material Order with {0} copies, its draft Sales Order and draft invoice will be created.", [doc.book_copies]));
	const points = [doc.review_notes, doc.erp_notes].filter(Boolean).join("\n").split("\n").filter(Boolean).length;
	if (points) lines.push(__("{0} point(s) to check are listed on this page.", [points]));
	if (doc.total_students) lines.push(__("A draft registration invoice will be created."));
	lines.push(__("Nothing is submitted. Continue?"));
	frappe.confirm(lines.join("<br>"), async () => {
		const { message } = await frappe.call({
			method: `${registrationApprovalMethod}.approve`,
			args: { scan: doc.name, create_school: doc.customer ? 0 : 1 },
			freeze: true,
			freeze_message: __("Updating the school..."),
		});
		frappe.show_alert({ message: __("School {0} is updated", [message.customer]), indicator: message.notes.length ? "orange" : "green" });
		frm.reload_doc();
	});
}

async function createRegistrationBookOrder(frm) {
	const { message } = await frappe.call({
		method: `${registrationApprovalMethod}.create_book_order`,
		args: { scan: frm.doc.name },
		freeze: true,
	});
	frappe.set_route("Form", "Study Material Order", message);
}

async function createRegistrationInvoice(frm) {
	const { message } = await frappe.call({
		method: `${registrationApprovalMethod}.create_invoice`,
		args: { scan: frm.doc.name },
		freeze: true,
		freeze_message: __("Creating the draft invoice..."),
	});
	frappe.set_route("Form", "Sales Invoice", message);
}

async function followRegistrationScan(frm) {
	const name = frm.doc.name;
	if (frm.registration_scan_followed === name) return;
	frm.registration_scan_followed = name;
	const active = (state) => ["queued", "processing"].includes(state.status);
	try {
		let state = await registrationScanStatus(name);
		if (!active(state)) {
			if (state.status === "failed" && frm.doc.status === "Draft") frm.set_intro(frappe.utils.escape_html(state.message || ""), "red");
			return;
		}
		while (active(state)) {
			if (cur_frm !== frm || frm.doc.name !== name) return; // the user moved on; the scan goes on
			frm.dashboard.show_progress(
				__("Scanning the registration form"),
				Math.max(3, (100 * Math.max(0, state.page - 1)) / state.pages),
				__("Reading page {0} of {1}", [Math.max(1, state.page), state.pages])
			);
			await new Promise((resolve) => setTimeout(resolve, 3000));
			state = await registrationScanStatus(name);
		}
		frm.dashboard.hide_progress();
		if (cur_frm === frm && frm.doc.name === name) {
			showRegistrationScanResult(state);
			frm.reload_doc();
		}
	} finally {
		if (frm.registration_scan_followed === name) frm.registration_scan_followed = null;
	}
}

async function registrationScanStatus(name) {
	const response = await frappe.call({ method: `${registrationScanMethod}.get_scan_status`, args: { scan: name }, type: "GET" });
	return response.message || { status: "none" };
}

function showRegistrationScanResult(state) {
	const failed = state.status === "failed";
	const lines = failed
		? [`<b>${frappe.utils.escape_html(state.message || "")}</b>`]
		: [
			__("{0} registrations read.", [state.students || 0]),
			state.notes ? __("{0} point(s) to check.", [state.notes]) : __("Nothing to check."),
			__("Check the form, then approve it. Teachers, registrations, Sales Order and draft invoices are saved with the approval."),
		];
	if (state.cost) lines.push(__("Estimated AI cost of this scan: ₹{0}", [state.cost.toFixed(2)]));
	frappe.msgprint({
		title: failed ? __("Scan Stopped") : __("Scan Finished"),
		message: lines.join("<br>"),
		indicator: failed ? "red" : state.notes ? "orange" : "green",
	});
}

function showRegistrationForm(frm) {
	const wrapper = frm.fields_dict.scan_preview.$wrapper.empty();
	if (!frm.doc.scan_file) return;
	const url = encodeURI(frm.doc.scan_file);
	const isPdf = /\.pdf$/i.test(frm.doc.scan_file);
	const target = isPdf ? `${url}#navpanes=0` : url;
	$("<a class='btn btn-default btn-xs' target='_blank' rel='noopener'>")
		.attr("href", target).text(__("Open the scanned form")).appendTo(wrapper);
	const preview = isPdf ? $("<iframe>").css({ height: "900px" }) : $("<img>");
	preview.attr("src", target).css({ width: "100%", border: "1px solid var(--border-color)", marginTop: "8px" }).appendTo(wrapper);
}
