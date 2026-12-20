import json

import frappe
from pos_next.api.invoices import update_invoice as original_method

from erpnext_moldova_pos.services.order_payments import payments_from_update, remember
from erpnext_moldova_pos.services.pos_fiscal_receipt_service import (
	cart_key_for_invoice,
	draft_name_for_update,
	lock_fiscal_receipt,
	prepare_sale_payment_change,
)


@frappe.whitelist()
def update_invoice(data):
	"""Keep Sales Order tender. The draft itself cannot store payment rows.

	A retry of the same unfinished sale reuses the draft stored on its receipt.
	While that sale call is still Sent, or still Pending with the same tender,
	the draft stays as queued. A Pending call with a different tender is cancelled
	and the same draft is rewritten. A different cart does not receive the previous
	sale's draft.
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
	"""Return the queued draft when the tender is unchanged. Rewrite it when Pending and the tender changed."""

	receipt = _open_receipt_for_update(data)
	if not receipt:
		return None
	draft = receipt.sales_invoice or data.get("name")
	if not draft or not frappe.db.exists("Sales Invoice", draft):
		return None
	prepared = prepare_sale_payment_change(receipt, data)
	if prepared.get("replaced"):
		return None
	if prepared.get("call"):
		return frappe.get_doc("Sales Invoice", draft).as_dict()
	return None


def _open_receipt_for_update(data: dict):
	receipt = None
	receipt_name = data.get("fiscal_receipt")
	if receipt_name and frappe.db.exists("POS Fiscal Receipt", receipt_name):
		lock_fiscal_receipt(receipt_name)
		frappe.clear_document_cache("POS Fiscal Receipt", receipt_name)
		receipt = frappe.get_doc("POS Fiscal Receipt", receipt_name)
	elif data.get("name"):
		found = frappe.db.get_value(
			"POS Fiscal Receipt",
			{"sales_invoice": data.get("name"), "status": "Open"},
			"name",
		)
		if found:
			lock_fiscal_receipt(found)
			frappe.clear_document_cache("POS Fiscal Receipt", found)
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
				lock_fiscal_receipt(found)
				frappe.clear_document_cache("POS Fiscal Receipt", found)
				receipt = frappe.get_doc("POS Fiscal Receipt", found)
	if not receipt or receipt.cart_key != cart_key_for_invoice(data):
		return None
	if receipt.status != "Open":
		return None
	return receipt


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
