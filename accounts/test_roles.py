"""
دور «محاسب»: يرى العمليات والتقارير والذمم ويسجّل السداد، ولا يغيّر المخزون.
الصلاحيات تُحسب في كل طلب من دوره في منشأته الحالية (accounts.backends.RoleAwareModelBackend).
"""

import json
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import RequestFactory, TestCase

from accounts.models import FarmMembership, Profile, UserRole
from accounts.roles import ACCOUNTANT_PERMS, ensure_operators_group
from core.models import Farm
from transactions import services
from transactions.models import LivestockClass, LivestockKind, PaymentMode

User = get_user_model()
CREDIT = dict(payment_mode=PaymentMode.CREDIT, customer_name="محمد", customer_phone="0551234567")
KIND, CLS = LivestockKind.HARRI, LivestockClass.JADH


class _RoleBase(TestCase):
    def setUp(self):
        self.farm = Farm.objects.create(name="مزرعة الأدوار")
        self.other_farm = Farm.objects.create(name="مزرعة أخرى")
        self.owner = self.make_user("owner_r", self.farm, UserRole.OWNER)

        # كان موظفًا (مجموعة Operators + صلاحية كتابة مباشرة) ثم صار محاسبًا
        self.acc = self.make_user("accountant_r", self.farm, UserRole.ACCOUNTANT, profile=False)
        self.acc.user_permissions.add(Permission.objects.get(codename="add_transaction"))
        self.membership = FarmMembership.objects.get(user=self.acc, farm=self.farm)

        self.tx = self.credit_sale(self.farm, self.owner)

    def make_user(self, username, farm, role, profile=True, **extra):
        user = User.objects.create_user(username=username, password="pass12345", **extra)
        user.groups.add(ensure_operators_group())
        if profile:
            Profile.objects.create(user=user, farm=farm, role=role)
        FarmMembership.objects.create(user=user, farm=farm, role=role)
        return user

    def credit_sale(self, farm, user):
        services.create_purchase(farm=farm, user=user, kind=KIND, cls=CLS, quantity=10, unit_price="800")
        tx, _ = services.create_sale(farm=farm, user=user, kind=KIND, cls=CLS, quantity=2,
                                     unit_price="1000", paid_amount="0", **CREDIT)
        return tx

    def fresh(self, user):
        return User.objects.get(pk=user.pk)  # كائن جديد = حساب صلاحيات جديد، مثل طلب جديد

    def post_json(self, url, data=None):
        return self.client.post(url, data=json.dumps(data or {}), content_type="application/json")


class AccountantPermissionTests(_RoleBase):
    def test_accountant_gets_exactly_accountant_permissions(self):
        acc = self.fresh(self.acc)
        # مجموعة Operators والصلاحية المباشرة لا تمنحان المحاسب شيئًا
        self.assertEqual(acc.get_all_permissions(), set(ACCOUNTANT_PERMS))
        self.assertFalse(acc.has_perm("transactions.add_transaction"))
        self.assertFalse(acc.has_perm("transactions.change_transaction"))

    def test_role_change_applies_on_next_request(self):
        self.membership.role = UserRole.STAFF
        self.membership.save()
        self.assertTrue(self.fresh(self.acc).has_perm("transactions.add_transaction"))
        self.membership.role = UserRole.ACCOUNTANT
        self.membership.save()
        self.assertFalse(self.fresh(self.acc).has_perm("transactions.add_transaction"))

    def test_deleted_membership_removes_accountant_access(self):
        self.membership.delete()
        acc = self.fresh(self.acc)
        self.assertNotEqual(acc.get_all_permissions(), set(ACCOUNTANT_PERMS))

    def test_writable_current_farm_keeps_write_access(self):
        # محاسب في منشأة، وموظف في منشأته الحالية (الملف الشخصي): يبقى له البيع والشراء
        Profile.objects.create(user=self.acc, farm=self.other_farm, role=UserRole.STAFF)
        FarmMembership.objects.create(user=self.acc, farm=self.other_farm, role=UserRole.STAFF)
        self.assertTrue(self.fresh(self.acc).has_perm("transactions.add_transaction"))

    def test_inactive_accountant_farm_does_not_restrict_other_farm(self):
        Profile.objects.create(user=self.acc, farm=self.farm, role=UserRole.ACCOUNTANT)
        FarmMembership.objects.create(user=self.acc, farm=self.other_farm, role=UserRole.STAFF)
        Farm.objects.filter(pk=self.farm.pk).update(is_active=False)
        self.assertTrue(self.fresh(self.acc).has_perm("transactions.add_transaction"))

    def test_owner_is_untouched(self):
        self.assertTrue(self.fresh(self.owner).has_perm("transactions.add_transaction"))


