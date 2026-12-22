import functools
import hashlib
import hmac
import json
import secrets
import time
from urllib.parse import urlencode

import frappe
import requests
from frappe import _
from frappe.integrations.utils import create_request_log
from frappe.utils import flt, get_url, getdate, now_datetime

SETTINGS_DOCTYPE = "Mintsoft Integration Setting RT"
SERVICE_NAME = "Mintsoft"
REQUEST_TIMEOUT = 60
ERROR_TITLE_PREFIX = "Mintsoft: "


# ---------------------------------------------------------------------------
# Error Log helpers: every error is written to Error Log with a "Mintsoft: " title
# ---------------------------------------------------------------------------


def log_mintsoft_error(title, reference_doctype=None, reference_name=None, message=None):
	"""Write an Error Log titled "Mintsoft: <title>". Never raises.

	The caller commits (or the request/job does); for errors that will roll the request back,
	use log_and_commit_error so the Error Log is not rolled back with it.
	"""
	try:
		clean_title = (ERROR_TITLE_PREFIX + str(title or "Error")).replace("\n", " ").replace("\r", " ")
		return frappe.log_error(
			title=clean_title[:140],
			message=message or frappe.get_traceback(with_context=True) or clean_title,
			reference_doctype=reference_doctype,
			reference_name=reference_name,
		)
	except Exception:
		# logging must never break the integration
		pass


def log_and_commit_error(title, reference_doctype=None, reference_name=None, message=None):
	"""Roll back the failed work, write the Error Log and commit it, so the log survives
	the rollback that follows the exception."""
	traceback_text = message or frappe.get_traceback(with_context=True)
	frappe.db.rollback()
	log_mintsoft_error(title, reference_doctype, reference_name, message=traceback_text)
	frappe.db.commit()


def mark_logged(exc):
	"""Flag an exception as already written to Error Log (avoids duplicate logs up the stack)."""
	try:
		exc.mintsoft_logged = True
	except Exception:
		pass
	return exc


def is_logged(exc):
	return bool(getattr(exc, "mintsoft_logged", False))


MINTSOFT_ERROR_MARKERS = ("refteck.mintsoft", "refteck/mintsoft.py")


def prefix_mintsoft_error_log(doc, method=None):
	"""Error Log before_insert (hooks.py): add the "Mintsoft: " title prefix to every Error Log
	that comes from Mintsoft code or a Mintsoft URL, including errors Frappe logs itself before
	our code runs (e.g. a webhook called with a wrong method name, permission errors).
	Deferred Error Logs pass through here too, so the request path is read from metadata."""
	try:
		title = str(doc.method or "")
		if title.startswith(ERROR_TITLE_PREFIX):
			return
		metadata = doc.metadata if isinstance(doc.metadata, str) else frappe.as_json(doc.metadata or {})
		sources = (title, metadata or "", str(doc.error or ""))
		if any(marker in text for text in sources for marker in MINTSOFT_ERROR_MARKERS):
			# Error Log.validate keeps the full title in the error text when it is over 140 chars
			doc.method = ERROR_TITLE_PREFIX + (title or "Error")
	except Exception:
		pass  # never block writing the Error Log


def get_reference_from_kwargs(kwargs):
	for key, doctype in (
		("purchase_order", "Purchase Order"),
		("sales_invoice", "Sales Invoice"),
	):
		if kwargs.get(key):
			return doctype, kwargs.get(key)
	return None, None


def mintsoft_error_log(operation):
	"""Decorator for whitelisted methods, background jobs and scheduler jobs: any error is
	written to Error Log ("Mintsoft: <operation>: <error>") and then raised again unchanged."""

	def decorator(fn):
		@functools.wraps(fn)
		def wrapper(*args, **kwargs):
			try:
				return fn(*args, **kwargs)
			except Exception as e:
				if not is_logged(e):
					reference_doctype, reference_name = get_reference_from_kwargs(kwargs)
					log_and_commit_error(
						"{0}: {1}".format(operation, frappe.utils.strip_html(str(e)) or type(e).__name__),
						reference_doctype,
						reference_name,
					)
					mark_logged(e)
				raise

		return wrapper

	return decorator


# ---------------------------------------------------------------------------
# Settings & API client
# ---------------------------------------------------------------------------


def get_settings():
	settings = frappe.get_cached_doc(SETTINGS_DOCTYPE)
	if not settings.enabled:
		frappe.throw(_("Mintsoft integration is disabled in {0}").format(SETTINGS_DOCTYPE))
	if not settings.base_url or not settings.get_password("api_key", raise_exception=False):
		frappe.throw(_("Please set Base URL and API Key in {0}").format(SETTINGS_DOCTYPE))
	return settings


def make_request(method, endpoint, data=None, operation=None, reference_doctype=None, reference_name=None):
	"""Call the Mintsoft API. Every call - success or failure, including timeouts and
	connection errors - is recorded in Integration Request (service "Mintsoft").

	Raises frappe.ValidationError on any failure (after logging it).
	"""
	settings = get_settings()
	url = "{0}/{1}".format(settings.base_url.rstrip("/"), endpoint.lstrip("/"))
	headers = {
		"ms-apikey": settings.get_password("api_key"),
		"Content-Type": "application/json",
		"Accept": "application/json",
	}
	description = operation or "{0} {1}".format(method, endpoint)

	response = response_data = None
	error = None
	started = time.monotonic()
	try:
		response = requests.request(method, url, json=data, headers=headers, timeout=REQUEST_TIMEOUT)
		try:
			response_data = response.json()
		except ValueError:
			response_data = response.text

		response.raise_for_status()
		if isinstance(response_data, dict) and response_data.get("Success") is False:
			raise Exception(response_data.get("Message") or "Mintsoft returned Success = false")
	except Exception as e:
		error = e

	if error:
		status_code = getattr(response, "status_code", None)
		log_mintsoft_error(
			"API Error - {0}: {1}".format(description, str(error)),
			reference_doctype,
			reference_name,
			message="Operation: {0}\nRequest: {1} {2}\nHTTP Status: {3}\n\nRequest Data:\n{4}\n\nResponse:\n{5}\n\n{6}".format(
				description,
				method,
				url,
				status_code,
				frappe.as_json(mask_secrets(data)) if data else "-",
				frappe.as_json(response_data) if isinstance(response_data, (dict, list)) else (response_data or "-"),
				frappe.get_traceback(with_context=True),
			),
		)

	log_outgoing_request(
		method=method,
		url=url,
		description=description,
		data=data,
		response=response,
		response_data=response_data,
		duration_ms=int((time.monotonic() - started) * 1000),
		error=error,
		reference_doctype=reference_doctype,
		reference_name=reference_name,
	)

	if error:
		# keep the Error Log + Integration Request even though the caller's request rolls back
		frappe.db.commit()
		notify_mintsoft_team(
			subject=_("Mintsoft API failed: {0}").format(description),
			message="{0}<br><br>{1}".format(
				str(error), frappe.as_json(response_data) if response_data else ""
			),
			reference_doctype=reference_doctype,
			reference_name=reference_name,
			is_failure=True,
		)
		try:
			frappe.throw(
				_("Mintsoft API error ({0}): {1}").format(description, str(error)), title=_("Mintsoft Error")
			)
		except frappe.ValidationError as exc:
			raise mark_logged(exc)

	return response_data


def log_outgoing_request(
	method, url, description, data, response, response_data, duration_ms, error, reference_doctype, reference_name
):
	"""Write one Integration Request for an ERPNext -> Mintsoft call. Never raises."""
	try:
		status_code = getattr(response, "status_code", None)
		create_request_log(
			data=mask_secrets(data) or {},
			service_name=SERVICE_NAME,
			status="Failed" if error else "Completed",
			request_description=description,
			request_id=None if error else get_id_from_response(response_data),
			url=url,
			# api key is never stored
			request_headers={"method": method, "Content-Type": "application/json", "ms-apikey": "*****"},
			# create_request_log converts data/output/error/request_headers to JSON but not
			# response_headers, so serialise it here (a dict breaks the insert)
			response_headers=frappe.as_json(
				{
					"status_code": status_code,
					"duration_ms": duration_ms,
					**(dict(response.headers) if response is not None else {}),
				}
			),
			output=response_data,
			error="HTTP {0}: {1}\n\n{2}".format(status_code, str(error), frappe.get_traceback())
			if error
			else None,
			reference_doctype=reference_doctype,
			reference_docname=reference_name,
		)
	except Exception:
		log_mintsoft_error("Could not write Integration Request ({0})".format(description), reference_doctype, reference_name)


SECRET_KEYS = ("extracode4", "password", "apikey", "ms-apikey", "authorization", "token")


def mask_secrets(data):
	"""Copy of data with secret values (webhook token in ExtraCode4, passwords, keys) masked."""
	if isinstance(data, dict):
		return {k: ("*****" if str(k).lower() in SECRET_KEYS and v else mask_secrets(v)) for k, v in data.items()}
	if isinstance(data, list):
		return [mask_secrets(d) for d in data]
	return data


def get_id_from_response(response_data, keys=("ID", "Id", "ASNId", "id")):
	"""Mintsoft create calls return an object (or a list with one object) holding the new ID."""
	if isinstance(response_data, list) and response_data:
		response_data = response_data[0]
	if isinstance(response_data, dict):
		for key in keys:
			if response_data.get(key):
				return str(response_data.get(key))
	elif isinstance(response_data, (int, str)) and str(response_data).isdigit():
		return str(response_data)
	return None


# ---------------------------------------------------------------------------
# Goods In Types (master data)
# ---------------------------------------------------------------------------

GOODS_IN_TYPE_DOCTYPE = "Mintsoft Goods In Types RT"


@frappe.whitelist()
@mintsoft_error_log("Fetch Goods In Types")
def fetch_goods_in_types():
	"""Settings button: GET /api/ASN/GoodsInTypes and create the records that do not exist yet."""
	frappe.only_for("System Manager")

	response = make_request(
		"GET",
		"/ASN/GoodsInTypes",
		operation="Fetch Goods In Types",
		reference_doctype=SETTINGS_DOCTYPE,
		reference_name=SETTINGS_DOCTYPE,
	)

	names = []
	for d in response if isinstance(response, list) else []:
		# Mintsoft may return plain strings or objects
		name = d if isinstance(d, str) else (d.get("Name") or d.get("GoodsInType") or d.get("Description"))
		if name and str(name).strip():
			names.append(str(name).strip())

	existing = {n.lower() for n in frappe.get_all(GOODS_IN_TYPE_DOCTYPE, pluck="name")}
	created = []
	for name in dict.fromkeys(names):
		if name.lower() in existing:
			continue
		frappe.get_doc({"doctype": GOODS_IN_TYPE_DOCTYPE, "goods_in_types": name}).insert(ignore_permissions=True)
		existing.add(name.lower())
		created.append(name)

	return {"total": len(names), "created": created}


