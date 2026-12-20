"""Close a printed fiscal sale once. Cashier wait, late Completed, and Desk use this."""

import frappe
from frappe import _
from frappe.utils import cint, flt

from erpnext_moldova_pos.services.pos_call_service import as_dict
from erpnext_moldova_pos.services.pos_command_payload import PAYMENT_METHODS, UNKNOWN_PAYMENT, payment_method
from erpnext_moldova_pos.services.pos_fiscal_receipt_service import finish_invoice


def complete_printed_sale(receipt_name: str, *, desk_user: bool = False) -> dict:
	"""Submit the draft stored on this receipt and mark the receipt Invoiced.

	The cashier path and the late handler switch to POS Opening Shift.user.
	Desk completion stays as the user who started it. A second call returns
	the invoice that is already submitted.
	"""

	frappe.db.sql(
		"SELECT name FROM `tabPOS Fiscal Receipt` WHERE name=%s FOR UPDATE",
		(receipt_name,),
	)
	frappe.clear_document_cache("POS Fiscal Receipt", receipt_name)
	receipt = frappe.get_doc("POS Fiscal Receipt", receipt_name)
	invoice_name = receipt.sales_invoice
	if not invoice_name:
		frappe.throw(_("POS Fiscal Receipt {0} has no Sales Invoice.").format(receipt_name))

	call = _latest_sale_call(receipt.name)
	unknown = unknown_snapshot_methods(receipt, as_dict(call.result) if call else None)
	if unknown:
		log_unknown_methods(receipt, unknown, call.name if call else None)
		frappe.throw(
			_("POS Fiscal Receipt {0} has a payment method that is not on the closed list.").format(
				receipt_name
			),
			title=_("POS Station"),
		)

	docstatus = cint(frappe.db.get_value("Sales Invoice", invoice_name, "docstatus"))
	if docstatus == 1:
		_link_finished_sale(receipt, invoice_name)
		return invoice_payload(invoice_name)

	previous_user = frappe.session.user
	cashier = None if desk_user else shift_cashier(receipt)
	try:
		if cashier and cashier != previous_user:
			frappe.set_user(cashier)
		_submit_draft(invoice_name)
		_link_finished_sale(receipt, invoice_name)
		return invoice_payload(invoice_name)
	except Exception:
		# The other closer may have submitted the same draft first.
		frappe.db.rollback()
		if cint(frappe.db.get_value("Sales Invoice", invoice_name, "docstatus")) == 1:
			receipt = frappe.get_doc("POS Fiscal Receipt", receipt_name)
			_link_finished_sale(receipt, invoice_name)
			return invoice_payload(invoice_name)
		frappe.log_error(
			title="POS sale submit failed",
			message=frappe.get_traceback(),
		)
		raise
	finally:
		if frappe.session.user != previous_user:
			frappe.set_user(previous_user)


def shift_cashier(receipt) -> str | None:
	if not receipt.pos_opening_shift:
		return None
	return frappe.db.get_value("POS Opening Shift", receipt.pos_opening_shift, "user")


def unknown_snapshot_methods(receipt, result=None) -> list[str]:
	"""Unknown methods from the structured receipt snapshot. raw is not read."""

	found = []
	for row in receipt.get("payments") or []:
		method = str(row.get("payment_type") or "").strip()
		if method and method not in PAYMENT_METHODS:
			found.append(method)
	payload = as_dict(result) if result is not None else {}
	device = payload.get("receipt") if isinstance(payload.get("receipt"), dict) else {}
	for row in device.get("payments") or []:
		if not isinstance(row, dict):
			continue
		if payment_method(row) == UNKNOWN_PAYMENT:
			found.append(str(row.get("method") or UNKNOWN_PAYMENT))
	# Keep order, drop duplicates.
	unique = []
	for method in found:
		if method not in unique:
			unique.append(method)
	return unique


def log_unknown_methods(receipt, methods: list[str], pos_call: str | None = None) -> None:
	call_name = pos_call or receipt.pos_call
	frappe.log_error(
		title="POS receipt payment method is unknown",
		message=(
			f"POS Fiscal Receipt: {receipt.name}\n"
			f"POS Call: {call_name or '—'}\n"
			f"uid: {receipt.uid or '—'}\n"
			f"method: {', '.join(methods)}"
		),
	)


def invoice_payload(invoice_name: str) -> dict:
	invoice = frappe.get_doc("Sales Invoice", invoice_name)
	return {
		"name": invoice.name,
		"status": invoice.docstatus,
		"grand_total": invoice.grand_total,
		"total": invoice.total,
		"net_total": invoice.net_total,
		"outstanding_amount": invoice.outstanding_amount,
		"paid_amount": invoice.paid_amount,
		"change_amount": invoice.change_amount,
	}