class AccountantEndpointTests(_RoleBase):
    def test_accountant_can_view_reports_and_receivables(self):
        self.client.force_login(self.acc)
        for url in ("/reports/summary/", "/reports/analytics/", f"/reports/tx/{self.tx.id}/",
                    "/transactions/api/ar/aging/", "/transactions/api/ar/clients/summary/"):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_accountant_can_record_payment(self):
        self.client.force_login(self.acc)
        r = self.post_json("/transactions/api/payment/add/", {"tx_id": self.tx.id, "amount": "500"})
        self.assertEqual(r.status_code, 200, r.content)
        self.tx.refresh_from_db()
        self.assertEqual(self.tx.amount_due, Decimal("1500.00"))

    def test_accountant_cannot_change_stock(self):
        self.client.force_login(self.acc)
        for url in ("/transactions/api/sale/", "/transactions/api/purchase/",
                    f"/transactions/api/tx/{self.tx.id}/cancel/", f"/transactions/api/tx/{self.tx.id}/return/"):
            self.assertEqual(self.post_json(url).status_code, 403, url)
        self.assertEqual(services.available_qty(self.farm, KIND, CLS), 8)

    def test_accountant_elsewhere_cannot_pay_in_current_farm_without_rights(self):
        # محاسب في منشأة أخرى، ومشاهد فقط في منشأته الحالية: لا سداد فيها
        viewer = self.make_user("viewer_r", self.farm, UserRole.VIEWER)
        viewer.groups.clear()
        viewer.user_permissions.add(Permission.objects.get(codename="view_transaction"))
        FarmMembership.objects.create(user=viewer, farm=self.other_farm, role=UserRole.ACCOUNTANT)
        self.client.force_login(viewer)
        r = self.post_json("/transactions/api/payment/add/", {"tx_id": self.tx.id, "amount": "100"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.tx.payments.count(), 0)

    def test_preview_hides_cancel_and_return_for_accountant(self):
        self.client.force_login(self.acc)
        html = self.client.get(f"/reports/tx/{self.tx.id}/").content.decode("utf-8")
        self.assertNotIn('id="cancelTxForm"', html)
        self.assertNotIn('id="returnTxForm"', html)

    def test_home_hides_sale_and_purchase_for_accountant(self):
        self.client.force_login(self.acc)
        html = self.client.get("/").content.decode("utf-8")
        self.assertNotIn('data-tab="purchase"', html)
        self.assertNotIn('data-tab="sale"', html)
        self.assertNotIn('id="purchase"', html)
        self.assertNotIn('id="sale"', html)
        self.assertIn('data-tab="collections"', html)

    def test_home_shows_everything_for_owner_and_visitor(self):
        for user in (self.owner, None):
            self.client.logout()
            if user:
                self.client.force_login(user)
            html = self.client.get("/").content.decode("utf-8")
            for marker in ('data-tab="purchase"', 'data-tab="sale"', 'id="sale"', 'data-tab="collections"'):
                self.assertIn(marker, html)


class AccountantAdminTests(_RoleBase):
    def setUp(self):
        super().setUp()
        User.objects.filter(pk=self.acc.pk).update(is_staff=True)
        self.other_owner = self.make_user("other_owner", self.other_farm, UserRole.OWNER)
        self.other_tx = self.credit_sale(self.other_farm, self.other_owner)
        self.client.force_login(self.fresh(self.acc))

    def test_admin_lists_only_own_farm(self):
        html = self.client.get("/admin/transactions/transaction/").content.decode("utf-8")
        self.assertIn(self.tx.reference, html)
        self.assertNotIn(self.other_tx.reference, html)
        html = self.client.get("/admin/transactions/counterparty/").content.decode("utf-8")
        self.assertEqual(html.count("محمد"), 1)

    def test_admin_cancel_action_hidden_and_blocked(self):
        url = "/admin/transactions/transaction/"
        self.assertNotIn("cancel_selected", self.client.get(url).content.decode("utf-8"))
        self.client.post(url, {"action": "cancel_selected", "_selected_action": [self.tx.id]})
        self.tx.refresh_from_db()
        self.assertEqual(self.tx.status, "POSTED")
        self.assertEqual(services.available_qty(self.farm, KIND, CLS), 8)

    def test_profile_only_accountant_can_pick_own_farm_sales(self):
        from transactions.admin import PaymentAddForm

        FarmMembership.objects.filter(user=self.acc).delete()
        Profile.objects.create(user=self.acc, farm=self.farm, role=UserRole.ACCOUNTANT)
        req = RequestFactory().get("/")
        req.user = self.fresh(self.acc)
        qs = PaymentAddForm(request=req).fields["transaction"].queryset
        self.assertIn(self.tx, qs)
        self.assertNotIn(self.other_tx, qs)
