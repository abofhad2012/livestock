"""
اختبارات الخدمة الموحدة للشراء والبيع (transactions/services.py)
ومسارات الويب التي تستدعيها.
"""

import json
import uuid
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from accounts.models import FarmMembership, Profile, UserRole
from core.models import Farm
from transactions import services
from transactions.models import (
    Counterparty,
    CounterpartyType,
    LivestockClass,
    LivestockKind,
    Payment,
    PaymentMode,
    Transaction,
    TransactionStatus,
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


# =========================
# ملاحظات مراجعة PR #1
# =========================
class ReversalStockTests(_Base):
    """الإلغاء والمرتجع يمران عبر الخدمة: قفل المنشأة ومنع الرصيد السالب."""

    def test_cancel_purchase_after_sale_would_go_negative_is_rejected(self):
        po, _ = self.buy(10)
        self.sell(8)
        with self.assertRaises(services.ServiceError) as ctx:
            services.cancel_transaction(farm=self.farm, tx_id=po.id)
        self.assertEqual(ctx.exception.code, "insufficient stock")
        po.refresh_from_db()
        self.assertEqual(po.status, TransactionStatus.POSTED)
        self.assertEqual(self.stock(), 2)

    def test_return_purchase_after_sale_would_go_negative_is_rejected(self):
        po, _ = self.buy(10)
        self.sell(8)
        with self.assertRaises(services.ServiceError) as ctx:
            services.create_return(farm=self.farm, user=self.user, tx_id=po.id)
        self.assertEqual(ctx.exception.code, "insufficient stock")
        self.assertFalse(Transaction.objects.filter(is_return=True).exists())

    def test_cancel_sale_restores_stock(self):
        # بيع آجل لم يُدفع منه شيء: الإلغاء مسموح
        self.buy(10)
        so, _ = self.sell(4, payment_mode=PaymentMode.CREDIT, paid_amount="0", customer_name="محمد", customer_phone="0551234567")
        services.cancel_transaction(farm=self.farm, tx_id=so.id)
        self.assertEqual(self.stock(), 10)

    def test_return_sale_restores_stock_once_only(self):
        self.buy(10)
        so, _ = self.sell(4)
        services.create_return(farm=self.farm, user=self.user, tx_id=so.id)
        self.assertEqual(self.stock(), 10)
        with self.assertRaises(services.ServiceError) as ctx:
            services.create_return(farm=self.farm, user=self.user, tx_id=so.id)
        self.assertEqual(ctx.exception.code, "already_returned")
        self.assertEqual(self.stock(), 10)

    def test_cannot_cancel_original_that_has_posted_return(self):
        self.buy(10)
        so, _ = self.sell(4)
        services.create_return(farm=self.farm, user=self.user, tx_id=so.id)
        with self.assertRaises(services.ServiceError) as ctx:
            services.cancel_transaction(farm=self.farm, tx_id=so.id)
        self.assertEqual(ctx.exception.code, "has_returns")
        self.assertEqual(self.stock(), 10)

    def test_other_farm_transaction_not_found(self):
        po, _ = self.buy(10)
        with self.assertRaises(services.ServiceError) as ctx:
            services.cancel_transaction(farm=self.other_farm, tx_id=po.id)
        self.assertEqual(ctx.exception.status, 404)

    def test_lock_error_becomes_busy_503(self):
        from unittest import mock

        from django.db import OperationalError

        with mock.patch.object(services, "_lock_farm", side_effect=OperationalError("database is locked")):
            with self.assertRaises(services.ServiceError) as ctx:
                self.buy(1)
        self.assertEqual(ctx.exception.code, "busy")
        self.assertEqual(ctx.exception.status, 503)
        self.assertFalse(Transaction.objects.exists())


class IdempotencyFullMatchTests(_Base):
    CREDIT = dict(payment_mode=PaymentMode.CREDIT, paid_amount="1000",
                  customer_name="محمد", customer_phone="0551234567")

    def test_retry_with_different_paid_amount_is_conflict(self):
        self.buy(10)
        self.sell(3, idempotency_key="c-1", **self.CREDIT)
        with self.assertRaises(services.ServiceError) as ctx:
            self.sell(3, idempotency_key="c-1", **{**self.CREDIT, "paid_amount": "500"})
        self.assertEqual(ctx.exception.code, "idempotency_conflict")

    def test_retry_with_different_customer_is_conflict(self):
        self.buy(10)
        self.sell(3, idempotency_key="c-2", **self.CREDIT)
        with self.assertRaises(services.ServiceError) as ctx:
            self.sell(3, idempotency_key="c-2", **{**self.CREDIT, "customer_phone": "0559999999"})
        self.assertEqual(ctx.exception.code, "idempotency_conflict")

    def test_retry_with_paid_vs_credit_is_conflict(self):
        self.buy(10)
        self.sell(3, idempotency_key="c-3", **self.CREDIT)
        with self.assertRaises(services.ServiceError) as ctx:
            self.sell(3, idempotency_key="c-3", customer_name="محمد", customer_phone="0551234567")
        self.assertEqual(ctx.exception.code, "idempotency_conflict")

    def test_identical_credit_retry_still_returns_same_tx_after_later_payment(self):
        from transactions.models import Payment

        self.buy(10)
        tx1, _ = self.sell(3, idempotency_key="c-4", **self.CREDIT)
        Payment.objects.create(farm=self.farm, transaction=tx1, date=tx1.date, amount=Decimal("500"))
        tx2, created = self.sell(3, idempotency_key="c-4", **self.CREDIT)
        self.assertFalse(created)
        self.assertEqual(tx1.pk, tx2.pk)
        self.assertEqual(self.stock(), 7)

    def test_retry_of_canceled_transaction_is_rejected(self):
        self.buy(10)
        tx, _ = self.sell(3, idempotency_key="c-5", payment_mode=PaymentMode.CREDIT, paid_amount="0", customer_name="محمد", customer_phone="0551234567")
        services.cancel_transaction(farm=self.farm, tx_id=tx.id)
        with self.assertRaises(services.ServiceError) as ctx:
            self.sell(3, idempotency_key="c-5", payment_mode=PaymentMode.CREDIT, paid_amount="0", customer_name="محمد", customer_phone="0551234567")
        self.assertEqual(ctx.exception.code, "idempotency_canceled")
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(self.stock(), 10)


class CustomerMatchingTests(_Base):
    def test_legacy_international_phone_matches_existing_customer(self):
        cp = Counterparty.objects.create(
            farm=self.farm, name="سعد", party_type=CounterpartyType.BUYER, phone="+966 55 123 4567"
        )
        self.buy(5)
        tx, _ = self.sell(1, customer_name="سعد", customer_phone="0551234567")
        self.assertEqual(tx.counterparty_id, cp.id)
        cp.refresh_from_db()
        self.assertEqual(cp.phone, "+966 55 123 4567")  # لا يُعدّل الرقم المخزن
        self.assertEqual(Counterparty.objects.filter(farm=self.farm).count(), 1)

    def test_unnamed_buyers_with_different_phones_do_not_collide(self):
        self.buy(5)
        tx1, _ = self.sell(1, customer_phone="0550000011")
        tx2, _ = self.sell(1, customer_phone="0550000022")
        self.assertNotEqual(tx1.counterparty_id, tx2.counterparty_id)
        self.assertEqual(self.stock(), 3)


class InputLimitTests(_Base):
    def test_oversized_values_are_validation_errors(self):
        cases = [
            dict(qty="1E+30"),
            dict(qty=100_000_000),
            dict(price="1E+30"),
            dict(price="99999999999"),
            dict(qty=99_999_999, price="1000"),  # الإجمالي يتجاوز سعة العمود
        ]
        for kw in cases:
            with self.subTest(**kw), self.assertRaises(services.ServiceError):
                self.buy(**kw)
        self.assertFalse(Transaction.objects.exists())

    def test_oversized_paid_amount_rejected(self):
        self.buy(5)
        with self.assertRaises(services.ServiceError) as ctx:
            self.sell(1, payment_mode=PaymentMode.CREDIT, paid_amount="1E+40",
                      customer_name="محمد", customer_phone="0551234567")
        self.assertEqual(ctx.exception.code, "invalid_paid_amount")

    def test_custom_due_date_kept_and_invalid_rejected(self):
        self.buy(5)
        tx, _ = self.sell(1, payment_mode=PaymentMode.CREDIT, paid_amount="0",
                          customer_name="محمد", customer_phone="0551234567", due_date="2027-03-01")
        self.assertEqual(str(tx.due_date), "2027-03-01")
        with self.assertRaises(services.ServiceError) as ctx:
            self.sell(1, payment_mode=PaymentMode.CREDIT, paid_amount="0",
                      customer_name="محمد", customer_phone="0551234567", due_date="01/03/2027")
        self.assertEqual(ctx.exception.code, "invalid_due_date")


class EndpointShapeTests(_Base):
    def setUp(self):
        self.client.force_login(self.user)

    def test_web_non_object_json_is_400(self):
        for body in ("[]", "null", "5", '"x"'):
            for url in ("/transactions/api/purchase/", "/transactions/api/sale/"):
                with self.subTest(body=body, url=url):
                    r = self.client.post(url, data=body, content_type="application/json")
                    self.assertEqual(r.status_code, 400)
                    self.assertEqual(r.json()["code"], "invalid_json")

    def test_web_cancel_and_return_use_service(self):
        self.user.user_permissions.add(
            Permission.objects.get(content_type__app_label="transactions", codename="change_transaction")
        )
        po, _ = self.buy(10)
        self.sell(8)
        r = self.client.post(f"/transactions/api/tx/{po.id}/cancel/")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["code"], "insufficient stock")
        r = self.client.post(f"/transactions/api/tx/{po.id}/return/")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.stock(), 2)