# ---------------------------------------------------------------------------
# Products (Item <-> Mintsoft Product, matched by SKU = Item Code)
# ---------------------------------------------------------------------------


def ensure_mintsoft_products(item_codes, reference_doctype=None, reference_name=None):
	"""Return {item_code: Mintsoft Product ID} for the given items.

	For an Item without custom_mintsoft_product_id: search Mintsoft by SKU; if not found,
	create the product in Mintsoft. The ID is saved on the Item master either way.
	"""
	product_ids = {}
	for item_code in dict.fromkeys(item_codes):  # unique, keeps order
		product_id = frappe.db.get_value("Item", item_code, "custom_mintsoft_product_id")
		if product_id:
			product_ids[item_code] = product_id
			continue

		product_id = find_mintsoft_product(item_code, reference_doctype, reference_name)
		action = _("found in Mintsoft")
		if not product_id:
			product_id = create_mintsoft_product(item_code, reference_doctype, reference_name)
			action = _("created in Mintsoft")

		frappe.db.set_value("Item", item_code, "custom_mintsoft_product_id", product_id, update_modified=False)
		frappe.get_doc("Item", item_code).add_comment(
			"Comment",
			_("Mintsoft Product ID {0} {1} (SKU {2}){3}").format(
				frappe.bold(product_id),
				action,
				item_code,
				" - {0}".format(frappe.get_desk_link(reference_doctype, reference_name))
				if reference_doctype and reference_name
				else "",
			),
		)
		product_ids[item_code] = product_id

	return product_ids


def find_mintsoft_product(sku, reference_doctype=None, reference_name=None):
	"""GET /api/Product/Search?Search=<sku> returns a list of products (partial matches too),
	so only an exact SKU match is accepted."""
	products = make_request(
		"GET",
		"/Product/Search?{0}".format(urlencode({"Search": sku})),
		operation="Search Product",
		reference_doctype=reference_doctype,
		reference_name=reference_name,
	)
	for product in products if isinstance(products, list) else []:
		if str(product.get("SKU") or "").strip().lower() != sku.strip().lower():
			continue
		if product.get("ID"):
			return str(product.get("ID"))
	return None


def create_mintsoft_product(item_code, reference_doctype=None, reference_name=None):
	"""PUT /api/Product -> NewProductResult (ProductId)."""
	item = frappe.db.get_value(
		"Item", item_code, ["item_name", "description", "weight_per_unit"], as_dict=True
	)
	payload = {
		"SKU": item_code,
		"Name": (item.item_name or item_code)[:250],
		"Description": frappe.utils.strip_html(item.description or "")[:1000],
		"CustomsDescription": (item.item_name or item_code)[:250],
		"Weight": flt(item.weight_per_unit),
	}

	response = make_request(
		"PUT",
		"/Product",
		data=payload,
		operation="Create Product",
		reference_doctype=reference_doctype,
		reference_name=reference_name,
	)
	product_id = get_id_from_response(response, keys=("ProductId", "ID", "Id"))
	if not product_id:
		frappe.throw(
			_("Product {0} was sent to Mintsoft but no Product ID was returned. Check Integration Request log.").format(
				item_code
			)
		)
	return product_id


# ---------------------------------------------------------------------------
# Create ASN
# ---------------------------------------------------------------------------


@frappe.whitelist()
@mintsoft_error_log("Get ASN Dialog Data")
def get_asn_dialog_data(purchase_order):
	"""Data to prefill the 'Create ASN' dialog on Purchase Order."""
	po = frappe.get_doc("Purchase Order", purchase_order)
	po.check_permission("read")

	items = []
	sent_qty_map = get_sent_qty_map(po)
	for row in po.items:
		pending_qty = flt(row.qty) - flt(sent_qty_map.get(row.name))
		if pending_qty <= 0:
			continue
		items.append(
			{
				"po_item": row.name,
				"item_code": row.item_code,
				"item_name": row.item_name,
				"uom": row.uom,
				"po_qty": row.qty,
				"pending_qty": pending_qty,
				"qty": pending_qty,
			}
		)

	goods_in_types = frappe.get_all(GOODS_IN_TYPE_DOCTYPE, pluck="name", limit=2)
	return {
		"client_po_no": get_client_po_no(po),
		"warehouse": po.set_warehouse or (po.items[0].warehouse if po.items else None),
		# preselect when there is only one Goods In Type
		"goods_in_type": goods_in_types[0] if len(goods_in_types) == 1 else None,
		"items": items,
	}


@frappe.whitelist()
@mintsoft_error_log("Create ASN")
def create_asn(purchase_order, expected_delivery_date, warehouse, goods_in_type, items, tracking_no=None):
	"""Create an ASN in Mintsoft against a submitted Purchase Order and add it to the
	PO's ASN Details table.

	items: list (or JSON string) of {"po_item": <PO Item name>, "qty": <qty in PO UOM>}
	"""
	if isinstance(items, str):
		items = json.loads(items)

	get_settings()  # fails early if the integration is disabled
	po = frappe.get_doc("Purchase Order", purchase_order)
	po.check_permission("write")

	if po.docstatus != 1:
		frappe.throw(_("ASN can only be created against a submitted Purchase Order"))
	if po.status in ("Closed", "Completed", "On Hold"):
		frappe.throw(_("Cannot create ASN for a Purchase Order with status {0}").format(po.status))
	if getdate(expected_delivery_date) < getdate():
		frappe.throw(_("Expected Delivery Date cannot be in the past"))
	if not goods_in_type or not frappe.db.exists(GOODS_IN_TYPE_DOCTYPE, goods_in_type):
		frappe.throw(
			_("Please select a valid Goods In Type. Use 'Fetch Goods In Types' in {0} to load them.").format(
				SETTINGS_DOCTYPE
			)
		)

	mintsoft_warehouse_id = frappe.db.get_value("Warehouse", warehouse, "custom_mintsoft_warehouse_id")
	if not mintsoft_warehouse_id:
		frappe.throw(_("Mintsoft Warehouse ID is not set for Warehouse {0}").format(warehouse))

	client_po_no = get_client_po_no(po)
	if not client_po_no:
		frappe.throw(
			_("Client PO No is not available for {0}. It is required as PO Reference in Mintsoft.").format(
				po.name
			)
		)

	asn_items = validate_and_build_asn_items(po, items)
	product_ids = ensure_mintsoft_products(
		[d["item_code"] for d in asn_items], reference_doctype="Purchase Order", reference_name=po.name
	)
	# saved in asn_items_json: the webhook matches received items by Product ID, because the
	# SKU in Mintsoft can differ from the ERPNext Item Code (items mapped by Product ID)
	for d in asn_items:
		d["product_id"] = str(product_ids.get(d["item_code"]) or "")
	total_qty = sum(flt(d["qty"]) for d in asn_items)
	total_mintsoft_qty = sum(d["mintsoft_qty"] for d in asn_items)

	payload = {
		"WarehouseId": int(mintsoft_warehouse_id),
		"POReference": client_po_no,
		"Supplier": po.supplier_name or po.supplier,
		"EstimatedDelivery": "{0}T00:00:00".format(getdate(expected_delivery_date).isoformat()),
		"Comments": "ERPNext PO: {0}{1}".format(
			po.name, " | Tracking No: {0}".format(tracking_no) if tracking_no else ""
		),
		"GoodsInType": goods_in_type,
		"Quantity": total_mintsoft_qty,
		"Items": [mintsoft_asn_item(d, product_ids) for d in asn_items],
	}

	# PUT /api/ASN -> ToolkitResult (ID = new ASN ID)
	response = make_request(
		"PUT",
		"/ASN",
		data=payload,
		operation="Create ASN",
		reference_doctype="Purchase Order",
		reference_name=po.name,
	)
	mintsoft_asn_id = get_id_from_response(response)
	if not mintsoft_asn_id:
		frappe.throw(
			_("ASN was sent to Mintsoft but no ASN ID was found in the response. Check Integration Request log.")
		)

	add_asn_row_to_po(po, mintsoft_asn_id, tracking_no, expected_delivery_date, warehouse, total_qty, asn_items)

	po.add_comment(
		"Comment",
		_("ASN {0} created in Mintsoft for Qty {1} (Tracking No: {2}, Expected Delivery: {3})").format(
			frappe.bold(mintsoft_asn_id),
			total_qty,
			tracking_no or "-",
			frappe.format(expected_delivery_date, {"fieldtype": "Date"}),
		),
	)

	# Webhook registration must not roll back an ASN that already exists in Mintsoft
	try:
		register_asn_webhook(mintsoft_asn_id, po.name)
	except Exception as e:
		frappe.clear_last_message()
		if not is_logged(e):
			log_mintsoft_error(
				"ASN webhook registration failed (ASN {0}): {1}".format(mintsoft_asn_id, e), "Purchase Order", po.name
			)
		po.add_comment(
			"Comment",
			_(
				"Could not register booking webhook for ASN {0}: {1}. Status will update via polling; "
				"use 'Re-register Webhook' on the ASN row to retry."
			).format(mintsoft_asn_id, str(e)),
		)

	return mintsoft_asn_id


def validate_and_build_asn_items(po, items):
	po_items = {d.name: d for d in po.items}
	sent_qty_map = get_sent_qty_map(po)
	asn_items = []

	for d in items:
		qty = flt(d.get("qty"))
		if qty <= 0:
			continue

		po_item = po_items.get(d.get("po_item"))
		if not po_item:
			frappe.throw(_("Row {0} does not belong to Purchase Order {1}").format(d.get("po_item"), po.name))

		pending_qty = flt(po_item.qty) - flt(sent_qty_map.get(po_item.name))
		if qty > pending_qty:
			frappe.throw(
				_("ASN Qty {0} for Item {1} is more than pending Qty {2}").format(
					qty, frappe.bold(po_item.item_code), pending_qty
				)
			)

		# Mintsoft works in stock units and whole quantities
		mintsoft_qty = qty * flt(po_item.conversion_factor or 1)
		if mintsoft_qty != int(mintsoft_qty):
			frappe.throw(
				_("Item {0}: quantity in stock UOM ({1} {2}) must be a whole number for Mintsoft").format(
					frappe.bold(po_item.item_code), mintsoft_qty, po_item.stock_uom
				)
			)

		asn_items.append(
			{
				"po_item": po_item.name,
				"item_code": po_item.item_code,
				"qty": qty,
				"uom": po_item.uom,
				"conversion_factor": flt(po_item.conversion_factor or 1),
				"stock_uom": po_item.stock_uom,
				"mintsoft_qty": int(mintsoft_qty),
				"rate": po_item.rate,
				"warehouse": po_item.warehouse,
			}
		)

	if not asn_items:
		frappe.throw(_("Please enter ASN Qty for at least one item"))

	return asn_items


