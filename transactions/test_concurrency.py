"""
اختبارات التزامن الحقيقي على PostgreSQL.

كل اختبار يطلق عدة خيوط تنفّذ عمليات الخدمة في اللحظة نفسها، لكل خيط اتصال مستقل
ومعاملات حقيقية تُحفظ فعلًا، ثم يتحقق أن المخزون والمبالغ لم تختل.

تُتخطى على SQLite (كاتب واحد فقط، لا يمثل الإنتاج). للتشغيل:
    DATABASE_URL=postgres://USER:PASS@localhost:5432/livestock manage.py test transactions.test_concurrency
"""

import threading
from decimal import Decimal
from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TransactionTestCase

from accounts.models import FarmMembership, Profile, UserRole
from core.models import Farm
from transactions import services
from transactions.models import (
    LivestockClass,
    LivestockKind,
    Payment,
    PaymentMode,
    Transaction,
    TransactionStatus,
    TransactionType,
)

THREADS = 8
KIND, CLS = LivestockKind.HARRI, LivestockClass.JADH
CREDIT = dict(payment_mode=PaymentMode.CREDIT, customer_name="محمد", customer_phone="0551234567")


def run_concurrently(fn, args_list):
    """
    يشغّل fn(*args) في خيوط متعددة تبدأ معًا (Barrier).
    يرجع قائمة (ok, نتيجة أو استثناء) بنفس ترتيب args_list.
    كل خيط يغلق اتصاله في النهاية حتى لا تبقى اتصالات مفتوحة.
    """
    from django.db import connections

    barrier = threading.Barrier(len(args_list))
    results = [None] * len(args_list)

    def worker(i, args):
        try:
            # مهلة على مستوى القاعدة: أي استعلام أو انتظار قفل عالق يُلغى بدل أن يبقى الخيط حيًا
            with connections["default"].cursor() as cur:
                cur.execute("SET statement_timeout = '60s'")
                cur.execute("SET lock_timeout = '60s'")
            barrier.wait(timeout=30)
            results[i] = (True, fn(*args))
        except Exception as exc:  # noqa: BLE001 — نجمع كل الأخطاء للتحقق منها
            results[i] = (False, exc)
        finally:
            connections.close_all()

    # daemon: لو علق خيط رغم المهلة فلا يُبقي عملية الاختبار حية
    threads = [threading.Thread(target=worker, args=(i, a), daemon=True) for i, a in enumerate(args_list)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert not any(t.is_alive() for t in threads), "خيط لم ينتهِ: احتمال قفل متبادل"
    return results


def service_codes(results):
    """رموز ServiceError للطلبات الفاشلة؛ أي استثناء آخر يُعد خطأ خادم."""
    codes = []
    for ok, val in results:
        if ok:
            continue
        if isinstance(val, services.ServiceError):
            codes.append(val.code)
        else:
            raise AssertionError(f"خطأ غير متوقع (كان سيظهر 500): {val!r}") from val
    return codes


@skipUnless(connection.vendor == "postgresql", "اختبارات التزامن تحتاج PostgreSQL")
class PostgresConcurrencyTests(TransactionTestCase):
    def setUp(self):
        User = get_user_model()
        self.farm = Farm.objects.create(name="مزرعة التزامن")
        self.user = User.objects.create_user(username="conc_user", password="pass12345")
        Profile.objects.create(user=self.user, farm=self.farm, role=UserRole.OWNER)
        FarmMembership.objects.create(user=self.user, farm=self.farm, role=UserRole.OWNER)

    # ---------- أدوات ----------
    def buy(self, qty):
        tx, _ = services.create_purchase(
            farm=self.farm, user=self.user, kind=KIND, cls=CLS, quantity=qty, unit_price="800"
        )
        return tx

    def sell(self, qty, **kw):
        return services.create_sale(
            farm=self.farm, user=self.user, kind=KIND, cls=CLS, quantity=qty, unit_price="1000", **kw
        )

    def stock(self):
        return services.available_qty(self.farm, KIND, CLS)

    # ---------- البيع ----------
    def test_concurrent_sales_never_oversell(self):
        self.buy(10)
        results = run_concurrently(lambda: self.sell(3), [()] * THREADS)
        codes = service_codes(results)
        succeeded = sum(1 for ok, _ in results if ok)

        self.assertEqual(succeeded, 3)  # 3 × 3 = 9 ≤ 10، والرابع كان سيجعل الرصيد سالبًا
        self.assertTrue(all(c == "insufficient stock" for c in codes), codes)
        self.assertEqual(self.stock(), 1)

    def test_concurrent_sale_same_idempotency_key_creates_one(self):
        self.buy(10)
        results = run_concurrently(lambda: self.sell(2, idempotency_key="sale-key-1"), [()] * THREADS)
        self.assertEqual(service_codes(results), [])
        ids = {val[0].id for ok, val in results if ok}
        self.assertEqual(len(ids), 1)
        self.assertEqual(Transaction.objects.filter(farm=self.farm, tx_type=TransactionType.SALE).count(), 1)
        self.assertEqual(self.stock(), 8)

    def test_concurrent_sales_and_purchases_keep_exact_stock(self):
        # رصيد 8 يكفي كل عمليات البيع بأي ترتيب: يجب أن تنجح كل العمليات الثماني
        self.buy(8)
        jobs = [("buy",)] * 4 + [("sell",)] * 4

        def job(kind):
            return self.buy(2) if kind == "buy" else self.sell(2)

        results = run_concurrently(job, jobs)
        self.assertEqual(service_codes(results), [])
        self.assertTrue(all(ok for ok, _ in results))
        self.assertEqual(self.stock(), 8 + 4 * 2 - 4 * 2)

    # ---------- السداد ----------
    def test_concurrent_payments_never_exceed_due(self):
        self.buy(10)
        tx, _ = self.sell(2, paid_amount="0", **CREDIT)  # 2000 آجل
        results = run_concurrently(
            lambda: services.add_payment(farm=self.farm, user=self.user, tx_id=tx.id, amount="500"),
            [()] * THREADS,
        )
        codes = service_codes(results)
        self.assertEqual(sum(1 for ok, _ in results if ok), 4)
        self.assertTrue(all(c in ("payment_exceeds_due", "nothing_due") for c in codes), codes)

        tx.refresh_from_db()
        self.assertEqual(tx.amount_paid, Decimal("2000.00"))
        self.assertEqual(tx.amount_due, Decimal("0.00"))
        self.assertEqual(Payment.objects.filter(transaction=tx).count(), 4)

    def test_concurrent_payment_same_key_creates_one(self):
        self.buy(10)
        tx, _ = self.sell(2, paid_amount="0", **CREDIT)
        results = run_concurrently(
            lambda: services.add_payment(
                farm=self.farm, user=self.user, tx_id=tx.id, amount="300", idempotency_key="pay-key-1"
            ),
            [()] * THREADS,
        )
        self.assertEqual(service_codes(results), [])
        self.assertEqual(len({val[0].id for ok, val in results if ok}), 1)
        tx.refresh_from_db()
        self.assertEqual(tx.amount_paid, Decimal("300.00"))

    # ---------- المرتجع والإلغاء ----------
    def test_return_racing_payments_stays_consistent(self):
        self.buy(10)
        tx, _ = self.sell(2, paid_amount="0", **CREDIT)
        # سداد مؤكد يسبق المرتجع: يجب أن يبقى بعده ويظهر في مبلغ الاسترداد
        first, _ = services.add_payment(farm=self.farm, user=self.user, tx_id=tx.id, amount="200")
        jobs = [("return",)] + [("pay",)] * (THREADS - 1)

        def job(kind):
            if kind == "return":
                return services.create_return(farm=self.farm, user=self.user, tx_id=tx.id)
            return services.add_payment(farm=self.farm, user=self.user, tx_id=tx.id, amount="200")

        results = run_concurrently(job, jobs)
        codes = service_codes(results)
        self.assertTrue(results[0][0], results[0][1])  # المرتجع ينجح دائمًا
        self.assertTrue(all(c == "returned" for c in codes), codes)  # 200 × 8 = 1600 < 2000

        accepted = [first] + [val[0] for (ok, val), j in zip(results, jobs) if ok and j[0] == "pay"]
        expected_paid = sum(p.amount for p in accepted)
        # كل سداد قبلته الخدمة ما زال محفوظًا، ولا سداد غيره
        self.assertEqual(
            set(Payment.objects.filter(transaction=tx).values_list("id", flat=True)),
            {p.id for p in accepted},
        )
        tx.refresh_from_db()
        ret = services.posted_return_of(tx)
        self.assertEqual(tx.amount_due, Decimal("0.00"))
        self.assertEqual(tx.amount_paid, expected_paid)
        self.assertEqual(services.refund_due_for_return(ret), expected_paid)
        self.assertEqual(self.stock(), 10)

    def test_concurrent_returns_create_one(self):
        self.buy(10)
        tx, _ = self.sell(2)
        results = run_concurrently(
            lambda: services.create_return(farm=self.farm, user=self.user, tx_id=tx.id), [()] * THREADS
        )
        codes = service_codes(results)
        self.assertEqual(sum(1 for ok, _ in results if ok), 1)
        self.assertTrue(all(c == "already_returned" for c in codes), codes)
        self.assertEqual(tx.return_txs.filter(status=TransactionStatus.POSTED).count(), 1)
        self.assertEqual(self.stock(), 10)

    def test_cancel_purchase_racing_sales_never_goes_negative(self):
        purchase = self.buy(6)
        jobs = [("cancel",)] + [("sell",)] * (THREADS - 1)

        def job(kind):
            if kind == "cancel":
                return services.cancel_transaction(farm=self.farm, tx_id=purchase.id)
            return self.sell(1)

        results = run_concurrently(job, jobs)
        codes = service_codes(results)
        self.assertTrue(all(c == "insufficient stock" for c in codes), codes)
        sold = sum(1 for (ok, _), j in zip(results, jobs) if ok and j[0] == "sell")
        cancelled = results[0][0]
        if cancelled:
            # الإلغاء سبق كل البيع: الرصيد صفر وكل البيع رُفض
            self.assertEqual(sold, 0)
            self.assertEqual(self.stock(), 0)
        else:
            # بيع سبق الإلغاء فرُفض الإلغاء: 6 رؤوس بيعت من 7 طلبات
            self.assertEqual(sold, 6)
            self.assertEqual(self.stock(), 0)

    # ---------- لقطة التقارير ----------
    def test_report_snapshot_uses_repeatable_read(self):
        from reports.views import report_snapshot

        with report_snapshot():
            with connection.cursor() as cur:
                cur.execute("SHOW transaction_isolation")
                self.assertEqual(cur.fetchone()[0], "repeatable read")
                cur.execute("SHOW transaction_read_only")
                self.assertEqual(cur.fetchone()[0], "on")

    def test_report_views_work_under_real_snapshot(self):
        from django.contrib.auth.models import Permission
        from rest_framework.authtoken.models import Token

        self.user.user_permissions.add(*Permission.objects.filter(codename="view_transaction"))
        self.buy(5)
        tx, _ = self.sell(2)
        self.client.force_login(self.user)
        for url in ("/reports/summary/", "/reports/summary/pdf/", "/reports/analytics/",
                    f"/reports/tx/{tx.id}/", f"/reports/tx/{tx.id}/pdf/"):
            self.assertEqual(self.client.get(url).status_code, 200, url)
        token, _ = Token.objects.get_or_create(user=self.user)
        r = self.client.get("/api/reports/summary/", HTTP_AUTHORIZATION=f"Token {token.key}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["totals"]["sales_total"], "2000.00")
