// Copyright (c) 2026, FinByz Tech Pvt Ltd and contributors
// For license information, please see license.txt

frappe.listview_settings["Whatomate Message Log"] = {
	get_indicator(doc) {
		const colors = { Queued: "blue", Sent: "cyan", Delivered: "green", Read: "green", Failed: "red", Skipped: "gray" };
		return [__(doc.status), colors[doc.status] || "gray", `status,=,${doc.status}`];
	},
};
