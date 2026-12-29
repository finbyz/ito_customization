// Copyright (c) 2026, FinByz Tech Pvt Ltd and contributors
// For license information, please see license.txt

frappe.ui.form.on("OMR Sheet", {
	refresh(frm) {
		showScanPage(frm);
		markFlaggedQuestions(frm);
		if (frm.is_new()) return;
		const reviewed = frm.doc.status === "Reviewed";
		if (frm.doc.status === "Needs Review" || reviewed) {
			const button = frm.add_custom_button(
				reviewed ? __("Send Back to Review") : __("Mark Reviewed"),
				async () => {
					if (frm.is_dirty()) await frm.save();
					await frappe.call({
						method: "ito_customization.ito_customization.doctype.omr_sheet.omr_sheet.set_reviewed",
						args: { name: frm.doc.name, reviewed: reviewed ? 0 : 1 },
					});
					frm.reload_doc();
				}
			);
			if (!reviewed) button.addClass("btn-primary");
		}
		if (frm.doc.status === "Needs Review") {
			frm.add_custom_button(__("Next to Review"), async () => {
				const next = await frappe.db.get_list("OMR Sheet", {
					filters: { omr: frm.doc.omr, status: "Needs Review", name: [">", frm.doc.name] },
					fields: ["name"], order_by: "name asc", limit: 1,
				});
				if (next.length) frappe.set_route("Form", "OMR Sheet", next[0].name);
				else frappe.show_alert(__("No more sheets to review after this one."));
			});
		}
	},
});

function showScanPage(frm) {
	const wrapper = frm.fields_dict.scan_preview.$wrapper.empty();
	if (!frm.doc.scan_file) return;
	const url = encodeURI(frm.doc.scan_file);
	const isPdf = /\.pdf$/i.test(frm.doc.scan_file);
	const target = isPdf ? `${url}#page=${cint(frm.doc.page_no) || 1}&navpanes=0` : url;
	$("<a class='btn btn-default btn-xs' target='_blank' rel='noopener'>")
		.attr("href", target).text(__("Open the scanned page")).appendTo(wrapper);
	const preview = isPdf ? $("<iframe>").css({ height: "900px" }) : $("<img>");
	preview.attr("src", target).css({ width: "100%", border: "1px solid var(--border-color)", marginTop: "8px" }).appendTo(wrapper);
}

function markFlaggedQuestions(frm) {
	const flagged = (frm.doc.flagged_questions || "").split(",");
	for (let number = 1; number <= 50; number++) {
		const field = frm.fields_dict[`q${number}`];
		const show = flagged.includes(String(number)) && frm.doc.status === "Needs Review";
		field?.$wrapper.css({ background: show ? "var(--bg-orange)" : "", borderRadius: show ? "6px" : "" });
	}
}