class TokenApiTests(_Base):
    def setUp(self):
        from rest_framework.authtoken.models import Token

        token, _ = Token.objects.get_or_create(user=self.user)
        self.auth = {"HTTP_AUTHORIZATION": f"Token {token.key}"}

    def test_token_non_object_json_is_400(self):
        for url in ("/api/purchase/", "/api/sale/"):
            r = self.client.post(url, data="[1, 2]", content_type="application/json", **self.auth)
            self.assertEqual(r.status_code, 400, url)
            self.assertEqual(r.json()["error"], "invalid_json")

    def test_token_sale_keeps_custom_due_date(self):
        self.buy(5)
        body = {
            "kind": "HARRI", "livestock_class": "JADH", "quantity": 1, "unit_price": "1000",
            "payment_mode": "CREDIT", "paid_amount": "0",
            "customer_name": "محمد", "customer_phone": "0551234567", "due_date": "2027-03-01",
        }
        r = self.client.post("/api/sale/", data=json.dumps(body), content_type="application/json", **self.auth)
        self.assertEqual(r.status_code, 201, r.content)
        tx = Transaction.objects.get(tx_type=TransactionType.SALE)
        self.assertEqual(str(tx.due_date), "2027-03-01")

        body["due_date"] = "not-a-date"
        r = self.client.post("/api/sale/", data=json.dumps(body), content_type="application/json", **self.auth)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["error"], "invalid_due_date")


