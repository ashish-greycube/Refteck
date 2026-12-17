# Copyright (c) 2026, GreyCube Technologies and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import validate_email_address


class MintsoftIntegrationSettingRT(Document):
	def validate(self):
		self.validate_notification_emails()

	def validate_notification_emails(self):
		"""Accept commas, semicolons, spaces or new lines; store as "a@x.com, b@y.com"."""
		emails = parse_notification_emails(self.notification_emails)
		invalid = [email for email in emails if not validate_email_address(email)]
		if invalid:
			frappe.throw(
				_("Invalid email address in Notification Emails: {0}").format(", ".join(invalid)),
				title=_("Invalid Email"),
			)
		self.notification_emails = ", ".join(emails)


def parse_notification_emails(value):
	"""Unique email addresses from the Notification Emails field, in the order entered."""
	emails = []
	for email in (value or "").replace(";", ",").replace("\n", ",").replace(" ", ",").split(","):
		email = email.strip()
		if email and email.lower() not in [e.lower() for e in emails]:
			emails.append(email)
	return emails
