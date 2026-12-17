from __future__ import unicode_literals

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.desk.page.setup_wizard.setup_wizard import make_records


def after_migrate():
	create_custom_fields_after_migrate()

def create_custom_fields_after_migrate():
    custom_fields = {
        "Supplier": [
            {
				"fieldname":"is_approved_for_purchase_cf",
				"label":"Is Approved For Purchase?",
				"fieldtype":"Check",
				"insert_after": "country",
				"is_custom_field":1,
				"is_system_generated":0
            }			
        ],
        "Request for Quotation": [	
			{
				"fieldname":"set_warehouse_cf",
				"label":"Item Warehouse",
				"fieldtype":"Link",
                "options":"Warehouse",
				"insert_after": "items_section",
				"is_custom_field":1,
				"is_system_generated":0
			}			
		],
        "Supplier Quotation": [	
			{
				"fieldname":"set_warehouse_cf",
				"label":"Item Warehouse",
				"fieldtype":"Link",
                "options":"Warehouse",
				"insert_after": "items_section",
				"is_custom_field":1,
				"is_system_generated":0
			}			
		],
        "Quotation": [	
			{
				"fieldname":"common_brands_in_item_cf",
				"label":"Common Brands",
				"fieldtype":"Small Text",
				"insert_after": "customer_name",
				"is_custom_field":1,
				"is_system_generated":0
			},
            {
                "fieldname": "custom_gsheet_links_section_break",
                "fieldtype": "Section Break",
                "insert_after" : "custom_previous_quotation_details",
                "is_custom_field":1,
				"is_system_generated":0
			},
             {
                "fieldname": "custom_generated_spreadsheet_urls",
                "fieldtype": "Table",
                "insert_after" : "custom_gsheet_links_section_break",
                "label":"Generated Spreadsheet URLs",
                "is_custom_field":1,
				"is_system_generated":0,
                "options" : "Generated Spreadsheet URL RT",
                "allow_on_submit" : 1
			}			
		],
        "Sales Order": [
            {
                "fieldname": "custom_gsheet_links_section_break",
                "fieldtype": "Section Break",
                "insert_after" : "custom_material_margin_",
                "is_custom_field":1,
				"is_system_generated":0
			},
             {
                "fieldname": "custom_generated_spreadsheet_urls",
                "fieldtype": "Table",
                "insert_after" : "custom_gsheet_links_section_break",
                "label":"Generated Spreadsheet URLs",
                "is_custom_field":1,
				"is_system_generated":0,
                "options" : "Generated Spreadsheet URL RT",
                "allow_on_submit" : 1
			},
            # Mintsoft Integration Custom Fields
            {
                "fieldname": "custom_mintsoft_order_id",
                "fieldtype": "Data",
                "insert_after": "po_date",
                "label": "Mintsoft Order ID",
                "read_only": 1,
                "no_copy": 1,
                "allow_on_submit": 1,
                "is_custom_field": 1,
                "is_system_generated": 0
            },
            {
                "fieldname": "custom_all_asn_received",
                "fieldtype": "Check",
                "insert_after": "custom_mintsoft_order_id",
                "label": "All ASN Received",
                "read_only": 0,
                "no_copy": 1,
                "depends_on": "eval:doc.custom_mintsoft_order_id && doc.custom_mintsoft_order_id.trim() != ''",
                "allow_on_submit": 1,
                "is_custom_field": 1,
                "is_system_generated": 0
            }
		],
        # Mintsoft Integration Custom Fields
        "Purchase Order": [
            {
                "fieldname": "custom_mintsoft_tab_break",
                "fieldtype": "Tab Break",
                "insert_after": "place_of_supply",
                "label": "Mintsoft Details",
                "is_custom_field": 1,
                "is_system_generated": 0
            },
            {
                "fieldname": "custom_mintsoft_receipt_status",
                "fieldtype": "Select",
                "insert_after": "custom_mintsoft_tab_break",
                "label": "Mintsoft Receipt Status",
                "options": "\nNot Created\nASN Created\nPartially Received\nFully Received",
                "default": "Not Created",
                "read_only": 1,
                "no_copy": 1,
                "allow_on_submit": 1,
                "in_standard_filter": 1,
                "is_custom_field": 1,
                "is_system_generated": 0
            },
            {
                "fieldname": "custom_mintsoft_column_break",
                "fieldtype": "Column Break",
                "insert_after": "custom_mintsoft_receipt_status",
                "is_custom_field": 1,
                "is_system_generated": 0
            },
            {
                "fieldname": "custom_total_asn_qty",
                "fieldtype": "Float",
                "insert_after": "custom_mintsoft_column_break",
                "label": "Total ASN Qty",
                "read_only": 1,
                "no_copy": 1,
                "allow_on_submit": 1,
                "is_custom_field": 1,
                "is_system_generated": 0
            },
            {
                "fieldname": "custom_total_received_qty",
                "fieldtype": "Float",
                "insert_after": "custom_total_asn_qty",
                "label": "Total Received Qty",
                "read_only": 1,
                "no_copy": 1,
                "allow_on_submit": 1,
                "is_custom_field": 1,
                "is_system_generated": 0
            },
            {
                "fieldname": "custom_asn_details_section",
                "fieldtype": "Section Break",
                "insert_after": "custom_total_received_qty",
                "is_custom_field": 1,
                "is_system_generated": 0
            },
            {
                "fieldname": "custom_asn_details",
                "fieldtype": "Table",
                "insert_after": "custom_asn_details_section",
                "label": "ASN Details",
                "options": "ASN Details RT",
                "no_copy": 1,
                "allow_on_submit": 1,
                "is_custom_field": 1,
                "is_system_generated": 0
            },
            {
                "fieldname": "custom_asn_item_details",
                "fieldtype": "Table",
                "insert_after": "custom_asn_details",
                "label": "ASN Item Details (Item-wise Comparison)",
                "options": "ASN Item Details RT",
                "read_only": 1,
                "no_copy": 1,
                "allow_on_submit": 1,
                "is_custom_field": 1,
                "is_system_generated": 0
            }
        ],
        "Warehouse": [
            {
                "fieldname": "custom_mintsoft_warehouse_id",
                "fieldtype": "Int",
                "insert_after": "company",
                "label": "Mintsoft Warehouse ID",
                "description": "Set only for warehouses managed in Mintsoft (GFL)",
                "is_custom_field": 1,
                "is_system_generated": 0
            }
        ],
        "Item": [
            {
                "fieldname": "custom_mintsoft_product_id",
                "fieldtype": "Data",
                "insert_after": "item_group",
                "label": "Mintsoft Product ID",
                "no_copy": 1,
                "search_index": 1,
                "is_custom_field": 1,
                "is_system_generated": 0
            }
        ],
        "Purchase Receipt": [
            {
                "fieldname": "custom_mintsoft_asn_id",
                "fieldtype": "Data",
                "insert_after": "supplier_delivery_note",
                "label": "Mintsoft ASN ID",
                "read_only": 1,
                "no_copy": 1,
                "is_custom_field": 1,
                "is_system_generated": 0
            }
        ],
        "Sales Invoice": [
            {
                "fieldname": "custom_mintsoft_tab_break",
                "fieldtype": "Tab Break",
                "insert_after": "terms",
                "label": "Mintsoft Details",
                "is_custom_field": 1,
                "is_system_generated": 0
            },
            {
                "fieldname": "custom_mintsoft_order_id",
                "fieldtype": "Data",
                "insert_after": "custom_mintsoft_tab_break",
                "label": "Mintsoft Order ID",
                "read_only": 1,
                "no_copy": 1,
                "allow_on_submit": 1,
                "is_custom_field": 1,
                "is_system_generated": 0
            },
            {
                "fieldname": "custom_mintsoft_order_status",
                "fieldtype": "Data",
                "insert_after": "custom_mintsoft_order_id",
                "label": "Mintsoft Order Status",
                "read_only": 1,
                "no_copy": 1,
                "allow_on_submit": 1,
                "is_custom_field": 1,
                "is_system_generated": 0
            },
            {
                "fieldname": "custom_mintsoft_dispatch_status",
                "fieldtype": "Select",
                "insert_after": "custom_mintsoft_order_status",
                "label": "Mintsoft Dispatch Status",
                "options": "\nNot Sent\nSent to Mintsoft\nDespatched\nCancelled\nFailed",
                "read_only": 1,
                "no_copy": 1,
                "allow_on_submit": 1,
                "in_standard_filter": 1,
                "is_custom_field": 1,
                "is_system_generated": 0
            },
            {
                "fieldname": "custom_mintsoft_column_break",
                "fieldtype": "Column Break",
                "insert_after": "custom_mintsoft_dispatch_status",
                "is_custom_field": 1,
                "is_system_generated": 0
            },
            {
                "fieldname": "custom_mintsoft_despatched_on",
                "fieldtype": "Datetime",
                "insert_after": "custom_mintsoft_column_break",
                "label": "Mintsoft Despatched On",
                "read_only": 1,
                "no_copy": 1,
                "allow_on_submit": 1,
                "is_custom_field": 1,
                "is_system_generated": 0
            },
            {
                "fieldname": "custom_mintsoft_tracking_no",
                "fieldtype": "Data",
                "insert_after": "custom_mintsoft_despatched_on",
                "label": "Mintsoft Tracking No",
                "read_only": 1,
                "no_copy": 1,
                "allow_on_submit": 1,
                "is_custom_field": 1,
                "is_system_generated": 0
            },
            {
                "fieldname": "custom_mintsoft_tracking_url",
                "fieldtype": "Data",
                "options": "URL",
                "insert_after": "custom_mintsoft_tracking_no",
                "label": "Mintsoft Tracking URL",
                "read_only": 1,
                "no_copy": 1,
                "allow_on_submit": 1,
                "is_custom_field": 1,
                "is_system_generated": 0
            },
            {
                "fieldname": "custom_mintsoft_webhook_token_hash",
                "fieldtype": "Data",
                "insert_after": "custom_mintsoft_tracking_url",
                "label": "Mintsoft Webhook Token Hash",
                "hidden": 1,
                "read_only": 1,
                "no_copy": 1,
                "allow_on_submit": 1,
                "is_custom_field": 1,
                "is_system_generated": 0
            },
            {
                "fieldname": "custom_awb_bol_section",
                "fieldtype": "Section Break",
                "insert_after": "custom_mintsoft_webhook_token_hash",
                "label": "Dispatch Details",
                "is_custom_field": 1,
                "is_system_generated": 0
            },
            {
                "fieldname": "custom_awb_bol_no",
                "fieldtype": "Data",
                "insert_after": "custom_awb_bol_section",
                "label": "AWB / BOL No",
                "no_copy": 1,
                "is_custom_field": 1,
                "is_system_generated": 0
            },
            {
                "fieldname": "custom_awb_bol_column_break",
                "fieldtype": "Column Break",
                "insert_after": "custom_awb_bol_no",
                "is_custom_field": 1,
                "is_system_generated": 0
            },
            {
                "fieldname": "custom_dispatch_date",
                "fieldtype": "Date",
                "insert_after": "custom_awb_bol_column_break",
                "label": "Dispatch Date",
                "no_copy": 1,
                "is_custom_field": 1,
                "is_system_generated": 0
            }
        ]
    }

    for dt, fields in custom_fields.items():
        print("*******\n %s: " % dt, [d.get("fieldname") for d in fields])
    create_custom_fields(custom_fields)