# =========================
# سلامة السداد
# =========================
class PaymentServiceTests(_Base):
    CREDIT = dict(payment_mode=PaymentMode.CREDIT, paid_amount="0",
                  customer_name="محمد", customer_phone="0551234567")

    def credit_sale(self, qty=2, price="1000"):
        self.buy(10)
        tx, _ = self.sell(qty, price=price, **self.CREDIT)
        return tx

    def pay(self, tx, amount, **kw):
        return services.add_payment(farm=self.farm, user=self.user, tx_id=tx.id, amount=amount, **kw)

    def test_partial_payment_updates_due(self):
        tx = self.credit_sale()
        pay, created = self.pay(tx, "500")
        self.assertTrue(created)
        tx.refresh_from_db()
        self.assertEqual(tx.amount_paid, Decimal("500.00"))
        self.assertEqual(tx.amount_due, Decimal("1500.00"))

    def test_overpayment_rejected_not_capped(self):
        tx = self.credit_sale()
        with self.assertRaises(services.ServiceError) as ctx:
            self.pay(tx, "2500")
        self.assertEqual(ctx.exception.code, "payment_exceeds_due")
        tx.refresh_from_db()
        self.assertEqual(tx.amount_paid, Decimal("0.00"))

    def test_invalid_amounts_rejected(self):
        tx = self.credit_sale()
        for bad in ("0", "-5", "abc", "10.555", "1E+40", None):
            with self.subTest(bad=bad), self.assertRaises(services.ServiceError) as ctx:
                self.pay(tx, bad)
            self.assertEqual(ctx.exception.code, "invalid_amount")

    def test_same_key_returns_same_payment_once(self):
        tx = self.credit_sale()
        p1, c1 = self.pay(tx, "500", idempotency_key="p-1")
        p2, c2 = self.pay(tx, "500", idempotency_key="p-1")
        self.assertTrue(c1)
        self.assertFalse(c2)
        self.assertEqual(p1.pk, p2.pk)
        tx.refresh_from_db()
        self.assertEqual(tx.amount_paid, Decimal("500.00"))

    def test_same_key_different_amount_is_conflict(self):
        tx = self.credit_sale()
        self.pay(tx, "500", idempotency_key="p-2")
        with self.assertRaises(services.ServiceError) as ctx:
            self.pay(tx, "700", idempotency_key="p-2")
        self.assertEqual(ctx.exception.code, "idempotency_conflict")
        self.assertEqual(ctx.exception.status, 409)

    def test_cannot_pay_purchase_or_other_farm(self):
        po, _ = self.buy(5)
        with self.assertRaises(services.ServiceError) as ctx:
            self.pay(po, "100")
        self.assertEqual(ctx.exception.code, "not_payable")
        tx = self.credit_sale()
        with self.assertRaises(services.ServiceError) as ctx:
            services.add_payment(farm=self.other_farm, user=self.user, tx_id=tx.id, amount="100")
        self.assertEqual(ctx.exception.status, 404)

    def test_cancel_sale_with_collections_is_blocked(self):
        tx = self.credit_sale()
        self.pay(tx, "500")
        with self.assertRaises(services.ServiceError) as ctx:
            services.cancel_transaction(farm=self.farm, tx_id=tx.id)
        self.assertEqual(ctx.exception.code, "has_payments")
        tx.refresh_from_db()
        self.assertEqual(tx.status, TransactionStatus.POSTED)

    def test_cancel_cash_sale_is_blocked_use_return_instead(self):
        self.buy(10)
        tx, _ = self.sell(2)
        with self.assertRaises(services.ServiceError) as ctx:
            services.cancel_transaction(farm=self.farm, tx_id=tx.id)
        self.assertEqual(ctx.exception.code, "has_payments")
        tx.refresh_from_db()
        self.assertEqual(tx.status, TransactionStatus.POSTED)
        # التصحيح بالمرتجع يعيد الرصيد
        services.create_return(farm=self.farm, user=self.user, tx_id=tx.id)
        self.assertEqual(self.stock(), 10)

    def test_cancel_credit_sale_with_initial_payment_is_blocked(self):
        self.buy(10)
        tx, _ = self.sell(2, payment_mode=PaymentMode.CREDIT, paid_amount="300",
                          customer_name="محمد", customer_phone="0551234567")
        with self.assertRaises(services.ServiceError) as ctx:
            services.cancel_transaction(farm=self.farm, tx_id=tx.id)
        self.assertEqual(ctx.exception.code, "has_payments")


