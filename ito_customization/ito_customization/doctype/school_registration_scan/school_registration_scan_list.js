frappe.listview_settings["School Registration Scan"] = {
	add_fields: ["status", "sales_invoice", "customer", "open_points"],
	onload(listview) {
		if (frappe.model.can_create("School Registration Scan")) {
			listview.page.add_inner_button(__("Scan Registration Form"), () => ito.scan_registration_form());
		}
		if (frappe.model.can_create("Bulk Scan")) {
			listview.page.add_inner_button(__("Bulk Scan"), () => frappe.new_doc("Bulk Scan", { scan_type: "School Registration" }));
		}
		if (frappe.model.can_write("School Registration Scan")) {
			listview.page.add_actions_menu_item(__("Approve Selected"), () => approveSelectedRegistrations(listview), false);
		}
	},
	get_indicator(doc) {
		const colors = { Draft: "gray", "To Review": "orange", Approved: "green" };
		return [__(doc.status), colors[doc.status], `status,=,${doc.status}`];
	},
};

function approveSelectedRegistrations(listview) {
	const selected = listview.get_checked_items();
	const ready = selected.filter((doc) => doc.status === "To Review" && doc.customer && !doc.open_points);
	const others = selected.length - ready.length;
	const left = others ? __("{0} selected form(s) are left out. New schools and forms with points to check are approved one by one.", [others]) : "";
	if (!ready.length) {
		frappe.msgprint(left);
		return;
	}
	const lines = [
		`<b>${__("{0} school(s) will be updated with the teachers and students of their form, and get a Study Material Order when the form has books.", [ready.length])}</b>`,
		__("Where a detail differs, the value in ERP stays. No invoice is created."),
		left,
		__("Continue?"),
	];
	frappe.confirm(lines.filter(Boolean).join("<br>"), async () => {
		const problems = [];
		let approved = 0;
		try {
			for (const [index, doc] of ready.entries()) {
				frappe.show_progress(__("Approving"), index + 1, ready.length, doc.name);
				// One request for each school: a problem with one never undoes the others.
				const { message } = await frappe.call({
					method: "ito_customization.ito_customization.registration_approval.approve_if_clear",
					args: { scan: doc.name },
				});
				if (message.left) problems.push([doc.name, message.left]);
				else {
					approved += 1;
					(message.notes || []).forEach((note) => problems.push([doc.name, note]));
				}
			}
		} finally {
			frappe.hide_progress();
			listview.clear_checked_items();
			listview.refresh();
		}
		const escape = frappe.utils.escape_html;
		frappe.msgprint({
			title: __("Approve Selected"),
			indicator: problems.length ? "orange" : "green",
			message: [__("{0} of {1} form(s) approved.", [approved, ready.length]), ...problems.map(([name, text]) => `${escape(name)}: ${escape(text)}`)].join("<br>"),
		});
	});
}
