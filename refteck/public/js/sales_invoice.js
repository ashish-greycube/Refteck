// Mintsoft: Sales Invoice -> Mintsoft Order

frappe.ui.form.on("Sales Invoice", {
    refresh: function (frm) {
        add_mintsoft_buttons(frm);
        show_mintsoft_dispatch_intro(frm);
    },
});

function add_mintsoft_buttons(frm) {
    if (frm.is_new() || frm.doc.is_return) return;

    const order_id = frm.doc.custom_mintsoft_order_id;

    if (order_id) {
        frm.add_custom_button(
            __("Refresh Mintsoft Status"),
            () =>
                frappe.call({
                    method: "refteck.mintsoft.refresh_mintsoft_order_status",
                    args: { sales_invoice: frm.doc.name },
                    freeze: true,
                    freeze_message: __("Fetching order status from Mintsoft..."),
                    callback: (r) => {
                        if (!r.exc) {
                            frappe.show_alert({
                                message: r.message && r.message.changed
                                    ? __("Mintsoft status updated")
                                    : __("No change in Mintsoft"),
                                indicator: "green",
                            });
                            frm.reload_doc();
                        }
                    },
                }),
            __("Mintsoft")
        );

        frm.add_custom_button(
            __("Re-register Webhook"),
            () =>
                frappe.confirm(
                    __("Register the despatch webhook again for Mintsoft Order {0}? A new token will be generated.", [order_id]),
                    () =>
                        frappe.call({
                            method: "refteck.mintsoft.reregister_order_webhook",
                            args: { sales_invoice: frm.doc.name },
                            freeze: true,
                            callback: (r) => {
                                if (!r.exc) {
                                    frappe.show_alert({ message: __("Webhook registered"), indicator: "green" });
                                    frm.reload_doc();
                                }
                            },
                        })
                ),
            __("Mintsoft")
        );
        return;
    }

    // not sent yet: offer manual send (first send normally happens automatically on save)
    if (frm.doc.docstatus !== 0) return;
    const warehouse = frm.doc.set_warehouse || (frm.doc.items || []).map((d) => d.warehouse).find(Boolean);
    if (!warehouse) return;

    frappe.db.get_value("Warehouse", warehouse, "custom_mintsoft_warehouse_id").then((r) => {
        if (!(r.message && r.message.custom_mintsoft_warehouse_id)) return;
        frm.add_custom_button(
            __("Send to Mintsoft"),
            () =>
                frappe.confirm(__("Create this order in Mintsoft now?"), () =>
                    frappe.call({
                        method: "refteck.mintsoft.send_sales_invoice_to_mintsoft",
                        args: { sales_invoice: frm.doc.name },
                        freeze: true,
                        freeze_message: __("Creating order in Mintsoft..."),
                        callback: (res) => {
                            if (res.message) {
                                frappe.show_alert({
                                    message: __("Mintsoft Order {0} created", [res.message]),
                                    indicator: "green",
                                });
                            }
                            frm.reload_doc();
                        },
                        error: () => frm.reload_doc(),
                    })
                ),
            __("Mintsoft")
        );
    });
}

function show_mintsoft_dispatch_intro(frm) {
    if (frm.doc.docstatus !== 0) return;

    const status = frm.doc.custom_mintsoft_dispatch_status;
    if (!frm.doc.custom_mintsoft_order_id) {
        if (status === "Failed") {
            frm.set_intro(__("Sending the order to Mintsoft failed. See comments, then use Mintsoft > Send to Mintsoft."), "red");
        }
        return;
    }
    if (status === "Despatched" && !(frm.doc.custom_awb_bol_no && frm.doc.custom_dispatch_date)) {
        frm.set_intro(
            __("Goods are despatched by GFL. Enter AWB / BOL No and Dispatch Date in the Mintsoft Details tab, then submit."),
            "orange"
        );
    } else if (status === "Cancelled") {
        frm.set_intro(__("This order was cancelled in Mintsoft."), "red");
    }
}