def mintsoft_asn_item(d, product_ids):
	item = {"SKU": d["item_code"], "Quantity": d["mintsoft_qty"]}
	product_id = product_ids.get(d["item_code"])
	if product_id:
		item["ProductId"] = frappe.utils.cint(product_id) if str(product_id).isdigit() else product_id
	return item


def add_asn_row_to_po(po, mintsoft_asn_id, tracking_no, expected_delivery_date, warehouse, total_qty, asn_items):
	"""PO is submitted, so insert the child row directly instead of po.save()
	(which would re-run PO validations / hooks)."""
	row = po.append(
		"custom_asn_details",
		{
			"mintsoft_asn_id": mintsoft_asn_id,
			"tracking_no": tracking_no,
			"expected_delivery_date": expected_delivery_date,
			"warehouse": warehouse,
			"asn_qty": total_qty,
			"received_qty": 0,
			"difference_qty": -total_qty,
			"asn_status": "New",
			"receipt_status": "Pending",
			"sync_status": "Sent",
			"asn_items_json": frappe.as_json(asn_items),
		},
	)
	row.docstatus = po.docstatus
	row.db_insert()
	upsert_asn_item_details(po, mintsoft_asn_id, compare_asn_items(asn_items, {}, booking_done=False))
	update_po_asn_summary(po)


def update_po_asn_summary(po):
	"""PO is Fully Received only when every ASN is Fully Received (item by item) and the
	ASNs cover the whole PO qty. Totals alone can hide short + extra on different items."""
	rows = [d for d in po.get("custom_asn_details") if d.sync_status == "Sent"]
	total_asn_qty = sum(flt(d.asn_qty) for d in rows)
	total_received_qty = sum(flt(d.received_qty) for d in rows)

	if not rows:
		status = "Not Created"
	elif all(d.receipt_status == "Fully Received" for d in rows) and total_asn_qty >= flt(po.total_qty):
		status = "Fully Received"
	elif total_received_qty:
		status = "Partially Received"
	else:
		status = "ASN Created"

	po.db_set(
		{
			"custom_total_asn_qty": total_asn_qty,
			"custom_total_received_qty": total_received_qty,
			"custom_mintsoft_receipt_status": status,
		},
		notify=True,
	)


def register_asn_webhook(mintsoft_asn_id, purchase_order):
	"""Ask Mintsoft to POST the ASN JSON to ERPNext when it is booked / part booked.

	A new random token is generated for every ASN and sent as ExtraCode4; Mintsoft returns
	it as the Authorization header on each webhook call. Only its SHA-256 hash is stored
	(on the ASN row), so the token itself is never saved in ERPNext.
	"""
	# token_urlsafe -> single word, no spaces (Frappe would treat "Basic x" / "token a:b"
	# as a login attempt and reject the webhook with 401)
	token = secrets.token_urlsafe(32)
	payload = {
		"Type": "API",
		"SourceASNId": mintsoft_asn_id,
		"Complete": False,
		"ExtraCode1": get_url("/api/method/refteck.mintsoft.asn_webhook"),
		"ExtraCode4": token,  # masked in the Integration Request log
	}

	# PUT per Mintsoft Swagger (help article says POST)
	make_request(
		"PUT",
		"/ASN/{0}/ConnectActions".format(mintsoft_asn_id),
		data=payload,
		operation="Register ASN Webhook",
		reference_doctype="Purchase Order",
		reference_name=purchase_order,
	)

	frappe.db.set_value(
		"ASN Details RT",
		{"mintsoft_asn_id": mintsoft_asn_id, "parent": purchase_order, "parenttype": "Purchase Order"},
		"webhook_token_hash",
		hash_webhook_token(token),
		update_modified=False,
	)


def hash_webhook_token(token):
	return hashlib.sha256(token.strip().encode()).hexdigest()


# ---------------------------------------------------------------------------
# ASN Webhook (goods received / booked in Mintsoft)
# ---------------------------------------------------------------------------

# Mintsoft ASN statuses (help article "ASN Statuses")
ASN_STATUS_MAP = {
	1: "New",
	2: "Awaiting Approval",
	3: "Awaiting Delivery",
	4: "BookedIn",
	6: "Complete",
	7: "Part Booked",
	8: "BookedIn-Partial",
	9: "Delivered",
	10: "Shipped",
	11: "Late",
	12: "Awaiting Putaway",
}

# Statuses after which GFL has finished booking the goods in. "Part Booked" (7) means
# booking is still in progress, so it is NOT here.
BOOKING_COMPLETE_STATUS_IDS = (4, 6, 8, 12)  # BookedIn, Complete, BookedIn-Partial, Awaiting Putaway
BOOKING_COMPLETE_STATUS_NAMES = ("bookedin", "complete", "bookedinpartial", "awaitingputaway")

# ASNItem (Mintsoft Swagger): QuantityExpected, QuantityReceieved (sic), QuantityBooked.
# Booked qty = goods booked into stock by GFL. The first key present is used.
RECEIVED_QTY_KEYS = ("QuantityBooked", "QuantityReceieved", "QuantityReceived")
PROBLEM_RECEIPT_STATUSES = ("Partially Received", "Extra Received", "Short & Extra Received")
ASN_ITEMS_KEYS = ("Items", "ASNItems")


@frappe.whitelist(allow_guest=True, methods=["POST"])
@mintsoft_error_log("ASN Webhook")
def asn_webhook():
	"""Endpoint registered on each ASN via ConnectActions (ExtraCode1).
	Mintsoft POSTs the same JSON as GET /api/ASN/{id} when the ASN is booked / part booked.

	Every call is recorded in Integration Request (is_remote_request = 1) before anything
	else happens. The processing runs in a background job which updates the same log.
	"""
	log = log_incoming_webhook("ASN Webhook", get_po_for_mintsoft_asn)
	if not log:
		frappe.throw(_("Could not record webhook"))

	if not log.request_id:
		reject_webhook(log, "ASN ID not found in webhook payload", "Purchase Order")

	if not is_valid_webhook_request(log.request_id):
		reject_webhook(log, "Invalid or missing webhook token for this ASN", "Purchase Order")

	if not frappe.db.get_single_value(SETTINGS_DOCTYPE, "enabled"):
		set_log_status(log, "Cancelled", error="Mintsoft integration is disabled")
		return {"status": "ignored"}

	frappe.enqueue(
		"refteck.mintsoft.process_asn_webhook",
		queue="short",
		integration_request=log.name,
		enqueue_after_commit=True,
	)
	return {"status": "queued", "log": log.name}


def log_incoming_webhook(description, get_reference_name=None, reference_doctype="Purchase Order"):
	"""Record an incoming Mintsoft webhook exactly as received. Never raises; returns the log."""
	raw_body = frappe.request.get_data(as_text=True) or ""
	try:
		payload = json.loads(raw_body) if raw_body else {}
	except ValueError:
		payload = {"raw_body": raw_body}
	if isinstance(payload, list) and payload:
		payload = payload[0]

	mintsoft_id = reference_name = None
	try:
		mintsoft_id = get_id_from_response(payload) if "raw_body" not in payload else None
		reference_name = get_reference_name(mintsoft_id) if (get_reference_name and mintsoft_id) else None
	except Exception:
		pass

	headers = {
		k: ("*****" if k.lower() in ("authorization", "cookie") else v) for k, v in frappe.request.headers.items()
	}
	try:
		return create_request_log(
			data=payload,
			service_name=SERVICE_NAME,
			is_remote_request=1,
			status="Queued",
			request_description=description,
			request_id=mintsoft_id,
			request_headers=headers,
			url=frappe.request.url.split("?")[0],  # drop ?APIKEY=
			reference_doctype=reference_doctype if reference_name else None,
			reference_docname=reference_name,
		)
	except Exception:
		log_mintsoft_error("Could not record webhook ({0})".format(description))
		return None


def reject_webhook(log, reason, reference_doctype=None):
	"""Mark the webhook log Failed, write an Error Log, commit both and answer 401."""
	set_log_status(log, "Failed", error=reason)
	log_mintsoft_error(
		"{0} rejected: {1} (ID {2})".format(log.request_description, reason, log.request_id or "-"),
		reference_doctype if log.reference_docname else None,
		log.reference_docname,
		message="{0}\n\nIntegration Request: {1}\nMintsoft ID: {2}\nURL: {3}".format(
			reason, log.name, log.request_id or "-", log.url
		),
	)
	frappe.db.commit()
	raise mark_logged(frappe.AuthenticationError(_("Not permitted")))


def set_log_status(log, status, output=None, error=None):
	values = {"status": status}
	if output is not None:
		values["output"] = output if isinstance(output, str) else frappe.as_json(output)
	if error is not None:
		values["error"] = error
	frappe.db.set_value("Integration Request", log if isinstance(log, str) else log.name, values)


def is_valid_webhook_request(mintsoft_asn_id):
	"""ASN webhook: compare the token with the hash stored on the ASN row at registration.
	ASNs without a stored hash (webhook never registered) are rejected; polling covers them."""
	stored_hash = frappe.db.get_value(
		"ASN Details RT",
		{"mintsoft_asn_id": mintsoft_asn_id, "parenttype": "Purchase Order"},
		"webhook_token_hash",
	)
	return verify_webhook_token(stored_hash)


def verify_webhook_token(stored_hash):
	"""Token sent by Mintsoft as Authorization header (ExtraCode4), or ?APIKEY= in the URL."""
	received = (frappe.get_request_header("Authorization") or frappe.form_dict.get("APIKEY") or "").strip()
	if not stored_hash or not received:
		return False
	return hmac.compare_digest(hash_webhook_token(received), stored_hash)


