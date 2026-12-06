"""
خدمة موحدة لعمليات الشراء والبيع.

تستدعيها واجهة الويب (/transactions/api/...) وواجهة التوكن للجوال (/api/...)
حتى لا تتكرر قواعد العمل في مكانين.

القواعد المطبقة هنا:
- عدد الرؤوس عدد صحيح موجب فقط.
- السعر رقم موجب بحد أقصى منزلتين عشريتين.
- قفل سجل المنشأة أثناء الشراء والبيع (select_for_update) حتى لا يتجاوز
  بيعان متزامنان الرصيد على PostgreSQL. على SQLite لا يضمن هذا القفل شيئًا،
  لذلك اختبار التزامن الحقيقي يجب أن يتم على PostgreSQL.
- مفتاح منع التكرار يرجع العملية نفسها إذا تطابقت البيانات، ويرفض الطلب
  إذا استُخدم المفتاح ببيانات مختلفة.
- لا يُستبدل رقم جوال عميل موجود، ولا يُدمج عميلان تلقائيًا.
"""

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction as db_transaction
from django.db.models import Sum
from django.utils import timezone

from core.models import Farm

from .models import (
    Counterparty,
    CounterpartyType,
    LineType,
    LivestockClass,
    LivestockKind,
    Payment,
    PaymentMethod,
    PaymentMode,
    Transaction,
    TransactionLine,
    TransactionStatus,
    TransactionType,
)

DEFAULT_TERMS_DAYS = 30
MONEY = Decimal("0.01")
TLYAN_KINDS = {LivestockKind.HARRI, LivestockKind.SAWAKNI, LivestockKind.NAIMI}


@dataclass
class ServiceError(Exception):
    """خطأ في قواعد العمل. code ثابت للبرمجة، message عربي للمستخدم."""

    code: str
    message: str
    status: int = 400
    extra: dict = field(default_factory=dict)

    def __str__(self) -> str:
        return self.message


# =========================
# التحقق من المدخلات
# =========================
def parse_head_count(value) -> int:
    """عدد الرؤوس: عدد صحيح أكبر من صفر. يقبل "5" و 5 و "5.00"، ويرفض 5.5."""
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError):
        raise ServiceError("invalid_quantity", "الكمية يجب أن تكون رقمًا صحيحًا.") from None

    if not d.is_finite():
        raise ServiceError("invalid_quantity", "الكمية يجب أن تكون رقمًا صحيحًا.")
    if d != d.to_integral_value():
        raise ServiceError("invalid_quantity", "عدد الرؤوس يجب أن يكون عددًا صحيحًا بدون كسور.")
    if d <= 0:
        raise ServiceError("invalid_quantity", "الكمية يجب أن تكون أكبر من صفر.")
    return int(d)


def parse_price(value, *, label: str = "سعر الوحدة") -> Decimal:
    """سعر موجب بحد أقصى منزلتين عشريتين."""
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError):
        raise ServiceError("invalid_price", f"{label} يجب أن يكون رقمًا صحيحًا.") from None

    if not d.is_finite():
        raise ServiceError("invalid_price", f"{label} يجب أن يكون رقمًا صحيحًا.")
    if d <= 0:
        raise ServiceError("invalid_price", f"{label} يجب أن يكون أكبر من صفر.")
    if d != d.quantize(MONEY):
        raise ServiceError("invalid_price", f"{label} يقبل منزلتين عشريتين فقط.")
    return d.quantize(MONEY)


def parse_paid_amount(value) -> Decimal:
    """المبلغ المدفوع عند البيع بالآجل: صفر أو أكثر، منزلتان عشريتان."""
    if value in (None, ""):
        return Decimal("0.00")
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError):
        raise ServiceError("invalid_paid_amount", "المبلغ المدفوع يجب أن يكون رقمًا صحيحًا.") from None

    if not d.is_finite():
        raise ServiceError("invalid_paid_amount", "المبلغ المدفوع يجب أن يكون رقمًا صحيحًا.")
    if d < 0:
        raise ServiceError("invalid_paid_amount", "المبلغ المدفوع لا يمكن أن يكون سالبًا.")
    if d != d.quantize(MONEY):
        raise ServiceError("invalid_paid_amount", "المبلغ المدفوع يقبل منزلتين عشريتين فقط.")
    return d.quantize(MONEY)


def is_tlyan(kind: str) -> bool:
    return kind in TLYAN_KINDS


