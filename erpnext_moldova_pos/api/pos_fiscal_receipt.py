import frappe
from frappe import _
from frappe.utils import cint, flt

from erpnext_moldova_pos.services.pos_fiscal_receipt_service import (
	cancel_receipt,
	enqueue_one,
	mark_printed,
)
from erpnext_moldova_pos.services.pos_sale_cycle import (
	actualize_invoice_payments,
	candidate_receipts,
	complete_printed_sale,
	link_submitted_invoice,
	payments_match_receipt,
	sale_state,
)


@frappe.whitelist()
def cancel_fiscal_receipt(fiscal_receipt: str):
	"""Cashier confirmed the terminal did not print this receipt."""

	cancel_receipt(fiscal_receipt)
	return {"fiscal_receipt": fiscal_receipt, "status": "Rejected"}


@frappe.whitelist()
def confirm_fiscal_receipt_printed(fiscal_receipt: str, invoice=None, data=None):
	"""Cashier confirmed the receipt printed. Submit the invoice without a new fiscal sale."""

	mark_printed(fiscal_receipt)
	if invoice is None:
		frappe.throw("Invoice is required to close the sale")
	from erpnext_moldova_pos.overrides.pos_next.submit_invoice import submit_invoice

	return submit_invoice(invoice=invoice, data=data)


@frappe.whitelist()
def request_reconcile(fiscal_receipt: str, receipt_number: str | None = None, mev_id: str | None = None, shift_id: str | None = None):
	"""Ask the station for the shift receipt list and match this document again."""

	return enqueue_one(
		fiscal_receipt,
		receipt_number=receipt_number,
		mev_id=mev_id,
		shift_id=shift_id,
	)


@frappe.whitelist()
def get_sale_state(fiscal_receipt: str | None = None, sales_invoice: str | None = None):
	"""Cashier view of one unfinished sale: receipt, draft, and sale call."""

	return sale_state(fiscal_receipt, sales_invoice)


@frappe.whitelist()
def get_sale_cycle_options(sales_invoice: str):
	invoice = _pos_invoice(sales_invoice)
	receipt = _linked_receipt(invoice.name)
	return {
		"sales_invoice": invoice.name,
		"docstatus": invoice.docstatus,
		"fiscal_receipt": receipt.name if receipt else None,
		"payments_match": bool(receipt and payments_match_receipt(invoice, receipt)),
		"needs_payment_actualize": _needs_payment_actualize(invoice, receipt),
		"candidates": [] if receipt else candidate_receipts(invoice),
		"can_complete": _can_complete(invoice, receipt),
	}


@frappe.whitelist()
def complete_sale_cycle(sales_invoice: str, fiscal_receipt: str | None = None):
	"""Finish a POS sale from Desk as the user who started the action."""

	invoice = _pos_invoice(sales_invoice)
	receipt = _linked_receipt(invoice.name)
	if not receipt:
		if not fiscal_receipt:
			frappe.throw(_("Select a printed POS Fiscal Receipt for this invoice."))
		receipt = frappe.get_doc("POS Fiscal Receipt", fiscal_receipt)
		if receipt.status not in ("Registered", "Unreconciled"):
			frappe.throw(_("POS Fiscal Receipt {0} cannot close this sale.").format(receipt.name))
	if not payments_match_receipt(invoice, receipt):
		frappe.throw(
			_("Payments do not match the receipt. Actualize payments from the receipt first."),
			title=_("POS Station"),
		)
	if invoice.docstatus == 0:
		if receipt.sales_invoice and receipt.sales_invoice != invoice.name:
			frappe.throw(_("POS Fiscal Receipt {0} belongs to another invoice.").format(receipt.name))
		if not receipt.sales_invoice:
			frappe.db.set_value(
				"POS Fiscal Receipt",
				receipt.name,
				"sales_invoice",
				invoice.name,
				update_modified=False,
			)
		return complete_printed_sale(receipt.name, desk_user=True)
	if invoice.docstatus == 1:
		return link_submitted_invoice(invoice.name, receipt.name)
	frappe.throw(_("Sales Invoice {0} cannot close this sale.").format(invoice.name))


@frappe.whitelist()
def actualize_payments_from_receipt(sales_invoice: str, fiscal_receipt: str | None = None):
	invoice = _pos_invoice(sales_invoice)
	receipt = _linked_receipt(invoice.name)
	if not receipt:
		if not fiscal_receipt:
			frappe.throw(_("Select a printed POS Fiscal Receipt for this invoice."))
		receipt = frappe.get_doc("POS Fiscal Receipt", fiscal_receipt)
	return actualize_invoice_payments(invoice.name, receipt.name)


def _pos_invoice(name: str):
	invoice = frappe.get_doc("Sales Invoice", name)
	if not cint(invoice.is_pos):
		frappe.throw(_("Sales Invoice {0} is not a POS invoice.").format(name))
	return invoice


def _linked_receipt(invoice_name: str):
	name = frappe.db.get_value(
		"POS Fiscal Receipt",
		{"sales_invoice": invoice_name, "status": ["!=", "Rejected"]},
		"name",
		order_by="creation desc",
	)
	if not name:
		name = frappe.db.get_value(
			"POS Fiscal Receipt",
			{"sales_invoice": invoice_name},
			"name",
			order_by="creation desc",
		)
	if not name:
		return None
	return frappe.get_doc("POS Fiscal Receipt", name)


def _needs_payment_actualize(invoice, receipt) -> bool:
	if invoice.docstatus not in (0, 1):
		return False
	paid = sum(flt(row.amount) for row in (invoice.payments or []))
	if not invoice.payments or paid + 0.009 < flt(invoice.grand_total):
		return True
	if receipt and not payments_match_receipt(invoice, receipt):
		return True
	return False


def _can_complete(invoice, receipt) -> bool:
	if invoice.docstatus == 0:
		return True
	if invoice.docstatus == 1 and not receipt:
		return True
	if invoice.docstatus == 1 and receipt and receipt.status != "Invoiced":
		return True
	return False