@mintsoft_error_log("ASN Webhook job")
def process_asn_webhook(integration_request):
	"""Background job for an incoming ASN webhook."""
	frappe.set_user("Administrator")
	log = frappe.get_doc("Integration Request", integration_request)
	try:
		result = process_asn_update(json.loads(log.data or "{}"), source="Webhook")
		set_log_status(log, "Completed", output=result)
	except Exception as e:
		traceback_text = frappe.get_traceback(with_context=True)
		frappe.db.rollback()
		set_log_status(log, "Failed", error=traceback_text)
		log_mintsoft_error(
			"ASN Webhook processing failed (ASN {0}): {1}".format(log.request_id or "-", e),
			log.reference_doctype,
			log.reference_docname,
			message=traceback_text,
		)
		notify_mintsoft_team(
			subject=_("Mintsoft ASN webhook failed for ASN {0}").format(log.request_id or "-"),
			message=str(e),
			reference_doctype=log.reference_doctype,
			reference_name=log.reference_docname,
		)
	frappe.db.commit()


def process_asn_update(asn_data, source="Webhook"):
	"""Update the PO's ASN row from Mintsoft ASN data, compare total ASN vs received qty
	and create a draft Purchase Receipt when fully received.

	Used by the webhook and by the polling fallback.
	"""
	mintsoft_asn_id = get_id_from_response(asn_data)
	if not mintsoft_asn_id:
		frappe.throw(_("ASN ID not found in Mintsoft data"))

	row_name = frappe.db.get_value(
		"ASN Details RT",
		{"mintsoft_asn_id": mintsoft_asn_id, "parenttype": "Purchase Order"},
		"name",
		for_update=True,  # serialise concurrent webhooks for the same ASN
	)
	if not row_name:
		frappe.throw(_("No Purchase Order found for Mintsoft ASN {0}").format(mintsoft_asn_id))

	row = frappe.get_doc("ASN Details RT", row_name)
	po = frappe.get_doc("Purchase Order", row.parent)
	if po.docstatus != 1:
		return {"asn": mintsoft_asn_id, "changed": False, "message": "Purchase Order is not submitted"}

	status_name, status_id = get_asn_status(asn_data)
	asn_items = json.loads(row.asn_items_json or "[]")
	received_by_sku, mintsoft_skus = get_received_qty_by_sku(asn_data, asn_items)

	booking_done = is_booking_complete(status_name, status_id)

	# item-by-item comparison (stock UOM, per SKU)
	item_results = compare_asn_items(asn_items, received_by_sku, booking_done, mintsoft_skus)
	receipt_status = get_receipt_status(item_results)

	# distribute received stock qty per SKU over the ASN item lines (needed for the PR)
	extra_stock_qty = apply_received_qty(asn_items, received_by_sku)
	received_qty = sum(flt(d.get("received_qty")) for d in asn_items) + extra_stock_qty

	previous = {"asn_status": row.asn_status, "receipt_status": row.receipt_status, "received_qty": row.received_qty}
	row.db_set(
		{
			"asn_status": status_name or row.asn_status,
			"received_qty": received_qty,
			"difference_qty": flt(received_qty) - flt(row.asn_qty),
			"receipt_status": receipt_status,
			"asn_items_json": frappe.as_json(asn_items),
		}
	)
	items_changed = upsert_asn_item_details(po, mintsoft_asn_id, item_results)

	changed = (
		items_changed
		or previous["asn_status"] != row.asn_status
		or previous["receipt_status"] != receipt_status
		or flt(previous["received_qty"]) != flt(received_qty)
	)
	pr_pending = receipt_status == "Fully Received" and not has_purchase_receipt(row)

	# nothing new, and no PR left to create (e.g. a repeated webhook)
	if not changed and not pr_pending:
		return {"asn": mintsoft_asn_id, "changed": False}

	po.reload()
	is_problem = receipt_status in PROBLEM_RECEIPT_STATUSES
	if changed:
		update_po_asn_summary(po)
		po.add_comment(
			"Comment",
			_("Mintsoft ASN {0} updated ({1}): Status {2}, Received Qty {3} / ASN Qty {4} → {5}").format(
				frappe.bold(mintsoft_asn_id),
				source,
				status_name or status_id or "-",
				received_qty,
				row.asn_qty,
				frappe.bold(receipt_status),
			)
			+ (item_results_html(item_results) if is_problem else ""),
		)

	purchase_receipt = None
	if pr_pending:
		# only when every item's received qty == ASN qty
		purchase_receipt = auto_create_purchase_receipt(po, row)

	elif is_problem and previous["receipt_status"] != receipt_status:
		# short / extra / both: no PR, team creates it manually
		notify_mintsoft_team(
			subject=_("{0}: Mintsoft ASN {1} for {2}").format(receipt_status, mintsoft_asn_id, po.name),
			message=_("Mintsoft Status: {0}<br>ASN Qty: {1}<br>Received Qty: {2}").format(
				status_name or status_id or "-", row.asn_qty, received_qty
			)
			+ item_results_html(item_results)
			+ "<br>"
			+ _("No Purchase Receipt was created. Please review and create it manually ('Create PR' on the ASN row)."),
			reference_doctype="Purchase Order",
			reference_name=po.name,
		)

	if changed:
		update_sales_order_asn_status(po)

	return {
		"asn": mintsoft_asn_id,
		"changed": changed,
		"asn_status": status_name,
		"receipt_status": receipt_status,
		"received_qty": received_qty,
		"items": item_results,
		"purchase_receipt": purchase_receipt,
	}


def compare_asn_items(asn_items, received_by_sku, booking_done, mintsoft_skus=None):
	"""Compare ASN qty with received qty per item, in stock UOM. Keys ("sku" in the result)
	are ERPNext Item Codes; "mintsoft_sku" is the SKU as known in Mintsoft (information only).

	Item status: Matched / Short / Extra / Pending. 'Short' is only decided once Mintsoft has
	finished booking in; before that a lower qty is still 'Pending'. A SKU received that is
	not on the ASN is 'Extra'.
	"""
	expected = {}
	for d in asn_items:
		expected[d["item_code"]] = flt(expected.get(d["item_code"])) + flt(d.get("mintsoft_qty"))

	results = []
	for sku in list(expected) + [k for k in received_by_sku if k not in expected]:
		asn_qty = flt(expected.get(sku))
		received_qty = flt(received_by_sku.get(sku))

		if received_qty > asn_qty:
			item_status = "Extra"
		elif received_qty == asn_qty:
			item_status = "Matched"
		elif booking_done and received_by_sku:
			item_status = "Short"
		else:
			item_status = "Pending"

		results.append(
			{
				"sku": sku,
				"mintsoft_sku": (mintsoft_skus or {}).get(sku) or sku,
				"asn_qty": asn_qty,
				"received_qty": received_qty,
				"difference_qty": received_qty - asn_qty,
				"item_status": item_status,
			}
		)
	return results


def get_receipt_status(item_results):
	"""ASN receipt status from the item-by-item comparison."""
	statuses = {d["item_status"] for d in item_results}
	if not any(flt(d["received_qty"]) for d in item_results):
		return "Pending"
	if "Extra" in statuses and "Short" in statuses:
		return "Short & Extra Received"
	if "Extra" in statuses:
		return "Extra Received"
	if "Short" in statuses:
		return "Partially Received"
	if "Pending" in statuses:
		return "Pending"
	return "Fully Received"


def upsert_asn_item_details(po, mintsoft_asn_id, item_results):
	"""Keep PO.custom_asn_item_details (one row per ASN x item) in sync. Returns True if anything changed."""
	existing = {
		(d.item_code or d.mintsoft_sku): d
		for d in po.get("custom_asn_item_details") or []
		if d.mintsoft_asn_id == mintsoft_asn_id
	}
	changed = False
	for r in item_results:
		values = {
			"asn_qty": r["asn_qty"],
			"received_qty": r["received_qty"],
			"difference_qty": r["difference_qty"],
			"item_status": r["item_status"],
			"mintsoft_sku": r.get("mintsoft_sku") or r["sku"],
		}
		row = existing.get(r["sku"])
		if row:
			if any(
				flt(row.get(k)) != flt(v) if k not in ("item_status", "mintsoft_sku") else row.get(k) != v
				for k, v in values.items()
			):
				frappe.db.set_value("ASN Item Details RT", row.name, values, update_modified=False)
				row.update(values)
				changed = True
			continue

		item = frappe.db.get_value("Item", r["sku"], ["name", "item_name", "stock_uom"], as_dict=True)
		new_row = po.append(
			"custom_asn_item_details",
			{
				"mintsoft_asn_id": mintsoft_asn_id,
				"item_code": item.name if item else None,
				"item_name": item.item_name if item else _("Not in ERPNext"),
				"stock_uom": item.stock_uom if item else None,
				**values,
			},
		)
		new_row.docstatus = po.docstatus
		new_row.db_insert()
		changed = True
	return changed


def item_results_html(item_results):
	rows = [d for d in item_results if d["item_status"] in ("Short", "Extra")]
	if not rows:
		return ""
	body = "".join(
		"<tr><td>{0}</td><td style='text-align:right'>{1}</td><td style='text-align:right'>{2}</td>"
		"<td style='text-align:right'>{3}</td><td>{4}</td></tr>".format(
			frappe.utils.escape_html(
				d["sku"]
				if (d.get("mintsoft_sku") or d["sku"]) == d["sku"]
				else "{0} (Mintsoft SKU {1})".format(d["sku"], d["mintsoft_sku"])
			),
			frappe.format(d["asn_qty"], {"fieldtype": "Float"}),
			frappe.format(d["received_qty"], {"fieldtype": "Float"}),
			frappe.format(d["difference_qty"], {"fieldtype": "Float"}),
			_(d["item_status"]),
		)
		for d in rows
	)
	return (
		"<br><br><table class='table table-bordered table-sm'><thead><tr>"
		"<th>{0}</th><th>{1}</th><th>{2}</th><th>{3}</th><th>{4}</th></tr></thead><tbody>{5}</tbody></table>"
	).format(_("Item"), _("ASN Qty"), _("Received Qty"), _("Difference"), _("Status"), body)


def is_booking_complete(status_name, status_id):
	"""True when Mintsoft has finished booking the ASN in.
	If Mintsoft sends no status at all, fall back to quantity only."""
	if not status_name and not status_id:
		return True

	if status_id and frappe.utils.cint(status_id) in BOOKING_COMPLETE_STATUS_IDS:
		return True
	normalized = (status_name or "").replace(" ", "").replace("-", "").lower()
	return normalized in BOOKING_COMPLETE_STATUS_NAMES


