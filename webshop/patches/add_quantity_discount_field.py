from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


def execute():
	"""Marks the total lines made by Webshop Quantity Discount."""
	create_custom_fields(
		{
			"Sales Taxes and Charges": [
				{
					"fieldname": "custom_quantity_discount",
					"label": "Webshop Quantity Discount",
					"fieldtype": "Data",
					"insert_after": "description",
					"read_only": 1,
					"hidden": 1,
					"print_hide": 1,
				}
			]
		}
	)
