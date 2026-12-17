frappe.ui.form.on("Purchase Order", {
    onload_post_render: function (frm) {
        frm.set_query("supplier", function () {
            return {
                filters: {
                    is_approved_for_purchase_cf: 1,
                },
            };
        });
    },
    refresh: function (frm) {
        frm.set_query("supplier", function () {
            return {
                filters: {
                    is_approved_for_purchase_cf: 1,
                },
            };
        });
        add_create_asn_button(frm);
    },
})

// ---------------------------------------------------------------------------
// Mintsoft: Create PR button on ASN Details row
// ---------------------------------------------------------------------------

frappe.ui.form.on("ASN Details RT", {
    reregister_webhook: function (frm, cdt, cdn) {
        const row = locals[cdt][cdn];

        if (frm.doc.docstatus !== 1) {
            frappe.msgprint(__("Purchase Order must be submitted."));
            return;
        }
        if (!row.mintsoft_asn_id) {
            frappe.msgprint(__("This ASN has not been created in Mintsoft."));
            return;
        }

        frappe.confirm(
            __(
                "Register the booking webhook again for Mintsoft ASN {0}? A new security token will be generated and the old one will stop working.",
                [row.mintsoft_asn_id]
            ),
            () => {
                frappe.call({
                    method: "refteck.mintsoft.reregister_asn_webhook",
                    args: { purchase_order: frm.doc.name, asn_row: row.name },
                    freeze: true,
                    freeze_message: __("Registering webhook in Mintsoft..."),
                    callback: (r) => {
                        if (!r.exc) {
                            frappe.show_alert({
                                message: __("Webhook registered for Mintsoft ASN {0}", [row.mintsoft_asn_id]),
                                indicator: "green",
                            });
                            frm.reload_doc();
                        }
                    },
                });
            }
        );
    },

    create_pr: function (frm, cdt, cdn) {
        const row = locals[cdt][cdn];

        if (frm.doc.docstatus !== 1) {
            frappe.msgprint(__("Purchase Order must be submitted to create a Purchase Receipt."));
            return;
        }
        if (!row.mintsoft_asn_id) {
            frappe.msgprint(__("This ASN has not been created in Mintsoft."));
            return;
        }

        // PR already created for this ASN -> just open it
        if (row.purchase_receipt_ref) {
            frappe.db.exists("Purchase Receipt", row.purchase_receipt_ref).then((exists) => {
                if (exists) {
                    frappe.set_route("Form", "Purchase Receipt", row.purchase_receipt_ref);
                } else {
                    confirm_and_create_pr(frm, row);
                }
            });
            return;
        }

        if (!flt(row.received_qty)) {
            frappe.msgprint(
                __("Nothing has been received in Mintsoft for ASN {0} yet.", [row.mintsoft_asn_id])
            );
            return;
        }

        confirm_and_create_pr(frm, row);
    },
});

function confirm_and_create_pr(frm, row) {
    let message = __("Create Draft Purchase Receipt for Mintsoft ASN {0}?", [row.mintsoft_asn_id]);
    message += `<br><br>${__("ASN Qty")}: <b>${format_number(row.asn_qty)}</b>`;
    message += `<br>${__("Received Qty")}: <b>${format_number(row.received_qty)}</b>`;

    if (row.receipt_status && row.receipt_status !== "Fully Received") {
        message += `<br><br><span class="text-warning">${__(
            "Receipt Status is {0}. The Purchase Receipt will use the received qty; please review before submitting.",
            [__(row.receipt_status)]
        )}</span>`;
    }

    frappe.confirm(message, () => {
        frappe.call({
            method: "refteck.mintsoft.create_pr_from_asn",
            args: {
                purchase_order: frm.doc.name,
                asn_row: row.name,
            },
            freeze: true,
            freeze_message: __("Creating Purchase Receipt..."),
            callback: (r) => {
                if (r.message) {
                    frappe.show_alert({
                        message: __("Draft Purchase Receipt {0} created", [r.message]),
                        indicator: "green",
                    });
                    frm.reload_doc();
                    frappe.set_route("Form", "Purchase Receipt", r.message);
                }
            },
        });
    });
}

// ---------------------------------------------------------------------------
// Mintsoft: Create ASN
// ---------------------------------------------------------------------------

function add_create_asn_button(frm) {
    if (frm.doc.docstatus !== 1) return;
    if (["Closed", "Completed", "On Hold"].includes(frm.doc.status)) return;
    if (flt(frm.doc.custom_total_asn_qty) >= flt(frm.doc.total_qty)) return;

    frm.add_custom_button(__("Create ASN"), () => show_create_asn_dialog(frm), __("Mintsoft"));
}

function show_create_asn_dialog(frm) {
    frappe.call({
        method: "refteck.mintsoft.get_asn_dialog_data",
        args: { purchase_order: frm.doc.name },
        freeze: true,
        callback: (r) => {
            const data = r.message || {};
            if (!(data.items || []).length) {
                frappe.msgprint(__("All items of this Purchase Order are already sent to Mintsoft in ASNs."));
                return;
            }
            make_create_asn_dialog(frm, data);
        },
    });
}

