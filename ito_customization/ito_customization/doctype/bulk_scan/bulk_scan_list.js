frappe.listview_settings["Bulk Scan"] = {
	add_fields: ["status"],
	get_indicator(doc) {
		const colors = { Draft: "gray", Running: "blue", Stopped: "red", "Needs School": "orange", Completed: "green" };
		return [__(doc.status), colors[doc.status], `status,=,${doc.status}`];
	},
};
