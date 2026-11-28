# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class CreditGrant(Document):
	pass


def on_doctype_update():
	frappe.db.add_unique("Credit Grant", ("site", "period", "source"))
