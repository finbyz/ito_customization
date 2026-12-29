frappe.listview_settings["OMR"] = {
	onload(listview) {
		listview.page.add_inner_button(__("Bulk Scan"), () => frappe.new_doc("Bulk Scan", { scan_type: "OMR" }));
	},
};