def sale_state(fiscal_receipt: str | None = None, sales_invoice: str | None = None) -> dict:
	receipt = _receipt_for_state(fiscal_receipt, sales_invoice)
	if not receipt:
		return {"found": False}
	invoice_name = receipt.sales_invoice
	docstatus = (
		cint(frappe.db.get_value("Sales Invoice", invoice_name, "docstatus")) if invoice_name else None
	)
	call = _latest_sale_call(receipt.name)
	call_status = call.status if call else None
	message = _state_message(receipt, docstatus, call)
	return {
		"found": True,
		"fiscal_receipt": receipt.name,
		"status": receipt.status,
		"sales_invoice": invoice_name,
		"docstatus": docstatus,
		"sale_status": call_status,
		"pos_call": call.name if call else None,
		"message": message,
	}


def payments_match_receipt(invoice, receipt) -> bool:
	invoice_rows = _payment_pairs(
		(row.mode_of_payment, row.amount) for row in (invoice.get("payments") or []) if flt(row.amount)
	)
	receipt_rows = _payment_pairs(_receipt_payment_pairs(receipt))
	if not invoice_rows:
		return False
	paid = sum(amount for _mode, amount in invoice_rows)
	total = flt(invoice.grand_total or invoice.rounded_total)
	if paid + 0.009 < total:
		return False
	return invoice_rows == receipt_rows


def receipt_matches_invoice(receipt, invoice) -> bool:
	if abs(flt(receipt.grand_total) - flt(invoice.grand_total)) > 0.009:
		return False
	if abs(flt(_receipt_tax(receipt)) - flt(invoice.total_taxes_and_charges)) > 0.05:
		return False
	return _qty_price_rows(receipt) == _invoice_qty_price_rows(invoice)


def candidate_receipts(invoice) -> list[dict]:
	rows = frappe.get_all(
		"POS Fiscal Receipt",
		filters={"status": ["in", ["Registered", "Unreconciled"]]},
		fields=["name", "status", "grand_total", "sales_invoice"],
		order_by="creation desc",
		limit=50,
	)
	matched = []
	for row in rows:
		if row.sales_invoice and row.sales_invoice != invoice.name:
			linked_status = cint(frappe.db.get_value("Sales Invoice", row.sales_invoice, "docstatus"))
			if linked_status == 1:
				continue
		receipt = frappe.get_doc("POS Fiscal Receipt", row.name)
		if receipt_matches_invoice(receipt, invoice):
			matched.append(
				{"name": receipt.name, "status": receipt.status, "grand_total": receipt.grand_total}
			)
	return matched


def actualize_invoice_payments(invoice_name: str, receipt_name: str) -> dict:
	invoice = frappe.get_doc("Sales Invoice", invoice_name)
	receipt = frappe.get_doc("POS Fiscal Receipt", receipt_name)
	rows = []
	for mode, amount in _receipt_payment_pairs(receipt):
		if not mode:
			frappe.throw(
				_("POS Fiscal Receipt {0} has a payment without Mode of Payment.").format(receipt_name)
			)
		account = _payment_account(mode, invoice.company)
		rows.append({"mode_of_payment": mode, "amount": amount, "account": account})
	if invoice.docstatus == 0:
		invoice.set("payments", [])
		for row in rows:
			invoice.append("payments", row)
		invoice.flags.ignore_permissions = True
		invoice.save()
	elif invoice.docstatus == 1:
		_replace_submitted_payments(invoice, rows)
	else:
		frappe.throw(_("Sales Invoice {0} cannot be updated.").format(invoice_name))
	return invoice_payload(invoice_name)


def link_submitted_invoice(invoice_name: str, receipt_name: str) -> dict:
	frappe.db.sql(
		"SELECT name FROM `tabPOS Fiscal Receipt` WHERE name=%s FOR UPDATE",
		(receipt_name,),
	)
	receipt = frappe.get_doc("POS Fiscal Receipt", receipt_name)
	call = _latest_sale_call(receipt.name)
	unknown = unknown_snapshot_methods(receipt, as_dict(call.result) if call else None)
	if unknown:
		log_unknown_methods(receipt, unknown, call.name if call else None)
		frappe.throw(
			_("POS Fiscal Receipt {0} has a payment method that is not on the closed list.").format(
				receipt_name
			)
		)
	frappe.db.set_value(
		"POS Fiscal Receipt",
		receipt_name,
		{"sales_invoice": invoice_name, "status": "Invoiced"},
		update_modified=True,
	)
	if receipt.pos_call:
		frappe.db.set_value("POS Call", receipt.pos_call, "invoice_name", invoice_name, update_modified=False)
	return invoice_payload(invoice_name)


def _submit_draft(invoice_name: str) -> None:
	from erpnext.controllers.stock_controller import StockController

	invoice = frappe.get_doc("Sales Invoice", invoice_name)
	invoice.flags.ignore_permissions = True
	frappe.flags.ignore_account_permission = True
	original = StockController.make_sl_entries

	def allow_negative(self, sl_entries, allow_negative_stock=False, via_landed_cost_voucher=False):
		return original(
			self,
			sl_entries,
			allow_negative_stock=True,
			via_landed_cost_voucher=via_landed_cost_voucher,
		)

	StockController.make_sl_entries = allow_negative
	try:
		invoice.submit()
	finally:
		StockController.make_sl_entries = original


