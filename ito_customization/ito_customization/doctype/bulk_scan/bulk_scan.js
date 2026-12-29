// Copyright (c) 2026, FinByz Tech Pvt Ltd and contributors
// For license information, please see license.txt

const bulkScanMethod = "ito_customization.ito_customization.bulk_scan";

const bulkPageTypes = {
	front: __("Front"), back: __("Back"), other: __("Other"), unknown: __("Unknown"),
	school_cover: __("Cover"), school_details: __("School details"), school_books_1: __("Books 1"), school_books_2: __("Books 2"),
	reg_details: __("School details"), reg_exams_1: __("Exams 1"), reg_exams_2: __("Exams 2"), reg_payment: __("Payment"),
	registration: __("Registration"),
	lc_cover: __("Cover"), lc_order: __("Books"), lc_payment: __("Payment"), lc_back: __("Back cover"),
};

frappe.ui.form.on("Bulk Scan", {
	setup() {
		frappe.meta.get_docfield("Bulk Scan Page", "page_type").formatter = (value) => bulkPageTypes[value] || value || "";
	},

	async refresh(frm) {
		if (frm.is_new()) {
			frm.set_intro(__("Save first, then upload one PDF with the scanned forms of all schools."), "blue");
			return;
		}
		const { status, scan_file: file } = frm.doc;
		if (status === "Draft") {
			if (file) frm.add_custom_button(__("Start Scan"), () => confirmBulkStart(frm)).addClass("btn-primary");
			const upload = frm.add_custom_button(file ? __("Change File") : __("Upload PDF"), () => uploadBulkFile(frm));
			if (!file) upload.addClass("btn-primary");
			return;
		}
		frm.disable_save();
		if (status === "Running") {
			const state = await bulkProgress(frm);
			if (state.active) followBulkScan(frm);
			// A restarted server can lose the waiting page; nothing that was read is lost.
			else addResume(frm);
			return;
		}
		if (status === "Stopped") addResume(frm);
		if (status === "Needs School") {
			frm.add_custom_button(__("Choose School"), () => chooseSchool(frm)).addClass("btn-primary");
		}
		if (frm.doc.documents_created) addReviewButton(frm);
	},
});

function uploadBulkFile(frm) {
	if (frm.is_dirty()) {
		frappe.msgprint(__("Save before uploading."));
		return;
	}
	new frappe.ui.FileUploader({
		doctype: frm.doctype,
		docname: frm.doc.name,
		allow_multiple: false,
		make_attachments_public: 0,
		allow_toggle_private: false,
		allow_web_link: false,
		restrictions: { allowed_file_types: ["application/pdf"] },
		async on_success(file) {
			await callBulk("set_file", frm, { file_name: file.name });
			await frm.reload_doc();
			confirmBulkStart(frm);
		},
	});
}

async function confirmBulkStart(frm) {
	const { message: info } = await frappe.call({
		method: `${bulkScanMethod}.get_estimate`, args: { bulk: frm.doc.name }, type: "GET",
	});
	const lines = [
		frm.doc.scan_type === "School Registration"
			? __("{0} page(s), {1}, {2}.", [info.pages, __(frm.doc.scan_type), frm.doc.academic_year])
			: __("{0} page(s), {1}, Round {2}, {3}.", [info.pages, __(frm.doc.scan_type), frm.doc.round, frm.doc.academic_year]),
		__("Estimated AI cost: about ₹{0}.", [Math.max(info.cost, 0.01).toFixed(2)]),
	];
	if (info.used_in.length) {
		lines.push(`<b>${__("The same file was already scanned in {0}. Scanning it again creates everything twice.", [info.used_in.join(", ")])}</b>`);
	}
	if (frm.doc.scan_type === "School Registration") {
		lines.push(__("Keep the pages of each school together, with the School details page first. Book order pages can follow the registration pages of their school. Each school gets its own record to check, no school is changed before it is approved."));
	}
	lines.push(__("Start the scan?"));
	frappe.confirm(lines.join("<br>"), () => startBulkScan(frm));
}

async function startBulkScan(frm) {
	await callBulk("start", frm);
	await frm.reload_doc();
}

