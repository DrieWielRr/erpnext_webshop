"""
Guest cart. The cart itself lives in the visitor's browser.

check_guest_cart   open to guests, checks and prices the lines, writes nothing
sync_guest_cart    logged-in users only, adds the lines to their cart

Switched on with the custom field Webshop Settings.custom_checkbox_enable_guest_cart.

Guest code must never call get_party() or _get_cart_quotation(): both create
a Customer when there is none.
"""

import json
from types import SimpleNamespace

import frappe
from erpnext.utilities.product import get_price
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils import cint, cstr, escape_html, flt, fmt_money

from webshop.webshop.quantity_discount import get_discounts
from webshop.webshop.shopping_cart.cart import (
	_get_cart_quotation,
	generate_configuration_hash,
	generate_configuration_summary,
	get_min_qty,
	normalize_config,
	normalize_configuration_for_hash,
	rebuild_configuration_from_server,
	update_cart,
	validate_config,
	validate_item_options,
	validate_mandatory_attributes,
)

MAX_PAYLOAD = 100_000
MAX_LINES = 30
MAX_QTY = 1000
MAX_OPTIONS = 50
MAX_TEXT = 200
MAX_NOTES = 1000


def is_guest_cart_enabled():
	settings = frappe.get_cached_doc("Webshop Settings")
	return bool(cint(settings.enabled) and cint(settings.get("custom_checkbox_enable_guest_cart")))


def ensure_enabled():
	if not is_guest_cart_enabled():
		frappe.throw(_("Not permitted"), frappe.PermissionError)


def parse_lines(lines):
	if not isinstance(lines, str) or len(lines) > MAX_PAYLOAD:
		frappe.throw(_("Invalid cart"))

	try:
		lines = json.loads(lines)
		# refuses characters that cannot be stored (lone surrogates)
		json.dumps(lines, ensure_ascii=False).encode("utf-8")
	except (ValueError, RecursionError):
		frappe.throw(_("Invalid cart"))

	if not isinstance(lines, list) or len(lines) > MAX_LINES:
		frappe.throw(_("Invalid cart"))

	return lines


def get_web_item(item_code):
	"""The published Website Item of an item, or of its template for a variant."""
	if not isinstance(item_code, str) or not item_code or len(item_code) > MAX_TEXT:
		return None

	fields = ["web_item_name", "thumbnail", "website_image", "route", "published"]
	web_item = frappe.db.get_value("Website Item", {"item_code": item_code}, fields, as_dict=True)

	if not web_item:
		template = frappe.db.get_value("Item", item_code, "variant_of")
		if template:
			web_item = frappe.db.get_value("Website Item", {"item_code": template}, fields, as_dict=True)

	return web_item if web_item and cint(web_item.published) else None


def read_options(configuration):
	if configuration is None:
		return []

	if not isinstance(configuration, list) or len(configuration) > MAX_OPTIONS:
		frappe.throw(_("Invalid cart"))

	options = []
	for c in configuration:
		if not isinstance(c, dict):
			frappe.throw(_("Invalid cart"))

		option = {key: c.get(key) for key in ("id", "attribute", "value")}
		if not all(isinstance(v, str) and v.strip() and len(v) <= MAX_TEXT for v in option.values()):
			frappe.throw(_("Invalid cart"))

		options.append(option)

	return options


def check_line(raw):
	"""Apply the cart rules to one line sent by the browser. Throws if refused."""
	if not isinstance(raw, dict):
		frappe.throw(_("Invalid cart"))

	item_code = raw.get("item_code")
	web_item = get_web_item(item_code)
	if not web_item:
		frappe.throw(_("This item is no longer available."))

	configuration = normalize_config(validate_config(read_options(raw.get("configuration"))))
	# before anything is looked up for an attribute the browser chose
	validate_item_options(item_code, configuration)

	configuration, extra_price = rebuild_configuration_from_server(configuration, web_item.web_item_name)
	if configuration is None:
		frappe.throw(_("A selected option is no longer available."))

	# again: different spellings may now be the same choice
	validate_item_options(item_code, configuration)
	validate_mandatory_attributes(item_code, configuration)

	try:
		qty = float(raw.get("qty"))
	except (TypeError, ValueError):
		qty = 0

	# also refuses "nan" and "inf"
	if not 0 < qty <= MAX_QTY:
		frappe.throw(_("Invalid quantity"))

	if not qty.is_integer():
		frappe.throw(_("Only whole quantities are allowed."))

	min_qty = get_min_qty(item_code)

	return frappe._dict(
		item_code=item_code,
		configuration=configuration,
		extra_price=extra_price,
		qty=max(qty, flt(min_qty)),
		raised=qty < min_qty,
		min_qty=min_qty,
		additional_notes=cstr(raw.get("additional_notes"))[:MAX_NOTES],
		web_item=web_item,
		hash=generate_configuration_hash(normalize_configuration_for_hash(configuration)),
	)


def get_item_label(raw):
	item_code = raw.get("item_code") if isinstance(raw, dict) else None
	web_item = get_web_item(item_code)

	return {
		"item_code": item_code if web_item else None,
		"name": escape_html(web_item.web_item_name) if web_item else _("Unknown item"),
		"route": web_item.route if web_item else None,
	}


