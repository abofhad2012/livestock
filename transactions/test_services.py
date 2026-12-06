"""
اختبارات الخدمة الموحدة للشراء والبيع (transactions/services.py)
ومسارات الويب التي تستدعيها.
"""

import json
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase

from accounts.models import FarmMembership, Profile, UserRole
from core.models import Farm
from transactions import services
from transactions.models import (
    Counterparty,
    CounterpartyType,
    LivestockClass,
    LivestockKind,
    PaymentMode,
    Transaction,
    TransactionType,
)


class _Base(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.farm = Farm.objects.create(name="مزرعة الاختبار")
        cls.other_farm = Farm.objects.create(name="مزرعة أخرى")
        cls.user = User.objects.create_user(username="svc_user", password="pass12345")
        Profile.objects.create(user=cls.user, farm=cls.farm, role=UserRole.OWNER)
        FarmMembership.objects.create(user=cls.user, farm=cls.farm, role=UserRole.OWNER)
        cls.user.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="transactions",
                codename__in=["add_transaction", "view_transaction"],
            )
        )

    def buy(self, qty=100, price="800", kind=LivestockKind.HARRI, cls=LivestockClass.JADH, **kw):
        return services.create_purchase(
            farm=self.farm, user=self.user, kind=kind, cls=cls, quantity=qty, unit_price=price, **kw
        )

    def sell(self, qty, price="1000", kind=LivestockKind.HARRI, cls=LivestockClass.JADH, **kw):
        return services.create_sale(
            farm=self.farm, user=self.user, kind=kind, cls=cls, quantity=qty, unit_price=price, **kw
        )

    def stock(self, kind=LivestockKind.HARRI, cls=LivestockClass.JADH):
        return services.available_qty(self.farm, kind, cls)


class HeadCountAndPriceTests(_Base):
    def test_fractional_quantity_rejected(self):
        with self.assertRaises(services.ServiceError) as ctx:
            self.buy(qty="1.5")
        self.assertEqual(ctx.exception.code, "invalid_quantity")
        self.assertFalse(Transaction.objects.exists())

    def test_negative_and_zero_quantity_rejected(self):
        for bad in ("-3", "0", "abc", "", None, "NaN", "Infinity"):
            with self.subTest(bad=bad), self.assertRaises(services.ServiceError):
                self.buy(qty=bad)
        self.assertFalse(Transaction.objects.exists())

    def test_whole_number_written_with_decimals_is_accepted(self):
        tx, created = self.buy(qty="5.00")
        self.assertTrue(created)
        self.assertEqual(tx.lines.get().quantity, Decimal("5"))

    def test_invalid_prices_rejected(self):
        for bad in ("0", "-1", "abc", "10.555"):
            with self.subTest(bad=bad), self.assertRaises(services.ServiceError) as ctx:
                self.buy(price=bad)
            self.assertEqual(ctx.exception.code, "invalid_price")

    def test_tlyan_requires_class(self):
        with self.assertRaises(services.ServiceError):
            self.buy(cls=LivestockClass.NONE)

    def test_non_tlyan_class_is_normalized_to_none(self):
        tx, _ = self.buy(kind=LivestockKind.SHEEP, cls=LivestockClass.JADH)
        self.assertEqual(tx.lines.get().livestock_class, LivestockClass.NONE)


class StockScenarioTests(_Base):
    def test_buy_sell_rebuy_partial_sell(self):
        """السيناريو المعتمد في الوثيقة: 100 ← 0 ← 100 ← 60."""
        self.buy(100)
        self.assertEqual(self.stock(), 100)
        self.sell(100)
        self.assertEqual(self.stock(), 0)
        self.buy(100)
        self.assertEqual(self.stock(), 100)
        self.sell(40)
        self.assertEqual(self.stock(), 60)
        self.assertEqual(Transaction.objects.filter(farm=self.farm).count(), 4)

    def test_sale_over_stock_rejected(self):
        self.buy(100)
        with self.assertRaises(services.ServiceError) as ctx:
            self.sell(120)
        self.assertEqual(ctx.exception.code, "insufficient stock")
        self.assertEqual(self.stock(), 100)

    def test_other_farm_stock_not_used(self):
        services.create_purchase(
            farm=self.other_farm, user=self.user, kind=LivestockKind.HARRI,
            cls=LivestockClass.JADH, quantity=50, unit_price="800",
        )
        with self.assertRaises(services.ServiceError):
            self.sell(1)


class IdempotencyTests(_Base):
    def test_same_key_same_data_returns_existing(self):
        self.buy(10)
        tx1, c1 = self.sell(3, idempotency_key="k-1")
        tx2, c2 = self.sell(3, idempotency_key="k-1")
        self.assertTrue(c1)
        self.assertFalse(c2)
        self.assertEqual(tx1.pk, tx2.pk)
        self.assertEqual(self.stock(), 7)

    def test_same_key_different_data_is_conflict(self):
        self.buy(10)
        self.sell(3, idempotency_key="k-2")
        with self.assertRaises(services.ServiceError) as ctx:
            self.sell(5, idempotency_key="k-2")
        self.assertEqual(ctx.exception.code, "idempotency_conflict")
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(self.stock(), 7)

    def test_same_key_other_type_is_conflict(self):
        self.buy(10, idempotency_key="k-3")
        with self.assertRaises(services.ServiceError) as ctx:
            self.sell(10, price="800", idempotency_key="k-3")
        self.assertEqual(ctx.exception.code, "idempotency_conflict")