class PaymentEndpointTests(_Base):
    def setUp(self):
        self.user.user_permissions.add(
            Permission.objects.get(content_type__app_label="transactions", codename="add_payment")
        )
        self.client.force_login(self.user)

    def post(self, data, **extra):
        body = data if isinstance(data, str) else json.dumps(data)
        return self.client.post("/transactions/api/payment/add/", data=body, content_type="application/json", **extra)

    def test_payment_endpoint_flow(self):
        self.buy(10)
        tx, _ = self.sell(2, payment_mode=PaymentMode.CREDIT, paid_amount="0",
                          customer_name="محمد", customer_phone="0551234567")
        r = self.post({"tx_id": tx.id, "amount": "500"}, HTTP_X_IDEMPOTENCY_KEY="w-1")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["due"], "1500.00")
        r = self.post({"tx_id": tx.id, "amount": "500"}, HTTP_X_IDEMPOTENCY_KEY="w-1")
        self.assertTrue(r.json()["idempotent"])
        self.assertEqual(r.json()["due"], "1500.00")
        r = self.post({"tx_id": tx.id, "amount": "5000"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["code"], "payment_exceeds_due")

    def test_payment_endpoint_bad_json_is_400(self):
        for body in ("{bad", "[]", "null", "5"):
            with self.subTest(body=body):
                r = self.post(body)
                self.assertEqual(r.status_code, 400)
                self.assertEqual(r.json()["code"], "invalid_json")

    def test_payment_endpoint_unknown_tx_is_404(self):
        for tx_id in ("abc", 999999):
            with self.subTest(tx_id=tx_id):
                r = self.post({"tx_id": tx_id, "amount": "5"})
                self.assertEqual(r.status_code, 404)

    def test_non_string_idempotency_key_is_400(self):
        self.buy(10)
        tx, _ = self.sell(2, payment_mode=PaymentMode.CREDIT, paid_amount="0",
                          customer_name="محمد", customer_phone="0551234567")
        for key in (123, ["a"], {"k": 1}):
            with self.subTest(key=key):
                r = self.post({"tx_id": tx.id, "amount": "100", "idempotency_key": key})
                self.assertEqual(r.status_code, 400)
                self.assertEqual(r.json()["code"], "invalid_idempotency_key")
        tx.refresh_from_db()
        self.assertEqual(tx.amount_paid, Decimal("0.00"))


class ArAgingEndpointTests(_Base):
    def test_aging_returns_display_fields(self):
        self.client.force_login(self.user)
        self.buy(10)
        self.sell(2, payment_mode=PaymentMode.CREDIT, paid_amount="0",
                  customer_name="محمد", customer_phone="0551234567")
        r = self.client.get("/transactions/api/ar/aging/")
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()
        self.assertEqual(data["totals"]["total"], "2000.00")
        self.assertIn("total_display", data["totals"])


class PaymentReviewFixTests(_Base):
    """ملاحظات مراجعة PR #2."""

    CREDIT = dict(payment_mode=PaymentMode.CREDIT, paid_amount="0",
                  customer_name="محمد", customer_phone="0551234567")

    def two_credit_sales(self):
        self.buy(10)
        a, _ = self.sell(2, **self.CREDIT)
        b, _ = self.sell(2, **self.CREDIT)
        return a, b

    def test_same_key_on_another_sale_is_conflict(self):
        a, b = self.two_credit_sales()
        services.add_payment(farm=self.farm, user=self.user, tx_id=a.id, amount="100", idempotency_key="k")
        with self.assertRaises(services.ServiceError) as ctx:
            services.add_payment(farm=self.farm, user=self.user, tx_id=b.id, amount="100", idempotency_key="k")
        self.assertEqual(ctx.exception.status, 409)

    def test_unique_race_becomes_conflict_not_500(self):
        from unittest import mock

        from django.db import IntegrityError

        a, b = self.two_credit_sales()
        services.add_payment(farm=self.farm, user=self.user, tx_id=a.id, amount="100", idempotency_key="race")
        with mock.patch.object(services, "_add_payment_locked", side_effect=IntegrityError("unique")):
            with self.assertRaises(services.ServiceError) as ctx:
                services.add_payment(farm=self.farm, user=self.user, tx_id=b.id, amount="100", idempotency_key="race")
            self.assertEqual(ctx.exception.code, "idempotency_conflict")
            pay, created = services.add_payment(
                farm=self.farm, user=self.user, tx_id=a.id, amount="100", idempotency_key="race"
            )
            self.assertFalse(created)

    def test_manual_payment_with_auto_note_still_blocks_cancel(self):
        from transactions.models import Payment

        a, _ = self.two_credit_sales()
        Payment.objects.create(
            farm=self.farm, transaction=a, date=a.date, amount=Decimal("100"),
            notes=services.AUTO_SALE_PAYMENT_NOTE,
        )
        with self.assertRaises(services.ServiceError) as ctx:
            services.cancel_transaction(farm=self.farm, tx_id=a.id)
        self.assertEqual(ctx.exception.code, "has_payments")

    def test_auto_payments_are_flagged(self):
        po, _ = self.buy(10)
        so, _ = self.sell(2)
        self.assertTrue(po.payments.get().is_auto)
        self.assertTrue(so.payments.get().is_auto)
        p, _ = services.add_payment(
            farm=self.farm, user=self.user,
            tx_id=self.sell(2, **self.CREDIT)[0].id, amount="100",
        )
        self.assertFalse(p.is_auto)

    def test_blank_keys_from_admin_do_not_collide(self):
        from transactions.models import Payment

        a, b = self.two_credit_sales()
        p1 = Payment.objects.create(farm=self.farm, transaction=a, date=a.date, amount=Decimal("10"), idempotency_key="")
        p2 = Payment.objects.create(farm=self.farm, transaction=b, date=b.date, amount=Decimal("10"), idempotency_key="  ")
        p1.refresh_from_db()
        p2.refresh_from_db()
        self.assertIsNone(p1.idempotency_key)
        self.assertIsNone(p2.idempotency_key)


class AutoPaymentBackfillTests(_Base):
    def test_backfill_marks_only_first_auto_noted_payment(self):
        import importlib

        from django.apps import apps as django_apps

        from transactions.models import Payment

        mig = importlib.import_module("transactions.migrations.0008_payment_idempotency_key")
        so, _ = self.sell_setup()
        Payment.objects.filter(transaction=so).update(is_auto=False)  # كأنها بيانات قديمة
        later = Payment.objects.create(
            farm=self.farm, transaction=so, date=so.date, amount=Decimal("1"),
            notes=services.AUTO_SALE_PAYMENT_NOTE,
        )
        mig.mark_existing_auto_payments(django_apps, None)
        first = so.payments.order_by("id").first()
        first.refresh_from_db()
        later.refresh_from_db()
        self.assertTrue(first.is_auto)
        self.assertFalse(later.is_auto)

    def sell_setup(self):
        self.buy(10)
        return self.sell(2, payment_mode=PaymentMode.CREDIT, paid_amount="500",
                         customer_name="محمد", customer_phone="0551234567")


class ReturnSettlesReceivableTests(_Base):
    """المرتجع الكامل لبيع آجل يسوّي ذمة العميل دون حذف السدادات."""

    CREDIT = dict(payment_mode=PaymentMode.CREDIT, customer_name="محمد", customer_phone="0551234567")

    def setUp(self):
        self.client.force_login(self.user)

    def credit_sale(self, qty=2, paid="0"):
        self.buy(10)
        tx, _ = self.sell(qty, paid_amount=paid, **self.CREDIT)
        return tx

    def do_return(self, tx):
        return services.create_return(farm=self.farm, user=self.user, tx_id=tx.id)

    def aging_total(self):
        r = self.client.get("/transactions/api/ar/aging/")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["totals"]["total"]

    def summary_item(self):
        r = self.client.get("/transactions/api/ar/clients/summary/")
        self.assertEqual(r.status_code, 200, r.content)
        items = [it for it in r.json()["items"] if it["counterparty"]["name"] == "محمد"]
        self.assertEqual(len(items), 1)
        return items[0]

    def test_credit_sale_return_clears_ar_aging_and_summary(self):
        tx = self.credit_sale()
        self.assertEqual(self.aging_total(), "2000.00")

        self.do_return(tx)
        tx.refresh_from_db()
        self.assertEqual(tx.amount_due, Decimal("0.00"))
        self.assertEqual(tx.total_amount, Decimal("2000.00"))
        self.assertEqual(self.aging_total(), "0.00")
        item = self.summary_item()
        self.assertEqual(item["status"], "paid")
        self.assertEqual(item["outstanding_raw"], "0.00")

    def test_partially_paid_return_keeps_payments_and_reports_refund(self):
        tx = self.credit_sale(paid="300")
        services.add_payment(farm=self.farm, user=self.user, tx_id=tx.id, amount="200")
        self.assertEqual(tx.payments.count(), 2)

        r = self.client.post(f"/transactions/api/tx/{tx.id}/return/")
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        self.assertEqual(body["refund_due"], "500.00")
        self.assertIn("استرداد", body["message"])

        tx.refresh_from_db()
        # السدادات باقية والمحصّل ظاهر، والذمة صفر
        self.assertEqual(tx.payments.count(), 2)
        self.assertEqual(tx.amount_paid, Decimal("500.00"))
        self.assertEqual(tx.amount_due, Decimal("0.00"))
        self.assertEqual(self.aging_total(), "0.00")

        # لا سداد إضافي على بيع مرتجع
        with self.assertRaises(services.ServiceError) as ctx:
            services.add_payment(farm=self.farm, user=self.user, tx_id=tx.id, amount="100")
        self.assertEqual(ctx.exception.code, "returned")

    def test_return_of_unpaid_credit_sale_has_no_refund(self):
        tx = self.credit_sale()
        r = self.client.post(f"/transactions/api/tx/{tx.id}/return/")
        self.assertEqual(r.json()["refund_due"], "0.00")
        self.assertNotIn("message", r.json())

    def test_canceling_return_restores_receivable(self):
        tx = self.credit_sale(paid="300")
        ret = self.do_return(tx)
        services.cancel_transaction(farm=self.farm, tx_id=ret.id)
        tx.refresh_from_db()
        self.assertEqual(tx.amount_due, Decimal("1700.00"))
        self.assertEqual(tx.amount_paid, Decimal("300.00"))
        self.assertEqual(self.aging_total(), "1700.00")

    def test_legacy_return_with_stale_due_is_excluded_from_ar(self):
        # بيانات قديمة: مرتجع مرحّل والبيع الأصلي ما زال يحمل متبقيًا
        tx = self.credit_sale()
        self.do_return(tx)
        Transaction.objects.filter(pk=tx.pk).update(amount_due=Decimal("2000.00"))
        self.assertEqual(self.aging_total(), "0.00")
        self.assertEqual(services.open_receivables(self.farm).count(), 0)

    def test_credit_limit_ignores_returned_sale(self):
        cp = Counterparty.objects.create(
            farm=self.farm, name="محمد", party_type=CounterpartyType.BUYER,
            phone="0551234567", credit_limit=Decimal("2500.00"),
        )
        tx = self.credit_sale()  # 2000 آجل
        self.assertEqual(tx.counterparty_id, cp.id)
        with self.assertRaises(services.ServiceError) as ctx:
            self.sell(1, paid_amount="0", **self.CREDIT)  # 2000 + 1000 > 2500
        self.assertEqual(ctx.exception.code, "credit_limit_exceeded")

        self.do_return(tx)
        # بعد المرتجع لا تُحسب ذمة البيع المرتجَع، حتى لو بقيت قيمة قديمة
        Transaction.objects.filter(pk=tx.pk).update(amount_due=Decimal("2000.00"))
        new_tx, created = self.sell(2, paid_amount="0", **self.CREDIT)  # 2000 ≤ 2500
        self.assertTrue(created)
        self.assertEqual(new_tx.amount_due, Decimal("2000.00"))


class PreviewButtonsTests(_Base):
    """صفحة معاينة العملية تعرض الإلغاء أو المرتجع حسب نفس قواعد الخدمة."""

    def setUp(self):
        self.user.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="transactions",
                codename__in=["change_transaction", "add_transaction", "view_transaction"],
            )
        )
        self.client.force_login(self.user)

    def page(self, tx):
        r = self.client.get(f"/reports/tx/{tx.id}/")
        self.assertEqual(r.status_code, 200)
        return r.content.decode("utf-8")

    def test_cash_sale_shows_return_not_cancel(self):
        self.buy(10)
        tx, _ = self.sell(2)
        html = self.page(tx)
        self.assertNotIn('id="cancelTxForm"', html)
        self.assertIn('id="returnTxForm"', html)
        self.assertIn("لا يمكن إلغاؤها", html)

    def test_unpaid_credit_sale_shows_cancel_and_return(self):
        self.buy(10)
        tx, _ = self.sell(2, payment_mode=PaymentMode.CREDIT, paid_amount="0",
                          customer_name="محمد", customer_phone="0551234567")
        html = self.page(tx)
        self.assertIn('id="cancelTxForm"', html)
        self.assertIn('id="returnTxForm"', html)
        self.assertNotIn("لا يمكن إلغاؤها", html)

    def test_returned_sale_and_return_itself(self):
        self.buy(10)
        tx, _ = self.sell(2)
        ret = services.create_return(farm=self.farm, user=self.user, tx_id=tx.id)
        html = self.page(tx)
        self.assertNotIn('id="cancelTxForm"', html)
        self.assertNotIn('id="returnTxForm"', html)
        html = self.page(ret)
        self.assertIn('id="cancelTxForm"', html)   # المرتجع نفسه يُلغى
        self.assertNotIn('id="returnTxForm"', html)


