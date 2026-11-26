# Copyright (c) 2025, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

"""
The product listing (and the product search list) resolves the party and the price list once per
request, not once per card.

* test_query_count_*, test_party_resolved_once_*: the cost of one more card is constant and the party
  is resolved once, whatever the settings.
* test_*_side_effect_*: `get_party` creates a Customer / adds a Portal User; this still happens exactly once.
* test_equivalence_*: the listing returns what the per-item API `get_product_info_for_website`
  (which resolves everything for each call) returns, for Guest, for a customer with its own price list and
  for a customer without one, with and without pricing rules, with `hide_price_for_guest`, `show_price`
  and `show_stock_availability` on and off, for template and variant items.
"""

from unittest import mock

import frappe
from erpnext.controllers.item_variant import create_variant
from erpnext.stock.doctype.item.test_item import make_item
from frappe.tests.utils import FrappeTestCase

from webshop.templates.pages.product_search import get_product_data, get_product_list
from webshop.webshop.api import get_product_filter_data
from webshop.webshop.doctype.override_doctype.item_group import get_item_for_list_in_html
from webshop.webshop.doctype.webshop_settings.test_webshop_settings import setup_webshop_settings
from webshop.webshop.doctype.website_item.test_website_item import (
	create_regular_web_item,
	make_web_pricing_rule,
)
from webshop.webshop.doctype.website_item.website_item import make_website_item
from webshop.webshop.shopping_cart.product_info import (
	get_product_info_for_website,
	set_product_info_for_website,
)

test_dependencies = ["Item", "Item Group"]

GROUP = "WSP Listing Group"
EMPTY_GROUP = "WSP Empty Group"
RETAIL = "_Test Price List India"
CUSTOMER_PL = "WSP Customer Price List"
CUSTOMER = "WSP Listing Customer"
CUSTOMER_USER = "wsp-listing-customer@example.com"
PLAIN_CUSTOMER = "WSP Plain Customer"  # no default price list
PLAIN_USER = "wsp-listing-plain@example.com"
NEW_USER = "wsp-listing-new@example.com"
USERS = (CUSTOMER_USER, PLAIN_USER, NEW_USER)
ITEMS = [f"WSP Listing Item {i:02d}" for i in range(28)]
TEMPLATE = "WSP Listing Template"
VARIANT_SIZE = "Large"  # an Item Attribute value of the test records ("Test Size")
CARDS = 24


def purge_fixtures():
	"""Remove everything this module creates. Run before the fixtures are made and after the last test, so a
	killed run cannot leave Website Items behind that other tests rank or count."""
	frappe.set_user("Administrator")
	for name in frappe.get_all("Pricing Rule", {"title": ["like", "WSP rule%"]}, pluck="name"):
		frappe.delete_doc("Pricing Rule", name, force=1, ignore_permissions=True)
	codes = [*ITEMS, TEMPLATE, *frappe.get_all("Item", {"variant_of": TEMPLATE}, pluck="name")]
	for code in codes:
		for doctype in ("Item Price", "Website Item"):
			for name in frappe.get_all(doctype, {"item_code": code}, pluck="name"):
				frappe.delete_doc(doctype, name, force=1, ignore_permissions=True)
	for code in reversed(codes):  # variants before the template
		frappe.delete_doc("Item", code, force=1, ignore_permissions=True)
	for contact in frappe.get_all("Contact Email", {"email_id": ["in", USERS]}, pluck="parent"):
		frappe.delete_doc("Contact", contact, force=1, ignore_permissions=True)
	for customer in frappe.get_all("Portal User", {"user": ["in", USERS]}, pluck="parent"):
		frappe.delete_doc("Customer", customer, force=1, ignore_permissions=True)
	for customer in (CUSTOMER, PLAIN_CUSTOMER):
		frappe.delete_doc("Customer", customer, force=1, ignore_permissions=True)
	for user in USERS:
		frappe.delete_doc("User", user, force=1, ignore_permissions=True)
	frappe.delete_doc("Price List", CUSTOMER_PL, force=1, ignore_permissions=True)
	for group in (GROUP, EMPTY_GROUP):
		frappe.delete_doc("Item Group", group, force=1, ignore_permissions=True)
	frappe.db.commit()


