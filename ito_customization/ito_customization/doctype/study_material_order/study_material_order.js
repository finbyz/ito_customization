// Copyright (c) 2026, FinByz Tech Pvt Ltd and contributors
// For license information, please see license.txt

const bookOrderScanMethod = "ito_customization.ito_customization.book_order_scan";

frappe.ui.form.on("Study Material Order", {
	refresh(frm) {
		showOrderFormScan(frm);
		if (frm.is_new()) return;
		if (!frm.doc.is_submitted) {
			const button = frm.add_custom_button(__("Scan Order Form"), () => uploadOrderForm(frm));
			if (!frm.doc.scan_status) button.addClass("btn-primary");
		}
		if (["Needs Review", "Reviewed"].includes(frm.doc.scan_status)) {
			const reviewed = frm.doc.scan_status === "Reviewed";
			const button = frm.add_custom_button(
				reviewed ? __("Send Back to Review") : __("Mark Reviewed"),
				async () => {
					if (frm.is_dirty()) await frm.save();
					await frappe.call({
						method: `${bookOrderScanMethod}.set_reviewed`,
						args: { order: frm.doc.name, reviewed: reviewed ? 0 : 1 },
					});
					frm.reload_doc();
				}
			);
			if (!reviewed) button.addClass("btn-primary");
		}
		// A scan keeps running when the page is closed; show it again when the user comes back.
		followOrderScan(frm, { silentWhenIdle: true });
	},
});

function uploadOrderForm(frm) {
	if (frm.is_dirty()) {
		frappe.msgprint(__("Save the order before scanning."));
		return;
	}
	const upload = (replace) => new frappe.ui.FileUploader({
		doctype: frm.doctype,
		docname: frm.doc.name,
		allow_multiple: false,
		make_attachments_public: 0,
		allow_toggle_private: false,
		allow_web_link: false,
		restrictions: { allowed_file_types: ["image/jpeg", "image/png", "image/webp", "application/pdf"] },
		on_success(file) {
			frappe.call({
				method: `${bookOrderScanMethod}.start_scan`,
				args: { order: frm.doc.name, file_name: file.name, replace },
				freeze: true,
				freeze_message: __("Starting the scan..."),
			}).then(() => followOrderScan(frm));
		},
	});
	if ((frm.doc.select_books || []).length) {
		frappe.confirm(
			__("This order already has {0} row(s) of books. The scanned form will replace them. Continue?", [frm.doc.select_books.length]),
			() => upload(1)
		);
	} else {
		upload(0);
	}
}

async function followOrderScan(frm, { silentWhenIdle = false } = {}) {
	const name = frm.doc.name;
	if (frm.order_scan_followed === name) return;
	frm.order_scan_followed = name;
	const active = (state) => ["queued", "processing"].includes(state.status);
	try {
		let state = await orderScanStatus(name);
		if (silentWhenIdle && !active(state)) return;
		while (active(state)) {
			if (cur_frm !== frm || frm.doc.name !== name) return; // the user moved on; the scan goes on
			frm.dashboard.show_progress(
				__("Scanning the order form"),
				Math.max(3, (100 * Math.max(0, state.page - 1)) / state.pages),
				__("Reading page {0} of {1}", [Math.max(1, state.page), state.pages])
			);
			await new Promise((resolve) => setTimeout(resolve, 3000));
			state = await orderScanStatus(name);
		}
		frm.dashboard.hide_progress();
		if (cur_frm === frm && frm.doc.name === name) {
			frm.order_scan_followed = null;
			showOrderScanResult(state);
			frm.reload_doc();
		}
	} finally {
		if (frm.order_scan_followed === name) frm.order_scan_followed = null;
	}
}

async function orderScanStatus(name) {
	const response = await frappe.call({
		method: `${bookOrderScanMethod}.get_scan_status`, args: { order: name }, type: "GET",
	});
	return response.message || { status: "none" };
}

function showOrderScanResult(state) {
	const failed = state.status === "failed";
	const lines = failed
		? [`<b>${frappe.utils.escape_html(state.message || "")}</b>`]
		: [
			__("{0} copies read, {1}.", [state.copies || 0, format_currency(state.amount || 0, "INR")]),
			state.notes ? __("{0} point(s) to check, see Review Notes.", [state.notes]) : __("Nothing to check."),
		];
	if (state.cost) lines.push(__("Estimated AI cost of this scan: ₹{0}", [state.cost.toFixed(2)]));
	frappe.msgprint({
		title: failed ? __("Scan Stopped") : __("Scan Finished"),
		message: lines.join("<br>"),
		indicator: failed ? "red" : state.notes ? "orange" : "green",
	});
}

function showOrderFormScan(frm) {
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
