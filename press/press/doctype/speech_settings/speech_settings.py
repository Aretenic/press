# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class SpeechSettings(Document):
	def validate(self):
		if self.enabled and self.usd_per_hour <= 0:
			frappe.throw(_("Set AssemblyAI's price per audio hour before enabling speech."))
