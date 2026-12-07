"""
One-off: remove the Website Slideshows of Website Items and their images, after
the images have been migrated to the item folders.

	bench --site <site> execute webshop.webshop.slideshow_cleanup.cleanup_slideshows
	bench --site <site> execute webshop.webshop.slideshow_cleanup.cleanup_slideshows --kwargs "{'dry_run': 0}"

Without dry_run 0 nothing is changed.

A slideshow is kept if anything other than a Website Item links to it.
A file is kept if it has no identical copy in the item folder, is attached to
something else, or is mentioned anywhere else in the database.
"""

import filecmp
import os
from urllib.parse import quote, unquote

import frappe
from frappe.utils import cint

from webshop.webshop.item_media import get_item_path

SLIDESHOW = "Website Slideshow"

# history and logs mention files without using them
IGNORED_TABLES = {
	"tabFile",  # checked separately
	"tabAccess Log",
	"tabActivity Log",
	"tabDeleted Document",
	"tabError Log",
	"tabRoute History",
	"tabScheduled Job Log",
	"tabVersion",
	"tabView Log",
	"tabWeb Page View",
}


def cleanup_slideshows(dry_run=1):
	dry_run = cint(dry_run)

	if frappe.db.db_type != "mariadb":
		frappe.throw("The reference scan is written for MariaDB only")

	web_items = frappe.get_all(
		"Website Item",
		filters={"slideshow": ["is", "set"]},
		fields=["name", "item_code", "slideshow"],
	)
	users = {}
	for web_item in web_items:
		users.setdefault(web_item.slideshow, []).append(web_item)

	used_elsewhere = get_slideshows_used_elsewhere()
	targets = sorted(s for s in users if s not in used_elsewhere)

	# url -> target slideshows that show it or hold it as attachment
	urls = {}
	for slideshow in targets:
		rows = frappe.get_doc(SLIDESHOW, slideshow).get("slideshow_items") or []
		attached = frappe.get_all(
			"File",
			filters={"attached_to_doctype": SLIDESHOW, "attached_to_name": slideshow},
			pluck="file_url",
		)
		for url in [row.image for row in rows] + attached:
			if url:
				urls.setdefault(url, set()).add(slideshow)

	keep = {url: set() for url in urls}

	for url, slideshows in urls.items():
		path = get_public_file_path(url)
		if not path:
			keep[url].add("not a public file on this server")
			continue

		for slideshow in slideshows:
			for web_item in users[slideshow]:
				if os.path.isfile(path) and not has_copy(path, web_item.item_code):
					keep[url].add(f"no copy in the folder of item {web_item.item_code}")

		for file in frappe.get_all(
			"File", filters={"file_url": url}, fields=["attached_to_doctype", "attached_to_name"]
		):
			doctype, name = file.attached_to_doctype, file.attached_to_name
			if doctype and not (doctype == SLIDESHOW and name in targets):
				keep[url].add(f"attached to {doctype} {name}")

	find_references(keep, targets)
	delete_urls = sorted(url for url in urls if not keep[url])

	result = {
		"dry_run": bool(dry_run),
		"delete_slideshows": targets,
		"keep_slideshows": {s: used_elsewhere[s] for s in users if s in used_elsewhere},
		"delete_files": delete_urls,
		"keep_files": {url: sorted(reasons) for url, reasons in keep.items() if reasons},
	}

	if dry_run:
		return result

	for slideshow in targets:
		for web_item in users[slideshow]:
			frappe.db.set_value("Website Item", web_item.name, "slideshow", None)

		# deleting a document also deletes its attachments, so detach what is kept
		for file in frappe.get_all(
			"File",
			filters={"attached_to_doctype": SLIDESHOW, "attached_to_name": slideshow},
			fields=["name", "file_url"],
		):
			if file.file_url not in delete_urls:
				frappe.db.set_value(
					"File",
					file.name,
					{"attached_to_doctype": None, "attached_to_name": None, "attached_to_field": None},
				)

		frappe.delete_doc(SLIDESHOW, slideshow, ignore_permissions=True)
		frappe.db.commit()

	for url in delete_urls:
		for name in frappe.get_all("File", filters={"file_url": url}, pluck="name"):
			frappe.delete_doc("File", name, ignore_permissions=True)
		frappe.db.commit()

		# files without a File document, or left behind by it
		path = get_public_file_path(url)
		if os.path.isfile(path) and not frappe.db.exists("File", {"file_url": url}):
			os.remove(path)

	return result


def get_public_file_path(url):
	"""Path of a /files/ url, or None for private, external or odd urls."""
	url = unquote(url.split("?")[0])
	if not url.startswith("/files/"):
		return None

	public_files = os.path.realpath(frappe.get_site_path("public", "files"))
	path = os.path.realpath(frappe.get_site_path("public", url.lstrip("/")))

	return path if path.startswith(public_files + os.sep) else None


def has_copy(path, item_code):
	folder = get_item_path(item_code)
	if not folder or not os.path.isdir(folder):
		return False

	for name in os.listdir(folder):
		other = os.path.join(folder, name)
		if os.path.isfile(other) and filecmp.cmp(path, other, shallow=False):
			return True

	return False


def get_slideshows_used_elsewhere():
	"""Slideshows linked from anything other than Website Item."""
	fields = [
		(f.parent, f.fieldname)
		for f in frappe.get_all(
			"DocField", filters={"fieldtype": "Link", "options": SLIDESHOW}, fields=["parent", "fieldname"]
		)
	] + [
		(f.dt, f.fieldname)
		for f in frappe.get_all(
			"Custom Field", filters={"fieldtype": "Link", "options": SLIDESHOW}, fields=["dt", "fieldname"]
		)
	]

	used = {}
	for doctype, fieldname in fields:
		if doctype == "Website Item" and fieldname == "slideshow":
			continue

		if frappe.get_meta(doctype).issingle:
			values = [frappe.db.get_single_value(doctype, fieldname)]
		else:
			values = frappe.get_all(doctype, filters={fieldname: ["is", "set"]}, pluck=fieldname)

		for value in values:
			if value:
				used[value] = f"used by {doctype}.{fieldname}"

	return used


def find_references(keep, targets):
	"""Add a reason for every url mentioned somewhere in the database."""
	needles = {}
	for url in keep:
		filename = unquote(url.split("?")[0]).rsplit("/", 1)[-1]
		if filename:
			needles[url] = {filename, quote(filename)}

	if not needles:
		return

	columns = frappe.db.sql(
		"""
		SELECT TABLE_NAME, COLUMN_NAME FROM information_schema.COLUMNS
		WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME LIKE 'tab%%'
		AND DATA_TYPE IN ('char', 'varchar', 'tinytext', 'text', 'mediumtext', 'longtext')
		"""
	)

	for table, column in columns:
		if table in IGNORED_TABLES:
			continue

		rows = frappe.db.sql(f"SELECT * FROM `{table}` WHERE `{column}` LIKE '%%files%%'", as_dict=True)

		for row in rows:
			# the slideshows being removed do not count
			if table == "tabWebsite Slideshow" and row.get("name") in targets:
				continue
			if table == "tabWebsite Slideshow Item" and row.get("parent") in targets:
				continue
			# "added file x" entries in the timeline
			if table == "tabComment" and row.get("comment_type") != "Comment":
				continue

			value = str(row.get(column))
			for url, names in needles.items():
				if any(name in value for name in names):
					owner = row.get("name") or row.get("doctype")
					keep[url].add(f"mentioned in {table[3:]} {owner} ({column})")
