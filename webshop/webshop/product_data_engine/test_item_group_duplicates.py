# Copyright (c) 2025, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

"""
A category page lists an item once, however many Website Item Group rows it has.

`build_item_group_filters` ORs a condition on the child table `Website Item Group` with one on the item's own
group, so the query joins the child rows; without DISTINCT an item with N rows came back N times
(and was counted N times).
"""

import frappe
from erpnext.stock.doctype.item.test_item import make_item
from frappe.tests.utils import FrappeTestCase

from webshop.webshop.api import get_product_filter_data
from webshop.webshop.doctype.webshop_settings.test_webshop_settings import setup_webshop_settings
from webshop.webshop.doctype.website_item.website_item import make_website_item

test_dependencies = ["Item", "Item Group"]

GROUP = "WSD Group"
OTHER = "WSD Other"
THIRD = "WSD Third"
GROUPS = (GROUP, OTHER, THIRD)
# item code -> (own group, groups of the Website Item Group rows, ranking)
ITEMS = {
	"WSD Many Rows": (GROUP, [GROUP, OTHER, THIRD], 6),  # own group and three rows: was listed 3 times
	"WSD Two Same Rows": (OTHER, [GROUP, GROUP], 5),  # only by its rows, two of them match: was 2 times
	"WSD One Row": (OTHER, [GROUP], 4),
	"WSD No Row": (GROUP, [], 3),
	"WSD Own And One Row": (GROUP, [GROUP], 2),
	"WSD Elsewhere": (OTHER, [THIRD], 1),  # not in the group at all
}
IN_GROUP = [
	code for code, (_, _, _) in sorted(ITEMS.items(), key=lambda kv: -kv[1][2]) if code != "WSD Elsewhere"
]


def purge():
	frappe.set_user("Administrator")
	for code in ITEMS:
		for name in frappe.get_all("Website Item", {"item_code": code}, pluck="name"):
			frappe.delete_doc("Website Item", name, force=1, ignore_permissions=True)
		frappe.delete_doc("Item", code, force=1, ignore_permissions=True)
	for group in GROUPS:
		frappe.delete_doc("Item Group", group, force=1, ignore_permissions=True)
	frappe.db.commit()


class TestItemGroupDuplicates(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.addClassCleanup(purge)
		purge()
		for group in GROUPS:
			frappe.get_doc(
				{
					"doctype": "Item Group",
					"item_group_name": group,
					"parent_item_group": "All Item Groups",
					"is_group": 0,
				}
			).insert()
		for code, (own_group, rows, ranking) in ITEMS.items():
			item = make_item(code, {"item_group": own_group})
			web_item = make_website_item(item, save=False)
			web_item.update(
				{
					"ranking": ranking,
					"item_group": own_group,
					"website_item_groups": [{"item_group": group} for group in rows],
				}
			)
			web_item.save()
		frappe.db.commit()

	def setUp(self):
		frappe.set_user("Administrator")
		setup_webshop_settings({"enabled": 0, "products_per_page": 20})
		frappe.local.shopping_cart_settings = None

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def listing(self, start=0, per_page=20):
		frappe.set_user("Administrator")
		setup_webshop_settings({"products_per_page": per_page})
		frappe.set_user("Guest")
		return get_product_filter_data(
			query_args={"field_filters": {}, "attribute_filters": {}, "item_group": GROUP, "start": start}
		)

	def test_an_item_is_listed_once_and_counted_once(self):
		result = self.listing()
		self.assertEqual([item.item_code for item in result["items"]], IN_GROUP)  # also by ranking
		self.assertEqual(result["items_count"], len(IN_GROUP))

	def test_paging_with_repeated_rows(self):
		first = self.listing(start=0, per_page=2)
		second = self.listing(start=2, per_page=2)
		third = self.listing(start=4, per_page=2)
		self.assertEqual([i.item_code for i in first["items"]], IN_GROUP[0:2])
		self.assertEqual([i.item_code for i in second["items"]], IN_GROUP[2:4])
		self.assertEqual([i.item_code for i in third["items"]], IN_GROUP[4:])
		self.assertEqual(first["items_count"], len(IN_GROUP))

	def test_items_with_at_most_one_row_are_unchanged(self):
		"No row, one row and own group plus one row give the same cards as before, in the same order."
		result = self.listing()
		singles = [
			i for i in result["items"] if i.item_code in ("WSD One Row", "WSD No Row", "WSD Own And One Row")
		]
		self.assertEqual([i.item_code for i in singles], ["WSD One Row", "WSD No Row", "WSD Own And One Row"])
		for item in singles:
			self.assertEqual(item.item_group, ITEMS[item.item_code][0])
			self.assertEqual(item.ranking, ITEMS[item.item_code][2])