def validate_kind_class(kind, cls) -> tuple[str, str]:
    kind = str(kind or "").strip()
    cls = str(cls or "").strip()

    if kind not in LivestockKind.values:
        raise ServiceError("kind is required", "اختر نوع المواشي.")
    if is_tlyan(kind):
        if cls not in {LivestockClass.JADH, LivestockClass.THANI}:
            raise ServiceError(
                "livestock_class is required for this kind",
                "اختر الصنف (جذع/ثني) للطليان.",
            )
        return kind, cls
    return kind, LivestockClass.NONE


_SA_MOBILE = re.compile(r"^5\d{8}$")


def normalize_sa_phone(raw) -> str:
    """
    يوحّد رقم الجوال السعودي إلى الصيغة المحلية 05XXXXXXXX.
    يقبل: 05XXXXXXXX ، 5XXXXXXXX ، 9665XXXXXXXX ، +9665XXXXXXXX ، 009665XXXXXXXX
    ويرجع "" إذا كان فارغًا، ويرفع خطأ إذا كان غير صالح.
    """
    s = str(raw or "").strip()
    if not s:
        return ""

    digits = "".join(ch for ch in s if ch.isdigit())
    if digits.startswith("00966"):
        digits = digits[5:]
    elif digits.startswith("966"):
        digits = digits[3:]
    elif digits.startswith("0"):
        digits = digits[1:]

    if not _SA_MOBILE.match(digits):
        raise ServiceError(
            "invalid_phone",
            "رقم الجوال غير صحيح. اكتبه بصيغة 05XXXXXXXX.",
        )
    return "0" + digits


# =========================
# المخزون
# =========================
def stock_map(farm) -> dict[tuple[str, str], Decimal]:
    """
    الرصيد لكل (نوع، صنف) = المشتريات − المبيعات، مع عكس الإشارة للمرتجعات.
    يعتمد على العمليات المرحّلة فقط.
    """
    rows = (
        TransactionLine.objects.filter(
            transaction__farm=farm,
            transaction__status=TransactionStatus.POSTED,
        )
        .values("livestock_kind", "livestock_class", "transaction__tx_type", "transaction__is_return")
        .annotate(qty=Sum("quantity"))
    )

    out: dict[tuple[str, str], Decimal] = {}
    for r in rows:
        tx_type = r["transaction__tx_type"]
        if tx_type == TransactionType.PURCHASE:
            sign = Decimal("1")
        elif tx_type == TransactionType.SALE:
            sign = Decimal("-1")
        else:
            continue
        if r["transaction__is_return"]:
            sign = -sign

        key = (r["livestock_kind"], r["livestock_class"] or LivestockClass.NONE)
        out[key] = out.get(key, Decimal("0")) + sign * (r["qty"] or Decimal("0"))
    return out


def available_qty(farm, kind: str, cls: str) -> Decimal:
    return stock_map(farm).get((kind, cls), Decimal("0"))


def _lock_farm(farm) -> Farm:
    """
    يقفل سجل المنشأة حتى نهاية المعاملة الذرية.
    كل عمليات الشراء والبيع للمنشأة نفسها تنتظر بعضها، فلا يُقرأ رصيد قديم.
    """
    return Farm.objects.select_for_update().get(pk=farm.pk)


# =========================
# منع التكرار
# =========================
def _same_request(tx: Transaction, *, tx_type, kind, cls, quantity, unit_price) -> bool:
    if tx.tx_type != tx_type or tx.is_return:
        return False
    lines = list(tx.lines.all()[:2])
    if len(lines) != 1:
        return False
    ln = lines[0]
    return (
        ln.livestock_kind == kind
        and ln.livestock_class == cls
        and ln.quantity == Decimal(quantity)
        and ln.unit_price == unit_price
    )


def _check_idempotency(farm, key, **request_fields) -> Transaction | None:
    """يرجع العملية السابقة إن تطابقت، أو None إن لم يُستخدم المفتاح، ويرفض التعارض."""
    if not key:
        return None
    if len(key) > 64:
        raise ServiceError("invalid_idempotency_key", "مفتاح منع التكرار أطول من المسموح.")

    existing = Transaction.objects.filter(farm=farm, idempotency_key=key).first()
    if not existing:
        return None
    if not _same_request(existing, **request_fields):
        raise ServiceError(
            "idempotency_conflict",
            "تم استخدام مفتاح منع التكرار لعملية أخرى ببيانات مختلفة.",
            status=409,
        )
    return existing