def has_purchase_receipt(row):
	"""Non-cancelled PR already exists for this ASN (by ref on the row or by ASN ID on the PR)."""
	if row.purchase_receipt_ref and frappe.db.exists(
		"Purchase Receipt", {"name": row.purchase_receipt_ref, "docstatus": ["<", 2]}
	):
		return True
	return bool(
		frappe.db.exists(
			"Purchase Receipt", {"custom_mintsoft_asn_id": row.mintsoft_asn_id, "docstatus": ["<", 2]}
		)
	)


def auto_create_purchase_receipt(po, row):
	"""Create the Draft PR. A failure here must not undo the ASN status update, so it runs
	inside a savepoint; the team is notified and polling / the 'Create PR' button can retry."""
	frappe.db.savepoint("mintsoft_auto_pr")
	try:
		return make_purchase_receipt_from_asn(po, row)
	except Exception as e:
		frappe.db.rollback(save_point="mintsoft_auto_pr")
		frappe.clear_last_message()
		log_mintsoft_error(
			"Auto Purchase Receipt failed (ASN {0}): {1}".format(row.mintsoft_asn_id, e), "Purchase Order", po.name
		)
		po.add_comment(
			"Comment",
			_("Automatic Purchase Receipt for Mintsoft ASN {0} failed: {1}").format(
				frappe.bold(row.mintsoft_asn_id), str(e)
			),
		)
		notify_mintsoft_team(
			subject=_("Automatic Purchase Receipt failed for Mintsoft ASN {0} ({1})").format(
				row.mintsoft_asn_id, po.name
			),
			message=_("{0}<br><br>Please create it with the 'Create PR' button on the ASN row.").format(str(e)),
			reference_doctype="Purchase Order",
			reference_name=po.name,
			is_failure=True,
		)
		return None


def get_asn_status(asn_data):
	"""Return (status name, status id) from Mintsoft ASN JSON."""
	status = asn_data.get("ASNStatus") or asn_data.get("Status")
	status_id = asn_data.get("ASNStatusId") or asn_data.get("StatusId")

	if isinstance(status, dict):
		status_id = status_id or status.get("ID") or status.get("Id")
		status = status.get("Name") or status.get("ExternalName")

	if not status and status_id:
		status = ASN_STATUS_MAP.get(frappe.utils.cint(status_id))
	return status, status_id


def get_received_qty_by_sku(asn_data, asn_items=None):
	"""Received qty (stock units) per ERPNext Item Code from the Mintsoft ASN items.

	Returns (received, mintsoft_skus):
	- received: {item_code: qty}
	- mintsoft_skus: {item_code: SKU as known in Mintsoft} (information only)

	Mintsoft items are matched to ERPNext by Product ID first (unique in Mintsoft); the SKU
	can differ from the Item Code for existing items mapped by Product ID. Order:
	1. Product ID on the ASN's own lines (asn_items_json)
	2. Item with custom_mintsoft_product_id = Product ID
	3. SKU equal to an ERPNext Item Code
	4. otherwise kept under the Mintsoft SKU (not in ERPNext -> counts as Extra)
	"""
	items = []
	for key in ASN_ITEMS_KEYS:
		if asn_data.get(key):
			items = asn_data.get(key)
			break

	asn_item_by_product_id = {
		str(d.get("product_id")): d["item_code"] for d in asn_items or [] if d.get("product_id")
	}

	received, mintsoft_skus = {}, {}
	for d in items:
		qty_key = next((k for k in RECEIVED_QTY_KEYS if d.get(k) is not None), None)
		qty = flt(d.get(qty_key)) if qty_key else 0

		product_id = str(d.get("ProductId") or "").strip()
		sku = str(d.get("SKU") or (d.get("Product") or {}).get("SKU") or "").strip()

		item_code = None
		if product_id:
			item_code = asn_item_by_product_id.get(product_id) or frappe.db.get_value(
				"Item", {"custom_mintsoft_product_id": product_id}, "name"
			)
		if not item_code and sku and frappe.db.exists("Item", sku):
			item_code = sku
		if not item_code:
			item_code = sku or "UNKNOWN-{0}".format(product_id or d.get("ID"))

		received[item_code] = flt(received.get(item_code)) + qty
		if sku:
			mintsoft_skus[item_code] = sku
	return received, mintsoft_skus


def apply_received_qty(asn_items, received_by_sku):
	"""Fill received_stock_qty / received_qty (PO UOM) on each ASN item line.
	Lines of the same item are filled in order; any surplus goes on the last line.
	Returns stock qty received for SKUs that are not on the ASN at all (counts as extra)."""
	remaining = dict(received_by_sku)
	lines_by_sku = {}
	for d in asn_items:
		lines_by_sku.setdefault(d["item_code"], []).append(d)

	for item_code, lines in lines_by_sku.items():
		available = flt(remaining.pop(item_code, 0))
		for i, d in enumerate(lines):
			is_last = i == len(lines) - 1
			allocated = available if is_last else min(available, flt(d.get("mintsoft_qty")))
			available -= allocated
			d["received_stock_qty"] = allocated
			d["received_qty"] = allocated / flt(d.get("conversion_factor") or 1)

	return sum(flt(v) for v in remaining.values())


def make_purchase_receipt_from_asn(po, row):
	"""Create a Draft Purchase Receipt from the PO with the received qty of this ASN.
	It is never submitted automatically."""
	from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_receipt

	asn_items = json.loads(row.asn_items_json or "[]")
	received_map = {}
	for d in asn_items:
		if flt(d.get("received_qty")) > 0:
			received_map[d["po_item"]] = flt(received_map.get(d["po_item"])) + flt(d.get("received_qty"))

	if not received_map:
		frappe.throw(_("No received quantity found for Mintsoft ASN {0}").format(row.mintsoft_asn_id))

	pr = make_purchase_receipt(po.name)
	pr.items = [d for d in pr.items if d.purchase_order_item in received_map]
	if not pr.items:
		frappe.throw(_("Items of ASN {0} are already fully received in ERPNext").format(row.mintsoft_asn_id))

	for idx, d in enumerate(pr.items, start=1):
		d.idx = idx
		d.qty = d.received_qty = received_map[d.purchase_order_item]
		d.stock_qty = flt(d.qty) * flt(d.conversion_factor or 1)
		if row.warehouse:
			d.warehouse = row.warehouse

	if row.warehouse:
		pr.set_warehouse = row.warehouse
	pr.supplier_delivery_note = row.tracking_no
	pr.custom_mintsoft_asn_id = row.mintsoft_asn_id
	pr.insert(ignore_permissions=True)

	row.db_set("purchase_receipt_ref", pr.name)
	for doc in (po, pr):
		doc.add_comment(
			"Comment",
			_("Draft Purchase Receipt {0} created automatically from Mintsoft ASN {1}. Please review and submit.").format(
				frappe.get_desk_link("Purchase Receipt", pr.name), frappe.bold(row.mintsoft_asn_id)
			),
		)
	return pr.name


@frappe.whitelist()
@mintsoft_error_log("Re-register ASN Webhook")
def reregister_asn_webhook(purchase_order, asn_row):
	"""'Re-register Webhook' button on the ASN row: register the booking webhook again with a
	new token (e.g. ASN created before per-ASN tokens, or first registration failed)."""
	po = frappe.get_doc("Purchase Order", purchase_order)
	po.check_permission("write")
	if po.docstatus != 1:
		frappe.throw(_("Purchase Order must be submitted"))

	row = next((d for d in po.get("custom_asn_details") if d.name == asn_row), None)
	if not row or not row.mintsoft_asn_id:
		frappe.throw(_("ASN row not found or not created in Mintsoft"))

	register_asn_webhook(row.mintsoft_asn_id, po.name)
	po.add_comment(
		"Comment",
		_("Booking webhook re-registered in Mintsoft for ASN {0} with a new token.").format(
			frappe.bold(row.mintsoft_asn_id)
		),
	)
	return row.mintsoft_asn_id


@frappe.whitelist()
@mintsoft_error_log("Create PR from ASN")
def create_pr_from_asn(purchase_order, asn_row):
	"""'Create PR' button on the ASN row: manual Draft PR for partial / extra receipts."""
	po = frappe.get_doc("Purchase Order", purchase_order)
	po.check_permission("read")
	frappe.has_permission("Purchase Receipt", "create", throw=True)

	row = next((d for d in po.get("custom_asn_details") if d.name == asn_row), None)
	if not row:
		frappe.throw(_("ASN row not found in Purchase Order {0}").format(purchase_order))
	if has_purchase_receipt(row):
		frappe.throw(_("A Purchase Receipt already exists for Mintsoft ASN {0}").format(row.mintsoft_asn_id))
	if not flt(row.received_qty):
		frappe.throw(_("Nothing has been received in Mintsoft for ASN {0} yet").format(row.mintsoft_asn_id))

	return make_purchase_receipt_from_asn(po, row)


def get_sales_order_asn_status(sales_order):
	"""Mintsoft receipt state of a Sales Order, looking only at its submitted Purchase Orders
	that have an ASN (POs without an ASN are not part of the Mintsoft process and are skipped).

	Returns None when no PO has an ASN, True when all of them are Fully Received, else False."""
	po_names = frappe.get_all(
		"Purchase Order Item", filters={"sales_order": sales_order, "docstatus": 1}, pluck="parent", distinct=True
	)
	if not po_names:
		return None
	statuses = [
		s
		for s in frappe.get_all(
			"Purchase Order", filters={"name": ["in", po_names]}, pluck="custom_mintsoft_receipt_status"
		)
		if s and s != "Not Created"
	]
	if not statuses:
		return None
	return all(s == "Fully Received" for s in statuses)


def update_sales_order_asn_status(po):
	"""Tick SO.custom_all_asn_received when every PO with an ASN against the SO is fully received in Mintsoft."""
	sales_orders = {d.sales_order for d in po.items if d.get("sales_order")}
	for so in sales_orders:
		all_received = 1 if get_sales_order_asn_status(so) else 0
		if frappe.db.get_value("Sales Order", so, "custom_all_asn_received") != all_received:
			frappe.db.set_value("Sales Order", so, "custom_all_asn_received", all_received)


def get_po_for_mintsoft_asn(mintsoft_asn_id):
	if not mintsoft_asn_id:
		return None
	return frappe.db.get_value(
		"ASN Details RT", {"mintsoft_asn_id": mintsoft_asn_id, "parenttype": "Purchase Order"}, "parent"
	)


# ---------------------------------------------------------------------------
# Polling fallback (hourly scheduler) for missed webhooks
# ---------------------------------------------------------------------------


