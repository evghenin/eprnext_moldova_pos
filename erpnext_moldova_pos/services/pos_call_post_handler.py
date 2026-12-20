import json

import frappe
from frappe import _
from frappe.utils import flt

from erpnext_moldova_pos.services.pos_call_service import as_dict


def handle_pos_call_result(pos_call):
    """
    Entry point for domain-level POS Call result handling.
    Called after POS Call is completed (success or failure).
    """

    pos_call_doc = frappe.get_doc("POS Call", pos_call)

    handlers = {
        "open_shift": handle_open_shift_result,
        "sale": handle_sale_result,
        "list_shifts": handle_list_shifts_result,
        "list_shift_receipts": handle_list_shift_receipts_result,
        "get_receipt": handle_get_receipt_result,
    }

    handler = handlers.get(pos_call_doc.command)
    if handler:
        handler(pos_call)


def handle_sale_result(pos_call):
    pos_call_doc = frappe.get_doc("POS Call", pos_call)
    if not pos_call_doc.pos_fiscal_receipt:
        return
    from erpnext_moldova_pos.services.pos_fiscal_receipt_service import mark_registered, mark_rejected
    from erpnext_moldova_pos.services.pos_call_service import as_dict
    from erpnext_moldova_pos.services.pos_sale_cycle import (
        complete_printed_sale,
        log_unknown_methods,
        unknown_snapshot_methods,
    )

    if pos_call_doc.status == "Failed":
        mark_rejected(pos_call_doc.pos_fiscal_receipt)
        return
    if pos_call_doc.status != "Completed":
        return

    mark_registered(pos_call_doc.pos_fiscal_receipt, as_dict(pos_call_doc.result))
    # Keep Registered even if the later submit fails. The station result is already committed.
    frappe.db.commit()
    receipt = frappe.get_doc("POS Fiscal Receipt", pos_call_doc.pos_fiscal_receipt)
    unknown = unknown_snapshot_methods(receipt, as_dict(pos_call_doc.result))
    if unknown:
        log_unknown_methods(receipt, unknown, pos_call_doc.name)
        return
    if not receipt.sales_invoice:
        return
    try:
        complete_printed_sale(receipt.name)
    except Exception:
        frappe.db.rollback()
        frappe.log_error(title="POS sale close failed", message=frappe.get_traceback())


def handle_list_shifts_result(pos_call):
    from erpnext_moldova_pos.services.pos_fiscal_receipt_service import apply_shift_list

    pos_call_doc = frappe.get_doc("POS Call", pos_call)
    apply_shift_list(pos_call_doc.name, pos_call_doc.status == "Completed")


def handle_list_shift_receipts_result(pos_call):
    from erpnext_moldova_pos.services.pos_fiscal_receipt_service import apply_shift_receipts

    pos_call_doc = frappe.get_doc("POS Call", pos_call)
    apply_shift_receipts(pos_call_doc.name, pos_call_doc.status == "Completed")


def handle_get_receipt_result(pos_call):
    from erpnext_moldova_pos.services.pos_fiscal_receipt_service import apply_receipt_detail
    from erpnext_moldova_pos.services.pos_service_receipt_service import apply_terminal_refresh

    pos_call_doc = frappe.get_doc("POS Call", pos_call)
    from erpnext_moldova_pos.services.pos_sale_cycle import log_unknown_methods, unknown_snapshot_methods

    known = _sale_payments_known(pos_call_doc)
    if pos_call_doc.status == "Completed" and not known and pos_call_doc.pos_fiscal_receipt:
        receipt = frappe.get_doc("POS Fiscal Receipt", pos_call_doc.pos_fiscal_receipt)
        unknown = unknown_snapshot_methods(receipt, as_dict(pos_call_doc.result))
        log_unknown_methods(receipt, unknown or ["UNKNOWN_PAYMENT"], pos_call_doc.name)
        apply_terminal_refresh(pos_call_doc.name, False)
        return
    completed = pos_call_doc.status == "Completed" and known
    apply_receipt_detail(pos_call_doc.name, completed)
    apply_terminal_refresh(pos_call_doc.name, completed)


def _sale_payments_known(pos_call_doc) -> bool:
    from erpnext_moldova_pos.services.pos_call_service import as_dict
    from erpnext_moldova_pos.services.pos_command_payload import UNKNOWN_PAYMENT, payment_method

    receipt = as_dict(pos_call_doc.result).get("receipt") or {}
    payments = receipt.get("payments")
    if not isinstance(payments, list):
        return True
    return all(
        payment_method(row) != UNKNOWN_PAYMENT for row in payments if isinstance(row, dict)
    )


def handle_open_shift_result(pos_call):
    """Create POS Opening Shift only after the terminal reports Completed."""

    pos_call_doc = frappe.get_doc("POS Call", pos_call)
    if pos_call_doc.status != "Completed":
        return
    ensure_opening_shift(pos_call)