# =========================
# العملاء
# =========================
def resolve_buyer(farm, name: str, phone: str) -> Counterparty | None:
    """
    يحدد العميل دون استبدال رقم جوال عميل سابق ودون دمج عميلين تلقائيًا.

    - عند وجود رقم جوال: يُستخدم العميل المسجل بنفس الرقم إن وُجد.
    - إذا لم يوجد: يُنشأ عميل جديد. وإذا وُجد عميل بنفس الاسم:
        * رقمه فارغ ← يُضاف له الرقم (إكمال وليس استبدالًا).
        * رقمه مختلف ← تُرفض العملية ويُطلب تمييز الاسم.
    - بدون رقم جوال: يُستخدم العميل بنفس الاسم أو يُنشأ.
    """
    name = (name or "").strip()
    if not name and not phone:
        return None

    if phone:
        cp = (
            Counterparty.objects.filter(farm=farm, party_type=CounterpartyType.BUYER, phone=phone)
            .order_by("id")
            .first()
        )
        if cp:
            return cp

        same_name = Counterparty.objects.filter(
            farm=farm, party_type=CounterpartyType.BUYER, name=name or "عميل"
        ).first()
        if same_name:
            if not same_name.phone:
                same_name.phone = phone
                same_name.save(update_fields=["phone"])
                return same_name
            raise ServiceError(
                "customer_name_conflict",
                "يوجد عميل بنفس الاسم ورقم جوال مختلف. أضف ما يميز الاسم (مثل اسم العائلة).",
            )

        return Counterparty.objects.create(
            farm=farm, name=name or "عميل", party_type=CounterpartyType.BUYER, phone=phone
        )

    cp, _ = Counterparty.objects.get_or_create(
        farm=farm, name=name, party_type=CounterpartyType.BUYER, defaults={"phone": ""}
    )
    return cp


# =========================
# الشراء والبيع
# =========================
def _make_reference(prefix: str, dt: date, tx_id: int) -> str:
    return f"{prefix}-{dt:%Y%m%d}-{tx_id:06d}"


def _kind_label(kind: str) -> str:
    return str(dict(LivestockKind.choices).get(kind, kind))


def create_purchase(*, farm, user, kind, cls, quantity, unit_price, idempotency_key=None):
    """
    يسجل عملية شراء مدفوعة نقدًا.
    يرجع (العملية، created) حيث created=False إذا أُعيدت عملية سابقة بنفس المفتاح.
    """
    kind, cls = validate_kind_class(kind, cls)
    qty = parse_head_count(quantity)
    unit = parse_price(unit_price)
    key = (str(idempotency_key or "").strip() or None)

    with db_transaction.atomic():
        _lock_farm(farm)

        existing = _check_idempotency(
            farm, key, tx_type=TransactionType.PURCHASE, kind=kind, cls=cls, quantity=qty, unit_price=unit
        )
        if existing:
            return existing, False

        today = timezone.localdate()
        total = (Decimal(qty) * unit).quantize(MONEY)

        tx = Transaction.objects.create(
            farm=farm,
            created_by=user,
            tx_type=TransactionType.PURCHASE,
            status=TransactionStatus.POSTED,
            date=today,
            idempotency_key=key,
            payment_mode=PaymentMode.PAID,
            amount_paid=total,
            amount_due=Decimal("0.00"),
            total_amount=total,
        )
        tx.reference = _make_reference("PO", today, tx.id)
        tx.save(update_fields=["reference"])

        TransactionLine.objects.create(
            transaction=tx,
            line_type=LineType.ANIMAL,
            livestock_kind=kind,
            livestock_class=cls,
            quantity=Decimal(qty),
            unit_price=unit,
            description=f"شراء - {_kind_label(kind)}",
        )
        Payment.objects.create(
            farm=farm,
            transaction=tx,
            date=today,
            amount=total,
            method=PaymentMethod.CASH,
            notes="دفعة شراء (تلقائي)",
            created_by=user,
        )

    tx.refresh_from_db()
    return tx, True


