frappe.ui.form.on("Sales Invoice", {
	refresh(frm) {
		if (!cint(frm.doc.is_pos) || frm.doc.docstatus === 2) {
			return;
		}
		frappe.call({
			method: "erpnext_moldova_pos.api.pos_fiscal_receipt.get_sale_cycle_options",
			args: { sales_invoice: frm.doc.name },
			callback(response) {
				const options = response.message || {};
				if (options.can_complete) {
					frm.add_custom_button(__("Complete POS Sale Cycle"), () => {
						complete_sale_cycle(frm, options);
					}, __("Actions"));
				}
				if (options.needs_payment_actualize) {
					frm.add_custom_button(__("Actualize Payments from Receipt"), () => {
						actualize_payments(frm, options);
					}, __("Actions"));
				}
			},
		});
	},
});

function complete_sale_cycle(frm, options) {
	const run = (fiscal_receipt) => {
		frappe.call({
			method: "erpnext_moldova_pos.api.pos_fiscal_receipt.complete_sale_cycle",
			args: { sales_invoice: frm.doc.name, fiscal_receipt },
			freeze: true,
			callback() {
				frm.reload_doc();
			},
		});
	};
	if (options.fiscal_receipt) {
		run(options.fiscal_receipt);
		return;
	}
	const candidates = options.candidates || [];
	if (!candidates.length) {
		frappe.msgprint(__("No printed POS Fiscal Receipt matches this invoice."));
		return;
	}
	const dialog = new frappe.ui.Dialog({
		title: __("Complete POS Sale Cycle"),
		fields: [
			{
				fieldname: "fiscal_receipt",
				fieldtype: "Select",
				label: __("POS Fiscal Receipt"),
				options: candidates.map((row) => row.name).join("\n"),
				reqd: 1,
			},
		],
		primary_action_label: __("Complete"),
		primary_action(values) {
			dialog.hide();
			run(values.fiscal_receipt);
		},
	});
	dialog.show();
}

function actualize_payments(frm, options) {
	const run = (fiscal_receipt) => {
		frappe.call({
			method: "erpnext_moldova_pos.api.pos_fiscal_receipt.actualize_payments_from_receipt",
			args: { sales_invoice: frm.doc.name, fiscal_receipt },
			freeze: true,
			callback() {
				frm.reload_doc();
			},
		});
	};
	if (options.fiscal_receipt) {
		run(options.fiscal_receipt);
		return;
	}
	const candidates = options.candidates || [];
	if (!candidates.length) {
		frappe.msgprint(__("No printed POS Fiscal Receipt matches this invoice."));
		return;
	}
	const dialog = new frappe.ui.Dialog({
		title: __("Actualize Payments from Receipt"),
		fields: [
			{
				fieldname: "fiscal_receipt",
				fieldtype: "Select",
				label: __("POS Fiscal Receipt"),
				options: candidates.map((row) => row.name).join("\n"),
				reqd: 1,
			},
		],
		primary_action_label: __("Actualize"),
		primary_action(values) {
			dialog.hide();
			run(values.fiscal_receipt);
		},
	});
	dialog.show();
}