class ReturnReviewFixTests(_Base):
    """مراجعة PR #3: صافي التقارير، أنواع المرتجع، تكرار الطلب، الصلاحيات، حارس السداد، المعاينة."""

    CREDIT = dict(payment_mode=PaymentMode.CREDIT, customer_name="محمد", customer_phone="0551234567")

    def setUp(self):
        self.client.force_login(self.user)
        self.today = timezone.localdate()

    def do_return(self, tx):
        return services.create_return(farm=self.farm, user=self.user, tx_id=tx.id)

    # --- صافي التقارير: المرتجع يُطرح في تاريخه ---
    def test_period_totals_net_return_on_its_date(self):
        from reports.views import period_totals

        self.buy(10)  # 8000
        tx, _ = self.sell(2)  # 2000
        self.do_return(tx)
        t = period_totals(self.farm, Transaction.objects.none(), self.today, self.today)
        self.assertEqual(t["sales_total"], Decimal("0.00"))
        self.assertEqual(t["purchases_total"], Decimal("8000.00"))

    def test_sale_in_earlier_period_stays_and_return_reduces_its_own_period(self):
        from reports.views import period_totals

        self.buy(10)
        tx, _ = self.sell(2)
        last_month = self.today - timedelta(days=40)
        Transaction.objects.filter(pk=tx.pk).update(date=last_month)
        self.do_return(tx)
        old = period_totals(self.farm, Transaction.objects.none(), last_month, last_month)
        self.assertEqual(old["sales_total"], Decimal("2000.00"))
        now = period_totals(self.farm, Transaction.objects.none(), self.today, self.today)
        self.assertEqual(now["sales_total"], Decimal("-2000.00"))

    def test_due_total_excludes_returned_credit_sale(self):
        from reports.views import period_totals

        self.buy(10)
        tx, _ = self.sell(2, paid_amount="0", **self.CREDIT)
        t = period_totals(self.farm, Transaction.objects.none(), self.today, self.today)
        self.assertEqual(t["due_total"], Decimal("2000.00"))
        self.do_return(tx)
        Transaction.objects.filter(pk=tx.pk).update(amount_due=Decimal("2000.00"))  # بيانات قديمة
        t = period_totals(self.farm, Transaction.objects.none(), self.today, self.today)
        self.assertEqual(t["due_total"], Decimal("0.00"))

    def test_api_summary_sales_total_net_of_return(self):
        from rest_framework.authtoken.models import Token

        token, _ = Token.objects.get_or_create(user=self.user)
        self.buy(10)
        tx, _ = self.sell(2)
        self.sell(1)
        self.do_return(tx)
        r = self.client.get("/api/reports/summary/", HTTP_AUTHORIZATION=f"Token {token.key}")
        self.assertEqual(r.status_code, 200, r.content)
        totals = r.json()["totals"]
        self.assertEqual(totals["sales_total"], "1000.00")
        self.assertEqual(totals["sales_count"], 2)  # المرتجع لا يُعد بيعًا

    def test_summary_page_shows_net_sales(self):
        self.buy(10)
        tx, _ = self.sell(2)
        self.do_return(tx)
        from reports.views import _build_summary_data

        data = _build_summary_data(self.user, self.today, self.today)
        self.assertEqual(data["sales_total"], Decimal("0.00"))

    # --- أنواع قابلة للإرجاع ---
    def test_non_sale_purchase_is_not_returnable(self):
        exp = Transaction.objects.create(
            farm=self.farm, tx_type=TransactionType.EXPENSE, date=self.today,
            status=TransactionStatus.POSTED, reference="EXP-1",
        )
        self.assertFalse(services.reversal_options(exp)["can_return"])
        with self.assertRaises(services.ServiceError) as ctx:
            self.do_return(exp)
        self.assertEqual(ctx.exception.code, "not_returnable")

    # --- تكرار طلب المرتجع آمن ---
    def test_replayed_return_request_is_idempotent(self):
        self.buy(10)
        tx, _ = self.sell(2)
        r1 = self.client.post(f"/transactions/api/tx/{tx.id}/return/")
        self.assertEqual(r1.status_code, 200, r1.content)
        self.assertFalse(r1.json()["idempotent"])
        r2 = self.client.post(f"/transactions/api/tx/{tx.id}/return/")
        self.assertEqual(r2.status_code, 200, r2.content)
        self.assertTrue(r2.json()["idempotent"])
        self.assertEqual(r2.json()["tx_id"], r1.json()["tx_id"])
        self.assertEqual(tx.return_txs.count(), 1)

    # --- مبلغ الاسترداد يحتاج صلاحية العرض ---
    def test_refund_due_hidden_without_view_permission(self):
        self.buy(10)
        tx, _ = self.sell(2)
        User = get_user_model()
        clerk = User.objects.create_user(username="clerk", password="pass12345")
        Profile.objects.create(user=clerk, farm=self.farm, role=UserRole.OWNER)
        FarmMembership.objects.create(user=clerk, farm=self.farm, role=UserRole.OWNER)
        clerk.user_permissions.add(Permission.objects.get(
            content_type__app_label="transactions", codename="add_transaction"))
        self.client.force_login(clerk)
        r = self.client.post(f"/transactions/api/tx/{tx.id}/return/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertNotIn("refund_due", r.json())
        self.assertNotIn("message", r.json())

    # --- حارس السداد في النموذج (الإدارة والكتابة المباشرة) ---
    def test_payment_model_blocks_new_payment_on_returned_sale(self):
        self.buy(10)
        tx, _ = self.sell(2, paid_amount="0", **self.CREDIT)
        self.do_return(tx)
        p = Payment(transaction=tx, amount=Decimal("100.00"), date=self.today)
        with self.assertRaises(ValidationError):
            p.full_clean()
        with self.assertRaises(ValidationError):
            p.save()
        self.assertEqual(tx.payments.count(), 0)

    def test_existing_payment_on_returned_sale_can_still_be_saved(self):
        self.buy(10)
        tx, _ = self.sell(2)  # نقدي بسداد تلقائي
        self.do_return(tx)
        p = tx.payments.first()
        p.notes = "تعديل ملاحظة"
        p.save()  # تعديل سجل قائم مسموح

    # --- المعاينة و PDF ---
    def test_return_preview_labels_and_refund(self):
        self.user.user_permissions.add(Permission.objects.get(
            content_type__app_label="transactions", codename="change_transaction"))
        self.buy(10)
        tx, _ = self.sell(2)
        ret = self.do_return(tx)
        r = self.client.get(f"/reports/tx/{ret.id}/")
        self.assertEqual(r.status_code, 200)
        html = r.content.decode("utf-8")
        self.assertIn("مرتجع بيع", html)
        self.assertIn(f'href="/reports/tx/{tx.id}/"', html)
        self.assertRegex(html, r"استرداد 2000[.,]00")

    def test_pdf_title_for_return(self):
        from reports import pdf_utils

        self.buy(10)
        tx, _ = self.sell(2)
        ret = self.do_return(tx)
        titles = []
        orig = pdf_utils._draw_r

        def spy(c, x, y, text, *a, **kw):
            titles.append(text)
            return orig(c, x, y, text, *a, **kw)

        with mock.patch.object(pdf_utils, "_draw_r", spy):
            pdf_utils.transaction_pdf_bytes(ret)
        self.assertIn("مرتجع بيع", titles)
        self.assertNotIn("فاتورة بيع", titles)


class ReportConcurrencyReviewTests(_Base):
    """مراجعة PR #4: لقطة واحدة للتقارير وحد أقصى لمدى الملخص."""

    def test_summary_range_is_capped(self):
        from reports.views import SUMMARY_MAX_DAYS, _build_summary_data

        today = timezone.localdate()
        data = _build_summary_data(self.user, today - timedelta(days=3000), today)
        # الحد شامل للطرفين: 366 يومًا بالضبط
        self.assertEqual((data["date_to"] - data["date_from"]).days + 1, SUMMARY_MAX_DAYS)

    def test_snapshot_sets_repeatable_read_on_postgresql(self):
        from contextlib import nullcontext

        from reports import views as report_views

        fake = mock.MagicMock(vendor="postgresql", in_atomic_block=False)
        cursor = fake.cursor.return_value.__enter__.return_value
        with mock.patch.object(report_views, "connection", fake), \
                mock.patch.object(report_views.transaction, "atomic", return_value=nullcontext()) as atomic:
            with report_views.report_snapshot():
                pass
        atomic.assert_called_once()
        cursor.execute.assert_called_once_with("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")

    def test_snapshot_inside_existing_transaction_is_noop(self):
        from reports import views as report_views

        fake = mock.MagicMock(vendor="postgresql", in_atomic_block=True)
        with mock.patch.object(report_views, "connection", fake):
            with report_views.report_snapshot():
                pass
        fake.cursor.assert_not_called()

    def test_report_views_still_work_under_snapshot(self):
        from rest_framework.authtoken.models import Token

        self.client.force_login(self.user)
        self.buy(5)
        for url in ("/reports/summary/", "/reports/summary/pdf/", "/reports/analytics/"):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200, url)
        token, _ = Token.objects.get_or_create(user=self.user)
        r = self.client.get("/api/reports/summary/", HTTP_AUTHORIZATION=f"Token {token.key}")
        self.assertEqual(r.status_code, 200)