@mintsoft_error_log("ASN Polling (scheduler)")
def sync_open_asns():
	settings = frappe.get_cached_doc(SETTINGS_DOCTYPE)
	if not (settings.enabled and settings.enable_status_polling):
		return

	# open ASNs: still pending, or short/extra while Mintsoft is still booking in
	rows = [
		d
		for d in frappe.get_all(
			"ASN Details RT",
			filters={
				"parenttype": "Purchase Order",
				"sync_status": "Sent",
				"receipt_status": ["in", ["Pending", "", *PROBLEM_RECEIPT_STATUSES]],
			},
			fields=["mintsoft_asn_id", "parent", "asn_status", "receipt_status"],
		)
		if d.receipt_status in ("Pending", "") or not is_booking_complete(d.asn_status, None)
	]
	# fully received but the automatic PR failed earlier -> retry
	rows += frappe.get_all(
		"ASN Details RT",
		filters={
			"parenttype": "Purchase Order",
			"sync_status": "Sent",
			"receipt_status": "Fully Received",
			"purchase_receipt_ref": ["is", "not set"],
		},
		fields=["mintsoft_asn_id", "parent"],
	)
	# polling failures go to Error Log only (no email), or every outage would email
	# the team every hour for each open document
	frappe.flags.mintsoft_polling = True
	try:
		for row in rows:
			asn_data = None
			try:
				asn_data = make_request(
					"GET",
					"/ASN/{0}".format(row.mintsoft_asn_id),
					operation="Get ASN (Polling)",
					reference_doctype="Purchase Order",
					reference_name=row.parent,
				)
				process_asn_update(asn_data, source="Polling")
				frappe.db.commit()
			except Exception as e:
				traceback_text = frappe.get_traceback(with_context=True)
				frappe.db.rollback()
				frappe.clear_last_message()
				if not is_logged(e):  # API errors are already logged by make_request
					log_mintsoft_error(
						"ASN Polling failed (ASN {0}): {1}".format(row.mintsoft_asn_id, e),
						"Purchase Order",
						row.parent,
						message=traceback_text,
					)
				if asn_data is not None:
					# GET succeeded (already logged) but processing failed -> record that too
					create_request_log(
						data=asn_data,
						service_name=SERVICE_NAME,
						status="Failed",
						request_description="Process ASN (Polling)",
						request_id=row.mintsoft_asn_id,
						error=traceback_text,
						reference_doctype="Purchase Order",
						reference_docname=row.parent,
					)
	finally:
		frappe.flags.mintsoft_polling = False


# ---------------------------------------------------------------------------
# Stock OUT: Sales Invoice -> Mintsoft Order
# ---------------------------------------------------------------------------

# Mintsoft only documents NEW=1 and PRINTED=2; other statuses are matched by name.
# GET /api/Order/Statuses. GET /api/Order/{id} returns only OrderStatusId (OrderStatus is null)
ORDER_STATUS_MAP = {
	1: "NEW",
	2: "PRINTED",
	3: "CANCELLED",
	4: "DESPATCHED",
	5: "INVOICED",
	6: "INVOICEFAILED",
	7: "HOLDING",
	8: "FAILED",
	9: "ONBACKORDER",
	10: "AWAITINGCONFIRMATION",
	11: "AWAITINGDOCUMENTATION",
	12: "AWAITINGPAYMENT",
	13: "QUERYRAISED",
	14: "PACKANDHOLD",
	15: "AWAITINGPICKING",
	16: "PICKINGSTARTED",
	17: "PICKED",
	18: "FRAUDRISK",
	19: "PICKINGSKIPPED",
	20: "PACKED",
	21: "AWAITINGREPLEN",
	22: "PROCESSING",
	23: "REBINNED",
}
DESPATCHED_STATUS_NAMES = ("despatched", "dispatched", "shipped", "delivered", "complete", "completed")
CANCELLED_STATUS_NAMES = ("cancelled", "canceled")


def get_invoice_warehouse(doc):
	return doc.get("set_warehouse") or next((d.warehouse for d in doc.get("items") or [] if d.warehouse), None)


def get_mintsoft_warehouse_id(warehouse):
	return frappe.db.get_value("Warehouse", warehouse, "custom_mintsoft_warehouse_id") if warehouse else None


def is_mintsoft_invoice(doc):
	"""Sales Invoice handled through Mintsoft: already sent, or (integration enabled, not a
	return, stock comes from a warehouse that has a Mintsoft Warehouse ID, and the goods
	came in through Mintsoft, i.e. a Purchase Order of its Sales Order has an ASN)."""
	if doc.get("custom_mintsoft_order_id"):
		return True
	if doc.get("is_return") or not frappe.db.get_single_value(SETTINGS_DOCTYPE, "enabled"):
		return False
	if not get_mintsoft_warehouse_id(get_invoice_warehouse(doc)):
		return False
	return has_mintsoft_asn(doc)


def has_mintsoft_asn(doc):
	"""True when at least one submitted Purchase Order against the invoice's Sales Orders
	has an ASN created in Mintsoft. Orders handled before go-live (no ASN) are invoiced
	the normal way: no ASN check and no Mintsoft order."""
	sales_orders = list({d.sales_order for d in doc.items if d.get("sales_order")})
	if not sales_orders:
		return False
	purchase_orders = frappe.get_all(
		"Purchase Order Item",
		filters={"sales_order": ["in", sales_orders], "docstatus": 1},
		pluck="parent",
		distinct=True,
	)
	if not purchase_orders:
		return False
	return bool(
		frappe.db.exists(
			"ASN Details RT",
			{
				"parenttype": "Purchase Order",
				"parent": ["in", purchase_orders],
				"mintsoft_asn_id": ["is", "set"],
			},
		)
	)


# ---------------- doc events (hooks.py) ----------------


def sales_invoice_before_validate(doc, method=None):
	if not is_mintsoft_invoice(doc):
		return

	# stock is deducted from the Mintsoft (GFL) warehouse on submit
	warehouse = get_invoice_warehouse(doc)
	doc.update_stock = 1
	doc.set_warehouse = warehouse
	for d in doc.items:
		if not d.warehouse:
			d.warehouse = warehouse
		elif d.warehouse != warehouse:
			frappe.throw(
				_("Row {0}: all items must be dispatched from the same Mintsoft warehouse {1}").format(
					d.idx, frappe.bold(warehouse)
				)
			)

	if not doc.custom_mintsoft_dispatch_status:
		doc.custom_mintsoft_dispatch_status = "Not Sent"

	if doc.is_new() and not doc.get("amended_from"):
		validate_all_asns_received(doc)

	if doc.custom_mintsoft_order_id:
		validate_no_item_change_after_order(doc)


def validate_all_asns_received(doc):
	"""Sales Invoice can be created only when all ASNs against the Sales Order are fully received.
	Purchase Orders without an ASN are skipped. Checked live, not from SO.custom_all_asn_received,
	so Sales Orders whose flag was set before this rule are not blocked."""
	sales_orders = {d.sales_order for d in doc.items if d.get("sales_order")}
	pending = [so for so in sales_orders if get_sales_order_asn_status(so) is False]
	if pending:
		frappe.throw(
			_("All ASNs against Sales Order {0} must be fully received in Mintsoft before creating the Sales Invoice.").format(
				", ".join(frappe.bold(so) for so in pending)
			),
			title=_("ASN Not Received"),
		)


def validate_no_item_change_after_order(doc):
	"""Items sent to Mintsoft must not change afterwards, or the order and the invoice differ."""
	before = doc.get_doc_before_save()
	if not before:
		return

	def signature(d):
		return sorted((x.item_code, flt(x.qty), x.uom, x.warehouse) for x in d.items)

	if signature(before) != signature(doc):
		frappe.throw(
			_(
				"Items, quantities or warehouse cannot be changed after the order is sent to Mintsoft (Order {0}). "
				"Cancel the order in Mintsoft and create a new Sales Invoice."
			).format(doc.custom_mintsoft_order_id),
			title=_("Mintsoft Order Exists"),
		)


def sales_invoice_after_insert(doc, method=None):
	"""Send the order to Mintsoft in the background once the Draft invoice is saved."""
	if doc.docstatus == 0 and is_mintsoft_invoice(doc) and not doc.custom_mintsoft_order_id:
		frappe.enqueue(
			"refteck.mintsoft.create_mintsoft_order_job",
			queue="short",
			sales_invoice=doc.name,
			enqueue_after_commit=True,
		)


def sales_invoice_before_submit(doc, method=None):
	"""Invoice is never submitted automatically. On manual submit: order must exist in
	Mintsoft and AWB/BOL + dispatch date must be filled."""
	if not is_mintsoft_invoice(doc):
		return

	if not doc.custom_mintsoft_order_id:
		frappe.throw(_("Please send this Sales Invoice to Mintsoft before submitting it."))

	missing = []
	if not doc.custom_awb_bol_no:
		missing.append(_("AWB / BOL No"))
	if not doc.custom_dispatch_date:
		missing.append(_("Dispatch Date"))
	if missing:
		frappe.throw(
			_("Please enter {0} in the Mintsoft Details tab before submitting.").format(", ".join(missing)),
			title=_("Dispatch Details Missing"),
		)

	if doc.custom_mintsoft_dispatch_status != "Despatched":
		frappe.msgprint(
			_("Mintsoft has not reported this order as despatched yet (status: {0}).").format(
				doc.custom_mintsoft_dispatch_status or "-"
			),
			indicator="orange",
			alert=True,
		)


def sales_invoice_on_trash(doc, method=None):
	if doc.custom_mintsoft_order_id and doc.custom_mintsoft_dispatch_status != "Cancelled":
		frappe.throw(
			_("Order {0} exists in Mintsoft. Cancel it in Mintsoft first, then delete this Sales Invoice.").format(
				frappe.bold(doc.custom_mintsoft_order_id)
			)
		)


# ---------------- create order ----------------


@frappe.whitelist()
@mintsoft_error_log("Send Sales Invoice to Mintsoft")
def send_sales_invoice_to_mintsoft(sales_invoice):
	"""'Send to Mintsoft' button (manual send / retry after a failure)."""
	frappe.get_doc("Sales Invoice", sales_invoice).check_permission("write")
	return create_mintsoft_order_safely(sales_invoice, raise_exception=True)


@mintsoft_error_log("Create Order (background job)")
def create_mintsoft_order_job(sales_invoice):
	"""Background job enqueued from after_insert."""
	create_mintsoft_order_safely(sales_invoice, raise_exception=False)


