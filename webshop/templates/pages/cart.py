# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

no_cache = 1

import frappe

from webshop.webshop.shopping_cart.cart import get_cart_quotation
from webshop.webshop.shopping_cart.guest_cart import is_guest_cart_enabled


def get_context(context):
	context.body_class = "product-page"

	if frappe.session.user == "Guest" and is_guest_cart_enabled():
		# the rows are filled in by guest_cart.js, nothing is created for guests
		settings = frappe.get_cached_doc("Webshop Settings")
		context.guest_cart = True
		context.guest_show_prices = (
			settings.enable_checkout or settings.show_price_in_quotation
		) and not settings.hide_price_for_guest
		return

	context.update(get_cart_quotation())
