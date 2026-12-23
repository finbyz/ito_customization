frappe.listview_settings["Result"] = {
    onload(listview) {
        listen_for_background_import();

        listview.page.add_inner_button(
            __("Upload Results"),
            () => {
                open_result_upload_dialog();
            }
        );
    },
};


const RESULT_METHOD = "ito_customization.ito_customization.doctype.result.result";

function open_result_upload_dialog() {
    let validated_file = null;
    let report = null;

    const dialog = new frappe.ui.Dialog({
        title: __("Result Import"),
        size: "large",
        fields: [
            {
                fieldtype: "HTML",
                fieldname: "instructions",
                options: `
                    <div class="mb-4">
                        <p>
                            ${__("Download the template, fill in the student result data, and upload it here.")}
                            ${__("Validate checks the file first and shows which students will be created, updated or skipped. Nothing is saved until you import.")}
                        </p>
                    </div>
                `,
            },
            {
                fieldname: "result_file",
                label: __("Result File"),
                fieldtype: "Attach",
                reqd: 1,
                description: __("Upload the completed CSV or Excel template."),
                onchange() {
                    reset_validation();
                },
            },
            {
                fieldtype: "HTML",
                fieldname: "validation",
            },
        ],

        primary_action_label: __("Validate"),

        primary_action(values) {
            if (!values.result_file) {
                frappe.msgprint(__("Please select a result file."));
                return;
            }

            if (validated_file === values.result_file) {
                import_results(values.result_file);
            } else {
                validate_file(values.result_file);
            }
        },
    });

    function reset_validation() {
        validated_file = null;
        report = null;
        dialog.fields_dict.validation.$wrapper.empty();
        dialog.set_primary_action(__("Validate"), dialog.primary_action);
        dialog.get_primary_btn().prop("disabled", false);
    }

    function validate_file(file_url) {
        frappe.call({
            method: `${RESULT_METHOD}.validate_results`,
            args: { file_url },
            freeze: true,
            freeze_message: __("Checking the file..."),
            callback(r) {
                if (!r.message) return;
                report = r.message;
                validated_file = file_url;
                dialog.fields_dict.validation.$wrapper.html(render_validation(report));
                dialog.fields_dict.validation.$wrapper
                    .find(".download-result-errors")
                    .on("click", () => download_errors(report));

                const ready = report.create + report.update;
                dialog.get_primary_btn().text(
                    ready ? __("Import {0} Students", [ready]) : __("Nothing to Import")
                );
                dialog.get_primary_btn().prop("disabled", !ready);
            },
        });
    }

    function import_results(file_url) {
        frappe.call({
            method: `${RESULT_METHOD}.upload_results`,
            args: { file_url },
            freeze: true,
            freeze_message: __("Importing results..."),
            callback(r) {
                if (!r.message) return;
                dialog.hide();

                if (r.message.queued) {
                    frappe.msgprint({
                        title: __("Import Started"),
                        indicator: "blue",
                        message: __(
                            "{0} students ({1} rows) are being imported in the background. Keep this page open to see the result, or check the Result list later.",
                            [r.message.students, r.message.rows]
                        ),
                    });
                    return;
                }

                show_import_result(r.message);
            },
        });
    }

    dialog.set_secondary_action_label(__("Download Template"));
    dialog.set_secondary_action(() => {
        download_result_template();
    });

    dialog.show();
}