def check_lines(lines):
	"""Returns accepted lines (identical ones merged) and rejected ones."""
	accepted, rejected = {}, []

	for ref, raw in enumerate(lines):
		try:
			line = check_line(raw)
		except frappe.ValidationError as e:
			frappe.clear_messages()
			rejected.append(dict(get_item_label(raw), ref=ref, reason=cstr(e)))
			continue

		# messages of accepted lines are not meant for the visitor
		frappe.clear_messages()
		key = (line.item_code, line.hash)
		if key in accepted:
			accepted[key].qty = min(accepted[key].qty + line.qty, flt(MAX_QTY))
			accepted[key].refs.append(ref)
		else:
			line.refs = [ref]
			accepted[key] = line

	return list(accepted.values()), rejected


class GuestRow(frappe._dict):
	"""Enough of a Quotation Item for cart_items.html."""

	def get_formatted(self, field):
		if field == "qty":
			qty = flt(self.get("qty"))
			return cstr(int(qty) if qty.is_integer() else qty)

		return fmt_money(self.get(field), currency=self.get("currency"))


def render_cart(accepted, settings):
	show_prices = bool(
		(cint(settings.enable_checkout) or cint(settings.show_price_in_quotation))
		and not cint(settings.hide_price_for_guest)
	)
	currency = frappe.db.get_value("Price List", settings.price_list, "currency")
	rows, total = [], 0.0

	for line in accepted:
		rate = 0.0
		if show_prices:
			price = get_price(
				line.item_code, settings.price_list, settings.default_customer_group, settings.company
			)
			rate = flt(price.price_list_rate if price else 0) + line.extra_price
			currency = (price.currency if price else None) or currency

		total += rate * line.qty
		rows.append(
			GuestRow(
				name=f"guest-{line.refs[0]}",
				item_code=line.item_code,
				item_name=line.web_item.web_item_name,
				web_item_name=line.web_item.web_item_name,
				thumbnail=line.web_item.thumbnail or line.web_item.website_image,
				custom_item_configurations=json.dumps(line.configuration),
				additional_notes=line.additional_notes,
				qty=line.qty,
				rate=rate,
				amount=rate * line.qty,
				currency=currency,
				is_free_item=0,
			)
		)

	context = {
		"doc": SimpleNamespace(items=rows, get_formatted=lambda field: fmt_money(total, currency=currency)),
		"cart_settings": frappe._dict(enable_checkout=show_prices, show_price_in_quotation=show_prices),
	}

	total_html = ""
	if show_prices and rows:
		total_html = frappe.render_template("templates/includes/cart/cart_items_total.html", context)

		discounts = get_discounts([(row.item_code, row.qty, row.amount) for row in rows])
		if discounts:
			total_html += frappe.render_template(
				"templates/includes/cart/guest_cart_discount.html",
				{
					"discounts": [
						{"title": offer.title, "formatted": fmt_money(amount, currency=currency)}
						for offer, amount in discounts
					],
					"grand_total": fmt_money(total - sum(a for _offer, a in discounts), currency=currency),
				},
			)

	return {
		"items": frappe.render_template("templates/includes/cart/cart_items.html", context),
		"total": total_html,
	}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=120, seconds=60)
def check_guest_cart(lines=None):
	"""Check and price a cart kept in the browser. Writes nothing."""
	ensure_enabled()
	accepted, rejected = check_lines(parse_lines(lines))
	settings = frappe.get_cached_doc("Webshop Settings")

	return dict(
		render_cart(accepted, settings),
		lines=[
			{
				"refs": line.refs,
				"item_code": line.item_code,
				"configuration": [
					{key: c[key] for key in ("id", "attribute", "value")} for c in line.configuration
				],
				"qty": line.qty,
				"additional_notes": line.additional_notes,
				"min_message": _("The minimum quantity for {0} with this configuration is {1}.").format(
					escape_html(line.web_item.web_item_name), line.min_qty
				)
				if line.raised
				else None,
			}
			for line in accepted
		],
		rejected=rejected,
	)


@frappe.whitelist(methods=["POST"])
def sync_guest_cart(lines=None):
	"""Add a browser cart to the cart of the logged-in user."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	ensure_enabled()
	added, rejected = 0, []

	for ref, raw in enumerate(parse_lines(lines)):
		# a refused line must not leave half of its changes behind
		frappe.db.savepoint("guest_cart_line")
		try:
			line = check_line(raw)
			existing = next(
				(
					d
					for d in _get_cart_quotation().items
					if d.item_code == line.item_code and d.custom_config_hash == line.hash
				),
				None,
			)
			# an identical configuration already in the account cart: add up
			update_cart(
				line.item_code,
				line.qty + (flt(existing.qty) if existing else 0),
				additional_notes=line.additional_notes or (existing.additional_notes if existing else None),
				configuration=json.dumps(line.configuration),
			)
			added += 1
		except Exception as e:
			frappe.db.rollback(save_point="guest_cart_line")
			if not isinstance(e, frappe.ValidationError):
				frappe.log_error(title="Guest cart sync failed", message=frappe.get_traceback())
				e = _("This item could not be added.")
			rejected.append(dict(get_item_label(raw), ref=ref, reason=cstr(e)))

		frappe.clear_messages()

	return {"added": added, "rejected": rejected}