function addResume(frm) {
	frm.add_custom_button(__("Resume"), () => startBulkScan(frm)).addClass("btn-primary");
	const failed = (frm.doc.results || []).some((row) => row.status === "Not Read");
	if (failed && frm.doc.status === "Stopped") {
		frm.add_custom_button(__("Continue Without Failed Pages"), () => frappe.confirm(
			frm.doc.scan_type === "OMR"
				? __("The pages that could not be read are left out. Continue?")
				: __("The documents are created without the pages that could not be read. Those next to such a page are marked for review. Continue?"),
			async () => {
				await callBulk("finish_without_failed_pages", frm);
				await frm.reload_doc();
			}
		));
	}
}

async function addReviewButton(frm) {
	const { message } = await frappe.call({
		method: `${bulkScanMethod}.get_documents_to_review`, args: { bulk: frm.doc.name }, type: "GET",
	});
	if (!message.names.length) return;
	frm.add_custom_button(__("Review {0}", [message.names.length]), () => {
		frappe.set_route("List", message.doctype, { name: ["in", message.names] });
	});
}

function chooseSchool(frm) {
	const waiting = {};
	(frm.doc.results || []).forEach((row) => {
		if (row.status !== "Needs School") return;
		(waiting[row.form_no] ||= { ...row, pages: [] }).pages.push(row.page_no);
	});
	const label = (form) => __("Form {0}, page {1}", [form.form_no, [...new Set(form.pages)].join(", ")]);
	const forms = Object.values(waiting);
	const show = () => {
		const form = forms.find((entry) => label(entry) === dialog.get_value("form"));
		dialog.set_value("school", form.suggested_school || "");
		const link = `${encodeURI(frm.scan_url)}#page=${form.pages[0]}`;
		dialog.fields_dict.info.$wrapper.html(
			`<p>${frappe.utils.escape_html(form.message || "").replace(/\n/g, "<br>")}</p>
			<p><a href="${link}" target="_blank" rel="noopener">${__("Open the scanned page")}</a></p>`
		);
		dialog.selected_form = form;
	};
	const dialog = new frappe.ui.Dialog({
		title: __("Choose School"),
		fields: [
			{ fieldname: "form", fieldtype: "Select", label: __("Form"), options: forms.map(label), default: label(forms[0]), reqd: 1, onchange: () => dialog.selected_form && show() },
			{ fieldname: "info", fieldtype: "HTML" },
			{ fieldname: "school", fieldtype: "Link", options: "Customer", label: __("School"), reqd: 1, description: __("A suggested school is only a guess from the written name, check it.") },
		],
		primary_action_label: __("Save Form"),
		async primary_action({ school }) {
			const { message: saved } = await callBulk("assign_school", frm, { form_no: dialog.selected_form.form_no, school });
			dialog.hide();
			frappe.show_alert({ message: __("Saved as {0}", [saved.name]), indicator: "green" });
			await frm.reload_doc();
			if (frm.doc.status === "Needs School") chooseSchool(frm);
		},
	});
	frappe.db.get_value("File", frm.doc.scan_file, "file_url").then(({ message }) => {
		frm.scan_url = message.file_url;
		dialog.show();
		show();
	});
}

async function followBulkScan(frm) {
	const name = frm.doc.name;
	if (frm.bulk_scan_followed === name) return;
	frm.bulk_scan_followed = name;
	try {
		let state = await bulkProgress(frm);
		while (state.active) {
			if (cur_frm !== frm || frm.doc.name !== name) return; // the user moved on; the scan goes on
			const reading = state.pages_done < state.pages;
			frm.dashboard.show_progress(
				__("Scanning"),
				Math.max(2, (100 * state.pages_done) / state.pages),
				reading
					? __("{0} of {1} pages read, {2} saved", [state.pages_done, state.pages, state.documents_created])
					: __("Creating the documents")
			);
			await new Promise((resolve) => setTimeout(resolve, 4000));
			state = await bulkProgress(frm);
		}
		if (cur_frm !== frm || frm.doc.name !== name) return;
		frm.dashboard.hide_progress();
		frm.bulk_scan_followed = null;
		frm.reload_doc();
	} finally {
		if (frm.bulk_scan_followed === name) frm.bulk_scan_followed = null;
	}
}

async function bulkProgress(frm) {
	const { message } = await frappe.call({
		method: `${bulkScanMethod}.get_progress`, args: { bulk: frm.doc.name }, type: "GET",
	});
	return message;
}

function callBulk(method, frm, args = {}) {
	return frappe.call({ method: `${bulkScanMethod}.${method}`, args: { bulk: frm.doc.name, ...args }, freeze: true });
}
