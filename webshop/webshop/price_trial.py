"""
TEMPORARY diagnostic, remove once option prices and pricing rules work together.

Compares the current and the proposed way of pricing options on a copy of a
quotation, using the real ERPNext. Everything is rolled back, nothing is saved.

	bench --site <site> execute webshop.webshop.price_trial.run
"""

import frappe
from frappe.utils import flt

from webshop.utils import parse_json
from webshop.webshop.shopping_cart import cart

SOURCE = "JOJA-QTN-2026-00036"
CAKE = "2b538927-8527-4608-aa33-4044e74f8d30"
QUANTITIES = [1, 2, 3, 4, 6, 1]
RULES = ["PRLE-0002", "PRLE-0003", "PRLE-0004"]


def proposed(quotation):
	"""Options become part of the list price, so discounts come off afterwards."""
	for item in quotation.get("items"):
		configuration = parse_json(item.get("custom_item_configurations"))
		if not configuration or not flt(item.price_list_rate):
			continue

		item.price_list_rate = flt(item.price_list_rate) + sum(flt(c.get("price")) for c in configuration)
		item.margin_type = None
		item.margin_rate_or_amount = 0
		item.rate_with_margin = item.price_list_rate
		item.rate = item.price_list_rate - flt(item.discount_amount)


def show(stage, qty, d):
	rules = "".join((d.pricing_rules or "").split())
	print(
		f"RESULT qty={qty} {stage:12} stock_qty={d.stock_qty} list={d.price_list_rate} "
		f"discount={d.discount_amount} discount%={d.discount_percentage} rate={d.rate} amount={d.amount} rules={rules}"
	)


def trial():
	source = frappe.get_doc("Quotation", SOURCE)
	party = frappe.get_doc("Customer", source.party_name)

	doc = frappe.copy_doc(source)
	cake_lines = [d for d in doc.items if d.item_code == CAKE]
	if not cake_lines:
		print(f"RESULT add the numeral cake to quotation {SOURCE} first")
		return

	doc.set("items", cake_lines[:1])
	doc.items[0].pricing_rules = None
	name = None

	for qty in QUANTITIES:
		if name:
			doc = frappe.get_doc("Quotation", name)

		doc.flags.ignore_permissions = True
		line = doc.items[0]
		line.qty = qty
		# rules are matched on stock_qty, which is otherwise still the old quantity
		line.stock_qty = flt(qty) * flt(line.conversion_factor or 1)
		line.discount_amount = 0

		cart.apply_cart_settings(party, doc)
		show("before save", qty, doc.items[0])
		doc.save()
		name = doc.name
		show("saved", qty, frappe.get_doc("Quotation", name).items[0])


def run():
	"""Trial with 'Mixed Conditions' switched off, inside the rolled back transaction."""
	current = cart.apply_option_prices
	try:
		for rule in RULES:
			frappe.db.set_value("Pricing Rule", rule, "mixed_conditions", 0)

		cart.apply_option_prices = proposed
		trial()
	finally:
		cart.apply_option_prices = current
		frappe.db.rollback()
		# a cached copy may hold the temporary setting
		for rule in RULES:
			frappe.clear_document_cache("Pricing Rule", rule)
		print("RESULT rolled back, nothing was saved")
