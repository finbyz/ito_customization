// Customer form: read this school's filled registration form. The school changes only after approval.
frappe.ui.form.on("Customer", {
	refresh(frm) {
		if (frm.is_new() || frm.doc.custom_customer_category !== "School Customer") return;
		if (frm.doc.custom_is_little_champ || frm.doc.custom_is_wof) return;
		if (!frappe.model.can_create("School Registration Scan")) return;
		frm.add_custom_button(__("Scan Registration Form"), () => ito.scan_registration_form({ customer: frm.doc.name }));
	},
});
