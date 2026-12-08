"""
TEMPORARY diagnostic, to be removed once the quantity discount is built.

Does a quantity discount, added as its own negative total line, stack correctly
with the coupons? Uses a copy of a quotation and the real ERPNext. Everything is
rolled back, nothing is saved.

	bench --site <site> execute webshop.webshop.price_trial.run
"""

import frappe

from webshop.webshop.shopping_cart import cart

SOURCE = "JOJA-QTN-2026-00036"
CAKE = "2b538927-8527-4608-aa33-4044e74f8d30"
LABEL = "Quantity discount"
COUPON_RULES = [None, "PRLE-0008", "PRLE-0005"]  # none, 20 euro off, 10% off


def show(stage, doc):
	taxes = [(t.description, t.charge_type, t.tax_amount) for t in doc.taxes]
	print(
		f"RESULT   {stage:12} total={doc.total} discount%={doc.additional_discount_percentage} "
		f"discount={doc.discount_amount} on={doc.apply_discount_on} grand_total={doc.grand_total} "
		f"rounded={doc.rounded_total} rows={taxes}"
	)


def trial(coupon_rule, quantity_discount):
	source = frappe.get_doc("Quotation", SOURCE)
	party = frappe.get_doc("Customer", source.party_name)
	coupon = coupon_rule and frappe.db.get_value("Coupon Code", {"pricing_rule": coupon_rule}, "name")
	print(f"RESULT coupon={coupon_rule or 'none'} quantity_discount={quantity_discount}")

	if coupon_rule and not coupon:
		print("RESULT   there is no Coupon Code for this rule")
		return

	doc = frappe.copy_doc(source)
	cake_lines = [d for d in doc.items if d.item_code == CAKE]
	if not cake_lines:
		print(f"RESULT   add the numeral cake to quotation {SOURCE} first")
		return

	doc.set("items", cake_lines[:1])
	doc.items[0].qty = 2
	doc.items[0].pricing_rules = None
	doc.set("taxes", [])
	doc.set("payment_schedule", [])
	doc.coupon_code = coupon
	doc.discount_amount = 0
	doc.additional_discount_percentage = 0
	doc.flags.ignore_permissions = True

	cart.apply_cart_settings(party, doc)

	if quantity_discount:
		account = frappe.get_all(
			"Account",
			filters={"company": doc.company, "is_group": 0, "root_type": "Expense"},
			pluck="name",
			limit=1,
		)[0]
		doc.append(
			"taxes",
			{"charge_type": "Actual", "account_head": account, "description": LABEL, "tax_amount": -quantity_discount},
		)
		doc.run_method("calculate_taxes_and_totals")

	doc.save()
	name = doc.name
	show("saved", frappe.get_doc("Quotation", name))

	again = frappe.get_doc("Quotation", name)
	again.flags.ignore_permissions = True
	again.save()
	show("saved again", frappe.get_doc("Quotation", name))


def run():
	try:
		for coupon_rule in COUPON_RULES:
			for quantity_discount in (0, 10):
				try:
					trial(coupon_rule, quantity_discount)
				except Exception as e:
					print(f"RESULT   Error: {type(e).__name__}: {e}")
				frappe.db.rollback()
	finally:
		frappe.db.rollback()
		print("RESULT rolled back, nothing was saved")