def _link_finished_sale(receipt, invoice_name: str) -> None:
	finish_invoice(receipt.name, invoice_name, unreconciled=False, doctype="Sales Invoice")
	call_name = receipt.pos_call or frappe.db.get_value(
		"POS Call",
		{
			"command": "sale",
			"pos_fiscal_receipt": receipt.name,
			"status": ["!=", "Canceled"],
		},
		"name",
		order_by="creation desc",
	)
	if call_name:
		frappe.db.set_value("POS Call", call_name, "invoice_name", invoice_name, update_modified=False)


def _receipt_for_state(fiscal_receipt: str | None, sales_invoice: str | None):
	if fiscal_receipt and frappe.db.exists("POS Fiscal Receipt", fiscal_receipt):
		return frappe.get_doc("POS Fiscal Receipt", fiscal_receipt)
	if sales_invoice:
		name = frappe.db.get_value(
			"POS Fiscal Receipt",
			{"sales_invoice": sales_invoice},
			"name",
			order_by="creation desc",
		)
		if name:
			return frappe.get_doc("POS Fiscal Receipt", name)
	return None


def _latest_sale_call(receipt_name: str):
	name = frappe.db.get_value(
		"POS Call",
		{
			"command": "sale",
			"pos_fiscal_receipt": receipt_name,
			"status": ["!=", "Canceled"],
		},
		"name",
		order_by="creation desc",
	)
	if not name:
		return None
	return frappe.get_doc("POS Call", name)


def _state_message(receipt, docstatus, call) -> str:
	if receipt.status == "Invoiced" or docstatus == 1:
		return _("The receipt was printed and the sale was submitted.")
	if receipt.status == "Registered" and docstatus == 0:
		return _("The receipt was printed, but the sale is not closed in ERP.")
	if receipt.status == "Rejected":
		from erpnext_moldova_pos.services.pos_call_failure import failure_message

		result = as_dict(call.result) if call else {}
		return failure_message(_("the sale"), call.status if call else "Failed", result)
	if call and call.status in ("Pending", "Sent"):
		return _("The receipt is being sent to the terminal and printed. Please wait.")
	if call and call.status == "Canceled":
		return _("The previous terminal call was cancelled. Repeat the payment.")
	return _("The POS station did not answer in time for {0}.").format(_("the sale"))


def _payment_pairs(rows) -> list[tuple]:
	pairs = [(str(mode or ""), flt(amount, 2)) for mode, amount in rows if flt(amount)]
	return sorted(pairs)


def _receipt_payment_pairs(receipt) -> list[tuple]:
	pairs = []
	for row in receipt.get("payments") or []:
		mode = row.get("mode_of_payment") or _mode_for_method(row.get("payment_type"))
		pairs.append((mode, flt(row.get("amount"))))
	return pairs


def _mode_for_method(method: str | None) -> str | None:
	if not method or method == UNKNOWN_PAYMENT:
		return None
	return frappe.db.get_value("Mode of Payment", {"pos_method": method}, "name")


def _receipt_tax(receipt) -> float:
	return sum(flt(row.vat_amount) for row in (receipt.get("taxes") or []))


def _qty_price_rows(receipt) -> list[tuple]:
	rows = [(flt(row.qty, 3), flt(row.rate, 2)) for row in (receipt.get("items") or [])]
	return sorted(rows)


def _invoice_qty_price_rows(invoice) -> list[tuple]:
	rows = [(flt(row.qty, 3), flt(row.rate, 2)) for row in (invoice.get("items") or [])]
	return sorted(rows)


def _payment_account(mode: str, company: str) -> str | None:
	return frappe.db.get_value(
		"Mode of Payment Account",
		{"parent": mode, "company": company},
		"default_account",
	)


def _replace_submitted_payments(invoice, rows: list[dict]) -> None:
	frappe.db.delete("Sales Invoice Payment", {"parent": invoice.name, "parenttype": "Sales Invoice"})
	paid = 0.0
	for index, row in enumerate(rows, start=1):
		paid += flt(row["amount"])
		child = frappe.get_doc(
			{
				"doctype": "Sales Invoice Payment",
				"parent": invoice.name,
				"parenttype": "Sales Invoice",
				"parentfield": "payments",
				"idx": index,
				"mode_of_payment": row["mode_of_payment"],
				"amount": row["amount"],
				"base_amount": flt(row["amount"]) * flt(invoice.conversion_rate or 1),
				"account": row.get("account"),
			}
		)
		child.insert(ignore_permissions=True)
	outstanding = flt(invoice.grand_total) - paid - flt(invoice.total_advance) - flt(invoice.write_off_amount)
	frappe.db.set_value(
		"Sales Invoice",
		invoice.name,
		{
			"paid_amount": paid,
			"base_paid_amount": paid * flt(invoice.conversion_rate or 1),
			"outstanding_amount": outstanding,
		},
		update_modified=True,
	)
