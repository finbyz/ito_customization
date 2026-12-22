// Labels and one-line description inside each card of the Connections tab.
// The texts come from override/customer_dashboard.py.
frappe.ui.form.on("Customer", {
	refresh(frm) {
		const descriptions = frm.dashboard.data?.link_descriptions;
		if (!descriptions) return;

		frappe.dom.set_style(
			`.customer-connections .document-link { max-width: none; }
			.form-links .customer-connections .document-link .open-notification { margin-left: auto; }
			.customer-connections .link-description {
				margin-top: 2px;
				color: var(--text-muted);
				font-size: var(--text-xs);
			}`,
			"customer-connections-style"
		);

		const $area = $(frm.dashboard.transactions_area).addClass("customer-connections");
		$area.find(".link-description").remove();
		// Frappe keeps the last customer's record names on a card when the next one has none
		$area.find(".document-link").removeAttr("data-names").find(".badge-link").removeAttr("disabled");
		$area.find(".document-link").each((i, el) => {
			const doctype = $(el).attr("data-doctype");
			const label = frm.dashboard.data.link_labels?.[doctype];
			if (label) $(el).find(".badge-link").text(label);

			const text = descriptions[doctype];
			if (!text) return;
			$('<div class="link-description"></div>')
				.text(text)
				.appendTo($(el).find(".document-link-badge"));
		});
	},
});
