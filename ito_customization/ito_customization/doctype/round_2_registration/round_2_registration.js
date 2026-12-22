frappe.ui.form.on("Round 2 Registration", {
	refresh(frm) {
		if (frm.is_new()) return;
		frm.add_custom_button(__("Refresh Payment Status"), () =>
			frm.call("refresh_payment").then(() => frm.reload_doc())
		);
		if (frm.doc.status === "Submitted") {
			frm.add_custom_button(__("Print Hall Tickets"), () =>
				window.open(
					"/api/method/ito_customization.ito_customization.round_two.download_hall_tickets?registration=" +
						encodeURIComponent(frm.doc.name)
				)
			);
		}
	},
});
