const OWN_BOOK = "Separate Round 2 Book";
const BOOK_FIELDS = {
	workbook_offer: "Practice Workbook",
	guide_offer: "Student Guide",
	paper_offer: "Previous Year Paper",
};
const LC_BOOK_FIELDS = {
	lc_text_book_offer: "Text Book",
	lc_work_book_offer: "Work Book",
};
const is_lc_book = (book_type) => Object.values(LC_BOOK_FIELDS).includes(book_type);
const get_subject_names = (frm, little_champ) =>
	(frm.doc[little_champ ? "lc_subjects" : "subjects"] || []).map((row) => row.subject).filter(Boolean);
const METHODS = "ito_customization.ito_customization.round_two";

frappe.ui.form.on("Round 2 Settings", {
	setup(frm) {
		frm.set_query("subject", "subjects", () => ({ filters: { little_champ: 0 } }));
		frm.set_query("subject", "lc_subjects", () => ({ filters: { little_champ: 1 } }));
		for (const field of ["fee_item", "lc_fee_item"]) {
			frm.set_query(field, () => ({ filters: { disabled: 0, item_group: "Fee Component" } }));
		}
		frm.set_query("subject", "books", (doc, cdt, cdn) => {
			const little_champ = is_lc_book(locals[cdt][cdn].book_type);
			const subjects = get_subject_names(frm, little_champ);
			return { filters: subjects.length ? { name: ["in", subjects] } : { little_champ: cint(little_champ) } };
		});
		frm.set_query("class", "books", (doc, cdt, cdn) => ({
			filters: { little_champ: cint(is_lc_book(locals[cdt][cdn].book_type)) },
		}));
		frm.set_query("item", "books", () => ({
			filters: { disabled: 0, has_variants: 0, item_group: ["!=", "Fee Component"] },
		}));
	},

	refresh(frm) {
		// Without this the header shows only the ITO switch, as "Enabled" or "Disabled".
		const open = [frm.doc.enabled && __("ITO"), frm.doc.lc_enabled && __("Little Champ")].filter(Boolean);
		if (!frm.is_dirty()) {
			frm.page.set_indicator(open.length ? __("Open: {0}", [open.join(", ")]) : __("Closed"), open.length ? "green" : "gray");
		}
		show_preview(frm);
	},

	fill_books(frm) {
		const fields = { ...BOOK_FIELDS, ...LC_BOOK_FIELDS };
		const own = Object.keys(fields)
			.filter((field) => frm.doc[field] === OWN_BOOK)
			.map((field) => fields[field]);
		if (!own.some((book_type) => get_subject_names(frm, is_lc_book(book_type)).length)) {
			frappe.msgprint(__("Add the Round 2 subjects first."));
			return;
		}
		frappe.call(`${METHODS}.get_book_kinds`).then(({ message: kinds }) => {
			if (!kinds?.length) {
				frappe.msgprint(__("No book items with a subject and class were found. Add the rows by hand."));
				return;
			}
			// Little Champ books are made from other items than ITO books.
			const kind_options = (book_type) => [
				"",
				...kinds
					.filter(({ little_champ }) => little_champ === is_lc_book(book_type))
					.map(({ kind, items }) => ({ value: kind, label: __("{0} ({1} items)", [kind, items]) })),
			];
			const dialog = new frappe.ui.Dialog({
				title: __("Fill Round 2 Books"),
				fields: [
					{
						fieldname: "book_type",
						fieldtype: "Select",
						label: __("Book"),
						options: own,
						default: own[own.length - 1],
						reqd: 1,
						onchange() {
							dialog.set_df_property("kind", "options", kind_options(this.get_value()));
							dialog.set_value("kind", "");
						},
					},
					{
						fieldname: "kind",
						fieldtype: "Select",
						label: __("Use These Items"),
						options: kind_options(own[own.length - 1]),
						reqd: 1,
						description: __("Adds the item of every Round 2 subject and class. Rows already in the table are kept."),
					},
				],
				primary_action_label: __("Fill"),
				primary_action({ book_type, kind }) {
					dialog.hide();
					frappe
						.call(`${METHODS}.find_books`, { kind, subjects: get_subject_names(frm, is_lc_book(book_type)) })
						.then(({ message }) => add_books(frm, book_type, message));
				},
			});
			dialog.show();
		});
	},
});

function add_books(frm, book_type, { books, missing }) {
	const key = (row) => [row.book_type, row.subject, row.class].join("|");
	const existing = new Set((frm.doc.books || []).map(key));
	const added = books.map((book) => ({ ...book, book_type })).filter((row) => !existing.has(key(row)));
	added.forEach((row) => frm.add_child("books", row));
	frm.refresh_field("books");
	if (added.length) frm.dirty();

	let message = added.length
		? __("{0} rows added. Check them, then save.", [added.length])
		: __("There was nothing new to add.");
	if (missing.length) {
		message += "<br><br>" + __("No item was found for:") + "<br>" + missing.map(frappe.utils.escape_html).join("<br>");
	}
	frappe.msgprint({ title: __("Round 2 Books"), message, indicator: missing.length ? "orange" : "green" });
}

/** "1", "2", "3", "5" becomes "1 to 3, 5". */
function class_ranges(classes) {
	const ranges = [];
	classes.forEach((name) => {
		const last = ranges[ranges.length - 1];
		if (last && cint(name) && cint(name) === cint(last[1]) + 1) last[1] = name;
		else ranges.push([name, name]);
	});
	return ranges.map(([from, to]) => (from === to ? from : `${from} to ${to}`)).join(", ");
}

function show_preview(frm) {
	const wrapper = frm.get_field("books_preview").$wrapper;
	frappe.call(`${METHODS}.get_books_preview`).then(({ message }) => {
		const { little_champ, ...ito } = message;
		if (!ito.subjects.length && !little_champ.subjects.length) {
			wrapper.html(`<p class="text-muted">${__("Add subjects and save to see the books.")}</p>`);
			return;
		}
		wrapper.html(
			`<p class="text-muted">${__("As last saved. Save the form to update it.")}</p>` +
				preview_table(__("ITO Schools"), ito) +
				preview_table(__("Little Champ Schools"), little_champ)
		);
	});
}

function preview_table(title, { types, subjects }) {
	if (!subjects.length) return "";
	const escape = frappe.utils.escape_html;
	const cell = (classes, offer) => {
		if (!offer) return `<td class="text-muted">${__("Not offered")}</td>`;
		if (classes.length) return `<td>${escape(cint(classes[0]) ? __("Class {0}", [class_ranges(classes)]) : classes.join(", "))}</td>`;
		return offer === OWN_BOOK
			? `<td style="color: var(--orange-700)">${__("No Round 2 book added")}</td>`
			: `<td class="text-muted">${__("No book in School Subject")}</td>`;
	};
	return `<h6>${title}</h6>
		<div class="table-responsive"><table class="table table-bordered">
			<thead><tr><th>${__("Subject")}</th>${types.map((type) => `<th>${__(type.label)}</th>`).join("")}</tr></thead>
			<tbody>${subjects
				.map(
					(row) =>
						`<tr><td>${escape(row.subject)}</td>${row.classes
							.map((classes, i) => cell(classes, types[i].offer))
							.join("")}</tr>`
				)
				.join("")}</tbody>
		</table></div>`;
}
