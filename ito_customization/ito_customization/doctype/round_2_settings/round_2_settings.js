const OWN_BOOK = "Separate Round 2 Book";
const BOOK_FIELDS = {
	workbook_offer: "Practice Workbook",
	guide_offer: "Student Guide",
	paper_offer: "Previous Year Paper",
};
const METHODS = "ito_customization.ito_customization.round_two";

frappe.ui.form.on("Round 2 Settings", {
	setup(frm) {
		frm.set_query("subject", "subjects", () => ({ filters: { little_champ: 0 } }));
		frm.set_query("fee_item", () => ({ filters: { disabled: 0, item_group: "Fee Component" } }));
		frm.set_query("subject", "books", () => {
			const subjects = (frm.doc.subjects || []).map((row) => row.subject).filter(Boolean);
			return { filters: subjects.length ? { name: ["in", subjects] } : { little_champ: 0 } };
		});
		frm.set_query("class", "books", () => ({ filters: { little_champ: 0 } }));
		frm.set_query("item", "books", () => ({
			filters: { disabled: 0, has_variants: 0, item_group: ["!=", "Fee Component"] },
		}));
	},

	refresh(frm) {
		show_preview(frm);
	},

	fill_books(frm) {
		const own = Object.keys(BOOK_FIELDS)
			.filter((field) => frm.doc[field] === OWN_BOOK)
			.map((field) => BOOK_FIELDS[field]);
		const subjects = (frm.doc.subjects || []).map((row) => row.subject).filter(Boolean);
		if (!subjects.length) {
			frappe.msgprint(__("Add the Round 2 subjects first."));
			return;
		}
		frappe.call(`${METHODS}.get_book_kinds`).then(({ message: kinds }) => {
			if (!kinds?.length) {
				frappe.msgprint(__("No book items with a subject and class were found. Add the rows by hand."));
				return;
			}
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
					},
					{
						fieldname: "kind",
						fieldtype: "Select",
						label: __("Use These Items"),
						options: [
							"",
							...kinds.map(({ kind, items }) => ({ value: kind, label: __("{0} ({1} items)", [kind, items]) })),
						],
						reqd: 1,
						description: __("Adds the item of every Round 2 subject and class. Rows already in the table are kept."),
					},
				],
				primary_action_label: __("Fill"),
				primary_action({ book_type, kind }) {
					dialog.hide();
					frappe
						.call(`${METHODS}.find_books`, { kind, subjects })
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
		const { types, subjects } = message;
		const escape = frappe.utils.escape_html;
		if (!subjects.length) {
			wrapper.html(`<p class="text-muted">${__("Add subjects and save to see the books.")}</p>`);
			return;
		}
		const cell = (classes, offer) => {
			if (!offer) return `<td class="text-muted">${__("Not offered")}</td>`;
			if (classes.length) return `<td>${__("Class {0}", [escape(class_ranges(classes))])}</td>`;
			return offer === OWN_BOOK
				? `<td style="color: var(--orange-700)">${__("No Round 2 book added")}</td>`
				: `<td class="text-muted">${__("No book in School Subject")}</td>`;
		};
		wrapper.html(`
			<p class="text-muted">${__("As last saved. Save the form to update it.")}</p>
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
			</table></div>`);
	});
}
