frappe.ui.form.on("Round 2 Settings", {
	setup(frm) {
		frm.set_query("subject", "subjects", () => ({ filters: { little_champ: 0 } }));
		frm.set_query("fee_item", () => ({ filters: { disabled: 0, item_group: "Fee Component" } }));
	},
});
