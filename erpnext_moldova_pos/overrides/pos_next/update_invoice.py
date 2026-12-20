import json

import frappe
from pos_next.api.invoices import update_invoice as original_method

from erpnext_moldova_pos.services.order_payments import payments_from_update, remember
from erpnext_moldova_pos.services.pos_fiscal_receipt_service import (
	cart_key_for_invoice,
	draft_name_for_update,
	inflight_sale_call,
)


@frappe.whitelist()
def update_invoice(data):
	"""Keep Sales Order tender. The draft itself cannot store payment rows.

	A retry of the same unfinished sale reuses the draft stored on its receipt.
	While that sale call is still Pending or Sent, the draft and its payments stay as queued.
	A different cart does not receive the previous sale's draft.
	"""

	parsed = json.loads(data) if isinstance(data, str) else dict(data or {})
	doctype, existing_name, payments = payments_from_update(parsed)
	if doctype != "Sales Order" and parsed.get("pos_profile"):
		station = frappe.db.get_value("POS Profile", parsed.get("pos_profile"), "pos_station")
		if station:
			held = _held_draft(parsed)
			if held:
				return held
			if not parsed.get("name"):
				draft = draft_name_for_update(parsed)
				if draft and frappe.db.get_value("Sales Invoice", draft, "docstatus") == 0:
					parsed["name"] = draft
			elif parsed.get("name"):
				_drop_foreign_draft(parsed)

	result = original_method(parsed)
	if doctype == "Sales Order" and isinstance(result, dict):
		remember(result.get("name") or existing_name, payments)
	return result


def _held_draft(data: dict):
	"""Return the queued draft unchanged. The station already has the old payments."""

	receipt = None
	receipt_name = data.get("fiscal_receipt")
	if receipt_name and frappe.db.exists("POS Fiscal Receipt", receipt_name):
		receipt = frappe.get_doc("POS Fiscal Receipt", receipt_name)
	elif data.get("name"):
		found = frappe.db.get_value(
			"POS Fiscal Receipt",
			{"sales_invoice": data.get("name"), "status": "Open"},
			"name",
		)
		if found:
			receipt = frappe.get_doc("POS Fiscal Receipt", found)
	if not receipt:
		found_draft = draft_name_for_update(data)
		if found_draft:
			found = frappe.db.get_value(
				"POS Fiscal Receipt",
				{"sales_invoice": found_draft, "status": "Open"},
				"name",
			)
			if found:
				receipt = frappe.get_doc("POS Fiscal Receipt", found)
	if not receipt or receipt.cart_key != cart_key_for_invoice(data):
		return None
	if not inflight_sale_call(receipt.name):
		return None
	draft = receipt.sales_invoice or data.get("name")
	if not draft or not frappe.db.exists("Sales Invoice", draft):
		return None
	return frappe.get_doc("Sales Invoice", draft).as_dict()


def _drop_foreign_draft(data: dict) -> None:
	"""A named draft stays only when it belongs to this cart."""

	name = data.get("name")
	if not name or not frappe.db.exists("Sales Invoice", name):
		data.pop("name", None)
		return
	if frappe.db.get_value("Sales Invoice", name, "docstatus") == 1:
		return
	receipt_name = frappe.db.get_value(
		"POS Fiscal Receipt",
		{"sales_invoice": name},
		"name",
		order_by="creation desc",
	)
	if not receipt_name:
		return
	receipt = frappe.get_doc("POS Fiscal Receipt", receipt_name)
	if receipt.cart_key and receipt.cart_key != cart_key_for_invoice(data):
		data.pop("name", None)
