# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import json
import hashlib
import unicodedata
import copy
import frappe
import frappe.defaults
from frappe import _, throw
from frappe.contacts.doctype.address.address import get_address_display
from frappe.contacts.doctype.contact.contact import get_contact_name
from frappe.utils import cint, cstr, escape_html, flt, get_fullname, add_days, nowdate
from frappe.utils.nestedset import get_root_of
from webshop.utils import log, parse_json
from webshop.webshop.quantity_discount import apply_quantity_discounts

from erpnext.accounts.utils import get_account_name
from webshop.webshop.doctype.webshop_settings.webshop_settings import (
    get_shopping_cart_settings,
)
from webshop.webshop.utils.product import get_web_item_qty_in_stock

try:
	from erpnext.selling.doctype.quotation.quotation import _make_sales_order
except ImportError:
	from erpnext.selling.doctype.quotation.mapper import _make_sales_order


class WebsitePriceListMissingError(frappe.ValidationError):
    pass

# EXTRA CUSTOM FUNCTIONS
# --------------------------------------------------
def normalize_config(config):
    """
    Normalizes the values send by the front-end to prevent issues down the line
    """
    for c in config:
        c["attribute"] = c["attribute"].strip()
        c["value"] = c["value"].strip()
        if "price" in c:
            c["price"] = float(c["price"])
    return config


def validate_config(config):
    """
    Validates if the config send by the front-end is valid.
    """
    if config is None:
        return []

    if not isinstance(config, list):
        frappe.throw("Invalid configuration format (must be list)")

    ALLOWED_KEYS = {"attribute", "value", "price", "id", "custom"}

    for c in config:

        if not isinstance(c, dict):
            frappe.throw("Invalid config entry (must be object)")

        # reject unknown keys early
        if not set(c.keys()).issubset(ALLOWED_KEYS):
            frappe.throw("Invalid config keys")

        # required fields
        if not c.get("attribute") or not c.get("value"):
            frappe.throw("Missing required config fields")

        if not isinstance(c["attribute"], str) or not isinstance(c["value"], str):
            frappe.throw("Invalid config types")

        # optional price validation
        if "price" in c:
            try:
                c["price"] = float(c["price"])
            except Exception:
                frappe.throw("Invalid price value")

            #if c["price"] < 0:
            #    frappe.throw("Price cannot be negative")

    return config

def normalize_configuration_for_hash(configuration):
    """
    Removes volatile fields from configuration.
    Hash represents the selected options, not their prices.
    """

    return [
        {
            "id": c.get("id"),
            "attribute": c.get("attribute"),
            "value": c.get("value"),
        }
        for c in configuration
    ]

