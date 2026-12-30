// Copyright (c) 2026, FinByz Tech Pvt Ltd and contributors

const ITO_IMPORT_COLORS = {
	Draft: "gray", Validated: "blue", Queued: "orange", "In Progress": "orange",
	Completed: "green", "Partially Completed": "yellow", Stopped: "orange", Failed: "red",
	Reverted: "gray", "Partially Reverted": "yellow",
};
const ITO_ROW_COLORS = { Valid: "green", Error: "red", Imported: "blue", Failed: "red", Reverted: "gray" };
const ITO_IMPORT_API = "ito_customization.ito_customization.bulk_registration_import";
const ITO_FORM_API = "ito_customization.ito_customization.doctype.ito_bulk_import.ito_bulk_import";
const ITO_PAGE_LENGTH = 50;
const ITO_POLL_MS = 4000;

frappe.ui.form.on("ITO Bulk Import", {
	setup(frm) {
		// An ITO schedule imports ITO schools, a Little Champ schedule Little Champ schools.
		frm.set_query("exam_detail", () => ({ filters: { docstatus: 1 } }));
		frm.set_query("customer", () => ({
			filters: {
				custom_customer_category: "School Customer",
				custom_is_little_champ: frm.doc.is_little_champ ? 1 : 0,
			},
		}));
		frm.ito_filter = "All";
		frm.ito_start = 0;
	},

	refresh(frm) {
		frm.page.set_indicator(__(frm.doc.status || "Draft"), ITO_IMPORT_COLORS[frm.doc.status] || "gray");
		ito_import.add_buttons(frm);
		ito_import.render(frm);
		ito_import.progress(frm);
		if (frm.doc.file_notes) {
			frm.dashboard.set_headline_alert(
				frappe.utils.escape_html(frm.doc.file_notes).replace(/\n/g, "<br>"), "yellow"
			);
		}
	},
});

