import json

import frappe

from erpnext_moldova_pos.services.pos_command_payload import compact_quantities


def execute():
	_compact_call_json("payload")
	_compact_call_json("result")


def _compact_call_json(field: str) -> None:
	if not frappe.db.has_column("POS Call", field):
		return
	rows = frappe.db.sql(
		f"select name, `{field}` as body from `tabPOS Call` where `{field}` is not null and `{field}` != ''",
		as_dict=True,
	)
	for row in rows:
		body = row.body
		if isinstance(body, str):
			try:
				body = json.loads(body)
			except Exception:
				continue
		if not isinstance(body, dict):
			continue
		compact = compact_quantities(json.loads(json.dumps(body, default=str)))
		if compact != body:
			frappe.db.set_value(
				"POS Call",
				row.name,
				field,
				json.dumps(compact, default=str),
				update_modified=False,
			)
