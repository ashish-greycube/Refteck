// Copyright (c) 2026, GreyCube Technologies and contributors
// For license information, please see license.txt

frappe.ui.form.on("Mintsoft Integration Setting RT", {
    fetch_goods_in_types(frm) {
        if (frm.is_dirty()) {
            frappe.msgprint(__("Please save the settings first."));
            return;
        }
        frappe.call({
            method: "refteck.mintsoft.fetch_goods_in_types",
            freeze: true,
            freeze_message: __("Fetching Goods In Types from Mintsoft..."),
            callback: (r) => {
                const res = r.message || {};
                const created = res.created || [];
                frappe.msgprint({
                    title: __("Goods In Types"),
                    indicator: "green",
                    message: created.length
                        ? __("{0} received from Mintsoft, {1} new created: {2}", [
                              res.total,
                              created.length,
                              created.join(", "),
                          ])
                        : __("{0} received from Mintsoft, all already exist.", [res.total]),
                });
            },
        });
    },
});
