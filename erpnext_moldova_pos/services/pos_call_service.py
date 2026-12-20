import json

import frappe
from frappe.utils import now_datetime, get_fullname

from erpnext_moldova_pos.services.pos_command_payload import POS_COMMANDS, compact_quantities
from erpnext_moldova_pos.services.pos_station_device_selector import (
	select_station_device_for_command,
)


def create_pos_call(
	*,
	command: str,
	pos_station: str,
	data: dict | None,
	opening_shift_reference_doctype: str | None = None,
	opening_shift_reference_name: str | None = None,
	closing_shift_reference_doctype: str | None = None,
	closing_shift_reference_name: str | None = None,
	invoice_reference_doctype: str | None = None,
	invoice_reference_name: str | None = None,
	pos_fiscal_receipt: str | None = None,
	pos_service_receipt: str | None = None,
	sale_uid: str | None = None,
	include_uid: bool = True,
	payload_extra: dict | None = None,
):
	"""Create a POS Call in Pending state with a protocol-neutral payload."""

	if command not in POS_COMMANDS:
		frappe.throw(f"Unsupported POS command: {command}")

	device, _app = select_station_device_for_command(pos_station=pos_station, command=command)
	payload_data = dict(data or {})
	payload = compact_quantities(
		{
			"device": {
				"serial_number": device.serial_number,
			},
			"user": get_fullname(frappe.session.user),
			"data": payload_data,
		}
	)
	if payload_extra:
		payload.update(payload_extra)

	doc = frappe.get_doc(
		{
			"doctype": "POS Call",
			"command": command,
			"pos_station": pos_station,
			"status": "Pending",
			"payload": payload,
			"opening_shift_reference_doctype": opening_shift_reference_doctype,
			"opening_shift_reference_name": opening_shift_reference_name,
			"closing_shift_reference_doctype": closing_shift_reference_doctype,
			"closing_shift_reference_name": closing_shift_reference_name,
			"invoice_doctype": invoice_reference_doctype,
			"invoice_name": invoice_reference_name,
			"pos_fiscal_receipt": pos_fiscal_receipt,
			"pos_service_receipt": pos_service_receipt,
			"created_date": now_datetime(),
		}
	)
	doc.insert(ignore_permissions=True)

	payload = compact_quantities(as_dict(doc.payload))
	payload.setdefault("data", {})
	if include_uid:
		payload["data"]["uid"] = sale_uid or doc.name
	# db_set does not encode JSON fields; a dict becomes a Python literal in SQL.
	doc.db_set("payload", json.dumps(payload, default=str), update_modified=False)
	doc.payload = payload
	# uid is written above. Notify after commit. The call stays Pending until
	# pull_calls claims it; the socket event is not the command body.
	publish_pos_call(doc)
	return doc


def mark_pos_call_sent(pos_call_name: str) -> bool:
	"""Claim a Pending call. True only when this request won the update."""

	frappe.db.sql(
		"""
		UPDATE `tabPOS Call`
		SET status = 'Sent'
		WHERE name = %s AND status = 'Pending'
		""",
		(pos_call_name,),
	)
	return _affected_rows() == 1


def cancel_pending_pos_call(pos_call_name: str) -> bool:
	"""Drop a sale the station has not taken. True only when this request won the update."""

	frappe.db.sql(
		"""
		UPDATE `tabPOS Call`
		SET status = 'Canceled',
			completed_date = %s
		WHERE name = %s AND status = 'Pending'
		""",
		(now_datetime(), pos_call_name),
	)
	applied = _affected_rows() == 1
	if applied:
		frappe.clear_document_cache("POS Call", pos_call_name)
	return applied


def complete_pos_call(
	*,
	pos_call: str,
	result: dict,
	success: bool,
) -> bool:
	"""Move Sent -> Completed or Failed. False when the row was no longer Sent."""

	new_status = "Completed" if success else "Failed"
	frappe.db.sql(
		"""
		UPDATE `tabPOS Call`
		SET status = %s,
			result = %s,
			completed_date = %s
		WHERE name = %s AND status = 'Sent'
		""",
		(new_status, json.dumps(compact_quantities(dict(result or {})), default=str), now_datetime(), pos_call),
	)
	applied = _affected_rows() == 1
	if applied:
		frappe.clear_document_cache("POS Call", pos_call)
	return applied


def call_message(doc) -> dict:
	"""Body of one pull_calls element.

	Station payload stays device, user and data. Opening context lives on the
	call so a late Completed can still create POS Opening Shift.
	"""

	payload = compact_quantities(dict(as_dict(doc.payload)))
	payload.pop("opening_context", None)
	return {
		"pos_call": doc.name,
		"command": doc.command,
		"payload": payload,
	}


def publish_pos_call(doc) -> None:
	"""Wake the station after commit. The command itself is taken with pull_calls."""

	service_user = frappe.db.get_value("POS Station", doc.pos_station, "service_user")
	if not service_user:
		return

	frappe.publish_realtime(
		"pos_call",
		{"pos_call": doc.name},
		user=service_user,
		after_commit=True,
	)


def as_dict(value):
	"""Return a JSON field as a dict. Frappe may already have parsed it."""

	if value is None or value == "":
		return {}
	if isinstance(value, str):
		parsed = json.loads(value)
		return parsed if isinstance(parsed, dict) else {}
	if isinstance(value, dict):
		return value
	return {}


def _affected_rows() -> int:
	return int(frappe.db._cursor.rowcount or 0)
