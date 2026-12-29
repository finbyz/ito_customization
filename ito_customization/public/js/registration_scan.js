// "Scan Registration Form": upload a filled School Registration Form and open its review record.
// Used on the Customer form and list and on School Registration Scan.
frappe.provide("ito");

ito.scan_registration_form = function ({ customer, scan } = {}) {
	new frappe.ui.FileUploader({
		...(scan ? { doctype: "School Registration Scan", docname: scan } : {}),
		dialog_title: __("Scan Registration Form"),
		allow_multiple: false,
		make_attachments_public: 0,
		allow_toggle_private: false,
		allow_web_link: false,
		restrictions: { allowed_file_types: ["image/jpeg", "image/png", "image/webp", "application/pdf"] },
		async on_success(file) {
			const { message } = await frappe.call({
				method: "ito_customization.ito_customization.registration_scan.start_scan",
				args: { file_name: file.name, customer, scan },
				freeze: true,
				freeze_message: __("Starting the scan..."),
			});
			if (cur_frm?.doctype === "School Registration Scan" && cur_frm.doc.name === message.scan) return cur_frm.reload_doc();
			frappe.set_route("Form", "School Registration Scan", message.scan);
		},
	});
};