def make_customer_with_user(customer_name, email, price_list=None):
	frappe.get_doc(
		{
			"doctype": "Customer",
			"customer_name": customer_name,
			"customer_group": "_Test Customer Group",
			"territory": "_Test Territory",
			"default_price_list": price_list,
		}
	).insert()
	frappe.get_doc(
		{
			"doctype": "User",
			"email": email,
			"first_name": customer_name,
			"send_welcome_email": 0,
			"user_type": "Website User",
		}
	).insert(ignore_permissions=True)
	contact = frappe.get_last_doc("Contact", filters={"email_id": email})
	contact.append("links", {"link_doctype": "Customer", "link_name": customer_name})
	contact.save(ignore_permissions=True)
	customer = frappe.get_doc("Customer", customer_name)
	customer.append("portal_users", {"user": email})
	customer.save(ignore_permissions=True)


class TestListingPricing(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		# runs even if the rest of this method fails
		cls.addClassCleanup(purge_fixtures)
		purge_fixtures()

		for group in (GROUP, EMPTY_GROUP):
			frappe.get_doc(
				{
					"doctype": "Item Group",
					"item_group_name": group,
					"parent_item_group": "All Item Groups",
					"is_group": 0,
				}
			).insert()
		if not frappe.db.exists("Price List", CUSTOMER_PL):
			frappe.get_doc(
				{
					"doctype": "Price List",
					"price_list_name": CUSTOMER_PL,
					"currency": "INR",
					"selling": 1,
					"enabled": 1,
				}
			).insert()

		def add_prices(code, index, template=False):
			for pl, rate in ((RETAIL, 100 + index), (CUSTOMER_PL, 80 + index)):
				price = frappe.get_doc(
					{
						"doctype": "Item Price",
						"item_code": code,
						"price_list": pl,
						"price_list_rate": rate,
						"selling": 1,
					}
				)
				# ERPNext refuses a price for a template, but `get_price` still falls back to it (old data)
				price.flags.ignore_validate = template
				price.insert()

		for index, code in enumerate(ITEMS):
			create_regular_web_item(code, item_args={"item_group": GROUP}, web_args={"ranking": index + 1})
			add_prices(code, index)

		# a template and a variant: only the template has a price, the variant falls back to it
		make_item(
			TEMPLATE,
			{
				"item_group": GROUP,
				"has_variants": 1,
				"variant_based_on": "Item Attribute",
				"attributes": [{"attribute": "Test Size"}],
			},
		)
		variant = create_variant(TEMPLATE, {"Test Size": VARIANT_SIZE})
		variant.item_group = GROUP
		variant.save()
		cls.variant_code = variant.name
		for offset, code in enumerate((TEMPLATE, variant.name)):
			web_item = make_website_item(frappe.get_doc("Item", code), save=False)
			web_item.update({"ranking": len(ITEMS) + 1 + offset, "item_group": GROUP})
			web_item.save()
		add_prices(TEMPLATE, 50, template=True)

		make_customer_with_user(CUSTOMER, CUSTOMER_USER, CUSTOMER_PL)
		make_customer_with_user(PLAIN_CUSTOMER, PLAIN_USER)

		# the listing is by ranking, descending: the rules are on cards of page 1; they are disabled until used
		cls.rule_names = []
		for code in ITEMS[-6:]:
			cls.rule_names.append(
				make_web_pricing_rule(
					title=f"WSP rule all {code}", item_code=code, selling=1, discount_percentage=10
				).name
			)
		for code in ITEMS[-9:-3]:
			cls.rule_names.append(
				make_web_pricing_rule(
					title=f"WSP rule customer {code}",
					item_code=code,
					selling=1,
					discount_percentage=25,
					price_list=CUSTOMER_PL,
					applicable_for="Customer",
					customer=CUSTOMER,
				).name
			)
		for name in cls.rule_names:
			frappe.db.set_value("Pricing Rule", name, "disable", 1)

		# the tests roll back after each case: keep the fixtures
		frappe.db.commit()

	def setUp(self):
		frappe.set_user("Administrator")
		self.set_settings(
			enabled=1,
			show_price=1,
			hide_price_for_guest=0,
			show_stock_availability=0,
			products_per_page=CARDS,
		)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()
		frappe.local.shopping_cart_settings = None

	# helpers

	def set_settings(self, **values):
		values.setdefault("company", "_Test Company")
		values.setdefault("default_customer_group", "_Test Customer Group")
		values.setdefault("price_list", RETAIL)
		user = frappe.session.user
		frappe.set_user("Administrator")
		setup_webshop_settings(values)
		frappe.set_user(user)
		frappe.local.shopping_cart_settings = None

	def set_rules(self, on):
		for name in self.rule_names:
			frappe.db.set_value("Pricing Rule", name, "disable", 0 if on else 1)
		frappe.clear_document_cache("Pricing Rule")
		frappe.local.cache = {}

	def listing(self, user=None, start=0):
		frappe.set_user(user or "Guest")
		frappe.local.shopping_cart_settings = None
		return get_product_filter_data(
			query_args={"field_filters": {}, "attribute_filters": {}, "item_group": GROUP, "start": start}
		)

	@staticmethod
	def card(item):
		keys = ("formatted_price", "formatted_mrp", "price_list_rate", "discount_percent", "discount")
		return {key: item.get(key) for key in keys}

	def counting(self, call):
		"""Returns (queries, get_party calls) of `call()`."""
		counter = {"sql": 0, "party": 0}
		real_sql = frappe.db.sql
		import webshop.webshop.shopping_cart.cart as cart
		import webshop.webshop.shopping_cart.product_info as product_info

		real_party = cart.get_party

		def sql(*args, **kwargs):
			counter["sql"] += 1
			return real_sql(*args, **kwargs)

		def party(*args, **kwargs):
			counter["party"] += 1
			return real_party(*args, **kwargs)

		# `get_party` is looked up as a global of both modules
		with (
			mock.patch.object(frappe.db, "sql", sql),
			mock.patch.object(cart, "get_party", party),
			mock.patch.object(product_info, "get_party", party),
		):
			call()
		return counter["sql"], counter["party"]

	def count_queries(self, user=None):
		return self.counting(lambda: self.listing(user))

	# query count

	def test_query_count_does_not_grow_per_card(self):
		self.listing()  # warm the caches that are shared by all requests
		self.set_settings(products_per_page=12)
		q12, _ = self.count_queries()
		self.set_settings(products_per_page=CARDS)
		q24, party_calls = self.count_queries()
		per_card = (q24 - q12) / 12
		# before: about 40 queries per card (party and customer resolved for every card); after: about 8
		self.assertLess(per_card, 15, f"{per_card} queries per card ({q12} for 12, {q24} for 24)")
		self.assertLess(q24, 400)
		self.assertEqual(party_calls, 1)

	def test_party_resolved_once_whatever_the_settings(self):
		for user in ("Guest", CUSTOMER_USER, PLAIN_USER):
			for values in (
				{},
				{"hide_price_for_guest": 1},
				{"show_price": 0},
				{"show_price": 0, "hide_price_for_guest": 1},
				{"show_stock_availability": 1},
			):
				with self.subTest(user=user, **values):
					self.set_settings(show_price=1, hide_price_for_guest=0, show_stock_availability=0)
					self.set_settings(**values)
					self.listing(user)
					_, party_calls = self.count_queries(user)
					self.assertEqual(party_calls, 1)

	def test_product_search_list_resolves_party_once(self):
		def search():
			frappe.set_user("Guest")
			return get_product_list(limit=12)

		search()
		_, party_calls = self.counting(search)
		self.assertEqual(party_calls, 1)

		# same html as the per-item resolution
		frappe.set_user("Guest")
		expected = []
		for item in get_product_data(None, 0, 12):
			set_product_info_for_website(item)  # no context: resolves for this item alone
			expected.append(get_item_for_list_in_html(item))
		self.assertEqual(len(expected), 12)
		self.assertEqual(search(), expected)

	def test_empty_listing_resolves_nothing(self):
		import webshop.webshop.shopping_cart.cart as cart
		import webshop.webshop.shopping_cart.product_info as product_info

		frappe.set_user("Guest")
		with (
			mock.patch.object(cart, "get_party") as p1,
			mock.patch.object(product_info, "get_party") as p2,
		):
			result = get_product_filter_data(
				query_args={"field_filters": {}, "attribute_filters": {}, "item_group": EMPTY_GROUP}
			)
		self.assertEqual(result["items"], [])
		self.assertEqual(p1.call_count + p2.call_count, 0)

	def test_cart_disabled_resolves_no_party(self):
		self.set_settings(enabled=0)
		import webshop.webshop.shopping_cart.cart as cart
		import webshop.webshop.shopping_cart.product_info as product_info

		with (
			mock.patch.object(cart, "get_party") as p1,
			mock.patch.object(product_info, "get_party") as p2,
		):
			result = self.listing()
		self.assertEqual(p1.call_count + p2.call_count, 0)
		self.assertEqual(len(result["items"]), CARDS)
		self.assertFalse(any(item.get("formatted_price") for item in result["items"]))

	# side effects of get_party

	def test_new_user_gets_one_customer_and_contact(self):
		frappe.set_user("Administrator")
		# a plain user: a Contact is created with it, but no Customer
		frappe.get_doc(
			{
				"doctype": "User",
				"email": NEW_USER,
				"first_name": "WSP New",
				"send_welcome_email": 0,
				"user_type": "Website User",
			}
		).insert(ignore_permissions=True)
		frappe.db.delete("Contact Email", {"email_id": NEW_USER})
		frappe.db.delete("Contact", {"email_id": NEW_USER})

		self.assertEqual(frappe.db.count("Portal User", {"user": NEW_USER}), 0)
		customers = frappe.db.count("Customer")
		contacts = frappe.db.count("Contact")
		self.listing(NEW_USER)
		self.assertEqual(frappe.db.count("Portal User", {"user": NEW_USER}), 1)
		self.assertEqual(frappe.db.count("Customer"), customers + 1)
		self.assertEqual(frappe.db.count("Contact"), contacts + 1)
		self.listing(NEW_USER)
		self.assertEqual(frappe.db.count("Portal User", {"user": NEW_USER}), 1)
		self.assertEqual(frappe.db.count("Customer"), customers + 1)
		self.assertEqual(frappe.db.count("Contact"), contacts + 1)

	def test_guest_customer_is_created_once_with_the_cart_on(self):
		"A listing for a Guest creates the shared Guest Customer when it is missing (as the first card did)."
		frappe.set_user("Administrator")
		for customer in frappe.get_all("Portal User", {"user": "Guest"}, pluck="parent"):
			frappe.delete_doc("Customer", customer, force=1, ignore_permissions=True)
		for contact in frappe.get_all("Contact Email", {"email_id": "Guest"}, pluck="parent"):
			frappe.delete_doc("Contact", contact, force=1, ignore_permissions=True)
		self.assertEqual(frappe.db.count("Portal User", {"user": "Guest"}), 0)
		customers = frappe.db.count("Customer")

		self.listing()
		self.assertEqual(frappe.db.count("Portal User", {"user": "Guest"}), 1)
		self.assertEqual(frappe.db.count("Customer"), customers + 1)
		self.listing()
		self.assertEqual(frappe.db.count("Customer"), customers + 1)

	def test_guest_customer_is_not_created_with_the_cart_off(self):
		self.set_settings(enabled=0)
		frappe.set_user("Administrator")
		for customer in frappe.get_all("Portal User", {"user": "Guest"}, pluck="parent"):
			frappe.delete_doc("Customer", customer, force=1, ignore_permissions=True)
		customers = frappe.db.count("Customer")
		self.listing()
		self.assertEqual(frappe.db.count("Customer"), customers)

	def test_portal_user_row_added_exactly_once(self):
		frappe.set_user("Administrator")
		frappe.db.delete("Portal User", {"parent": CUSTOMER, "user": CUSTOMER_USER})
		self.listing(CUSTOMER_USER)
		self.assertEqual(frappe.db.count("Portal User", {"parent": CUSTOMER, "user": CUSTOMER_USER}), 1)
		self.listing(CUSTOMER_USER)
		self.assertEqual(frappe.db.count("Portal User", {"parent": CUSTOMER, "user": CUSTOMER_USER}), 1)

	# nothing is kept between calls

	def by_code(self, result):
		return {item.item_code: self.card(item) for item in result["items"]}

	def test_no_state_between_users_and_calls(self):
		last = ITEMS[-1]
		guest_1 = self.by_code(self.listing())
		customer = self.by_code(self.listing(CUSTOMER_USER))
		plain = self.by_code(self.listing(PLAIN_USER))
		guest_2 = self.by_code(self.listing())
		self.assertEqual(guest_1, guest_2)
		self.assertNotEqual(guest_1, customer)
		self.assertEqual(customer[last]["price_list_rate"], 80 + len(ITEMS) - 1)
		self.assertEqual(guest_1[last]["price_list_rate"], 100 + len(ITEMS) - 1)
		# no default price list: the price list of the settings, as for a guest
		self.assertEqual(plain, guest_1)

	def test_price_list_change_between_requests_is_seen(self):
		last = ITEMS[-1]
		before = self.by_code(self.listing(CUSTOMER_USER))
		frappe.db.set_value("Customer", CUSTOMER, "default_price_list", RETAIL)
		frappe.clear_document_cache("Customer", CUSTOMER)
		after = self.by_code(self.listing(CUSTOMER_USER))
		self.assertNotEqual(before, after)
		self.assertEqual(after[last]["price_list_rate"], 100 + len(ITEMS) - 1)

		self.set_settings(price_list=CUSTOMER_PL)
		guest = self.by_code(self.listing())
		self.assertEqual(guest[last]["price_list_rate"], 80 + len(ITEMS) - 1)

	def test_variant_uses_the_price_of_its_template(self):
		cards = self.by_code(self.listing())
		self.assertEqual(cards[TEMPLATE]["price_list_rate"], 150)
		self.assertEqual(cards[self.variant_code]["price_list_rate"], 150)
		cards = self.by_code(self.listing(CUSTOMER_USER))
		self.assertEqual(cards[self.variant_code]["price_list_rate"], 130)

	# equivalence with the per-item API

	def check_against_per_item_api(self, user, rules, hide_for_guest, show_price):
		items = self.listing(user)["items"]
		self.assertEqual(len(items), CARDS)
		codes = {item.item_code for item in items}
		self.assertTrue({TEMPLATE, self.variant_code} <= codes)
		for item in items:
			frappe.set_user(user)
			expected = get_product_info_for_website(item.item_code, skip_quotation_creation=True).product_info
			price = expected.get("price") or {}
			self.assertEqual(item.get("formatted_price"), price.get("formatted_price"), item.item_code)
			self.assertEqual(item.get("formatted_mrp"), price.get("formatted_mrp"), item.item_code)
			self.assertEqual(item.get("price_list_rate"), price.get("price_list_rate"), item.item_code)
			self.assertEqual(item.get("discount_percent"), price.get("discount_percent"), item.item_code)
		hidden = not show_price or (user == "Guest" and hide_for_guest)
		self.assertEqual(any(i.get("formatted_price") for i in items), not hidden)
		self.assertEqual(bool([i for i in items if i.get("discount_percent")]), bool(rules and not hidden))
		return len(items)

	def test_equivalence_with_per_item_api(self):
		checked = 0
		for rules in (False, True):
			for hide_for_guest in (0, 1):
				for user in ("Guest", CUSTOMER_USER, PLAIN_USER):
					with self.subTest(rules=rules, hide_price_for_guest=hide_for_guest, user=user):
						self.set_rules(rules)
						self.set_settings(hide_price_for_guest=hide_for_guest)
						checked += self.check_against_per_item_api(user, rules, hide_for_guest, 1)
		self.assertEqual(checked, 12 * CARDS)

	def test_equivalence_with_price_and_stock_settings(self):
		for values in ({"show_price": 0}, {"show_stock_availability": 1}):
			for user in ("Guest", CUSTOMER_USER, PLAIN_USER):
				with self.subTest(user=user, **values):
					self.set_settings(show_price=1, show_stock_availability=0)
					self.set_settings(**values)
					self.check_against_per_item_api(user, False, 0, values.get("show_price", 1))