def create_sale(
    *,
    farm,
    user,
    kind,
    cls,
    quantity,
    unit_price,
    payment_mode=PaymentMode.PAID,
    paid_amount=None,
    method=PaymentMethod.CASH,
    customer_name="",
    customer_phone="",
    due_date: date | None = None,
    idempotency_key=None,
):
    """
    يسجل عملية بيع نقدية أو آجلة.
    يرجع (العملية، created) حيث created=False إذا أُعيدت عملية سابقة بنفس المفتاح.
    """
    kind, cls = validate_kind_class(kind, cls)
    qty = parse_head_count(quantity)
    unit = parse_price(unit_price)
    key = (str(idempotency_key or "").strip() or None)

    payment_mode = str(payment_mode or PaymentMode.PAID).strip()
    if payment_mode not in PaymentMode.values:
        raise ServiceError("invalid_payment_mode", "طريقة الدفع غير صحيحة.")
    if method not in PaymentMethod.values:
        method = PaymentMethod.CASH

    customer_name = str(customer_name or "").strip()
    phone = normalize_sa_phone(customer_phone)
    total = (Decimal(qty) * unit).quantize(MONEY)

    if payment_mode == PaymentMode.PAID:
        amount_paid = total
    else:
        amount_paid = parse_paid_amount(paid_amount)
        if amount_paid > total:
            raise ServiceError(
                "paid_exceeds_total",
                "المبلغ المدفوع أكبر من إجمالي البيع.",
                extra={"total": str(total)},
            )
    amount_due = (total - amount_paid).quantize(MONEY)

    if amount_due > 0:
        if not phone:
            raise ServiceError("customer_phone_required", "رقم الجوال مطلوب عند البيع بالآجل.")
        if not customer_name:
            raise ServiceError("customer_name_required", "اسم العميل مطلوب عند البيع بالآجل.")

    with db_transaction.atomic():
        _lock_farm(farm)

        existing = _check_idempotency(
            farm, key, tx_type=TransactionType.SALE, kind=kind, cls=cls, quantity=qty, unit_price=unit
        )
        if existing:
            return existing, False

        available = available_qty(farm, kind, cls)
        if Decimal(qty) > available:
            raise ServiceError(
                "insufficient stock",
                f"لا يمكن البيع فوق الرصيد. الرصيد الحالي: {int(available)} رأس.",
                extra={"available": str(available.quantize(MONEY))},
            )

        cp = resolve_buyer(farm, customer_name, phone)

        today = timezone.localdate()
        if amount_due > 0:
            due_date = due_date or (today + timedelta(days=DEFAULT_TERMS_DAYS))
            mode = PaymentMode.CREDIT
            _check_credit_limit(farm, cp, amount_due)
        else:
            due_date = None
            mode = PaymentMode.PAID

        tx = Transaction.objects.create(
            farm=farm,
            created_by=user,
            tx_type=TransactionType.SALE,
            status=TransactionStatus.POSTED,
            date=today,
            idempotency_key=key,
            counterparty=cp,
            payment_mode=mode,
            amount_paid=amount_paid,
            amount_due=amount_due,
            due_date=due_date,
            customer_name=customer_name,
            customer_phone=phone,
            total_amount=total,
        )
        tx.reference = _make_reference("SO", today, tx.id)
        tx.save(update_fields=["reference"])

        TransactionLine.objects.create(
            transaction=tx,
            line_type=LineType.ANIMAL,
            livestock_kind=kind,
            livestock_class=cls,
            quantity=Decimal(qty),
            unit_price=unit,
            description=f"بيع - {_kind_label(kind)}",
        )
        if amount_paid > 0:
            Payment.objects.create(
                farm=farm,
                transaction=tx,
                counterparty=cp,
                date=today,
                amount=amount_paid,
                method=method,
                notes="دفعة بيع (تلقائي)",
                created_by=user,
            )

    tx.refresh_from_db()
    return tx, True


def _check_credit_limit(farm, cp, new_due: Decimal) -> None:
    limit = getattr(cp, "credit_limit", None) if cp else None
    if limit is None:
        return
    outstanding = (
        Transaction.objects.filter(
            farm=farm,
            tx_type=TransactionType.SALE,
            status=TransactionStatus.POSTED,
            is_return=False,
            counterparty=cp,
            amount_due__gt=0,
        ).aggregate(s=Sum("amount_due"))["s"]
        or Decimal("0.00")
    )
    projected = Decimal(outstanding) + new_due
    if projected > Decimal(limit):
        raise ServiceError(
            "credit_limit_exceeded",
            "تجاوز حد الائتمان لهذا العميل. لا يمكن إنشاء بيع آجل بهذا المبلغ.",
            extra={
                "outstanding": str(outstanding),
                "credit_limit": str(limit),
                "projected": str(projected),
            },
        )