function render_validation(report) {
    const esc = frappe.utils.escape_html;
    const errors = report.errors || [];
    const warnings = report.warnings || [];

    // Group failures by reason: "ROLL: Could not find School: X; ..." -> "Could not find School" (X, Y ...).
    const reasons = {};
    errors.forEach((error) => {
        const text = error.slice(error.indexOf(": ") + 2);
        text.split("; ").forEach((problem) => {
            const at = problem.indexOf(": ");
            const reason = at === -1 ? problem : problem.slice(0, at);
            const value = at === -1 ? "" : problem.slice(at + 2);
            reasons[reason] ||= { count: 0, values: {} };
            reasons[reason].count += 1;
            if (value) reasons[reason].values[value] = (reasons[reason].values[value] || 0) + 1;
        });
    });
    const reason_rows = Object.entries(reasons)
        .sort((a, b) => b[1].count - a[1].count)
        .map(([reason, info]) => {
            const values = Object.entries(info.values).sort((a, b) => b[1] - a[1]);
            const shown = values
                .slice(0, 15)
                .map(([value, count]) => `${esc(value)} (${count})`)
                .join(", ");
            const more = values.length > 15 ? ` ${__("and {0} more", [values.length - 15])}` : "";
            return `<tr><td>${esc(reason)}${shown ? `<div class="text-muted small">${shown}${more}</div>` : ""}</td><td class="text-right">${info.count}</td></tr>`;
        })
        .join("");

    let html = `
        <div class="mt-2">
            <table class="table table-bordered table-sm">
                <tr><td>${__("Rows in file")}</td><td class="text-right">${report.rows}</td></tr>
                <tr><td>${__("Results (roll number and year)")}</td><td class="text-right">${report.students}</td></tr>
                <tr class="text-success"><td><b>${__("Will be created")}</b></td><td class="text-right"><b>${report.create}</b></td></tr>
                <tr class="text-info"><td><b>${__("Will be updated (same roll number and year)")}</b></td><td class="text-right"><b>${report.update}</b></td></tr>
                <tr class="text-danger"><td><b>${__("Will not be imported")}</b></td><td class="text-right"><b>${errors.length}</b></td></tr>
                <tr><td>${__("Subjects marked as qualified for Round 2")}</td><td class="text-right">${report.qualified}</td></tr>
            </table>
    `;

    if (report.rows_without_roll_no) {
        html += `<p class="text-warning">${__("{0} rows have no roll number and will be skipped.", [report.rows_without_roll_no])}</p>`;
    }
    if (report.missing_columns?.length) {
        html += `<p class="text-warning">${__("Columns not found in the file: {0}", [esc(report.missing_columns.join(", "))])}</p>`;
    }
    if (report.ignored_columns?.length) {
        html += `<p class="text-muted small">${__("Columns ignored: {0}", [esc(report.ignored_columns.join(", "))])}</p>`;
    }

    if (errors.length) {
        html += `
            <div class="d-flex justify-content-between align-items-center mt-3">
                <b>${__("Why students will not be imported")}</b>
                <button class="btn btn-xs btn-default download-result-errors">${__("Download All Errors")}</button>
            </div>
            <table class="table table-bordered table-sm mt-2">
                <tr><th>${__("Reason")}</th><th class="text-right">${__("Students")}</th></tr>
                ${reason_rows}
            </table>
            <details>
                <summary>${__("Show students ({0})", [errors.length])}</summary>
                <div style="max-height: 200px; overflow-y: auto;">
                    <ul>${errors.slice(0, 200).map((e) => `<li>${esc(e)}</li>`).join("")}</ul>
                    ${errors.length > 200 ? `<p class="text-muted">${__("First 200 shown. Download for the full list.")}</p>` : ""}
                </div>
            </details>
        `;
    }

    if (warnings.length) {
        html += `
            <details class="mt-2">
                <summary class="text-warning">${__("Warnings ({0}), these students will still be imported", [warnings.length])}</summary>
                <div style="max-height: 200px; overflow-y: auto;">
                    <ul>${warnings.slice(0, 200).map((w) => `<li>${esc(w)}</li>`).join("")}</ul>
                </div>
            </details>
        `;
    }

    return html + "</div>";
}


function download_errors(report) {
    const rows = [["Roll No", "Reason"]];
    (report.errors || []).forEach((error) => {
        const at = error.indexOf(": ");
        rows.push([error.slice(0, at), error.slice(at + 2)]);
    });
    (report.warnings || []).forEach((warning) => {
        const at = warning.indexOf(": ");
        rows.push([warning.slice(0, at), "Warning: " + warning.slice(at + 2)]);
    });
    frappe.tools.downloadify(rows, null, "result_import_errors");
}


function listen_for_background_import() {
    if (frappe._result_import_listening) return;
    frappe._result_import_listening = true;

    frappe.realtime.on("result_import_progress", (data) => {
        frappe.show_progress(
            __("Importing Results"),
            data.progress,
            data.total,
            __("{0} of {1} students", [data.progress, data.total]),
            true
        );
    });

    frappe.realtime.on("result_import_done", (data) => {
        frappe.hide_progress();
        show_import_result(data);
    });
}


function download_result_template() {
    const url =
        "/api/method/ito_customization.ito_customization.doctype.result.result.download_result_template";

    window.open(url, "_blank");
}


function show_import_result(result) {
    let message = `
        <div>
            <p>
                <b>${__("Created")}:</b>
                ${result.created || 0}
            </p>

            <p>
                <b>${__("Updated")}:</b>
                ${result.updated || 0}
            </p>

            <p>
                <b>${__("Rows Processed")}:</b>
                ${result.rows_processed || 0}
            </p>

            <p>
                <b>${__("Errors")}:</b>
                ${result.error_count ?? (result.errors?.length || 0)}
            </p>
        </div>
    `;

    if (result.errors?.length) {
        message += `
            <hr>

            <b>${__("Errors")}</b>
            ${result.error_count > result.errors.length
                ? `<p class="text-muted">${__("Showing the first {0}. All errors are in the Error Log.", [result.errors.length])}</p>`
                : ""}

            <div style="max-height: 250px; overflow-y: auto;">
                <ul>
                    ${result.errors
                        .map(
                            (error) =>
                                `<li>${frappe.utils.escape_html(error)}</li>`
                        )
                        .join("")}
                </ul>
            </div>
        `;
    }

    frappe.msgprint({
        title: __("Import Result"),
        message,
        indicator: result.errors?.length
            ? "orange"
            : "green",
    });

    if (!result.errors?.length) {
        setTimeout(() => {
            window.location.reload();
        }, 1000);
    }
}