class AdminPaymentAndLimitsReviewTests(_Base):
    """مراجعة PR #5: سداد لوحة الإدارة عبر الخدمة، حدود شاملة للتواريخ، لقطة لصفحات الفاتورة."""

    CREDIT = dict(payment_mode=PaymentMode.CREDIT, customer_name="محمد", customer_phone="0551234567")

    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_superuser(username="boss", password="pass12345", email="b@example.com")
        self.client.force_login(self.admin)
        self.buy(10)
        self.tx, _ = self.sell(2, paid_amount="0", **self.CREDIT)  # 2000 آجل

    def admin_add(self, amount, tx=None, key=None):
        return self.client.post("/admin/transactions/payment/add/", {
            "transaction": (tx or self.tx).id, "amount": amount, "method": "CASH",
            "idempotency_key": key or uuid.uuid4().hex,
        })

    def test_admin_payment_goes_through_service(self):
        r = self.admin_add("500")
        self.assertEqual(r.status_code, 302, r.content.decode("utf-8")[:2000])
        self.tx.refresh_from_db()
        self.assertEqual(self.tx.amount_paid, Decimal("500.00"))
        self.assertEqual(self.tx.amount_due, Decimal("1500.00"))
        pay = self.tx.payments.get()
        self.assertEqual(pay.created_by, self.admin)
        self.assertEqual(pay.farm, self.farm)

    def test_admin_payment_above_due_is_rejected(self):
        r = self.admin_add("2500")
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "المبلغ أكبر من المتبقي")
        self.assertEqual(self.tx.payments.count(), 0)

    def admin_form(self, user, data):
        from django.test import RequestFactory

        from transactions.admin import PaymentAddForm

        req = RequestFactory().post("/")
        req.user = user
        return PaymentAddForm(data=data, request=req)

    def test_returned_sale_rejected_by_service_from_stale_form(self):
        # نموذج عُرض قبل المرتجع: البيع كان في القائمة، ثم أُرجع وبقي عليه متبقٍ قديم
        services.create_return(farm=self.farm, user=self.user, tx_id=self.tx.id)
        Transaction.objects.filter(pk=self.tx.pk).update(amount_due=Decimal("2000.00"))
        form = self.admin_form(self.admin, {
            "transaction": self.tx.id, "amount": "100", "method": "CASH", "idempotency_key": "k1"})
        self.assertNotIn(self.tx, form.fields["transaction"].queryset)  # لا يُعرض في القائمة
        form.fields["transaction"].queryset = Transaction.objects.all()  # محاكاة نموذج قديم
        self.assertFalse(form.is_valid())
        self.assertIn("مرتجع", str(form.errors))
        self.assertEqual(self.tx.payments.count(), 0)

    def test_staff_cannot_pay_other_farm_sale(self):
        User = get_user_model()
        staff = User.objects.create_user(username="other_staff", password="pass12345", is_staff=True)
        FarmMembership.objects.create(user=staff, farm=self.other_farm, role=UserRole.STAFF)
        form = self.admin_form(staff, {
            "transaction": self.tx.id, "amount": "100", "method": "CASH", "idempotency_key": "k2"})
        self.assertNotIn(self.tx, form.fields["transaction"].queryset)
        form.fields["transaction"].queryset = Transaction.objects.all()
        self.assertFalse(form.is_valid())
        self.assertIn("لا تملك صلاحية", str(form.errors))
        self.assertEqual(self.tx.payments.count(), 0)

    def test_admin_resubmit_same_form_does_not_duplicate(self):
        self.assertEqual(self.admin_add("500", key="same-form").status_code, 302)
        self.assertEqual(self.admin_add("500", key="same-form").status_code, 302)
        self.tx.refresh_from_db()
        self.assertEqual(self.tx.payments.count(), 1)
        self.assertEqual(self.tx.amount_paid, Decimal("500.00"))

    def test_admin_existing_payment_is_readonly_and_undeletable(self):
        services.add_payment(farm=self.farm, user=self.user, tx_id=self.tx.id, amount="300")
        pay = self.tx.payments.get()
        url = f"/admin/transactions/payment/{pay.id}/change/"
        html = self.client.get(url).content.decode("utf-8")
        for field in ("amount", "transaction", "date", "method"):
            self.assertNotIn(f'name="{field}"', html)  # لا حقل قابل للتعديل
        # إرسال نموذج كامل بقيم جديدة لا يغيّر شيئًا
        r = self.client.post(url, {
            "transaction": self.tx.id, "amount": "1", "method": "TRANSFER",
            "date": "2020-01-01", "notes": "x",
        })
        self.assertEqual(r.status_code, 302)
        pay.refresh_from_db()
        self.assertEqual(pay.amount, Decimal("300.00"))
        self.assertEqual(self.client.get(f"/admin/transactions/payment/{pay.id}/delete/").status_code, 403)

    def test_date_caps_are_inclusive(self):
        from reports.views import ANALYTICS_MAX_DAYS, cap_date_range

        today = timezone.localdate()
        f, t = cap_date_range(today - timedelta(days=ANALYTICS_MAX_DAYS), today, ANALYTICS_MAX_DAYS)
        self.assertEqual((t - f).days + 1, ANALYTICS_MAX_DAYS)
        # فترة ضمن الحد لا تتغير
        f2, _ = cap_date_range(today - timedelta(days=10), today, ANALYTICS_MAX_DAYS)
        self.assertEqual(f2, today - timedelta(days=10))

    def test_api_summary_is_capped(self):
        from rest_framework.authtoken.models import Token

        from reports.views import SUMMARY_MAX_DAYS

        token, _ = Token.objects.get_or_create(user=self.user)
        today = timezone.localdate()
        r = self.client.get(
            f"/api/reports/summary/?from={today - timedelta(days=3000)}&to={today}",
            HTTP_AUTHORIZATION=f"Token {token.key}",
        )
        self.assertEqual(r.status_code, 200, r.content)
        period = r.json()["period"]
        days = (date.fromisoformat(period["to"]) - date.fromisoformat(period["from"])).days + 1
        self.assertEqual(days, SUMMARY_MAX_DAYS)

    def test_invoice_views_use_snapshot(self):
        from reports import views as report_views

        self.user.user_permissions.add(*Permission.objects.filter(codename="view_transaction"))
        self.client.force_login(self.user)
        for url in (f"/reports/tx/{self.tx.id}/", f"/reports/tx/{self.tx.id}/pdf/"):
            fake = mock.MagicMock()
            in_atomic = mock.PropertyMock(return_value=True)
            type(fake).in_atomic_block = in_atomic
            with mock.patch.object(report_views, "connection", fake):
                self.assertEqual(self.client.get(url).status_code, 200, url)
            in_atomic.assert_called()  # report_snapshot دخل في الطلب