def generate_configuration_hash(configuration):
    """
    Generates deterministic hash based on configuration.
    """
    return hashlib.md5(
        json.dumps(configuration, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()         


def clear_attribute_price_map(doc, method=None, *args):
    """
    Item Attribute hook, so changed options and prices apply to the cart at once.
    after_rename also passes the old and new name.
    """
    for name in {doc.name, *[a for a in args if isinstance(a, str)]}:
        frappe.cache().delete_value(f"attr_price_map:{name}")


def get_attribute_price_map(attribute_name):

    cache_key = f"attr_price_map:{attribute_name}"
    cache = frappe.cache()

    cached = cache.get_value(cache_key)
    if cached:
        return json.loads(cached)

    rows = frappe.get_all(
        "Item Attribute Value",
        filters={"parent": attribute_name},
        fields=["attribute_value", "custom_price"]
    )

    result = {
        r["attribute_value"]: float(r.get("custom_price") or 0)
        for r in rows
    }

    cache.set_value(cache_key, json.dumps(result), expires_in_sec=3600)

    return result

def simplify_value(value):
    """
    Capitals, spaces, punctuation and accents do not make a different choice.
    """
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    return "".join(char for char in decomposed if char.isalnum())


def match_listed_value(value, price_map):
    """
    The listed value that typed text stands for (in either language), or None.
    """
    if value in price_map:
        return value

    typed = simplify_value(value)
    if not typed:
        return None

    return next(
        (
            listed
            for listed in price_map
            if typed in (simplify_value(listed), simplify_value(_(listed)))
        ),
        None,
    )


def rebuild_configuration_from_server(configuration, item_name=None):
    """
    Server is the source of truth.

    - Validates attribute/value combinations
    - Replaces client prices
    - Returns updated configuration and total price
    """

    if not configuration:
        return [], 0.0

    total_extra = 0.0
    updated_configuration = []

    for c in configuration:

        attribute_id = c.get("id")
        attribute_name = c.get("attribute")
        value = c.get("value")

        if not isinstance(attribute_id, str) or not attribute_id or not attribute_name or not value:
            frappe.throw(
                "Invalid configuration entry"
            )

        attr = frappe.db.get_value(
            "Item Attribute",
            attribute_id,
            ["name", "custom_display_name", "custom_checkbox_free_text"],
            as_dict=True,
        )
        # never trust the name sent by the browser
        if attr:
            attribute_name = (attr.custom_display_name or attr.name).strip()

        price_map = get_attribute_price_map(attribute_id)
        is_custom = False

        if attr and value in price_map:
            server_price = price_map[value]
        elif attr and cint(attr.custom_checkbox_free_text):
            # one line only, so typed text cannot pose as extra lines in the summary
            value = " ".join(value.split())
            listed = match_listed_value(value, price_map)

            if listed:
                # typed a listed choice: it costs what the list says
                value = listed
                server_price = price_map[listed]
            else:
                # Cart templates do not auto-escape, so refuse markup in typed values
                if "<" in value or ">" in value:
                    frappe.throw(_("The characters < and > are not allowed."))
                server_price = 0.0
                is_custom = True
        else:
            frappe.msgprint(
                f"Configuration removed because '{escape_html(f'{attribute_name}: {value}')}' "
                f"is no longer available for {escape_html(item_name or 'this item')}.",
                alert=True
            )

            return None, None

        updated_configuration.append({
            "id": attribute_id,
            "attribute": attribute_name,
            "value": value,
            "price": server_price,
        })
        if is_custom:
            updated_configuration[-1]["custom"] = True

        total_extra += server_price

    return updated_configuration, total_extra


@frappe.whitelist(allow_guest=True)
def get_cart_status(item_code):
	"""
	Returns the quantity of a specific item currently in the active cart.
	Returns 0 if not found.
	"""
	log("")
	log(f"=== CHECKING CART STATUS FOR: {item_code} ===")
	log("=" * 60)

	# return 0 if user is a guest
	if frappe.session.user == "Guest":
		log("Guest user detected. Returning qty 0.")
		log("=" * 60)
		log("")
		return {
			"in_cart": False,
			"qty": 0,
			"configurations": []
		}

	# Use the same helper function you use in update_cart
	quotation = _get_cart_quotation()
    
	# Filter for the specific item_code
	items_in_cart = [d for d in quotation.items if d.item_code == item_code]
    
	# Sum the quantity (handles cases where the same item might be added multiple times)
	total_qty = sum(flt(d.qty) for d in items_in_cart)
    
	log(f"Found {total_qty} units of {item_code} in cart.")
	log("=" * 60)
	log("")
	return {
        "in_cart": total_qty > 0,
        "qty": total_qty,
        "configurations": [
            json.loads(d.custom_item_configurations or "[]") for d in items_in_cart
        ]
    }

def generate_configuration_summary(configuration):
    if not configuration:
        return ""

    grouped = {}
    custom_attributes = set()

    for option in configuration:
        attribute = option.get("attribute")
        value = option.get("value")
        price = flt(option.get("price", 0))

        if not attribute or not value:
            continue

        attribute = _(attribute)
        value = _(value)

        label = value

        # not from the list: any extra costs still need to be checked
        if option.get("custom"):
            custom_attributes.add(attribute)

        if price:
            label += f" (+€{price:.2f})"

        grouped.setdefault(attribute, []).append(label)

    summary = ""

    for attribute, values in grouped.items():
        warning = "⚠ " if attribute in custom_attributes else ""
        summary += f"• {warning}{attribute}: {', '.join(values)}\n"

    return summary.strip()




def get_min_qty(item_code):
    """
    Minimum quantity of an item in the cart, 1 if none is set.
    """
    try:
        value = frappe.db.get_value(
            "Item Price",
            {"item_code": item_code, "price_list": "Standard Selling"},
            "custom_initial_quantity"
        )
        return int(float(value)) if value is not None else 1
    except Exception as e:
        log(f"[MIN_QTY ERROR] Failed to fetch or parse custom_initial_quantity: {str(e)}")
        return 1


def validate_quantity(qty):
    """
    Only whole numbers, 0 removes the line.
    """
    try:
        number = float(qty)
    except (TypeError, ValueError):
        number = -1

    # also refuses "nan" and "inf"
    if not (number >= 0 and number.is_integer()):
        frappe.throw(_("Only whole quantities are allowed."))


def validate_item_options(item_code, configuration):
    """
    Options must belong to the item, be chosen once and respect the selection limit.
    Without this, options (with negative prices) could be stacked by hand.
    """
    if not configuration:
        return

    item = frappe.get_cached_doc("Item", item_code)
    allowed = {row.attribute for row in item.get("custom_customization_attributes") or [] if row.attribute}
    chosen = {}

    for c in configuration:
        attribute_id = c.get("id")
        if not isinstance(attribute_id, str) or attribute_id not in allowed:
            frappe.throw(_("A selected option is not available for this item."))

        values = chosen.setdefault(attribute_id, [])
        if c.get("value") in values:
            frappe.throw(_("An option was selected more than once."))
        values.append(c.get("value"))

    for attribute_id, values in chosen.items():
        attr = frappe.get_cached_doc("Item Attribute", attribute_id)
        # as in the configurator: 0 or -1 means no limit for multi select
        limit = cint(attr.get("custom_max_select")) if cint(attr.get("custom_checkbox_multi_select")) else 1

        if limit > 0 and len(values) > limit:
            frappe.throw(
                _("Too many options selected for {0}.").format(
                    _(attr.get("custom_display_name") or attr.name)
                )
            )


def validate_mandatory_attributes(item_code, configuration):
    """
    Throws if an attribute flagged as mandatory has no value.
    """
    item = frappe.get_cached_doc("Item", item_code)
    filled = {c.get("id") for c in configuration}
    missing = []

    for row in item.get("custom_customization_attributes") or []:
        if not row.attribute or row.attribute in filled:
            continue

        attr = frappe.get_cached_doc("Item Attribute", row.attribute)
        if cint(attr.get("custom_checkbox_mandatory")):
            missing.append(_(attr.get("custom_display_name") or attr.name))

    if missing:
        frappe.throw(
            _("Please fill in the following required fields: {0}").format(", ".join(missing)),
            title=_("Missing information")
        )


# --------------------------------------------------
# CUSTOM UPDATE CART (v0.0.4)
#
# Changelog:
# - v0.0.1, Initial clone of original function
# - v0.0.2, Adding "configuration=None" to the function
# - v0.0.3, Apply the item configuration to the item when provided
# - v0.0.4, Enforce initial selling quantity
# --------------------------------------------------

@frappe.whitelist()
def update_cart(item_code, qty, additional_notes=None, with_items=False, configuration=None, is_add_to_cart=False):
	
	log("")
	log("=== CUSTOM UPDATE_CART START ===")
	log("=" * 60)

	log(f"item_code={item_code}")
	log(f"qty={qty}")
	log(f"additional_notes={additional_notes}")
	log(f"with_items={with_items}")
	log(f"is_add_to_cart={is_add_to_cart}")
	log(f"configuration={configuration}")

	validate_quantity(qty)

	item_configuration = json.loads(configuration or "[]") 
	item_configuration = validate_config(item_configuration)
	item_configuration = normalize_config(item_configuration)
	item_configuration_original = copy.deepcopy(item_configuration)
	item_configuration_original_hash = generate_configuration_hash(
		normalize_configuration_for_hash(item_configuration_original)
	)
	item_configuration, item_configuration_price = (
		rebuild_configuration_from_server(
			item_configuration,
			item_code
		)
	)

	# configuration no longer exists
	if item_configuration is None:
		valid_configuration = False
	else:
		valid_configuration = True

	quotation = _get_cart_quotation()
	if valid_configuration:
		item_is_customized = bool(item_configuration)
		item_configuration_hash = generate_configuration_hash(
			normalize_configuration_for_hash(item_configuration)
		)
		item_configuration_summary = generate_configuration_summary(
			item_configuration
		)
		item_configuration_summary = generate_configuration_summary(item_configuration)
		
		# a line added before an attribute was renamed still has the old hash
		line_hashes = {item_configuration_hash, item_configuration_original_hash}

		log(f"item_configuration={item_configuration}")
		log(f"item_configuration_hash={item_configuration_hash}")
		log(f"item_configuration_price={item_configuration_price}")

		# Force qty to float immediately to ensure all numerical comparisons are safe
		qty = flt(qty)
		
		log(f"quotation name={quotation.get('name')}")
		quotation.valid_till = add_days(nowdate(), 14)
		log(f"quotation valid_till={quotation.get("valid_till")}")
		log(f"party name={quotation.get('party_name')}")
		log(f"party type={quotation.get('quotation_to')}")


		empty_card = False    
		if qty == 0:
			log(f"[ITEM_REMOVAL] qty: {qty}, total quotation items: {len(quotation.items)}")
			quotation_items = [
				d for d in quotation.items
				if not (
					d.item_code == item_code
					and d.custom_config_hash in line_hashes
				)
			]
			log(f"[ITEM_REMOVAL] quotation item qty after removal: {len(quotation_items)}")
			if quotation_items:
				quotation.set("items", quotation_items)
			else:
				empty_card = True

		else:
			warehouse = frappe.get_cached_value(
				"Website Item", {"item_code": item_code}, "website_warehouse"
			)
			
			quotation_items = [
				d for d in quotation.items
				if d.item_code == item_code
				and d.custom_config_hash in line_hashes
			]        
			
			# Not on quantity or note changes, so older cart lines stay editable
			if cint(is_add_to_cart) or not quotation_items:
				validate_item_options(item_code, item_configuration)
				validate_mandatory_attributes(item_code, item_configuration)

			# ENFORCE MINIMUM PURCHASE QUANTITY)
			########################################################################
			# The minimum applies to every line, so to each configuration on its own
			min_qty = get_min_qty(item_code)

			if quotation_items and cint(is_add_to_cart):
				qty = flt(quotation_items[0].qty) + 1

			if qty < min_qty:
				log(f"[MIN_QTY CHECK] CRITICAL: {qty} is below the minimum of {min_qty}. Overriding qty.")
				# tell the customer why an existing line did not go lower
				if quotation_items and not cint(is_add_to_cart):
					item_name = frappe.get_cached_value("Item", item_code, "item_name") or item_code
					frappe.msgprint(
						_("The minimum quantity for {0} with this configuration is {1}.").format(
							escape_html(item_name), min_qty
						),
						title=_("Minimum quantity")
					)
				qty = flt(min_qty)
			else:
				log(f"[MIN_QTY CHECK] Quantity {qty} is valid (Minimum is {min_qty}).")
			########################################################################
			
			if not quotation_items:
				log(f"appending item to quotation:")
				log(f"doctype=doctype")
				log(f"item_code={item_code}")
				log(f"qty={qty}")
				log(f"additional_notes={additional_notes}")
				log(f"warehouse={warehouse}")
				log(f"custom_config_hash={item_configuration_hash}")
				log(f"custom_item_configurations={json.dumps(item_configuration)}")            
				quotation.append(
					"items",
					{
						"doctype": "Quotation Item",
						"item_code": item_code,
						"qty": qty,
						"additional_notes": additional_notes,
						"warehouse": warehouse,
						"custom_config_hash": item_configuration_hash,            
						"custom_item_configurations": json.dumps(item_configuration), 
						"custom_item_configurations_summary": item_configuration_summary,
						"custom_customized": item_is_customized
					},
				)
			else:
				log(f"Updating quotation items")
				log(f"qty={qty}")
				log(f"warehouse={warehouse}")
				log(f"additional_notes={additional_notes}")
				quotation_items[0].qty = flt(qty)
				quotation_items[0].warehouse = warehouse
				quotation_items[0].custom_config_hash = item_configuration_hash
				quotation_items[0].custom_item_configurations = json.dumps(item_configuration)
				quotation_items[0].custom_item_configurations_summary = item_configuration_summary
				quotation_items[0].additional_notes = additional_notes
	else:
		# Only drop the line with the invalid configuration, keep the rest of the cart
		stale_items = [
			d for d in quotation.items
			if d.item_code == item_code
			and d.custom_config_hash == item_configuration_original_hash
		]
		if not stale_items:
			frappe.throw(_("This configuration is no longer available. Please reload the page and choose again."))

		quotation.remove(stale_items[0])
		empty_card = not quotation.items
		frappe.msgprint(
			f"{item_code} removed from cart because the configuration is no longer valid."
		)

	log(f"Applying cart settings")
	apply_cart_settings(quotation=quotation)
  
	quotation.flags.ignore_permissions = True

	if not empty_card:
		log(f"Quotation save")
		quotation.save()
	else:
		log(f"Quotation delete")
		quotation.delete()
		quotation = None

	log(f"Applying cart count")
	set_cart_count(quotation)

	log(f"Return render_template")
	log("=" * 60)
	log("=== CUSTOM UPDATE_CART END ===")
	log("")
	if cint(with_items):                 
		context = get_cart_quotation(quotation)
			
		return {
            "items": frappe.render_template(
                "templates/includes/cart/cart_items.html", context
            ),
            "total": frappe.render_template(
                "templates/includes/cart/cart_items_total.html", context
            ),
            "taxes_and_totals": frappe.render_template(
                "templates/includes/cart/cart_payment_summary.html", context
            )
        }
	else:
		return {"name": quotation.name if quotation else None}
# ----------------------------------------------------------------------------------------------------


def set_cart_count(quotation=None):
	if cint(frappe.db.get_singles_value("Webshop Settings", "enabled")):
		if not quotation:
			quotation = _get_cart_quotation()
		cart_count = cstr(cint(quotation.get("total_qty")))

		if hasattr(frappe.local, "cookie_manager"):
			frappe.local.cookie_manager.set_cookie("cart_count", cart_count)


@frappe.whitelist()
def get_cart_quotation(doc=None):
	party = get_party()

	if not doc:
		quotation = _get_cart_quotation(party)
		doc = quotation
		set_cart_count(quotation)

	addresses = get_address_docs(party=party)

	if not doc.customer_address and addresses:
		update_cart_address("billing", addresses[0].name)

	return {
		"doc": decorate_quotation_doc(doc),
		"shipping_addresses": get_shipping_addresses(party),
		"billing_addresses": get_billing_addresses(party),
		"shipping_rules": get_applicable_shipping_rules(party),
		"cart_settings": frappe.get_cached_doc("Webshop Settings"),
	}


@frappe.whitelist()
def get_shipping_addresses(party=None):
	if not party:
		party = get_party()
	addresses = get_address_docs(party=party)
	return [
		{
			"name": address.name,
			"title": address.address_title,
			"display": address.display,
		}
		for address in addresses
		if address.address_type == "Shipping"
	]


@frappe.whitelist()
def get_billing_addresses(party=None):
	if not party:
		party = get_party()
	addresses = get_address_docs(party=party)
	return [
		{
			"name": address.name,
			"title": address.address_title,
			"display": address.display,
		}
		for address in addresses
		if address.address_type == "Billing"
	]


@frappe.whitelist()
def place_order():
	quotation = _get_cart_quotation()
	cart_settings = frappe.get_cached_doc("Webshop Settings")
	quotation.company = cart_settings.company

	quotation.flags.ignore_permissions = True
	quotation.submit()

	if quotation.quotation_to == "Lead" and quotation.party_name:
		# company used to create customer accounts
		frappe.defaults.set_user_default("company", quotation.company)

	if not (quotation.shipping_address_name or quotation.customer_address):
		frappe.throw(_("Set Shipping Address or Billing Address"))

	sales_order = frappe.get_doc(
		_make_sales_order(
			quotation.name, ignore_permissions=True
		)
	)
	sales_order.payment_schedule = []

	if not cint(cart_settings.allow_items_not_in_stock):
		for item in sales_order.get("items"):
			item.warehouse = frappe.db.get_value(
				"Website Item", {"item_code": item.item_code}, "website_warehouse"
			)
			is_stock_item = frappe.db.get_value("Item", item.item_code, "is_stock_item")

			if is_stock_item:
				item_stock = get_web_item_qty_in_stock(
					item.item_code, "website_warehouse"
				)
				if not cint(item_stock.in_stock):
					throw(_("{0} Not in Stock").format(item.item_code))
				if item.qty > item_stock.stock_qty:
					throw(
						_("Only {0} in Stock for item {1}").format(
							item_stock.stock_qty, item.item_code
						)
					)

	sales_order.flags.ignore_permissions = True
	sales_order.insert()
	sales_order.submit()

	if hasattr(frappe.local, "cookie_manager"):
		frappe.local.cookie_manager.delete_cookie("cart_count")

	return sales_order.name


@frappe.whitelist()
def request_for_quotation():
	quotation = _get_cart_quotation()
	quotation.flags.ignore_permissions = True

	if get_shopping_cart_settings().save_quotations_as_draft:
		quotation.save()
	else:
		quotation.submit()

	return quotation.name


@frappe.whitelist()
def update_cart_ORIGINAL(item_code, qty, additional_notes=None, with_items=False):
	quotation = _get_cart_quotation()

	empty_card = False
	qty = flt(qty)
	if qty == 0:
		quotation_items = quotation.get("items", {"item_code": ["!=", item_code]})
		if quotation_items:
			quotation.set("items", quotation_items)
		else:
			empty_card = True

	else:
		warehouse = frappe.get_cached_value(
			"Website Item", {"item_code": item_code}, "website_warehouse"
		)

		quotation_items = quotation.get("items", {"item_code": item_code})
		if not quotation_items:
			quotation.append(
				"items",
				{
					"doctype": "Quotation Item",
					"item_code": item_code,
					"qty": qty,
					"additional_notes": additional_notes,
					"warehouse": warehouse,
				},
			)
		else:
			quotation_items[0].qty = qty
			quotation_items[0].warehouse = warehouse
			quotation_items[0].additional_notes = additional_notes

	apply_cart_settings(quotation=quotation)

	quotation.flags.ignore_permissions = True
	quotation.payment_schedule = []
	if not empty_card:
		quotation.save()
	else:
		quotation.delete()
		quotation = None

	set_cart_count(quotation)

	if cint(with_items):
		context = get_cart_quotation(quotation)
		return {
			"items": frappe.render_template(
				"templates/includes/cart/cart_items.html", context
			),
			"total": frappe.render_template(
				"templates/includes/cart/cart_items_total.html", context
			),
			"taxes_and_totals": frappe.render_template(
				"templates/includes/cart/cart_payment_summary.html", context
			),
		}
	else:
		return {"name": quotation.name}


@frappe.whitelist()
def get_shopping_cart_menu(context=None):
	if not context:
		context = get_cart_quotation()

	return frappe.render_template("templates/includes/cart/cart_dropdown.html", context)


@frappe.whitelist()
def add_new_address(doc):
	doc = frappe.parse_json(doc)
	doc.update({"doctype": "Address"})
	address = frappe.get_doc(doc)
	address.save(ignore_permissions=True)

	return address

@frappe.whitelist(allow_guest=True)
def create_lead_for_item_inquiry(
	lead,
	subject,
	message,
	item_code,
	item_route,
):
	lead = frappe.parse_json(lead)

	# Find an existing Product Inquiry Lead for this customer + item
	existing_lead = frappe.db.get_value(
		"Lead",
		{
			"email_id": lead.get("email_id"),
			"custom_item_code": item_code,
			"utm_source": "Product Inquiry",
		},
		"name",
	)

	if existing_lead:
		lead_doc = frappe.get_doc("Lead", existing_lead)

		# Keep the latest inquiry information on the Lead		
		lead_doc.set("custom_item_code", item_code)
		lead_doc.set("custom_inquiry", message)
		lead_doc.set("custom_inquiry_route", item_route)
		lead_doc.save(ignore_permissions=True)

	else:
		lead_doc = frappe.new_doc("Lead")

		for fieldname in ("lead_name", "company_name", "email_id", "phone"):
			lead_doc.set(fieldname, lead.get(fieldname))

		lead_doc.set("lead_owner", "")
		lead_doc.set("utm_source", "Product Inquiry")		
		lead_doc.set("custom_item_code", item_code)
		lead_doc.set("custom_inquiry", message)
		lead_doc.set("custom_inquiry_route", item_route)

		lead_doc.insert(ignore_permissions=True)

	# Keep every inquiry in the Lead timeline
	lead_doc.add_comment(
		"Comment",
		text="""
		<div>
			<h5>{subject}</h5>
			<p>{message}</p>
		</div>
		""".format(
			subject=subject,
			message=message,
		),
	)

	return lead_doc


@frappe.whitelist()
def get_terms_and_conditions(terms_name):
	return frappe.db.get_value("Terms and Conditions", terms_name, "terms")


@frappe.whitelist()
def update_cart_address(address_type, address_name):
	quotation = _get_cart_quotation()
	address_doc = frappe.get_doc("Address", address_name).as_dict()
	address_display = get_address_display(address_doc)

	if address_type.lower() == "billing":
		quotation.customer_address = address_name
		quotation.address_display = address_display
		quotation.shipping_address_name = (
			quotation.shipping_address_name or address_name
		)
		address_doc = next(
			(doc for doc in get_billing_addresses() if doc["name"] == address_name),
			None,
		)
	elif address_type.lower() == "shipping":
		quotation.shipping_address_name = address_name
		quotation.shipping_address = address_display
		quotation.customer_address = quotation.customer_address or address_name
		address_doc = next(
			(doc for doc in get_shipping_addresses() if doc["name"] == address_name),
			None,
		)
	apply_cart_settings(quotation=quotation)

	quotation.flags.ignore_permissions = True
	quotation.save()

	context = get_cart_quotation(quotation)
	context["address"] = address_doc

	return {
		"taxes": frappe.render_template(
			"templates/includes/order/order_taxes.html", context
		),
		"address": frappe.render_template(
			"templates/includes/cart/address_card.html", context
		),
	}


def guess_territory():
	territory = None
	geoip_country = frappe.session.get("session_country")
	if geoip_country:
		territory = frappe.db.get_value("Territory", geoip_country)

	return (
		territory
		or get_root_of("Territory")
	)


def decorate_quotation_doc(doc):
	for d in doc.get("items", []):
		item_code = d.item_code
		fields = ["web_item_name", "thumbnail", "website_image", "description", "route"]

		# Variant Item
		if not frappe.db.exists("Website Item", {"item_code": item_code}):
			variant_data = frappe.db.get_values(
				"Item",
				filters={"item_code": item_code},
				fieldname=["variant_of", "item_name", "image"],
				as_dict=True,
			)[0]
			item_code = variant_data.variant_of
			fields = fields[1:]
			d.web_item_name = variant_data.item_name

			if variant_data.image:  # get image from variant or template web item
				d.thumbnail = variant_data.image
				fields = fields[2:]

		d.update(
			frappe.db.get_value(
				"Website Item", {"item_code": item_code}, fields, as_dict=True
			)
		)

		website_warehouse = frappe.get_cached_value(
			"Website Item", {"item_code": item_code}, "website_warehouse"
		)

		d.warehouse = website_warehouse

	return doc


def _get_cart_quotation(party=None):
	"""Return the open Quotation of type "Shopping Cart" or make a new one"""
	if not party:
		party = get_party()

	quotation = frappe.get_all(
		"Quotation",
		fields=["name"],
		filters={
			"party_name": party.name,
			"contact_email": frappe.session.user,
			"order_type": "Shopping Cart",
			"docstatus": 0,
		},
		order_by="modified desc",
		limit_page_length=1,
	)

	if quotation:
		qdoc = frappe.get_doc("Quotation", quotation[0].name)
	else:
		company = frappe.db.get_single_value("Webshop Settings", "company")
		qdoc = frappe.get_doc(
			{
				"doctype": "Quotation",
				"naming_series": get_shopping_cart_settings().quotation_series
				or "QTN-CART-",
				"quotation_to": party.doctype,
				"company": company,
				"order_type": "Shopping Cart",
				"status": "Draft",
				"docstatus": 0,
				"__islocal": 1,
				"party_name": party.name,
			}
		)

		qdoc.contact_person = frappe.db.get_value(
			"Contact", {"email_id": frappe.session.user}
		)
		qdoc.contact_email = frappe.session.user

		qdoc.flags.ignore_permissions = True
		qdoc.run_method("set_missing_values")
		apply_cart_settings(party, qdoc)

	return qdoc


def update_party(fullname, company_name=None, mobile_no=None, phone=None):
	party = get_party()

	party.customer_name = company_name or fullname
	party.customer_type = "Company" if company_name else "Individual"

	contact_name = frappe.db.get_value("Contact", {"email_id": frappe.session.user})
	contact = frappe.get_doc("Contact", contact_name)
	contact.first_name = fullname
	contact.last_name = None
	contact.customer_name = party.customer_name
	contact.mobile_no = mobile_no
	contact.phone = phone
	contact.flags.ignore_permissions = True
	contact.save()

	party_doc = frappe.get_doc(party.as_dict())
	party_doc.flags.ignore_permissions = True
	party_doc.save()

	qdoc = _get_cart_quotation(party)
	if not qdoc.get("__islocal"):
		qdoc.customer_name = company_name or fullname
		qdoc.run_method("set_missing_lead_customer_details")
		qdoc.flags.ignore_permissions = True
		qdoc.save()


def apply_cart_settings(party=None, quotation=None):
	if not party:
		party = get_party()
	if not quotation:
		quotation = _get_cart_quotation(party)

	cart_settings = frappe.get_cached_doc("Webshop Settings")

	set_price_list_and_rate(quotation, cart_settings)

	quotation.run_method("calculate_taxes_and_totals")

	set_taxes(quotation, cart_settings)

	_apply_shipping_rule(party, quotation, cart_settings)

	apply_quantity_discounts(quotation)


def apply_option_prices(quotation):
	"""
	Add the price of the chosen options to the list price of every configured line,
	so that discounts of pricing rules come off afterwards.

	Not stored as a margin: ERPNext removes margins on lines with a pricing rule.
	"""
	for item in quotation.get("items"):
		configuration = parse_json(item.get("custom_item_configurations"))
		if not configuration or not flt(item.price_list_rate):
			continue

		extra = sum(flt(c.get("price")) for c in configuration)
		item.price_list_rate = flt(item.price_list_rate + extra, item.precision("price_list_rate"))
		item.margin_type = None
		item.margin_rate_or_amount = 0
		item.rate_with_margin = item.price_list_rate
		item.rate = flt(item.price_list_rate - flt(item.discount_amount), item.precision("rate"))
		log(
			f"[OPTION PRICES] {item.item_code}: options {extra}, list {item.price_list_rate}, "
			f"discount {item.discount_amount}, rate {item.rate}"
		)


def set_price_list_and_rate(quotation, cart_settings):
	"""set price list based on billing territory"""

	_set_price_list(cart_settings, quotation)

	# reset values
	quotation.price_list_currency = (
		quotation.currency
	) = quotation.plc_conversion_rate = quotation.conversion_rate = None
	for item in quotation.get("items"):
		item.price_list_rate = item.discount_percentage = item.rate = item.amount = None
		item.discount_amount = 0
		# pricing rules are matched on stock_qty, which still holds the old quantity
		item.stock_qty = flt(item.qty) * flt(item.conversion_factor or 1)

	# refetch values
	quotation.run_method("set_price_list_and_item_details")
	apply_option_prices(quotation)

	if hasattr(frappe.local, "cookie_manager"):
		# set it in cookies for using in product page
		frappe.local.cookie_manager.set_cookie(
			"selling_price_list", quotation.selling_price_list
		)


def _set_price_list(cart_settings, quotation=None):
	"""Set price list based on customer or shopping cart default"""
	from erpnext.accounts.party import get_default_price_list

	party_name = quotation.get("party_name") if quotation else get_party().get("name")
	selling_price_list = None

	# check if default customer price list exists
	if party_name and frappe.db.exists("Customer", party_name):
		selling_price_list = get_default_price_list(
			frappe.get_doc("Customer", party_name)
		)

	# check default price list in shopping cart
	if not selling_price_list:
		selling_price_list = cart_settings.price_list

	if quotation:
		quotation.selling_price_list = selling_price_list

	return selling_price_list


def set_taxes(quotation, cart_settings):
	"""set taxes based on billing territory"""
	from erpnext.accounts.party import set_taxes

	customer_group = frappe.db.get_value(
		"Customer", quotation.party_name, "customer_group"
	)

	quotation.taxes_and_charges = set_taxes(
		quotation.party_name,
		"Customer",
		quotation.transaction_date,
		quotation.company,
		customer_group=customer_group,
		supplier_group=None,
		tax_category=quotation.tax_category,
		billing_address=quotation.customer_address,
		shipping_address=quotation.shipping_address_name,
		use_for_shopping_cart=1,
	)
	#
	# 	# clear table
	quotation.set("taxes", [])
	#
	# 	# append taxes
	quotation.append_taxes_from_master()
	quotation.append_taxes_from_item_tax_template()


def get_party(user=None):
	if not user:
		user = frappe.session.user

	contact_name = get_contact_name(user)
	party = None

	if contact_name:
		contact = frappe.get_doc("Contact", contact_name)
		if contact.links:
			party_doctype = contact.links[0].link_doctype
			party = contact.links[0].link_name

	cart_settings = frappe.get_cached_doc("Webshop Settings")

	debtors_account = ""

	if cart_settings.enable_checkout:
		debtors_account = get_debtors_account(cart_settings)

	if party:
		doc = frappe.get_doc(party_doctype, party)
		if doc.doctype in ["Customer", "Supplier"]:
			if not frappe.db.exists("Portal User", {"parent": doc.name, "user": user}):
				doc.append("portal_users", {"user": user})
				doc.flags.ignore_permissions = True
				doc.flags.ignore_mandatory = True
				doc.save()

		return doc

	elif not frappe.db.exists("Portal User", {"user": user}):
		if not cart_settings.enabled:
			frappe.local.flags.redirect_location = "/contact"
			raise frappe.Redirect
		customer = frappe.new_doc("Customer")
		fullname = get_fullname(user)
		customer.update(
			{
				"customer_name": fullname,
				"customer_type": "Individual",
				"customer_group": get_shopping_cart_settings().default_customer_group,
				"territory": get_root_of("Territory"),
			}
		)

		customer.append("portal_users", {"user": user})

		if debtors_account:
			customer.update(
				{
					"accounts": [
						{"company": cart_settings.company, "account": debtors_account}
					]
				}
			)

		customer.flags.ignore_mandatory = True
		customer.insert(ignore_permissions=True)

		contact = frappe.new_doc("Contact")
		contact.update(
			{"first_name": fullname, "email_ids": [{"email_id": user, "is_primary": 1}]}
		)
		contact.append("links", dict(link_doctype="Customer", link_name=customer.name))
		contact.flags.ignore_mandatory = True
		contact.insert(ignore_permissions=True)

		return customer
	else:
		customer = frappe.db.get_value(
			"Portal User", {"user": user}, ["parent"]
		)

		if frappe.db.exists("Customer", customer):
			return frappe.get_doc("Customer", customer)


def get_debtors_account(cart_settings):
	if not cart_settings.payment_gateway_account:
		frappe.throw(_("Payment Gateway Account not set"), _("Mandatory"))

	payment_gateway_account_currency = frappe.get_doc(
		"Payment Gateway Account", cart_settings.payment_gateway_account
	).currency

	account_name = _("Debtors ({0})").format(payment_gateway_account_currency)

	debtors_account_name = get_account_name(
		"Receivable",
		"Asset",
		is_group=0,
		account_currency=payment_gateway_account_currency,
		company=cart_settings.company,
	)

	if not debtors_account_name:
		debtors_account = frappe.get_doc(
			{
				"doctype": "Account",
				"account_type": "Receivable",
				"root_type": "Asset",
				"is_group": 0,
				"parent_account": get_account_name(
					root_type="Asset", is_group=1, company=cart_settings.company
				),
				"account_name": account_name,
				"currency": payment_gateway_account_currency,
			}
		).insert(ignore_permissions=True)

		return debtors_account.name

	else:
		return debtors_account_name


def get_address_docs(
    doctype=None,
    txt=None,
    filters=None,
    limit_start=0,
    limit_page_length=20,
    party=None,
):
	if not party:
		party = get_party()

	if not party:
		return []

	address_names = frappe.db.get_all(
		"Dynamic Link",
		fields=("parent"),
		filters=dict(
			parenttype="Address", link_doctype=party.doctype, link_name=party.name
		),
	)

	out = []

	for a in address_names:
		address = frappe.get_doc("Address", a.parent)
		address.display = get_address_display(address.as_dict())
		out.append(address)

	return out


@frappe.whitelist()
def apply_shipping_rule(shipping_rule):
	quotation = _get_cart_quotation()

	quotation.shipping_rule = shipping_rule

	apply_cart_settings(quotation=quotation)

	quotation.flags.ignore_permissions = True
	quotation.save()

	return get_cart_quotation(quotation)


def _apply_shipping_rule(party=None, quotation=None, cart_settings=None):
	if not quotation.shipping_rule:
		shipping_rules = get_shipping_rules(quotation, cart_settings)

		if not shipping_rules:
			return

		elif quotation.shipping_rule not in shipping_rules:
			quotation.shipping_rule = shipping_rules[0]

	if quotation.shipping_rule:
		quotation.run_method("apply_shipping_rule")
		quotation.run_method("calculate_taxes_and_totals")


def get_applicable_shipping_rules(party=None, quotation=None):
	shipping_rules = get_shipping_rules(quotation)

	if shipping_rules:
		rule_label_map = frappe.db.get_values("Shipping Rule", shipping_rules, "label")
		# we need this in sorted order as per the position of the rule in the settings page
		return [[rule, rule] for rule in shipping_rules]


def get_shipping_rules(quotation=None, cart_settings=None):
	if not quotation:
		quotation = _get_cart_quotation()

	shipping_rules = []
	if quotation.shipping_address_name:
		country = frappe.db.get_value(
			"Address", quotation.shipping_address_name, "country"
		)
		if country:
			sr_country = frappe.qb.DocType("Shipping Rule Country")
			sr = frappe.qb.DocType("Shipping Rule")
			query = (
				frappe.qb.from_(sr_country)
				.join(sr)
				.on(sr.name == sr_country.parent)
				.select(sr.name)
				.distinct()
				.where((sr_country.country == country) & (sr.disabled != 1) & (sr.shipping_rule_type == "Selling"))
			)
			result = query.run(as_list=True)
			shipping_rules = [x[0] for x in result]

	return shipping_rules


def get_address_territory(address_name):
	"""Tries to match city, state and country of address to existing territory"""
	territory = None

	if address_name:
		address_fields = frappe.db.get_value(
			"Address", address_name, ["city", "state", "country"]
		)
		for value in address_fields:
			territory = frappe.db.get_value("Territory", value)
			if territory:
				break

	return territory


def show_terms(doc):
	return doc.tc_name


@frappe.whitelist(allow_guest=True)
def apply_coupon_code(applied_code, applied_referral_sales_partner):
    if not applied_code:
        frappe.throw(_("Please enter a coupon code"))

    coupon_list = frappe.get_all(
        "Coupon Code",
        filters={"coupon_code": applied_code},
    )

    if not coupon_list:
        frappe.throw(_("Please enter a valid coupon code"))

    coupon_name = coupon_list[0].name

    from erpnext.accounts.doctype.pricing_rule.utils import validate_coupon_code

    validate_coupon_code(coupon_name)

    quotation = _get_cart_quotation()

    quotation.flags.ignore_permissions = True
    quotation.ignore_pricing_rule = 0
    quotation.coupon_code = coupon_name

    from erpnext.accounts.doctype.pricing_rule.utils import (
        apply_pricing_rule_on_transaction,
    )
    
    log("BEFORE APPLY")
    log("discount_amount = " + str(quotation.discount_amount))
    log("additional_discount_percentage = " + str(
        quotation.additional_discount_percentage
    ))
    log("net_total = " + str(quotation.net_total))
    log("grand_total = " + str(quotation.grand_total))

    apply_pricing_rule_on_transaction(quotation)

    log("AFTER APPLY")
    log("discount_amount = " + str(quotation.discount_amount))
    log("additional_discount_percentage = " + str(
        quotation.additional_discount_percentage
    ))
    log("net_total = " + str(quotation.net_total))
    log("grand_total = " + str(quotation.grand_total))

    if applied_referral_sales_partner:
        sales_partner = frappe.db.get_value(
            "Sales Partner",
            {"referral_code": applied_referral_sales_partner},
            "name",
        )

        if sales_partner:
            quotation.referral_sales_partner = sales_partner

    # IMPORTANT:
    # This actually evaluates the Pricing Rules against the items.
    quotation.set_missing_item_details()

    # Now recalculate totals using the updated item rates/discounts.
    quotation.calculate_taxes_and_totals()

    log("PRICING RULE:")
    log(
        frappe.db.get_value(
            "Pricing Rule",
            "PRLE-0005",
            [
                "apply_on",
                "coupon_code_based",
                "selling",
                "applicable_for",
                "customer_group",
                "for_price_list",
                "company",
                "currency",
                "valid_from",
                "valid_upto",
                "rate_or_discount",
                "discount_percentage",
                "apply_discount_on",
            ],
            as_dict=True,
        )
    )

    quotation.save()    
    return quotation

 
@frappe.whitelist(allow_guest=True)
def remove_coupon_code():
	quotation = _get_cart_quotation()
	quotation.coupon_code = ""
	quotation.referral_sales_partner = ""
	quotation.flags.ignore_permissions = True

	# reset discount amount if coupon code is removed (on desk it is done in client side)
	# as we are enabling ignore_pricing_rule, so we also need to manually reset discount percentage
	quotation.discount_amount = 0
	quotation.additional_discount_percentage = 0
	quotation.ignore_pricing_rule = 1

	quotation.save()

	return quotation