const ito_import = {
	// The form does not hold the rows (a big sheet is too large to send back and forth).
	// The server gives the counts on load, and the rows come a page at a time from get_rows.
	stats(frm) {
		const st = (frm.doc.__onload || {}).row_stats || {};
		return { counts: st.counts || {}, fixes: st.fixes || 0 };
	},

	call(frm, method, args, message) {
		return frappe.call({
			method: `${ITO_FORM_API}.run_action`,
			args: { name: frm.doc.name, action: method, args: args || {} },
			freeze: true,
			freeze_message: message || __("Checking the file..."),
		}).then(() => frm.reload_doc());
	},

	// ------------------------------------------------------------------ progress

	// Asked from the server every few seconds while the job runs, so it is also right after a reload.
	progress(frm) {
		clearTimeout(frm.ito_timer);
		const box = frm.get_field("progress_html").$wrapper;
		if (frm.is_new() || ["Draft", "Validated"].includes(frm.doc.status)) {
			box.empty();
			return;
		}
		const name = frm.doc.name;
		const shown = () => cur_frm === frm && frm.doc.name === name && frappe.get_route()[0] === "Form";
		const again = () => {
			clearTimeout(frm.ito_timer);
			frm.ito_timer = setTimeout(() => shown() && ito_import.progress(frm), ITO_POLL_MS);
		};
		frappe.call({ method: `${ITO_FORM_API}.get_progress`, args: { name }, type: "GET" }).then((r) => {
			const p = r.message;
			if (!p || !shown()) return;
			box.html(ito_import.progress_html(p));
			const was_running = ["Queued", "In Progress"].includes(frm.doc.status);
			if (p.stopped) {
				frappe.call({
					method: `${ITO_FORM_API}.run_action`,
					args: { name, action: "mark_dead_job", args: {} },
				}).then(() => shown() && frm.reload_doc());
			} else if (p.running) {
				frm.page.set_indicator(__(p.status), ITO_IMPORT_COLORS[p.status]);
				again();
			} else if (was_running) {
				frm.reload_doc();
			}
		}, () => ["Queued", "In Progress"].includes(frm.doc.status) && again());
	},

	progress_html(p) {
		const revert = p.method === "run_revert";
		const color = p.running ? "var(--blue-500, #2490ef)" : p.left ? "var(--orange-500, #f59e0b)" : "var(--green-500, #16a34a)";
		const title = p.status === "Queued" ? __("Waiting in the background queue")
			: p.running ? (revert ? __("Reverting") : __("Importing"))
			: p.left ? __("Not finished") : __("Finished");
		const chips = revert
			? [[__("Reverted"), p.reverted, "gray"], [__("Left"), p.left, "orange"]]
			: [[__("Created"), p.created, "green"], [__("Updated"), p.updated, "blue"],
				[__("Skipped (needs fixing)"), p.skipped, "yellow"], [__("Failed"), p.failed, "red"], [__("Left"), p.left, "orange"]];
		return `
			<div class="ito-progress" style="margin-bottom:12px">
				<div style="display:flex;justify-content:space-between;margin-bottom:4px">
					<b>${title}</b><span>${__("{0} of {1} schools", [p.done, p.total])} &middot; <b>${p.percent}%</b></span>
				</div>
				<div class="progress" style="height:10px;margin-bottom:8px">
					<div class="progress-bar" role="progressbar" aria-valuenow="${p.percent}" aria-valuemin="0" aria-valuemax="100"
						style="width:${p.percent}%;background-color:${color}"></div>
				</div>
				<div>${chips.map(([label, n, c]) => `<span class="indicator-pill ${c}" style="margin:0 6px 4px 0">${label}: ${n}</span>`).join("")}</div>
			</div>`;
	},

	download(method, args) {
		window.open(`/api/method/${ITO_IMPORT_API}.${method}?` + new URLSearchParams(args));
	},

	add_buttons(frm) {
		const running = ["Queued", "In Progress"].includes(frm.doc.status);
		const { counts, fixes } = ito_import.stats(frm);

		if (frm.doc.exam_detail) {
			const dl = __("Download");
			frm.add_custom_button(__("Empty Template"), () =>
				ito_import.download("download_template", { exam_detail: frm.doc.exam_detail }), dl);
			frm.add_custom_button(__("Schools of this Schedule (to update)"), () =>
				ito_import.download("download_prefilled", Object.assign(
					{ exam_detail: frm.doc.exam_detail }, frm.doc.customer ? { customer: frm.doc.customer } : {}
				)), dl);
			if (!frm.is_new() && counts.Errors) {
				frm.add_custom_button(__("Rows to Fix (Excel)"), () =>
					ito_import.download("download_errors", { import_name: frm.doc.name }), dl);
			}
		}

		// The queue decides, not the status: a killed job leaves the import on In Progress.
		if (!frm.is_new() && !frm.is_dirty()) {
			frappe.call({
				method: `${ITO_FORM_API}.run_action`,
				args: { name: frm.doc.name, action: "can_retry_job", args: {} },
			}).then(r => {
				if (!r.message || (frm.custom_buttons || {})[__("Retry Job")]) return;
				// The job died but the import still says it is running: progress() corrects the status first.
				if (["Queued", "In Progress"].includes(frm.doc.status)) return;
				frm.add_custom_button(__("Retry Job"), () =>
					frappe.confirm(
						__("The background job stopped before it finished. Continue with the schools that are left? Schools already done are not done again."),
						() => ito_import.call(frm, "retry_job", {}, __("Starting..."))
					));
			});
		}

		if (frm.is_new() || frm.is_dirty() || !frm.doc.import_file || running) return;

		frm.add_custom_button(frm.doc.status === "Draft" ? __("Validate") : __("Check Again"), () =>
			ito_import.call(frm, "validate_file"));

		if (fixes) {
			frm.add_custom_button(__("Apply {0} Suggested Fixes", [fixes]), () =>
				frappe.confirm(__("Apply all {0} suggested fixes and check again?", [fixes]), () =>
					ito_import.call(frm, "apply_all_fixes")));
		}

		const valid = counts.Ready || 0;
		if (frm.doc.status !== "Draft" && valid) {
			frm.add_custom_button(__("Start Import"), () => {
				let msg = __("Import {0} schools? Rows with errors are skipped.", [valid]);
				if ((frm.doc.file_notes || "").includes("already imported")) {
					msg = `<b>${__("This file was already imported before.")}</b><br>${msg}`;
				}
				frappe.confirm(msg, () => ito_import.call(frm, "start_import", {}, __("Starting...")));
			}).addClass("btn-primary");
		}

		const imported = counts.Imported || 0;
		if (imported) {
			frm.add_custom_button(__("Revert Import"), () =>
				frappe.confirm(
					__("Undo what this import did for {0} schools? New records are deleted and updated ones get their old values back. Records changed since the import are left as they are.", [imported]),
					() => ito_import.call(frm, "start_revert", {}, __("Starting..."))
				));
		}
	},

	// ------------------------------------------------------------------ school cards

	render(frm) {
		const wrapper = frm.get_field("rows_html").$wrapper;
		const { counts } = ito_import.stats(frm);
		if (frm.is_new() || !counts.All) {
			wrapper.html(`<div class="text-muted">${__("Attach the sheet and click Validate to see the schools here.")}</div>`);
			return;
		}
		const names = ["All", "Ready", "Warnings", "Errors", "Failed", "New", "Updates", "Imported", "Reverted"];
		const bar = names.map((name) => {
			const n = counts[name] || 0;
			if (!n && !["All", "Ready", "Errors"].includes(name)) return "";
			const active = frm.ito_filter === name ? "btn-primary" : "btn-default";
			return `<button class="btn btn-xs ${active} ito-filter" data-filter="${name}" style="margin:0 4px 4px 0">${__(name)} (${n})</button>`;
		}).join("");
		wrapper.html(`
			<div class="ito-import">
				<div style="margin-bottom:8px">${bar}</div>
				<div class="ito-cards"><div class="text-muted">${__("Loading...")}</div></div>
			</div>`);
		wrapper.find(".ito-filter").on("click", function () {
			frm.ito_filter = $(this).data("filter");
			frm.ito_start = 0;
			ito_import.render(frm);
		});

		const token = (frm.ito_token = (frm.ito_token || 0) + 1);
		frappe.call({
			method: `${ITO_FORM_API}.get_rows`,
			args: { name: frm.doc.name, filter: frm.ito_filter, start: frm.ito_start || 0, page_length: ITO_PAGE_LENGTH },
		}).then((r) => {
			if (token !== frm.ito_token) return;
			ito_import.render_page(frm, wrapper.find(".ito-cards"), r.message || { total: 0, rows: [] });
		});
	},

	render_page(frm, box, page) {
		const rows = page.rows || [];
		const start = Math.min(frm.ito_start || 0, Math.max(page.total - 1, 0));
		const pager = page.total > ITO_PAGE_LENGTH ? `
			<div style="display:flex;align-items:center;gap:8px;margin:4px 0 8px">
				<button class="btn btn-xs btn-default ito-page" data-step="-1" ${start ? "" : "disabled"}>${__("Previous")}</button>
				<span class="text-muted small">${__("Schools {0} to {1} of {2}", [start + 1, start + rows.length, page.total])}</span>
				<button class="btn btn-xs btn-default ito-page" data-step="1" ${start + rows.length < page.total ? "" : "disabled"}>${__("Next")}</button>
			</div>` : "";
		box.html(rows.length
			? pager + rows.map((r) => ito_import.card(frm, r)).join("") + pager
			: `<div class="text-muted">${__("No schools in this filter.")}</div>`);

		box.find(".ito-page").on("click", function () {
			frm.ito_start = Math.max(0, start + $(this).data("step") * ITO_PAGE_LENGTH);
			ito_import.render(frm);
		});
		box.find(".ito-toggle").on("click", function () {
			$(this).closest(".ito-card").find(".ito-body").toggle();
		});
		box.find(".ito-fix").on("click", function () {
			const row = rows.find((r) => r.row_no == $(this).data("row"));
			const issue = row.d.issues[$(this).data("issue")];
			ito_import.call(frm, "save_corrections", { row_no: row.row_no, corrections: { [issue.path]: issue.fix } });
		});
		box.find(".ito-action").on("click", function () {
			const row = rows.find((r) => r.row_no == $(this).data("row"));
			ito_import.action(frm, row.d.issues[$(this).data("issue")].action);
		});
		box.find(".ito-edit").on("click", function () {
			ito_import.edit(frm, rows.find((r) => r.row_no == $(this).data("row")));
		});
	},

	card(frm, r) {
		const esc = frappe.utils.escape_html;
		const p = r.d.preview || {};
		const issues = r.d.issues || [];
		const editable = !["Imported"].includes(r.status) && !["Queued", "In Progress"].includes(frm.doc.status);
		const link = (dt, name) => name
			? `<a href="/app/${frappe.router.slug(dt)}/${encodeURIComponent(name)}" target="_blank">${esc(dt)}: ${esc(name)}</a>`
			: "";
		const links = [link("Customer", r.customer), link("Exams Summary", r.exams_summary), link("Study Material Order", r.books_selection)]
			.filter(Boolean).join(" &middot; ");
		const kind = p.is_new === undefined ? "" : `<span class="badge" style="margin-left:6px">${p.is_new ? __("New school") : __("Update")}</span>`;
		const corrected = r.corrections ? `<span class="badge" style="margin-left:6px">${__("Corrected on form")}</span>` : "";

		const issue_html = issues.map((i, idx) => {
			const icon = i.level === "error" ? "&#10006;" : "&#9888;";
			const color = i.level === "error" ? "var(--red-600)" : "var(--yellow-700, #a16207)";
			const where = [i.cell, i.label].filter(Boolean).map(esc).join(" ");
			let buttons = "";
			if (editable && i.fix) {
				buttons += ` <button class="btn btn-xs btn-default ito-fix" data-row="${r.row_no}" data-issue="${idx}">${__("Use")} ${esc(i.fix)}</button>`;
			}
			if (editable && i.action) {
				const label = i.action.type === "create_subject" ? __("Create Subject") : __("Add to Schedule");
				buttons += ` <button class="btn btn-xs btn-default ito-action" data-row="${r.row_no}" data-issue="${idx}">${label}</button>`;
			}
			return `<div style="color:${color};margin:2px 0">${icon} ${where ? `<b>${where}</b>: ` : ""}${esc(i.text)}${buttons}</div>`;
		}).join("");

		const changes = (p.changes || []).length ? `
			<table class="table table-bordered table-sm" style="margin:6px 0;font-size:12px">
				<tr><th>${__("Field")}</th><th>${__("Now")}</th><th>${__("After import")}</th></tr>
				${p.changes.map((c) => `<tr><td>${esc(c.label)}</td><td class="text-muted">${esc(c.old || "-")}</td><td>${esc(c.new)}</td></tr>`).join("")}
			</table>` : `<div class="text-muted">${__("No school details change.")}</div>`;

		const by_subject = {};
		(p.exams || []).forEach((e) => {
			(by_subject[e.subject] = by_subject[e.subject] || []).push(`${/^Group /.test(e.class) ? e.class : `${__("Class")} ${e.class}`}: ${e.no_of_students}`);
		});
		const exams = Object.keys(by_subject).length
			? Object.entries(by_subject).map(([s, list]) => `<div><b>${esc(s)}</b>: ${esc(list.join(", "))}</div>`).join("")
			: `<div class="text-muted">${__("No exam rows.")}</div>`;
		const books = (p.books || []).length
			? p.books.map((b) => `<div>${esc(b.subject)}, ${__("class")} ${esc(b.class)}: ${esc(Object.entries(b.books).map(([k, v]) => `${k} ${v}`).join(", "))}</div>`).join("")
			: `<div class="text-muted">${__("No books.")}</div>`;
		const staff = (p.staff || []).length
			? p.staff.map((s) => `<div>${esc(s.role)}: ${esc([s.name, s.mobile, s.email].filter(Boolean).join(", "))}</div>`).join("")
			: `<div class="text-muted">${__("No staff.")}</div>`;
		// A failed row says where it stopped and why, on the card itself, with its Error Log.
		const f = r.status === "Failed" ? r.d.failure : null;
		const failure_html = f ? `
			<div style="margin-top:6px;padding:6px 8px;border-radius:6px;background:var(--red-50, #fef2f2);color:var(--red-700, #b91c1c);font-size:12px">
				<div><b>${__("Failed while {0}", [esc(f.step)])}</b> <span class="text-muted">(${esc(f.type)})</span></div>
				<div style="white-space:pre-wrap">${esc(f.text)}</div>
				${f.hint ? `<div style="margin-top:2px;color:var(--text-color)">${esc(f.hint)}</div>` : ""}
				${f.log ? `<div style="margin-top:2px"><a href="/app/error-log/${encodeURIComponent(f.log)}" target="_blank">${__("Open Error Log {0}", [esc(f.log)])}</a></div>` : ""}
			</div>` : (r.status === "Failed" && r.message
				? `<div style="margin-top:6px;color:var(--red-700, #b91c1c);font-size:12px;white-space:pre-wrap">${esc(r.message.split("\n")[0])}</div>` : "");
		// An imported school whose address, principal or teachers could not be saved says so on the card.
		const parts = r.status === "Imported" ? (r.d.not_saved || []) : [];
		const parts_html = parts.length ? `
			<div style="margin-top:6px;padding:6px 8px;border-radius:6px;background:var(--yellow-50, #fefce8);color:var(--yellow-800, #854d0e);font-size:12px">
				<div><b>${__("Imported, but not everything was saved")}</b></div>
				${parts.map((p) => `<div style="white-space:pre-wrap">${esc(p)}</div>`).join("")}
			</div>` : "";
		const result_lines = ["Imported", "Failed", "Reverted"].includes(r.status)
			? `<div class="text-muted" style="white-space:pre-wrap;margin-bottom:6px">${esc((r.message || "").split("\n").filter((l) => !l.startsWith("Warning:")).slice(0, 6).join("\n"))}</div>` : "";

		return `
			<div class="ito-card" style="border:1px solid var(--border-color);border-radius:8px;padding:10px 12px;margin-bottom:8px">
				<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
					<div>
						<span class="indicator-pill ${ITO_ROW_COLORS[r.status] || "gray"}">${__(r.status)}</span>
						<b style="margin-left:6px">${__("Row")} ${r.row_no} &middot; ${esc(r.school_code || "")}</b>
						<span style="margin-left:6px">${esc(r.school_name || "")}</span>${kind}${corrected}
					</div>
					<div>
						${editable && (r.d.fields || []).length ? `<button class="btn btn-xs btn-default ito-edit" data-row="${r.row_no}">${__("Edit Values")}</button>` : ""}
						<button class="btn btn-xs btn-default ito-toggle">${__("Details")}</button>
					</div>
				</div>
				${links ? `<div style="margin-top:4px;font-size:12px">${links}</div>` : ""}
				${issue_html ? `<div style="margin-top:6px;font-size:12px">${issue_html}</div>` : ""}
				${failure_html}
				${parts_html}
				<div class="ito-body" style="display:none;margin-top:8px;font-size:12px">
					${result_lines}
					<div style="font-weight:600">${__("School details")}</div>${changes}
					<div style="font-weight:600;margin-top:6px">${__("Staff")}</div>${staff}
					<div style="font-weight:600;margin-top:6px">${__("Exam enrollment")}</div>${exams}
					<div style="font-weight:600;margin-top:6px">${__("Books")}</div>${books}
				</div>
			</div>`;
	},

	edit(frm, row) {
		const fields = row.d.fields || [];
		const key = (i) => `f_${i}`;
		const d = new frappe.ui.Dialog({
			title: __("Row {0}: {1}", [row.row_no, row.school_name || row.school_code || ""]),
			fields: [{ fieldtype: "HTML", options: `<div class="text-muted small">${__("Corrected values are used instead of the sheet. Clear a field to ignore the sheet value.")}</div>` }]
				.concat(fields.map((f, i) => ({ fieldtype: "Data", fieldname: key(i), label: f.label, default: f.value }))),
			primary_action_label: __("Save and Check"),
			primary_action(values) {
				const corrections = {};
				fields.forEach((f, i) => {
					const v = (values[key(i)] || "").trim();
					if (v !== (f.value || "")) corrections[f.path] = v;
				});
				d.hide();
				if (!Object.keys(corrections).length) return;
				ito_import.call(frm, "save_corrections", { row_no: row.row_no, corrections });
			},
		});
		d.show();
	},

	action(frm, action) {
		if (action.type === "add_to_schedule") {
			frappe.confirm(__("Add {0} to exam schedule {1}? Fill its slot dates there afterwards.", [action.subject, frm.doc.exam_detail]),
				() => ito_import.call(frm, "add_subject_to_schedule", { subject: action.subject }));
			return;
		}
		const words = (action.header || "").replace(/\b(EXAM|TEACHER|WB)\b/g, "").trim();
		const title = words ? frappe.utils.to_title_case(words.toLowerCase()) : "";
		const d = new frappe.ui.Dialog({
			title: __("Create School Subject"),
			fields: [
				{ fieldtype: "Data", fieldname: "subject_name", label: __("Subject Name"), reqd: 1,
					default: title && !/olympiad/i.test(title) ? `${title} Olympiad` : title,
					description: __("Other subjects use the form 'Maths Olympiad (IMO)'.") },
				{ fieldtype: "Data", fieldname: "abbr", label: __("Abbreviation"), reqd: 1, default: action.key || "",
					description: __("The sheet columns are matched by this, for example ABACUS.") },
				{ fieldtype: "Check", fieldname: "add_to_schedule", label: __("Add to exam schedule {0}", [frm.doc.exam_detail]), default: 1 },
			],
			primary_action_label: __("Create and Check"),
			primary_action(values) {
				d.hide();
				ito_import.call(frm, "create_subject", values);
			},
		});
		d.show();
	},
};
