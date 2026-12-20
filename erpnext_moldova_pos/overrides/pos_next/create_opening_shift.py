import frappe
from frappe import _
from erpnext_moldova_pos.services.pos_call_service import create_pos_call
from erpnext_moldova_pos.services.pos_command_payload import build_open_shift_data
from erpnext_moldova_pos.services.pos_call_failure import raise_for_pos_call
from erpnext_moldova_pos.services.pos_call_waiter import (
    wait_for_opening_shift_link,
    wait_for_pos_call_result_short,
)
from erpnext_moldova_pos.services.pos_call_post_handler import (
    ensure_opening_shift,
    opening_shift_matches,
    opening_shift_response,
    parse_json_list,
)
from pos_next.api.shifts import check_opening_shift
from pos_next.api.shifts import create_opening_shift as original_method


SHORT_WAIT_SECONDS = 30
OPENING_LINK_WAIT_SECONDS = 10


@frappe.whitelist()
def create_opening_shift(*args, **kwargs):
    """
    Override for POSNext create_opening_shift.
    """
    kwargs.pop("cmd", None)

    pos_profile, company, balance_details, sales_persons = _opening_args(args, kwargs)
    if not pos_profile:
        return original_method(*args, **kwargs)

    profile = frappe.get_doc("POS Profile", pos_profile)

    from erpnext_moldova_pos.services.pos_service_receipt_service import (
        require_cashbox_reset_accounts,
    )

    require_cashbox_reset_accounts(profile)

    # 2. Check if POS Station is configured
    if not profile.pos_station:
        # No POS integration — fallback to default behavior
        return original_method(*args, **kwargs)

    from erpnext_moldova_pos.services.pos_service_receipt_service import require_cash_accounts

    require_cash_accounts(profile)

    cashier = frappe.session.user
    existing = check_opening_shift(cashier)
    if existing:
        shift = existing["pos_opening_shift"]
        if opening_shift_matches(
            shift,
            cashier=cashier,
            pos_profile=pos_profile,
            company=company,
            balance_details=balance_details,
            sales_persons=sales_persons,
        ):
            return opening_shift_response(shift.name)
        frappe.throw(_("You already have an open shift: {0}").format(shift.name))

    pos_call = _reusable_open_shift_call(profile.pos_station)
    if not pos_call:
        pos_call = create_pos_call(
            command="open_shift",
            pos_station=profile.pos_station,
            data=build_open_shift_data(
                balance_details,
                profile.get("posa_cash_mode_of_payment") or "Cash",
            ),
            payload_extra={
                "opening_context": {
                    "cashier": cashier,
                    "pos_profile": pos_profile,
                    "company": company,
                    "balance_details": parse_json_list(balance_details),
                    "sales_persons": parse_json_list(sales_persons),
                }
            },
        )

    status = pos_call.status
    if status not in ("Completed", "Failed"):
        status = wait_for_pos_call_result_short(
            pos_call.name,
            timeout=SHORT_WAIT_SECONDS,
        )

    if status != "Completed":
        raise_for_pos_call(pos_call.name, status, _("opening the shift"))

    # The post-handler creates the document after Completed, including a late
    # result. Wait for that link, then create it here if the handler did not.
    shift_name = wait_for_opening_shift_link(
        pos_call.name,
        timeout=OPENING_LINK_WAIT_SECONDS,
    )
    if not shift_name:
        shift_name = ensure_opening_shift(pos_call.name)
    if not shift_name:
        frappe.throw(
            _("POS Opening Shift was not created for POS Call {0}.").format(pos_call.name),
            title=_("POS Station"),
        )

    return opening_shift_response(shift_name)


def _opening_args(args, kwargs):
    pos_profile = kwargs.get("pos_profile")
    company = kwargs.get("company")
    balance_details = kwargs.get("balance_details")
    sales_persons = kwargs.get("sales_persons")
    if pos_profile is None and args:
        pos_profile = args[0]
    if company is None and len(args) > 1:
        company = args[1]
    if balance_details is None and len(args) > 2:
        balance_details = args[2]
    if sales_persons is None and len(args) > 3:
        sales_persons = args[3]
    return pos_profile, company, balance_details, sales_persons


def _reusable_open_shift_call(pos_station: str):
    """Latest open_shift of this station that should not be sent again.

    Pending and Sent are still on the device. Completed without a linked
    opening shift means the terminal already opened and ERP still has to
    write the document. Failed and Timeout start a new call.
    """

    pending = frappe.db.get_value(
        "POS Call",
        {
            "pos_station": pos_station,
            "command": "open_shift",
            "status": ["in", ["Pending", "Sent"]],
        },
        "name",
        order_by="creation desc",
    )
    if pending:
        return frappe.get_doc("POS Call", pending)

    latest = frappe.get_all(
        "POS Call",
        filters={"pos_station": pos_station, "command": "open_shift"},
        fields=["name", "status", "opening_shift_reference_name"],
        order_by="creation desc",
        limit=1,
    )
    if not latest:
        return None
    row = latest[0]
    if row.status == "Completed" and not row.opening_shift_reference_name:
        return frappe.get_doc("POS Call", row.name)
    return None
