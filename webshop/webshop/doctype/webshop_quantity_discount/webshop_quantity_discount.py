import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt


class WebshopQuantityDiscount(Document):
	def validate(self):
		quantities = [cint(tier.min_qty) for tier in self.tiers]
		if any(qty < 1 for qty in quantities) or len(set(quantities)) != len(quantities):
			frappe.throw(_("Each tier needs its own quantity of 1 or more."))

		if any(flt(tier.discount_amount) <= 0 for tier in self.tiers):
			frappe.throw(_("Each tier needs a discount above 0."))

		if frappe.get_cached_value("Account", self.account, "is_group"):
			frappe.throw(_("Choose a ledger account, not a group."))

		# only the field that applies is kept
		if self.apply_on == "Item":
			self.item_group = None
		else:
			self.item = None

		if self.enabled and frappe.db.exists(
			"Webshop Quantity Discount",
			{
				"enabled": 1,
				"apply_on": self.apply_on,
				"item" if self.apply_on == "Item" else "item_group": self.item or self.item_group,
				"name": ["!=", self.name],
			},
		):
			frappe.throw(_("There already is an enabled discount for this item or item group."))
