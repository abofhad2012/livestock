"""دور «محاسب»: يرى العمليات والتقارير والذمم ويسجّل السداد، ولا يغيّر المخزون."""

import io
import json
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import TestCase

from accounts.models import FarmMembership, Profile, UserRole
from accounts.roles import ACCOUNTANT_GROUP, ensure_operators_group
from core.models import Farm
from transactions import services
from transactions.models import LivestockClass, LivestockKind, PaymentMode

User = get_user_model()
CREDIT = dict(payment_mode=PaymentMode.CREDIT, customer_name="محمد", customer_phone="0551234567")


class AccountantRoleTests(TestCase):
    def setUp(self):
        self.farm = Farm.objects.create(name="مزرعة الأدوار")
        self.owner = User.objects.create_user(username="owner_r", password="pass12345")
        self.owner.groups.add(ensure_operators_group())
        Profile.objects.create(user=self.owner, farm=self.farm, role=UserRole.OWNER)
        FarmMembership.objects.create(user=self.owner, farm=self.farm, role=UserRole.OWNER)

        self.acc = User.objects.create_user(username="accountant_r", password="pass12345")
        self.acc.groups.add(ensure_operators_group())  # كان موظفًا قبل تعيينه محاسبًا
        self.membership = FarmMembership.objects.create(user=self.acc, farm=self.farm, role=UserRole.ACCOUNTANT)

        services.create_purchase(farm=self.farm, user=self.owner, kind=LivestockKind.HARRI,
                                 cls=LivestockClass.JADH, quantity=10, unit_price="800")
        self.tx, _ = services.create_sale(farm=self.farm, user=self.owner, kind=LivestockKind.HARRI,
                                          cls=LivestockClass.JADH, quantity=2, unit_price="1000",
                                          paid_amount="0", **CREDIT)

    def fresh(self, user):
        return User.objects.get(pk=user.pk)  # بدون ذاكرة الصلاحيات المؤقتة

    def login(self, user):
        self.client.force_login(user)

    def post_json(self, url, data=None):
        return self.client.post(url, data=json.dumps(data or {}), content_type="application/json")

    # ---------- المجموعات ----------
    def test_accountant_gets_only_accountant_permissions(self):
        acc = self.fresh(self.acc)
        names = set(acc.groups.values_list("name", flat=True))
        self.assertEqual(names, {ACCOUNTANT_GROUP})
        self.assertTrue(acc.has_perm("transactions.view_transaction"))
        self.assertTrue(acc.has_perm("transactions.add_payment"))
        self.assertFalse(acc.has_perm("transactions.add_transaction"))
        self.assertFalse(acc.has_perm("transactions.change_transaction"))

    def test_leaving_accountant_role_restores_operator(self):
        self.membership.role = UserRole.STAFF
        self.membership.save()
        acc = self.fresh(self.acc)
        self.assertNotIn(ACCOUNTANT_GROUP, acc.groups.values_list("name", flat=True))
        self.assertTrue(acc.has_perm("transactions.add_transaction"))

    def test_owner_is_untouched(self):
        owner = self.fresh(self.owner)
        self.assertEqual(set(owner.groups.values_list("name", flat=True)), {"Operators"})
        self.assertTrue(owner.has_perm("transactions.add_transaction"))

    def test_setup_roles_creates_accountant_group(self):
        Group.objects.filter(name=ACCOUNTANT_GROUP).delete()
        call_command("setup_roles", stdout=io.StringIO())
        group = Group.objects.get(name=ACCOUNTANT_GROUP)
        self.assertEqual(
            set(group.permissions.values_list("codename", flat=True)),
            {"view_transaction", "view_transactionline", "view_counterparty", "view_payment", "add_payment"},
        )

    # ---------- ما يستطيعه المحاسب ----------
    def test_accountant_can_view_reports_and_receivables(self):
        self.login(self.acc)
        for url in ("/reports/summary/", "/reports/analytics/", f"/reports/tx/{self.tx.id}/",
                    "/transactions/api/ar/aging/", "/transactions/api/ar/clients/summary/"):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_accountant_can_record_payment(self):
        self.login(self.acc)
        r = self.post_json("/transactions/api/payment/add/", {"tx_id": self.tx.id, "amount": "500"})
        self.assertEqual(r.status_code, 200, r.content)
        self.tx.refresh_from_db()
        self.assertEqual(self.tx.amount_due, Decimal("1500.00"))

    # ---------- ما لا يستطيعه ----------
    def test_accountant_cannot_change_stock(self):
        self.login(self.acc)
        for url in ("/transactions/api/sale/", "/transactions/api/purchase/",
                    f"/transactions/api/tx/{self.tx.id}/cancel/", f"/transactions/api/tx/{self.tx.id}/return/"):
            self.assertEqual(self.post_json(url).status_code, 403, url)
        self.assertEqual(services.available_qty(self.farm, LivestockKind.HARRI, LivestockClass.JADH), 8)

    def test_preview_hides_cancel_and_return_for_accountant(self):
        self.login(self.acc)
        html = self.client.get(f"/reports/tx/{self.tx.id}/").content.decode("utf-8")
        self.assertNotIn('id="cancelTxForm"', html)
        self.assertNotIn('id="returnTxForm"', html)

    # ---------- الصفحة الرئيسية ----------
    def test_home_hides_sale_and_purchase_for_accountant(self):
        self.login(self.acc)
        html = self.client.get("/").content.decode("utf-8")
        self.assertNotIn('data-tab="purchase"', html)
        self.assertNotIn('id="sale"', html)
        self.assertIn('data-tab="collections"', html)

    def test_home_shows_everything_for_owner_and_visitor(self):
        for user in (self.owner, None):
            self.client.logout()
            if user:
                self.login(user)
            html = self.client.get("/").content.decode("utf-8")
            self.assertIn('data-tab="purchase"', html)
            self.assertIn('id="sale"', html)
            self.assertIn('data-tab="collections"', html)