def create_mintsoft_order_safely(sales_invoice, raise_exception):
	try:
		order_id = create_mintsoft_order(sales_invoice)
		frappe.db.commit()
		return order_id
	except Exception as e:
		traceback_text = frappe.get_traceback(with_context=True)
		frappe.db.rollback()
		frappe.clear_last_message()
		if not is_logged(e):  # API errors are already logged by make_request
			log_mintsoft_error(
				"Create Order failed ({0}): {1}".format(sales_invoice, e),
				"Sales Invoice",
				sales_invoice,
				message=traceback_text,
			)
			mark_logged(e)
		if frappe.db.exists("Sales Invoice", sales_invoice):
			si = frappe.get_doc("Sales Invoice", sales_invoice)
			if not si.custom_mintsoft_order_id:
				si.db_set("custom_mintsoft_dispatch_status", "Failed", notify=True)
			si.add_comment("Comment", _("Sending order to Mintsoft failed: {0}").format(str(e)))
			if not raise_exception:
				notify_mintsoft_team(
					subject=_("Mintsoft order not created for {0}").format(sales_invoice),
					message=str(e),
					reference_doctype="Sales Invoice",
					reference_name=sales_invoice,
				)
		frappe.db.commit()
		if raise_exception:
			raise
		return None


def create_mintsoft_order(sales_invoice):
	# lock the row: the background job and the button must not both send the order
	existing_order_id = frappe.db.get_value(
		"Sales Invoice", sales_invoice, "custom_mintsoft_order_id", for_update=True
	)
	if existing_order_id:
		frappe.throw(_("Order {0} is already created in Mintsoft").format(existing_order_id))

	si = frappe.get_doc("Sales Invoice", sales_invoice)
	if si.docstatus != 0:
		frappe.throw(_("Only a Draft Sales Invoice can be sent to Mintsoft"))
	if not is_mintsoft_invoice(si):
		if get_mintsoft_warehouse_id(get_invoice_warehouse(si)):
			frappe.throw(
				_("No ASN was created in Mintsoft for the Purchase Orders of this invoice's Sales Order, so it is not sent to Mintsoft")
			)
		frappe.throw(_("Warehouse {0} is not a Mintsoft warehouse").format(get_invoice_warehouse(si) or "-"))

	settings = get_settings()
	warehouse_id = get_mintsoft_warehouse_id(get_invoice_warehouse(si))
	order_number = get_client_po_no_for_invoice(si)
	if not order_number:
		frappe.throw(
			_("Client PO No (Customer's Purchase Order) is required as Order Number in Mintsoft for {0}").format(
				si.name
			)
		)

	# items must exist in Mintsoft: search by SKU, create the missing ones
	product_ids = ensure_mintsoft_products(
		[d.item_code for d in si.items], reference_doctype="Sales Invoice", reference_name=si.name
	)
	payload = build_mintsoft_order_payload(si, settings, order_number, warehouse_id, product_ids)

	response = make_request(
		"PUT",
		"/Order",
		data=payload,
		operation="Create Order",
		reference_doctype="Sales Invoice",
		reference_name=si.name,
	)
	order_id = get_id_from_response(response, keys=("OrderId", "ID", "Id"))
	if not order_id:
		frappe.throw(
			_("Order was sent to Mintsoft but no Order ID was found in the response. Check Integration Request log.")
		)

	# actual status from Mintsoft, e.g. ONBACKORDER when GFL has no free stock for the items
	order_result = response[0] if isinstance(response, list) and response else response
	order_status = (get_order_status_name(order_result) if isinstance(order_result, dict) else None) or "NEW"

	si.db_set(
		{
			"custom_mintsoft_order_id": order_id,
			"custom_mintsoft_order_status": order_status,
			"custom_mintsoft_dispatch_status": "Sent to Mintsoft",
		},
		notify=True,
	)
	update_sales_order_mintsoft_order_id(si, order_id)
	si.add_comment(
		"Comment",
		_("Order {0} created in Mintsoft with Order Number {1}, Status {2}").format(
			frappe.bold(order_id), order_number, order_status
		),
	)

	# webhook registration must not undo an order that already exists in Mintsoft
	try:
		register_order_webhook(order_id, si.name)
	except Exception as e:
		frappe.clear_last_message()
		if not is_logged(e):
			log_mintsoft_error(
				"Order webhook registration failed (Order {0}): {1}".format(order_id, e), "Sales Invoice", si.name
			)
		si.add_comment(
			"Comment",
			_(
				"Could not register despatch webhook for Mintsoft Order {0}: {1}. Status will update via polling; "
				"use Mintsoft > Re-register Webhook to retry."
			).format(order_id, str(e)),
		)

	return order_id


def build_mintsoft_order_payload(si, settings, order_number, warehouse_id, product_ids):
	address_name = si.shipping_address_name or si.customer_address
	if not address_name:
		frappe.throw(_("Shipping Address or Customer Address is required to create the order in Mintsoft"))
	address = frappe.get_doc("Address", address_name)
	country_code = (frappe.db.get_value("Country", address.country, "code") or "").upper()

	contact_name = (si.contact_display or si.customer_name or "").strip()
	first_name, _sep, last_name = contact_name.partition(" ")

	items = []
	for d in si.items:
		stock_qty = flt(d.stock_qty) or flt(d.qty) * flt(d.conversion_factor or 1)
		if stock_qty != int(stock_qty):
			frappe.throw(
				_("Row {0}: quantity in stock UOM ({1} {2}) must be a whole number for Mintsoft").format(
					d.idx, stock_qty, d.stock_uom
				)
			)
		item = {
			"SKU": d.item_code,
			"Quantity": int(stock_qty),
			# price per stock unit in invoice currency (Mintsoft sets 0 if omitted)
			"UnitPrice": flt(flt(d.net_amount) / stock_qty, 4) if stock_qty else 0,
			"Details": (d.item_name or "")[:250],
		}
		product_id = product_ids.get(d.item_code)
		if product_id:
			item["ProductId"] = frappe.utils.cint(product_id) if str(product_id).isdigit() else product_id
		items.append(item)

	payload = {
		"OrderNumber": order_number,
		"ExternalOrderReference": si.name,
		"WarehouseId": frappe.utils.cint(warehouse_id),
		"CourierService": settings.default_courier_service or "AUTO",
		"CompanyName": si.customer_name,
		"FirstName": first_name or si.customer_name,
		"LastName": last_name,
		"Address1": address.address_line1,
		"Address2": address.address_line2 or "",
		"Town": address.city,
		"County": address.state or "",
		"PostCode": address.pincode or "",
		"Country": country_code or address.country,
		"Email": si.contact_email or address.email_id or "",
		"Phone": si.contact_mobile or address.phone or "",
		"Currency": si.currency,
		"OrderValue": flt(si.grand_total),
		"Comments": "ERPNext Sales Invoice: {0}".format(si.name),
		"OrderItems": items,
	}
	return payload


def get_client_po_no_for_invoice(si):
	"""Client PO number: Sales Invoice po_no (copied from SO), else po_no of the linked Sales Order."""
	if si.get("po_no"):
		return si.po_no.strip()
	for so in {d.sales_order for d in si.items if d.get("sales_order")}:
		po_no = frappe.db.get_value("Sales Order", so, "po_no")
		if po_no:
			return po_no.strip()
	return None


def update_sales_order_mintsoft_order_id(si, order_id):
	"""Keep the Mintsoft Order ID(s) on the Sales Order for reference (comma separated)."""
	for so in {d.sales_order for d in si.items if d.get("sales_order")}:
		existing = frappe.db.get_value("Sales Order", so, "custom_mintsoft_order_id") or ""
		ids = [x.strip() for x in existing.split(",") if x.strip()]
		if order_id not in ids:
			ids.append(order_id)
			frappe.db.set_value("Sales Order", so, "custom_mintsoft_order_id", ", ".join(ids))


def register_order_webhook(order_id, sales_invoice):
	"""Despatched -> ExtraCode1, Cancelled -> ExtraCode2. A new random token per order is sent
	as ExtraCode4; only its hash is stored on the Sales Invoice."""
	token = secrets.token_urlsafe(32)
	url = get_url("/api/method/refteck.mintsoft.order_webhook")
	payload = {
		"Type": "API",
		"SourceOrderId": order_id,
		"Complete": False,
		"ExtraCode1": url + "?event=despatched",
		"ExtraCode2": url + "?event=cancelled",
		"ExtraCode4": token,  # masked in the Integration Request log
	}
	# ASN ConnectActions is PUT in the Swagger spec; same assumed for orders
	make_request(
		"PUT",
		"/Order/{0}/ConnectActions".format(order_id),
		data=payload,
		operation="Register Order Webhook",
		reference_doctype="Sales Invoice",
		reference_name=sales_invoice,
	)
	frappe.db.set_value(
		"Sales Invoice",
		sales_invoice,
		"custom_mintsoft_webhook_token_hash",
		hash_webhook_token(token),
		update_modified=False,
	)


@frappe.whitelist()
@mintsoft_error_log("Re-register Order Webhook")
def reregister_order_webhook(sales_invoice):
	si = frappe.get_doc("Sales Invoice", sales_invoice)
	si.check_permission("write")
	if not si.custom_mintsoft_order_id:
		frappe.throw(_("This Sales Invoice has not been sent to Mintsoft"))
	register_order_webhook(si.custom_mintsoft_order_id, si.name)
	si.add_comment(
		"Comment",
		_("Despatch webhook re-registered in Mintsoft for Order {0} with a new token.").format(
			frappe.bold(si.custom_mintsoft_order_id)
		),
	)
	return si.custom_mintsoft_order_id


# ---------------- order webhook (despatched / cancelled) ----------------


@frappe.whitelist(allow_guest=True, methods=["POST"])
@mintsoft_error_log("Order Webhook")
def order_webhook(event=None):
	"""Mintsoft POSTs the same JSON as GET /api/Order/{id} when the order is despatched
	(ExtraCode1, ?event=despatched) or cancelled (ExtraCode2, ?event=cancelled)."""
	event = (event or frappe.form_dict.get("event") or "").strip().lower()
	log = log_incoming_webhook(
		"Order Webhook ({0})".format(event or "-"), get_sales_invoice_for_mintsoft_order, "Sales Invoice"
	)
	if not log:
		frappe.throw(_("Could not record webhook"))

	if not log.request_id:
		reject_webhook(log, "Order ID not found in webhook payload", "Sales Invoice")

	stored_hash = frappe.db.get_value(
		"Sales Invoice", {"custom_mintsoft_order_id": log.request_id}, "custom_mintsoft_webhook_token_hash"
	)
	if not verify_webhook_token(stored_hash):
		reject_webhook(log, "Invalid or missing webhook token for this order", "Sales Invoice")

	if not frappe.db.get_single_value(SETTINGS_DOCTYPE, "enabled"):
		set_log_status(log, "Cancelled", error="Mintsoft integration is disabled")
		return {"status": "ignored"}

	frappe.enqueue(
		"refteck.mintsoft.process_order_webhook",
		queue="short",
		integration_request=log.name,
		event=event,
		enqueue_after_commit=True,
	)
	return {"status": "queued", "log": log.name}


