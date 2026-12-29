frappe.listview_settings["Study Material Order"] = {
	add_fields: ["scan_status"],
	onload(listview) {
		listview.page.add_inner_button(__("Bulk Scan"), () => frappe.new_doc("Bulk Scan", { scan_type: "Book Order" }));
	},
	get_indicator(doc) {
		const colors = { "Needs Review": "orange", Read: "blue", Reviewed: "green" };
		if (doc.scan_status) return [__(doc.scan_status), colors[doc.scan_status], `scan_status,=,${doc.scan_status}`];
	},
};
