import json
import uuid

import frappe
from frappe import _
from frappe.utils import cint, flt
from erpnext_moldova_pos.services.pos_call_service import create_pos_call
from erpnext_moldova_pos.services.pos_call_failure import raise_for_pos_call
from erpnext_moldova_pos.services.pos_command_payload import build_sale_data
from erpnext_moldova_pos.services.pos_fiscal_receipt_service import (
    begin_attempt,
    finish_invoice,
    inflight_sale_call,
    latest_sale_call,
    link_failure_response,
    mark_rejected,
    prepare_sale_payment_change,
    prepare_sale_receipt,
    receipt_had_sale_call,
)
from erpnext_moldova_pos.services.pos_sale_cycle import complete_printed_sale, invoice_payload
from erpnext_moldova_pos.services.pos_call_waiter import (
    wait_for_pos_call_result_short,
)
from pos_next.api.invoices import submit_invoice as original_method
from erpnext_moldova_pos.services.order_payments import restore as restore_order_payments


SHORT_WAIT_SECONDS = 300


def _item_tax_template_name(profile, invoice: dict, item: dict) -> str | None:
    """Item tax template for the POS Profile tax category. Customer and line values are ignored."""

    from erpnext.stock.get_item_details import get_item_tax_template

    if not profile.tax_category:
        frappe.throw(
            _("POS Profile {0} has no Tax Category.").format(profile.name),
            title=_("Tax Configuration Error"),
        )

    return get_item_tax_template(
        {
            "item_code": item.get("item_code"),
            "company": profile.company,
            "tax_category": profile.tax_category,
            "posting_date": invoice.get("posting_date")
            or invoice.get("transaction_date")
            or invoice.get("delivery_date"),
            "base_net_rate": item.get("base_net_rate") or item.get("net_rate") or item.get("rate"),
        }
    )