@mintsoft_error_log("Order Webhook job")
def process_order_webhook(integration_request, event=None):
	frappe.set_user("Administrator")
	log = frappe.get_doc("Integration Request", integration_request)
	try:
		result = process_order_update(json.loads(log.data or "{}"), event=event, source="Webhook")
		set_log_status(log, "Completed", output=result)
	except Exception as e:
		traceback_text = frappe.get_traceback(with_context=True)
		frappe.db.rollback()
		set_log_status(log, "Failed", error=traceback_text)
		log_mintsoft_error(
			"Order Webhook processing failed (Order {0}): {1}".format(log.request_id or "-", e),
			log.reference_doctype,
			log.reference_docname,
			message=traceback_text,
		)
		notify_mintsoft_team(
			subject=_("Mintsoft order webhook failed for Order {0}").format(log.request_id or "-"),
			message=str(e),
			reference_doctype=log.reference_doctype,
			reference_name=log.reference_docname,
		)
	frappe.db.commit()


def process_order_update(order_data, event=None, source="Webhook"):
	"""Update the Sales Invoice from Mintsoft order data (webhook, polling or manual refresh)."""
	order_id = get_id_from_response(order_data)
	if not order_id:
		frappe.throw(_("Order ID not found in Mintsoft data"))

	si_name = frappe.db.get_value("Sales Invoice", {"custom_mintsoft_order_id": order_id}, "name", for_update=True)
	if not si_name:
		frappe.throw(_("No Sales Invoice found for Mintsoft Order {0}").format(order_id))
	si = frappe.get_doc("Sales Invoice", si_name)

	status_name = get_order_status_name(order_data)
	dispatch_status = get_dispatch_status(event, status_name, si.custom_mintsoft_dispatch_status)
	tracking_no = order_data.get("TrackingNumber")
	tracking_url = order_data.get("TrackingURL")

	values = {
		"custom_mintsoft_order_status": status_name or si.custom_mintsoft_order_status,
		"custom_mintsoft_dispatch_status": dispatch_status,
	}
	if tracking_no:
		values["custom_mintsoft_tracking_no"] = tracking_no
	if tracking_url:
		values["custom_mintsoft_tracking_url"] = tracking_url
	if dispatch_status == "Despatched" and not si.custom_mintsoft_despatched_on:
		values["custom_mintsoft_despatched_on"] = now_datetime()

	previous_dispatch_status = si.custom_mintsoft_dispatch_status
	changed = {k: v for k, v in values.items() if (si.get(k) or None) != (v or None)}
	if not changed:
		return {"order": order_id, "changed": False}

	# db_set works on Draft and Submitted invoices without re-running validations
	si.db_set(changed, notify=True)
	si.add_comment(
		"Comment",
		_("Mintsoft Order {0} updated ({1}): Status {2}, Dispatch Status {3}{4}").format(
			frappe.bold(order_id),
			source,
			status_name or "-",
			frappe.bold(dispatch_status),
			", " + _("Tracking No {0}").format(tracking_no) if tracking_no else "",
		),
	)

	if dispatch_status == "Despatched" and previous_dispatch_status != "Despatched" and si.docstatus == 0:
		notify_mintsoft_team(
			subject=_("Goods despatched by GFL for {0}").format(si.name),
			message=_("Mintsoft Order {0} is despatched. Please enter AWB/BOL No and Dispatch Date, then submit the Sales Invoice.").format(order_id),
			reference_doctype="Sales Invoice",
			reference_name=si.name,
		)
	elif dispatch_status == "Cancelled" and previous_dispatch_status != "Cancelled":
		notify_mintsoft_team(
			subject=_("Mintsoft Order {0} cancelled ({1})").format(order_id, si.name),
			message=_("The order was cancelled in Mintsoft."),
			reference_doctype="Sales Invoice",
			reference_name=si.name,
		)

	return {"order": order_id, "changed": True, "values": changed}


def get_order_status_name(order_data):
	status = order_data.get("OrderStatus")
	if isinstance(status, dict):
		status = status.get("Name") or status.get("ExternalName")
	if not status and order_data.get("OrderStatusId"):
		status_id = frappe.utils.cint(order_data.get("OrderStatusId"))
		status = ORDER_STATUS_MAP.get(status_id) or "Status {0}".format(status_id)
	return status


def get_dispatch_status(event, status_name, current):
	if event == "despatched":
		return "Despatched"
	if event == "cancelled":
		return "Cancelled"

	normalized = (status_name or "").replace(" ", "").lower()
	if normalized in DESPATCHED_STATUS_NAMES:
		return "Despatched"
	if normalized in CANCELLED_STATUS_NAMES:
		return "Cancelled"
	if current in (None, "", "Not Sent", "Failed"):
		return "Sent to Mintsoft"
	return current


def get_sales_invoice_for_mintsoft_order(order_id):
	if not order_id:
		return None
	return frappe.db.get_value("Sales Invoice", {"custom_mintsoft_order_id": order_id}, "name")


@frappe.whitelist()
@mintsoft_error_log("Refresh Order Status")
def refresh_mintsoft_order_status(sales_invoice):
	"""'Refresh Mintsoft Status' button: GET /api/Order/{id} and apply it."""
	si = frappe.get_doc("Sales Invoice", sales_invoice)
	si.check_permission("read")
	if not si.custom_mintsoft_order_id:
		frappe.throw(_("This Sales Invoice has not been sent to Mintsoft"))

	order_data = make_request(
		"GET",
		"/Order/{0}".format(si.custom_mintsoft_order_id),
		operation="Get Order (Manual Refresh)",
		reference_doctype="Sales Invoice",
		reference_name=si.name,
	)
	return process_order_update(order_data, source="Manual Refresh")


@mintsoft_error_log("Order Polling (scheduler)")
def sync_open_orders():
	"""Hourly fallback for missed despatch webhooks."""
	settings = frappe.get_cached_doc(SETTINGS_DOCTYPE)
	if not (settings.enabled and settings.enable_status_polling):
		return

	invoices = frappe.get_all(
		"Sales Invoice",
		filters={
			"docstatus": ["<", 2],
			"custom_mintsoft_order_id": ["is", "set"],
			"custom_mintsoft_dispatch_status": "Sent to Mintsoft",
		},
		fields=["name", "custom_mintsoft_order_id"],
	)
	# polling failures go to Error Log only (no email), or every outage would email
	# the team every hour for each open document
	frappe.flags.mintsoft_polling = True
	try:
		for inv in invoices:
			order_data = None
			try:
				order_data = make_request(
					"GET",
					"/Order/{0}".format(inv.custom_mintsoft_order_id),
					operation="Get Order (Polling)",
					reference_doctype="Sales Invoice",
					reference_name=inv.name,
				)
				process_order_update(order_data, source="Polling")
				frappe.db.commit()
			except Exception as e:
				traceback_text = frappe.get_traceback(with_context=True)
				frappe.db.rollback()
				frappe.clear_last_message()
				if not is_logged(e):  # API errors are already logged by make_request
					log_mintsoft_error(
						"Order Polling failed (Order {0}): {1}".format(inv.custom_mintsoft_order_id, e),
						"Sales Invoice",
						inv.name,
						message=traceback_text,
					)
				if order_data is not None:
					create_request_log(
						data=order_data,
						service_name=SERVICE_NAME,
						status="Failed",
						request_description="Process Order (Polling)",
						request_id=inv.custom_mintsoft_order_id,
						error=traceback_text,
						reference_doctype="Sales Invoice",
						reference_docname=inv.name,
					)
	finally:
		frappe.flags.mintsoft_polling = False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def get_client_po_no(po):
	"""Client PO number: PO.custom_customer_po_no, else po_no of the linked Sales Order."""
	if po.get("custom_customer_po_no"):
		return po.custom_customer_po_no.strip()

	sales_orders = {d.sales_order for d in po.items if d.get("sales_order")}
	for so in sales_orders:
		po_no = frappe.db.get_value("Sales Order", so, "po_no")
		if po_no:
			return po_no.strip()
	return None


def get_sent_qty_map(po):
	"""{PO Item name: qty already sent to Mintsoft in earlier ASNs}"""
	sent = {}
	for row in po.get("custom_asn_details") or []:
		if row.sync_status != "Sent" or not row.asn_items_json:
			continue
		for d in json.loads(row.asn_items_json):
			sent[d["po_item"]] = flt(sent.get(d["po_item"])) + flt(d.get("qty"))
	return sent


def notify_mintsoft_team(subject, message, reference_doctype=None, reference_name=None, is_failure=False):
	"""Email the alert to every address in Settings > Notification Emails. Never raises.

	is_failure: technical failures (API error, automatic PR failed). These are not emailed
	during the hourly polling run; they are in Error Log / Integration Request only.

	The email is queued (Email Queue, sent by the scheduler from the default outgoing Email
	Account) and linked to the document, so it also shows on its timeline."""
	if is_failure and frappe.flags.mintsoft_polling:
		return
	try:
		from refteck.refteck.doctype.mintsoft_integration_setting_rt.mintsoft_integration_setting_rt import (
			parse_notification_emails,
		)

		recipients = parse_notification_emails(
			frappe.db.get_single_value(SETTINGS_DOCTYPE, "notification_emails")
		)
		if not recipients:
			return

		subject = str(subject or "")
		if not subject.lower().startswith("mintsoft"):
			subject = ERROR_TITLE_PREFIX + subject

		body = "<p>{0}</p>".format(message or "")
		if reference_doctype and reference_name:
			body += "<p>{0}: <a href=\"{1}\">{2}</a></p>".format(
				_(reference_doctype),
				frappe.utils.get_url_to_form(reference_doctype, reference_name),
				frappe.utils.escape_html(reference_name),
			)

		frappe.sendmail(
			recipients=recipients,
			subject=subject,
			message=body,
			reference_doctype=reference_doctype,
			reference_name=reference_name,
		)
	except Exception:
		log_mintsoft_error("Notification failed: {0}".format(subject), reference_doctype, reference_name)
