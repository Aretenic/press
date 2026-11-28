# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class R2MediaUsage(Document):
	pass


def on_doctype_update():
	frappe.db.add_unique("R2 Media Usage", ("site", "date"))