def ensure_opening_shift(pos_call_name: str) -> str | None:
    """Create and bind POS Opening Shift for a Completed open_shift.

    Idempotent: a second caller waits on the row lock and returns the existing
    link. The document is written as the cashier stored on the call, because
    push_result runs as the station service user.
    """

    frappe.db.sql(
        "SELECT name FROM `tabPOS Call` WHERE name=%s FOR UPDATE",
        (pos_call_name,),
    )
    frappe.clear_document_cache("POS Call", pos_call_name)
    pos_call_doc = frappe.get_doc("POS Call", pos_call_name)

    if pos_call_doc.command != "open_shift":
        return None
    if pos_call_doc.opening_shift_reference_name:
        return pos_call_doc.opening_shift_reference_name
    if pos_call_doc.status != "Completed":
        return None

    context = opening_context(pos_call_doc)
    cashier = context.get("cashier")
    pos_profile = context.get("pos_profile")
    company = context.get("company")
    if not cashier or not pos_profile or not company:
        frappe.throw(_("Opening context is missing on POS Call {0}.").format(pos_call_name))

    previous_user = frappe.session.user
    try:
        if cashier != previous_user:
            frappe.set_user(cashier)

        from pos_next.api.shifts import check_opening_shift
        from pos_next.api.shifts import create_opening_shift as original_method
        from erpnext_moldova_pos.services.pos_service_receipt_service import (
            post_opening_cash_deposit,
        )

        existing = check_opening_shift(cashier)
        if existing:
            shift = existing["pos_opening_shift"]
            if opening_shift_matches(
                shift,
                cashier=cashier,
                pos_profile=pos_profile,
                company=company,
                balance_details=context.get("balance_details"),
                sales_persons=context.get("sales_persons"),
            ):
                _bind_opening_shift(pos_call_name, shift.name)
                post_opening_cash_deposit(shift.name, context.get("balance_details"))
                return shift.name
            frappe.throw(_("You already have an open shift: {0}").format(shift.name))

        opening_data = original_method(
            pos_profile=pos_profile,
            company=company,
            balance_details=context.get("balance_details") or [],
            sales_persons=context.get("sales_persons"),
        )
        opening_shift = opening_data.get("pos_opening_shift") or {}
        shift_name = (
            opening_shift.get("name")
            if isinstance(opening_shift, dict)
            else getattr(opening_shift, "name", None)
        )
        if not shift_name:
            frappe.throw(_("POS Opening Shift was not created for POS Call {0}.").format(pos_call_name))

        _bind_opening_shift(pos_call_name, shift_name)
        post_opening_cash_deposit(shift_name, context.get("balance_details"))
        return shift_name
    finally:
        if frappe.session.user != previous_user:
            frappe.set_user(previous_user)


def opening_context(pos_call_doc) -> dict:
    payload = as_dict(pos_call_doc.payload)
    context = payload.get("opening_context")
    return context if isinstance(context, dict) else {}


def opening_shift_matches(
    shift,
    *,
    cashier: str,
    pos_profile: str,
    company: str,
    balance_details,
    sales_persons,
) -> bool:
    if getattr(shift, "user", None) != cashier:
        return False
    if getattr(shift, "pos_profile", None) != pos_profile:
        return False
    if getattr(shift, "company", None) != company:
        return False
    if _shift_balances(shift) != _requested_balances(balance_details):
        return False
    if _shift_sales_persons(shift) != _requested_sales_persons(sales_persons):
        return False
    return True


def opening_shift_response(shift_name: str) -> dict:
    opening = frappe.get_doc("POS Opening Shift", shift_name)
    return {
        "pos_opening_shift": opening.as_dict(),
        "pos_profile": frappe.get_doc("POS Profile", opening.pos_profile),
        "company": frappe.get_doc("Company", opening.company),
    }


def parse_json_list(value):
    if value is None or value == "":
        return []
    if isinstance(value, str):
        parsed = json.loads(value)
        return parsed if isinstance(parsed, list) else []
    if isinstance(value, list):
        return value
    return []


def _bind_opening_shift(pos_call_name: str, shift_name: str) -> None:
    frappe.db.set_value(
        "POS Call",
        pos_call_name,
        {
            "opening_shift_reference_doctype": "POS Opening Shift",
            "opening_shift_reference_name": shift_name,
        },
        update_modified=False,
    )


def _shift_balances(shift) -> dict:
    balances = {}
    for row in getattr(shift, "balance_details", None) or []:
        mode = getattr(row, "mode_of_payment", None)
        if mode:
            balances[mode] = flt(getattr(row, "amount", 0))
    return balances


def _requested_balances(balance_details) -> dict:
    balances = {}
    for row in parse_json_list(balance_details):
        if not isinstance(row, dict):
            continue
        mode = row.get("mode_of_payment")
        if mode:
            balances[mode] = flt(row.get("opening_amount", row.get("amount", 0)))
    return balances


def _shift_sales_persons(shift) -> set:
    names = set()
    for row in getattr(shift, "sales_persons", None) or []:
        name = getattr(row, "sales_person", None)
        if name:
            names.add(name)
    return names


def _requested_sales_persons(sales_persons) -> set:
    names = set()
    for row in parse_json_list(sales_persons):
        name = row.get("sales_person") if isinstance(row, dict) else row
        if name:
            names.add(name)
    return names
