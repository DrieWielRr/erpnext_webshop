"""
Quantity discounts: a fixed amount off the total once enough pieces are in the
cart, set up in "Webshop Quantity Discount".

On a quotation each discount is its own negative total line, so it stacks with
coupons, which use the Additional Discount field. Pricing rules cannot express
this: their discount amount counts for every piece.
"""

import frappe
from frappe.utils import cint, flt

DOCTYPE = "Webshop Quantity Discount"
# custom field on Sales Taxes and Charges, marks the lines made here
MARKER = "custom_quantity_discount"


def get_offers():
	"""Enabled offers with their tiers."""
	# the code may be pulled before "bench migrate" has run
	if not frappe.db.table_exists(DOCTYPE):
		return []

	offers = frappe.get_all(
		DOCTYPE,
		filters={"enabled": 1},
		fields=["name", "title", "apply_on", "item_group", "item", "account"],
	)
	for offer in offers:
		offer.tiers = frappe.get_all(
			"Webshop Quantity Discount Tier",
			filters={"parent": offer.name, "parenttype": DOCTYPE},
			fields=["min_qty", "discount_amount"],
			order_by="min_qty asc",
		)

	return offers


def find_offer(item_code, offers):
	"""An offer for the item itself wins over one for its item group."""
	for offer in offers:
		if offer.apply_on == "Item" and offer.item == item_code:
			return offer

	item_group = frappe.get_cached_value("Item", item_code, "item_group")

	return next(
		(o for o in offers if o.apply_on == "Item Group" and o.item_group == item_group),
		None,
	)


def get_discounts(lines, offers=None):
	"""
	lines: (item_code, qty, amount) tuples.
	Returns (offer, discount) for every offer that has reached a tier.
	"""
	offers = get_offers() if offers is None else offers
	if not offers:
		return []

	totals = {}
	for item_code, qty, amount in lines:
		offer = find_offer(item_code, offers)
		if offer:
			total = totals.setdefault(offer.name, [offer, 0.0, 0.0])
			total[1] += flt(qty)
			total[2] += flt(amount)

	discounts = []
	for offer, qty, amount in totals.values():
		reached = [tier for tier in offer.tiers if qty >= cint(tier.min_qty)]
		if not reached:
			continue

		# never more than what these pieces cost
		discount = min(flt(max(reached, key=lambda t: cint(t.min_qty)).discount_amount), amount)
		if discount > 0:
			discounts.append((offer, discount))

	return discounts


def apply_quantity_discounts(quotation):
	"""Replace the quantity discount lines of a quotation with the current ones."""
	taxes = quotation.get("taxes") or []
	other_taxes = [row for row in taxes if not row.get(MARKER)]
	discounts = get_discounts(
		[(d.item_code, d.qty, d.amount) for d in quotation.get("items") if not d.get("is_free_item")]
	)

	if not discounts and len(other_taxes) == len(taxes):
		return

	quotation.set("taxes", other_taxes)

	# ERPNext only adds the template's taxes to an empty table
	if discounts and not other_taxes and quotation.get("taxes_and_charges"):
		quotation.run_method("append_taxes_from_master")

	for offer, discount in discounts:
		quotation.append(
			"taxes",
			{
				"charge_type": "Actual",
				"account_head": offer.account,
				# needed to book to a profit and loss account on the invoice
				"cost_center": frappe.get_cached_value("Company", quotation.company, "cost_center"),
				"description": offer.title,
				"tax_amount": -discount,
				MARKER: offer.name,
			},
		)

	quotation.run_method("calculate_taxes_and_totals")
