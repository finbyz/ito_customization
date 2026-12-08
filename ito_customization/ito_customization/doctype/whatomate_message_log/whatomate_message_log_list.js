// Copyright (c) 2026, FinByz Tech Pvt Ltd and contributors
// For license information, please see license.txt

frappe.listview_settings["Whatomate Message Log"] = {
	add_fields: ["meta_block"],
	get_indicator(doc) {
		if (doc.status === "Failed" && doc.meta_block) {
			return [__("Blocked by Meta"), "orange", `meta_block,=,${doc.meta_block}`];
		}
		const colors = { Queued: "blue", Sent: "cyan", Delivered: "green", Read: "green", Failed: "red", Skipped: "gray" };
		return [__(doc.status), colors[doc.status] || "gray", `status,=,${doc.status}`];
	},
	onload(listview) {
		const API = "ito_customization.ito_customization.doc_events.whatsapp_followup";
		const run = (method, title, confirm_msg) => {
			const names = listview.get_checked_items(true);
			if (!names.length) return frappe.msgprint(__("Select the failed messages first."));
			frappe.confirm(confirm_msg(names.length), () =>
				frappe.call({
					method: `${API}.${method}`,
					args: { names },
					freeze: true,
					freeze_message: __("Working..."),
					callback(r) {
						if (r.exc || !r.message) return;
						const m = r.message;
						ito_whatsapp.show_followup_result(title, m.queued || m.sent || [], m.skipped || []);
						listview.refresh();
					},
				})
			);
		};
		listview.page.add_actions_menu_item(__("Retry Failed"), () =>
			run("bulk_retry", __("Retry"), (n) => __("Send {0} failed message(s) again? Ones Meta will still block are skipped.", [n]))
		);
		listview.page.add_actions_menu_item(__("Send Failed by Email"), () =>
			run("bulk_email_fallback", __("Sent by Email"), (n) =>
				__("Email {0} failed message(s) to the first email address on each record, with the same text and attachment?", [n])
			)
		);
	},
};