function make_create_asn_dialog(frm, data) {
    const dialog = new frappe.ui.Dialog({
        title: __("Create ASN in Mintsoft"),
        size: "extra-large",
        fields: [
            {
                fieldname: "client_po_no",
                fieldtype: "Data",
                label: __("Client PO No (Mintsoft PO Reference)"),
                read_only: 1,
                default: data.client_po_no,
            },
            {
                fieldname: "warehouse",
                fieldtype: "Link",
                label: __("Mintsoft Warehouse"),
                options: "Warehouse",
                reqd: 1,
                default: data.warehouse,
                get_query: () => ({
                    filters: {
                        company: frm.doc.company,
                        is_group: 0,
                        custom_mintsoft_warehouse_id: [">", 0],
                    },
                }),
            },
            {
                fieldname: "goods_in_type",
                fieldtype: "Link",
                label: __("Goods In Type"),
                options: "Mintsoft Goods In Types RT",
                reqd: 1,
                default: data.goods_in_type,
            },
            { fieldtype: "Column Break" },
            {
                fieldname: "expected_delivery_date",
                fieldtype: "Date",
                label: __("Expected Delivery Date"),
                reqd: 1,
            },
            {
                fieldname: "tracking_no",
                fieldtype: "Data",
                label: __("Tracking No"),
            },
            { fieldtype: "Section Break", label: __("Items") },
            {
                fieldname: "items",
                fieldtype: "Table",
                label: __("Items"),
                cannot_add_rows: true,
                in_place_edit: true,
                data: data.items,
                get_data: () => data.items,
                fields: [
                    { fieldname: "po_item", fieldtype: "Data", hidden: 1 },
                    {
                        fieldname: "item_code",
                        fieldtype: "Link",
                        options: "Item",
                        label: __("Item Code"),
                        read_only: 1,
                        in_list_view: 1,
                        columns: 2,
                    },
                    {
                        fieldname: "item_name",
                        fieldtype: "Data",
                        label: __("Item Name"),
                        read_only: 1,
                        in_list_view: 1,
                        columns: 3,
                    },
                    {
                        fieldname: "uom",
                        fieldtype: "Link",
                        options: "UOM",
                        label: __("UOM"),
                        read_only: 1,
                        in_list_view: 1,
                        columns: 1,
                    },
                    {
                        fieldname: "po_qty",
                        fieldtype: "Float",
                        label: __("PO Qty"),
                        read_only: 1,
                        in_list_view: 1,
                        columns: 1,
                    },
                    {
                        fieldname: "pending_qty",
                        fieldtype: "Float",
                        label: __("Pending Qty"),
                        read_only: 1,
                        in_list_view: 1,
                        columns: 1,
                    },
                    {
                        fieldname: "qty",
                        fieldtype: "Float",
                        label: __("ASN Qty"),
                        in_list_view: 1,
                        columns: 2,
                    },
                ],
            },
            {
                fieldname: "total_asn_qty_html",
                fieldtype: "HTML",
            },
        ],
        primary_action_label: __("Create ASN"),
        primary_action: (values) => {
            const items = (values.items || [])
                .filter((d) => flt(d.qty) > 0)
                .map((d) => ({ po_item: d.po_item, qty: flt(d.qty) }));

            if (!items.length) {
                frappe.msgprint(__("Please enter ASN Qty for at least one item."));
                return;
            }

            const over = (values.items || []).filter((d) => flt(d.qty) > flt(d.pending_qty));
            if (over.length) {
                frappe.msgprint(
                    __("ASN Qty cannot be more than Pending Qty for: {0}", [
                        over.map((d) => d.item_code).join(", "),
                    ])
                );
                return;
            }

            const total = items.reduce((sum, d) => sum + d.qty, 0);
            frappe.confirm(
                __("Create ASN in Mintsoft for total Qty {0} with PO Reference {1}?", [
                    total,
                    values.client_po_no || "-",
                ]),
                () => {
                    frappe.call({
                        method: "refteck.mintsoft.create_asn",
                        args: {
                            purchase_order: frm.doc.name,
                            expected_delivery_date: values.expected_delivery_date,
                            warehouse: values.warehouse,
                            goods_in_type: values.goods_in_type,
                            tracking_no: values.tracking_no,
                            items: items,
                        },
                        freeze: true,
                        freeze_message: __("Creating ASN in Mintsoft..."),
                        callback: (r) => {
                            if (r.message) {
                                dialog.hide();
                                frappe.show_alert({
                                    message: __("Mintsoft ASN {0} created", [r.message]),
                                    indicator: "green",
                                });
                                frm.reload_doc();
                            }
                        },
                    });
                }
            );
        },
    });

    const update_total = () => {
        const rows = dialog.fields_dict.items.grid.get_data() || [];
        const total = rows.reduce((sum, d) => sum + flt(d.qty), 0);
        dialog.fields_dict.total_asn_qty_html.$wrapper.html(
            `<div class="text-right text-muted">${__("Total ASN Qty")}: <b>${format_number(total)}</b></div>`
        );
    };

    // refresh total whenever an ASN Qty is edited
    dialog.fields_dict.items.grid.wrapper.on("change", "input", () => setTimeout(update_total, 100));
    update_total();

    if (!data.client_po_no) {
        dialog.set_df_property(
            "client_po_no",
            "description",
            `<span class="text-danger">${__("Client PO No is missing. ASN cannot be created.")}</span>`
        );
    }

    dialog.show();
}
