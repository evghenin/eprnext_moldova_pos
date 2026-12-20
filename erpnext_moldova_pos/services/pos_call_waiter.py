import time
from erpnext_moldova_pos.moldova_pos.doctype.pos_call import pos_call
import frappe


def wait_for_pos_call_result_short(
    pos_call_name: str,
    timeout: int = 30,
    poll_interval: float = 0.5,
) -> str | None:
    """
    Short wait for POS Call result.
    Returns 'Completed', 'Failed' or None.
    """

    deadline = time.time() + timeout

    while time.time() < deadline:
        frappe.db.commit()  # Ensure we read the latest data
        status = frappe.db.get_value(
            "POS Call",
            pos_call_name,
            "status",
        )

        if status in ("Completed", "Failed", "Canceled"):
            return status

        time.sleep(poll_interval)

    return None


def wait_for_opening_shift_link(
    pos_call_name: str,
    timeout: int = 10,
    poll_interval: float = 0.5,
) -> str | None:
    """Wait until the Completed open_shift call is linked to POS Opening Shift."""

    deadline = time.time() + timeout

    while time.time() < deadline:
        frappe.db.commit()
        shift_name = frappe.db.get_value(
            "POS Call",
            pos_call_name,
            "opening_shift_reference_name",
        )
        if shift_name:
            return shift_name

        time.sleep(poll_interval)

    return frappe.db.get_value(
        "POS Call",
        pos_call_name,
        "opening_shift_reference_name",
    )
