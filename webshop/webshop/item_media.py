"""
Item page media, read from folders on disk.

	sites/<site>/public/images/items/<item_code>/       served at /images/items/<item_code>/
	sites/<site>/public/images/trash/<item_code>__<date>/

Files are managed directly on disk, they have no File documents.

Run from the backend console:
	bench --site <site> execute webshop.webshop.item_media.create_all_item_folders
	bench --site <site> execute webshop.webshop.item_media.migrate_slideshow_images --kwargs "{'dry_run': 1}"
	bench --site <site> execute webshop.webshop.item_media.migrate_slideshow_images
"""

import os
import re
import shutil
from datetime import date, timedelta
from urllib.parse import quote, unquote

import frappe
from frappe.utils import cint

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
VIDEO_EXTENSIONS = {".mp4", ".webm"}
TRASH_DAYS = 30

# "1.jpg", "1-front.jpg" and "1 front.jpg" are numbered, "281d1a52-....jpg" is not
NUMBER_PREFIX = re.compile(r"^(\d+)(?![0-9A-Za-z])")
# only folders named like this are ever moved to trash
GUID = re.compile(r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
TRASH_NAME = re.compile(r"__(\d{4}-\d{2}-\d{2})(-\d+)?$")


def get_items_path():
	return frappe.get_site_path("public", "images", "items")


def get_trash_path():
	return frappe.get_site_path("public", "images", "trash")


def get_item_path(item_code):
	"""Folder of an item, or None if the item code cannot be used as a folder name."""
	if not item_code or item_code.startswith(".") or "/" in item_code or "\\" in item_code or "\0" in item_code:
		return None

	return os.path.join(get_items_path(), item_code)


def ensure_item_folder(item_code):
	"""Create the folder of an item. Returns True if it was created."""
	path = get_item_path(item_code)
	if not path or os.path.isdir(path):
		return False

	os.makedirs(path)
	# group write, so files can be managed through a network share
	os.chmod(path, 0o775)
	return True


def create_item_folder(doc, method=None):
	"""Item after_insert hook. A disk problem must not block creating the item."""
	try:
		ensure_item_folder(doc.name)
	except OSError:
		frappe.log_error(title="Item image folder not created", message=frappe.get_traceback())


def sort_key(filename):
	"""Numbered files first in numeric order, the rest alphabetically."""
	match = NUMBER_PREFIX.match(filename)
	if match:
		return (0, int(match.group(1)), filename.lower())

	return (1, 0, filename.lower())


def get_item_media(item_code, alt=""):
	"""Slides for the item page carousel, empty if there are no usable files."""
	path = get_item_path(item_code)
	if not path or not os.path.isdir(path):
		return []

	slides = []
	for filename in sorted(os.listdir(path), key=sort_key):
		file_path = os.path.join(path, filename)
		extension = os.path.splitext(filename)[1].lower()

		if filename.startswith(".") or os.path.islink(file_path) or not os.path.isfile(file_path):
			continue

		if extension not in IMAGE_EXTENSIONS and extension not in VIDEO_EXTENSIONS:
			continue

		# the version makes browsers reload a file replaced under the same name
		version = int(os.path.getmtime(file_path))
		slides.append(
			frappe._dict(
				image=f"/images/items/{quote(item_code)}/{quote(filename)}?v={version}",
				heading=alt,
				is_video=extension in VIDEO_EXTENSIONS,
			)
		)

	return slides


def create_all_item_folders():
	"""One-off: create folders for existing items."""
	item_codes = frappe.get_all("Item", pluck="name")
	created = sum(1 for item_code in item_codes if ensure_item_folder(item_code))

	return {
		"items": len(item_codes),
		"created": created,
		"unusable_item_codes": [c for c in item_codes if not get_item_path(c)],
		# folders of these items are never cleaned up
		"not_guid": len([c for c in item_codes if not GUID.match(c)]),
	}


def move_orphaned_folders():
	"""Monthly: move folders of items that no longer exist to trash."""
	items_path = get_items_path()
	if not os.path.isdir(items_path):
		return []

	item_codes = {c.lower() for c in frappe.get_all("Item", pluck="name")}
	# an empty result is more likely a problem than a shop without items
	if not item_codes:
		return []

	moved = []
	for name in os.listdir(items_path):
		path = os.path.join(items_path, name)

		if not GUID.match(name) or os.path.islink(path) or not os.path.isdir(path):
			continue

		if name.lower() in item_codes:
			continue

		os.makedirs(get_trash_path(), exist_ok=True)
		# moving does not change folder times, so the name records when it was trashed
		target = base = os.path.join(get_trash_path(), f"{name}__{date.today().isoformat()}")
		counter = 1
		while os.path.exists(target):
			counter += 1
			target = f"{base}-{counter}"

		shutil.move(path, target)
		moved.append(name)

	return moved


def purge_trash():
	"""Daily: delete folders that have been in trash for more than TRASH_DAYS."""
	trash_path = get_trash_path()
	if not os.path.isdir(trash_path):
		return []

	limit = date.today() - timedelta(days=TRASH_DAYS)
	purged = []
	for name in os.listdir(trash_path):
		path = os.path.join(trash_path, name)
		match = TRASH_NAME.search(name)

		if not match or os.path.islink(path) or not os.path.isdir(path):
			continue

		try:
			trashed_on = date.fromisoformat(match.group(1))
		except ValueError:
			continue

		if trashed_on < limit:
			shutil.rmtree(path)
			purged.append(name)

	return purged


def migrate_slideshow_images(dry_run=0):
	"""
	One-off: copy the images of each Website Item's slideshow into the item folder.

	Originals are left in place. Files are prefixed 00_, 01_, ... matching the
	position in the slideshow, so the order is kept. Safe to run again, existing files are not overwritten.
	"""
	dry_run = cint(dry_run)
	public_files = os.path.realpath(frappe.get_site_path("public", "files"))
	result = {"dry_run": bool(dry_run), "copied": 0, "already_there": 0, "skipped": []}

	web_items = frappe.get_all(
		"Website Item",
		filters={"slideshow": ["is", "set"]},
		fields=["name", "item_code", "slideshow"],
	)

	for web_item in web_items:
		target_path = get_item_path(web_item.item_code)
		if not target_path:
			result["skipped"].append(f"{web_item.name}: unusable item code")
			continue

		rows = frappe.get_doc("Website Slideshow", web_item.slideshow).get("slideshow_items") or []

		for position, row in enumerate(rows):
			url = unquote((row.image or "").split("?")[0])
			label = f"{web_item.slideshow} #{position} ({row.image})"

			# private files and external links are not published by this script
			if not url.startswith("/files/"):
				result["skipped"].append(f"{label}: not a public file")
				continue

			source = os.path.realpath(frappe.get_site_path("public", url.lstrip("/")))
			if not source.startswith(public_files + os.sep) or not os.path.isfile(source):
				result["skipped"].append(f"{label}: file not found")
				continue

			if os.path.splitext(source)[1].lower() not in IMAGE_EXTENSIONS | VIDEO_EXTENSIONS:
				result["skipped"].append(f"{label}: unsupported file type")
				continue

			target = os.path.join(target_path, f"{position:02d}_{os.path.basename(url)}")
			if os.path.exists(target):
				result["already_there"] += 1
				continue

			if not dry_run:
				ensure_item_folder(web_item.item_code)
				shutil.copyfile(source, target)
				os.chmod(target, 0o664)

			result["copied"] += 1

	return result