@frappe.whitelist()
def submit_invoice(*args, **kwargs):
    """
    Override for POSNext submit_invoice.
    """
    kwargs.pop("cmd", None)

    # 1. Determine POS Profile
    if kwargs.get("invoice"):
        invoice = json.loads(kwargs.get("invoice"))
    else:
        frappe.throw(_("Offline invoices are not acceptable for POS processing"))

    pos_profile = invoice.get("pos_profile")

    if not pos_profile:
        return original_method(*args, **kwargs)

    # A return is not a sale. Sending it as command "sale" makes the station
    # compare a negative tender to a zero receipt total and reject the print.
    if cint(invoice.get("is_return")):
        return _submit_return(invoice, args, kwargs)

    profile = frappe.get_doc("POS Profile", pos_profile)

    # 2. Check if POS Station is configured
    if not profile.pos_station:
        # No POS integration — fallback to default behavior
        return original_method(*args, **kwargs)

    items = invoice.get("items") or []
    for item in items:
        template_name = _item_tax_template_name(profile, invoice, item)
        if template_name:
            item["item_tax_template"] = template_name
            continue
        if not profile.taxes_and_charges:
            frappe.throw(
                _("POS Profile {0} has no Sales Taxes and Charges Template.").format(profile.name),
                title=_("Tax Configuration Error"),
            )
        charges = frappe.get_doc("Sales Taxes and Charges Template", profile.taxes_and_charges)
        item["item_tax_template"] = None
        item["item_tax_rate"] = {charges.title: tax.rate for tax in charges.taxes}

    restore_order_payments(invoice)
    _require_full_tender(invoice, kwargs.get("data"))

    receipt, action = prepare_sale_receipt(profile, invoice)
    sale_doctype = invoice.get("doctype") or "Sales Invoice"
    draft_name = invoice.get("name") or receipt.sales_invoice
    if draft_name and sale_doctype == "Sales Invoice":
        frappe.db.set_value(
            "POS Fiscal Receipt",
            receipt.name,
            "sales_invoice",
            draft_name,
            update_modified=False,
        )
        receipt.sales_invoice = draft_name

    if action == "already_invoiced":
        payload = invoice_payload(receipt.sales_invoice)
        payload["fiscal_receipt"] = receipt.name
        return payload

    if action == "submit_only":
        if sale_doctype != "Sales Invoice":
            return _submit_original(args, kwargs, receipt, unreconciled=True, doctype=sale_doctype)
        return _close_sale(receipt, draft_name, kwargs.get("data"))

    if action == "reuse":
        latest = latest_sale_call(receipt.name)
        if latest and latest.status == "Completed":
            if sale_doctype != "Sales Invoice":
                return _submit_original(
                    args, kwargs, receipt, unreconciled=False, pos_call_name=latest.name, doctype=sale_doctype
                )
            return _close_sale(receipt, draft_name, kwargs.get("data"))
        prepare_sale_payment_change(receipt, invoice)
        receipt = frappe.get_doc("POS Fiscal Receipt", receipt.name)

    pos_call = inflight_sale_call(receipt.name) if action == "reuse" else None
    if not pos_call:
        had_sale_call = receipt_had_sale_call(receipt.name)
        pos_call = create_pos_call(
            command="sale",
            pos_station=profile.pos_station,
            data=build_sale_data(invoice),
            invoice_reference_doctype=sale_doctype,
            invoice_reference_name=draft_name,
            pos_fiscal_receipt=receipt.name,
            sale_uid=_receipt_uid(receipt),
        )
        receipt.db_set("pos_call", pos_call.name, update_modified=False)
        serial = (pos_call.payload.get("device") or {}).get("serial_number")
        if serial and not receipt.device_serial:
            receipt.db_set("device_serial", serial, update_modified=False)
        if not had_sale_call:
            begin_attempt(receipt)
    elif draft_name and not pos_call.invoice_name:
        frappe.db.set_value("POS Call", pos_call.name, "invoice_name", draft_name, update_modified=False)

    frappe.db.commit()

    try:
        status = pos_call.status if pos_call.status in ("Completed", "Failed") else None
        if not status:
            status = wait_for_pos_call_result_short(
                pos_call.name,
                timeout=SHORT_WAIT_SECONDS,
            )
        if status != "Completed":
            status = frappe.db.get_value("POS Call", pos_call.name, "status")

        if status == "Canceled":
            current = inflight_sale_call(receipt.name) or latest_sale_call(receipt.name)
            if current and current.name != pos_call.name:
                pos_call = current
                status = current.status
                if status not in ("Completed", "Failed"):
                    status = wait_for_pos_call_result_short(
                        pos_call.name,
                        timeout=SHORT_WAIT_SECONDS,
                    )
                    if status != "Completed":
                        status = frappe.db.get_value("POS Call", pos_call.name, "status")

        if status == "Failed":
            mark_rejected(receipt.name)
            raise_for_pos_call(pos_call.name, status, _("the sale"))

        if status != "Completed":
            response = link_failure_response(receipt)
            response["sales_invoice"] = draft_name
            return response

        if sale_doctype != "Sales Invoice":
            return _submit_original(
                args, kwargs, receipt, unreconciled=False, pos_call_name=pos_call.name, doctype=sale_doctype
            )
        return _close_sale(receipt, draft_name, kwargs.get("data"))
    except frappe.ValidationError:
        raise
    except Exception:
        # The terminal may already have printed. A 500 leaves the cashier with no recovery.
        frappe.db.rollback()
        invoice_name = draft_name or frappe.db.get_value("POS Fiscal Receipt", receipt.name, "sales_invoice")
        if invoice_name and frappe.db.get_value("Sales Invoice", invoice_name, "docstatus") == 1:
            payload = invoice_payload(invoice_name)
            payload["fiscal_receipt"] = receipt.name
            return payload
        frappe.log_error(title="POS sale interrupted", message=frappe.get_traceback())
        return link_failure_response(receipt)


def _receipt_uid(receipt) -> str:
    """Fiscal Service stores Uid only when it is a GUID. The document name is not."""

    uid = (receipt.uid or "").strip()
    if uid:
        return uid
    uid = str(uuid.uuid4())
    receipt.db_set("uid", uid, update_modified=False)
    return uid


