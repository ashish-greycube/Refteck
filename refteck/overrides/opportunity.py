import frappe


class RefteckOpportunity:
	"""Keep an Opportunity at "Quotation" when its quotations expire.

	Standard ERPNext falls back from "Quotation" to "Open" once no active quotation is
	left, and it counts Expired quotations as not active. In Refteck an expired
	quotation still means the Opportunity was quoted, so the status stays "Quotation".
	Lost, Converted and a cancelled quotation (which passes status="Open") keep the
	standard behaviour.
	"""

	def get_status(self):
		result = super().get_status()
		if (
			result.get("status") == "Open"
			and self.status == "Quotation"
			and self.has_expired_quotation()
		):
			result["status"] = "Quotation"
		return result

	def has_expired_quotation(self) -> list[str]:
		quotation = frappe.qb.DocType("Quotation")
		return self.get_linked_quotations((quotation.docstatus == 1) & (quotation.status == "Expired"))