class CreditAndCustomerTests(_Base):
    def test_credit_sale_records_partial_payment(self):
        self.buy(20)
        tx, _ = self.sell(
            10, payment_mode=PaymentMode.CREDIT, paid_amount="3000",
            customer_name="محمد", customer_phone="0551234567",
        )
        self.assertEqual(tx.total_amount, Decimal("10000.00"))
        self.assertEqual(tx.amount_paid, Decimal("3000.00"))
        self.assertEqual(tx.amount_due, Decimal("7000.00"))
        self.assertEqual(tx.payment_mode, PaymentMode.CREDIT)
        self.assertIsNotNone(tx.due_date)

    def test_paid_more_than_total_rejected(self):
        self.buy(5)
        with self.assertRaises(services.ServiceError) as ctx:
            self.sell(
                1, payment_mode=PaymentMode.CREDIT, paid_amount="5000",
                customer_name="محمد", customer_phone="0551234567",
            )
        self.assertEqual(ctx.exception.code, "paid_exceeds_total")

    def test_credit_requires_phone_and_name(self):
        self.buy(5)
        with self.assertRaises(services.ServiceError) as ctx:
            self.sell(1, payment_mode=PaymentMode.CREDIT, paid_amount="0", customer_name="محمد")
        self.assertEqual(ctx.exception.code, "customer_phone_required")
        with self.assertRaises(services.ServiceError) as ctx:
            self.sell(1, payment_mode=PaymentMode.CREDIT, paid_amount="0", customer_phone="0551234567")
        self.assertEqual(ctx.exception.code, "customer_name_required")

    def test_phone_formats_are_normalized_to_same_customer(self):
        self.buy(10)
        tx1, _ = self.sell(1, customer_name="سعد", customer_phone="+966 55 123 4567")
        tx2, _ = self.sell(1, customer_name="سعد", customer_phone="0551234567")
        tx3, _ = self.sell(1, customer_name="سعد", customer_phone="966551234567")
        self.assertEqual(tx1.customer_phone, "0551234567")
        self.assertEqual(tx1.counterparty_id, tx2.counterparty_id)
        self.assertEqual(tx2.counterparty_id, tx3.counterparty_id)
        self.assertEqual(Counterparty.objects.filter(farm=self.farm).count(), 1)

    def test_invalid_phone_rejected(self):
        self.buy(5)
        with self.assertRaises(services.ServiceError) as ctx:
            self.sell(1, customer_name="سعد", customer_phone="12345")
        self.assertEqual(ctx.exception.code, "invalid_phone")

    def test_existing_customer_phone_is_never_replaced(self):
        """نفس الاسم برقم مختلف: لا يُستبدل رقم العميل السابق."""
        Counterparty.objects.create(
            farm=self.farm, name="خالد", party_type=CounterpartyType.BUYER, phone="0550000001"
        )
        self.buy(5)
        with self.assertRaises(services.ServiceError) as ctx:
            self.sell(1, customer_name="خالد", customer_phone="0550000002")
        self.assertEqual(ctx.exception.code, "customer_name_conflict")
        self.assertEqual(Counterparty.objects.get(name="خالد").phone, "0550000001")
        self.assertEqual(self.stock(), 5)

    def test_customer_without_phone_gets_phone_filled(self):
        cp = Counterparty.objects.create(farm=self.farm, name="فهد", party_type=CounterpartyType.BUYER)
        self.buy(5)
        tx, _ = self.sell(1, customer_name="فهد", customer_phone="0550000003")
        cp.refresh_from_db()
        self.assertEqual(tx.counterparty_id, cp.id)
        self.assertEqual(cp.phone, "0550000003")


class WebEndpointTests(_Base):
    def setUp(self):
        self.client.force_login(self.user)

    def post(self, url, data):
        return self.client.post(url, data=json.dumps(data), content_type="application/json")

    def test_web_purchase_and_sale_use_service(self):
        r = self.post("/transactions/api/purchase/", {"kind": "HARRI", "cls": "JADH", "quantity": 100, "unit_price": "800"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()["ok"])

        r = self.post("/transactions/api/sale/", {"kind": "HARRI", "cls": "JADH", "quantity": 120, "unit_price": "1000"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("لا يمكن البيع فوق الرصيد", r.json()["error"])

        r = self.post("/transactions/api/sale/", {"kind": "HARRI", "cls": "JADH", "quantity": 1.5, "unit_price": "1000"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["code"], "invalid_quantity")

        r = self.post("/transactions/api/sale/", {"kind": "HARRI", "cls": "JADH", "quantity": 30, "unit_price": "1000"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["total"], "30000.00")
        self.assertEqual(self.stock(), 70)
        self.assertEqual(
            Transaction.objects.filter(farm=self.farm, tx_type=TransactionType.SALE).count(), 1
        )

    def test_web_invalid_json_returns_400(self):
        r = self.client.post("/transactions/api/purchase/", data="{bad", content_type="application/json")
        self.assertEqual(r.status_code, 400)
        self.assertFalse(r.json()["ok"])