def _close_sale(receipt, draft_name: str | None, data) -> dict:
    if isinstance(data, str):
        data = json.loads(data) if data else {}
    data = data or {}
    write_off = flt(data.get("write_off_amount"))
    if draft_name and write_off:
        frappe.db.set_value("Sales Invoice", draft_name, "write_off_amount", write_off, update_modified=False)
    payload = complete_printed_sale(receipt.name)
    payload["fiscal_receipt"] = receipt.name
    return payload


def _submit_original(
    args, kwargs, receipt, *, unreconciled: bool, pos_call_name: str | None = None, doctype: str = "Sales Invoice"
):
    submit_invoice_data = original_method(*args, **kwargs)
    invoice_name = (submit_invoice_data or {}).get("name")
    if invoice_name:
        if pos_call_name:
            frappe.db.set_value("POS Call", pos_call_name, "invoice_name", invoice_name, update_modified=False)
        finish_invoice(receipt.name, invoice_name, unreconciled=unreconciled, doctype=doctype)
    return submit_invoice_data


def _require_full_tender(invoice: dict, data) -> None:
    """A fiscal sale is all or nothing. A failed card part must not leave a partly paid invoice."""

    if isinstance(data, str):
        data = json.loads(data) if data else {}
    data = data or {}
    if data.get("is_credit_sale"):
        return

    total = flt(invoice.get("grand_total") or invoice.get("rounded_total") or invoice.get("base_grand_total"))
    paid = sum(flt(payment.get("amount")) for payment in (invoice.get("payments") or []))
    write_off = flt(data.get("write_off_amount") or invoice.get("write_off_amount"))
    if paid + write_off + 0.009 < total:
        frappe.throw(
            _(
                "The sale is not fully paid ({0} of {1}). The receipt is not printed until every payment method succeeds."
            ).format(flt(paid, 2), flt(total, 2)),
            title=_("POS Station"),
        )


def _submit_return(invoice, args, kwargs):
    """Ask the station to pay cash back, and submit the return only after that.

    The waiter commits on every poll so the station, on another connection, can
    read the POS Call and write its result. A return saved before that wait is
    committed with the call. Cancelling it afterwards does not survive: the
    failure exception rolls the cancel back and leaves the submitted invoice.

    Cash refunds use cash_withdrawal with reason refund. A card or wallet
    return has no cash to withdraw and is submitted without a station call.
    """
    profile_name = invoice.get("pos_profile")
    station = frappe.db.get_value("POS Profile", profile_name, "pos_station") if profile_name else None
    cash_amount = _cash_refund_amount(invoice)
    if not station or cash_amount <= 0:
        return original_method(*args, **kwargs)

    pos_call = create_pos_call(
        command="cash_withdrawal",
        pos_station=station,
        data={
            "amount": flt(cash_amount),
            "currency": invoice.get("currency"),
            "reason": "refund",
        },
        invoice_reference_doctype="Sales Invoice",
        invoice_reference_name=None,
        include_uid=False,
    )
    status = wait_for_pos_call_result_short(pos_call.name, timeout=SHORT_WAIT_SECONDS)
    if status != "Completed":
        raise_for_pos_call(pos_call.name, status, _("the cash withdrawal"))

    result = original_method(*args, **kwargs)
    invoice_name = result.get("name") if isinstance(result, dict) else None
    if invoice_name:
        frappe.db.set_value("POS Call", pos_call.name, "invoice_name", invoice_name, update_modified=False)
    return result


def _cash_refund_amount(invoice: dict) -> float:
    """Cash the drawer must pay back. Return payment rows are negative."""

    payments = [row for row in (invoice.get("payments") or []) if row.get("mode_of_payment")]
    if not payments:
        return 0.0

    modes = frappe.get_all(
        "Mode of Payment",
        filters={"name": ["in", [row.get("mode_of_payment") for row in payments]]},
        fields=["name", "pos_method", "type"],
    )
    by_name = {row.name: row for row in modes}
    total = 0.0
    for payment in payments:
        mode = by_name.get(payment.get("mode_of_payment"))
        if not mode:
            continue
        is_cash = mode.pos_method == "cash" or (not mode.pos_method and mode.type == "Cash")
        if is_cash:
            total += abs(flt(payment.get("amount")))
    return flt(total)
