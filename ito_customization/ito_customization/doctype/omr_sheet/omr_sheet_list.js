frappe.listview_settings["OMR Sheet"] = {
	add_fields: ["status"],
	get_indicator(doc) {
		const colour = { "Needs Review": "orange", Read: "blue", Reviewed: "green" }[doc.status];
		return [__(doc.status), colour, `status,=,${doc.status}`];
	},
};
