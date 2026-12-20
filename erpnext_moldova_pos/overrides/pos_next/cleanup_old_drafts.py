from datetime import datetime, timedelta

import frappe
from frappe import _

from erpnext_moldova_pos.services.pos_fiscal_receipt_service import linked_draft_names


@frappe.whitelist()
def cleanup_old_drafts(pos_profile=None, max_age_hours=48):
	"""Delete old POS drafts, except a draft that a POS Fiscal Receipt still holds."""

	doctype = "Sales Invoice"
	cutoff_time = datetime.now() - timedelta(hours=int(max_age_hours))
	filters = {
		"docstatus": 0,
		"is_pos": 1,
		"modified": ["<", cutoff_time.strftime("%Y-%m-%d %H:%M:%S")],
	}
	if pos_profile:
		filters["pos_profile"] = pos_profile

	held = linked_draft_names()
	old_drafts = frappe.get_all(
		doctype,
		filters=filters,
		fields=["name", "modified"],
		limit_page_length=100,
	)

	deleted_count = 0
	for draft in old_drafts:
		if draft["name"] in held:
			continue
		try:
			frappe.delete_doc(doctype, draft["name"], force=True, ignore_permissions=True)
			deleted_count += 1
		except Exception as e:
			frappe.log_error(
				f"Failed to delete draft {draft['name']}: {e!s}",
				"Draft Cleanup Error",
			)

	return {
		"deleted": deleted_count,
		"message": _("Cleaned up {0} old draft invoices").format(deleted_count),
	}
