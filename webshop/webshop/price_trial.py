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
QUANTITIES = [1, 2, 4]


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


def spy_on_pricing_rules():
	"""Print what ERPNext receives from a pricing rule, and what it puts on the line."""
	from erpnext.controllers.accounts_controller import AccountsController

	original = AccountsController.apply_pricing_rule_on_items

	def spy(self, item, args):
		keys = [
			"pricing_rule_for", "price_or_product_discount", "validate_applied_rule",
			"discount_amount", "discount_percentage", "apply_rule_on_other_items", "has_margin",
		]
		print("RESULT   rule data:", {k: args.get(k) for k in keys})
		result = original(self, item, args)
		print(f"RESULT   after rule: discount={item.discount_amount} discount%={item.discount_percentage} rate={item.rate}")
		return result

	AccountsController.apply_pricing_rule_on_items = spy
	return AccountsController, original


def run():
	current = cart.apply_option_prices

	def traced(quotation):
		for item in quotation.get("items"):
			print(f"RESULT   after item details: discount={item.discount_amount} rate={item.rate} rules={''.join((item.pricing_rules or '').split())}")
		proposed(quotation)

	controller, original = spy_on_pricing_rules()
	try:
		cart.apply_option_prices = traced
		trial()
	finally:
		controller.apply_pricing_rule_on_items = original
		cart.apply_option_prices = current
		frappe.db.rollback()
		print("RESULT rolled back, nothing was saved")
