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

import functools
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, OperationalError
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
AUTO_SALE_PAYMENT_NOTE = "دفعة بيع (تلقائي)"
UNNAMED_BUYER = "عميل"
TLYAN_KINDS = {LivestockKind.HARRI, LivestockKind.SAWAKNI, LivestockKind.NAIMI}

# حدود أعمدة قاعدة البيانات: المبالغ max_digits=12 (10 خانات قبل الفاصلة)،
# والكمية max_digits=10 (8 خانات قبل الفاصلة).
MAX_MONEY = Decimal("9999999999.99")
MAX_HEAD_COUNT = 99_999_999


def _to_decimal(value) -> Decimal | None:
    """يحوّل القيمة إلى Decimal منتهٍ، أو None إن لم تكن رقمًا صالحًا."""
    if isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError):
        return None
    return d if d.is_finite() else None


def _quantize_money(d: Decimal) -> Decimal | None:
    """تقريب إلى منزلتين، أو None إذا كان الرقم أكبر من أن يُقرَّب."""
    try:
        return d.quantize(MONEY)
    except InvalidOperation:
        return None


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
    d = _to_decimal(value)
    if d is None:
        raise ServiceError("invalid_quantity", "الكمية يجب أن تكون رقمًا صحيحًا.")
    if d <= 0:
        raise ServiceError("invalid_quantity", "الكمية يجب أن تكون أكبر من صفر.")
    if d > MAX_HEAD_COUNT:
        raise ServiceError("invalid_quantity", f"الكمية أكبر من الحد المسموح ({MAX_HEAD_COUNT:,} رأس).")
    if d != d.to_integral_value():
        raise ServiceError("invalid_quantity", "عدد الرؤوس يجب أن يكون عددًا صحيحًا بدون كسور.")
    return int(d)


def _parse_money(value, *, code: str, label: str, allow_zero: bool) -> Decimal:
    d = _to_decimal(value)
    if d is None:
        raise ServiceError(code, f"{label} يجب أن يكون رقمًا صحيحًا.")
    if d < 0 or (d == 0 and not allow_zero):
        raise ServiceError(code, f"{label} يجب أن يكون أكبر من صفر." if not allow_zero else f"{label} لا يمكن أن يكون سالبًا.")
    if d > MAX_MONEY:
        raise ServiceError(code, f"{label} أكبر من الحد المسموح.")
    q = _quantize_money(d)
    if q is None or d != q:
        raise ServiceError(code, f"{label} يقبل منزلتين عشريتين فقط.")
    return q


def parse_price(value, *, label: str = "سعر الوحدة") -> Decimal:
    """سعر موجب بحد أقصى منزلتين عشريتين."""
    return _parse_money(value, code="invalid_price", label=label, allow_zero=False)


def parse_paid_amount(value) -> Decimal:
    """المبلغ المدفوع عند البيع بالآجل: صفر أو أكثر، منزلتان عشريتان."""
    if value in (None, ""):
        return Decimal("0.00")
    return _parse_money(value, code="invalid_paid_amount", label="المبلغ المدفوع", allow_zero=True)


def line_total(qty: int, unit: Decimal) -> Decimal:
    """إجمالي السطر مع رفض ما يتجاوز سعة عمود المبلغ."""
    total = Decimal(qty) * unit
    if total > MAX_MONEY:
        raise ServiceError("total_too_large", "إجمالي العملية أكبر من الحد المسموح.")
    return total.quantize(MONEY)


def parse_due_date(value) -> date | None:
    """تاريخ الاستحقاق بصيغة YYYY-MM-DD، أو None إن كان فارغًا."""
    if isinstance(value, date):
        return value
    text = str(value if value is not None else "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ServiceError("invalid_due_date", "تاريخ الاستحقاق غير صحيح. استخدم الصيغة YYYY-MM-DD.") from None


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
    كل عملية تغيّر المخزون (شراء، بيع، إلغاء، مرتجع) تستدعيه أولًا،
    فتنتظر عمليات المنشأة نفسها بعضها ولا يُقرأ رصيد قديم.

    على SQLite لا يقفل select_for_update الصف، لكن SQLite يسمح بكاتب واحد فقط؛
    إذا انتهت مهلة الانتظار يحوّل stock_writer الخطأ إلى رسالة "حاول مرة أخرى".
    """
    return Farm.objects.select_for_update().get(pk=farm.pk)


def _is_lock_error(exc: OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "deadlock" in msg or "could not serialize" in msg


def stock_writer(func):
    """
    يغلّف عمليات تغيير المخزون: إذا فشل القفل بسبب تزاحم الطلبات
    يرجع خطأ 503 واضحًا بدل خطأ خادم، ولا يُحفظ شيء (المعاملة الذرية تُلغى كاملة).
    """

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except OperationalError as exc:
            if _is_lock_error(exc):
                raise ServiceError(
                    "busy",
                    "النظام مشغول بعملية أخرى على نفس المنشأة. حاول مرة أخرى بعد لحظات.",
                    status=503,
                ) from exc
            raise

    return wrapper


# =========================
# منع التكرار
# =========================
_UNSET = object()


def _same_request(
    tx: Transaction,
    *,
    tx_type,
    kind,
    cls,
    quantity,
    unit_price,
    payment_mode=_UNSET,
    amount_paid=_UNSET,
    customer_name=_UNSET,
    customer_phone=_UNSET,
    due_date=_UNSET,
    method=_UNSET,
) -> bool:
    """
    يطابق الطلب المعاد مع العملية المسجلة في كل ما يؤثر على المخزون والمال والعميل.
    الحقول غير الممررة (_UNSET) لا تُقارن.
    """
    if tx.tx_type != tx_type or tx.is_return:
        return False
    lines = list(tx.lines.all()[:2])
    if len(lines) != 1:
        return False
    ln = lines[0]
    if not (
        ln.livestock_kind == kind
        and ln.livestock_class == cls
        and ln.quantity == Decimal(quantity)
        and ln.unit_price == unit_price
    ):
        return False

    if tx_type != TransactionType.SALE:
        return True

    # نقارن بحالة العملية لحظة إنشائها، لا بعد سدادات لاحقة:
    # المدفوع الأولي = الدفعة التلقائية التي أُنشئت مع البيع فقط.
    auto_payments = list(tx.payments.filter(is_auto=True).order_by("id"))
    initial_paid = sum((p.amount for p in auto_payments), Decimal("0.00"))
    initial_mode = PaymentMode.CREDIT if tx.total_amount - initial_paid > 0 else PaymentMode.PAID

    checks = [
        (payment_mode, initial_mode),
        (amount_paid, initial_paid),
        (customer_name, tx.customer_name or ""),
        (customer_phone, tx.customer_phone or ""),
    ]
    # تاريخ الاستحقاق يُقارن فقط إذا أرسله الطلب صراحة وما زال مسجلًا على العملية
    if due_date not in (_UNSET, None) and initial_mode == PaymentMode.CREDIT and tx.due_date:
        checks.append((due_date, tx.due_date))
    if method is not _UNSET and auto_payments:
        checks.append((method, auto_payments[0].method))

    return all(requested is _UNSET or requested == stored for requested, stored in checks)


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
    if existing.status != TransactionStatus.POSTED:
        raise ServiceError(
            "idempotency_canceled",
            "العملية المسجلة بهذا المفتاح ملغاة. أنشئ عملية جديدة بمفتاح جديد.",
            status=409,
            extra={"tx_id": existing.id},
        )
    return existing


# =========================
# العملاء
# =========================
def _same_sa_phone(stored, normalized: str) -> bool:
    try:
        return normalize_sa_phone(stored) == normalized
    except ServiceError:
        return False


def _find_buyer_by_phone(farm, phone: str) -> Counterparty | None:
    """
    يبحث عن العميل بالرقم الموحّد، حتى لو كان الرقم مخزنًا بصيغة أخرى
    (مثل +966... أو بمسافات) من قبل توحيد الأرقام. لا يعدّل الرقم المخزن.
    """
    exact = (
        Counterparty.objects.filter(farm=farm, party_type=CounterpartyType.BUYER, phone=phone)
        .order_by("id")
        .first()
    )
    if exact:
        return exact

    # نطابق بالرقم الموحّد في بايثون (الصيغ القديمة قد تحوي مسافات أو شرطات)
    rows = (
        Counterparty.objects.filter(farm=farm, party_type=CounterpartyType.BUYER)
        .exclude(phone="")
        .order_by("id")
        .values_list("id", "phone")
    )
    for cp_id, stored in rows:
        if _same_sa_phone(stored, phone):
            return Counterparty.objects.get(pk=cp_id)
    return None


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
        cp = _find_buyer_by_phone(farm, phone)
        if cp:
            return cp

        # مشترٍ بلا اسم: نميّزه برقمه حتى لا يتعارض مع مشترين آخرين بلا اسم
        lookup_name = name or f"{UNNAMED_BUYER} {phone}"
        same_name = Counterparty.objects.filter(
            farm=farm, party_type=CounterpartyType.BUYER, name=lookup_name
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
            farm=farm, name=lookup_name, party_type=CounterpartyType.BUYER, phone=phone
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


@stock_writer
def create_purchase(*, farm, user, kind, cls, quantity, unit_price, idempotency_key=None):
    """
    يسجل عملية شراء مدفوعة نقدًا.
    يرجع (العملية، created) حيث created=False إذا أُعيدت عملية سابقة بنفس المفتاح.
    """
    kind, cls = validate_kind_class(kind, cls)
    qty = parse_head_count(quantity)
    unit = parse_price(unit_price)
    total = line_total(qty, unit)
    key = (str(idempotency_key or "").strip() or None)

    with db_transaction.atomic():
        _lock_farm(farm)

        existing = _check_idempotency(
            farm, key, tx_type=TransactionType.PURCHASE, kind=kind, cls=cls, quantity=qty, unit_price=unit
        )
        if existing:
            return existing, False

        today = timezone.localdate()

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
            is_auto=True,
            created_by=user,
        )

    tx.refresh_from_db()
    return tx, True


@stock_writer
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
    due_date = parse_due_date(due_date)
    total = line_total(qty, unit)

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

    effective_mode = PaymentMode.CREDIT if amount_due > 0 else PaymentMode.PAID

    with db_transaction.atomic():
        _lock_farm(farm)

        existing = _check_idempotency(
            farm,
            key,
            tx_type=TransactionType.SALE,
            kind=kind,
            cls=cls,
            quantity=qty,
            unit_price=unit,
            payment_mode=effective_mode,
            amount_paid=amount_paid,
            customer_name=customer_name,
            customer_phone=phone,
            due_date=due_date if effective_mode == PaymentMode.CREDIT else None,
            method=method,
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
                notes=AUTO_SALE_PAYMENT_NOTE,
                is_auto=True,
                created_by=user,
            )

    tx.refresh_from_db()
    return tx, True


# =========================
# سداد الآجل
# =========================
def _same_payment(pay: Payment, *, tx_id, amount, method) -> bool:
    return pay.transaction_id == tx_id and pay.amount == amount and pay.method == method


@stock_writer
def add_payment(*, farm, user, tx_id, amount, method=PaymentMethod.CASH, idempotency_key=None):
    """
    يسجل سدادًا على بيع آجل مرحّل.
    - يقفل سجل العملية حتى لا يتجاوز سدادان متزامنان المتبقي.
    - يرفض المبلغ الأكبر من المتبقي بدل قصّه بصمت.
    - مفتاح منع التكرار يرجع السداد نفسه عند إعادة الطلب ويرفض البيانات المختلفة.
    يرجع (السداد، created).
    """
    try:
        tx_id = int(tx_id)
    except (TypeError, ValueError):
        raise ServiceError("not_found", "المعاملة غير موجودة.", status=404) from None
    amt = _parse_money(amount, code="invalid_amount", label="المبلغ", allow_zero=False)
    if method not in PaymentMethod.values:
        method = PaymentMethod.CASH
    key = (str(idempotency_key or "").strip() or None)
    if key and len(key) > 64:
        raise ServiceError("invalid_idempotency_key", "مفتاح منع التكرار أطول من المسموح.")

    try:
        return _add_payment_locked(farm=farm, user=user, tx_id=tx_id, amt=amt, method=method, key=key)
    except IntegrityError:
        # سباق نادر على نفس المفتاح رغم القفل (مثلًا نسخة خادم قديمة): نعامله كتعارض لا كخطأ خادم
        if key:
            existing = Payment.objects.filter(farm=farm, idempotency_key=key).first()
            if existing and _same_payment(existing, tx_id=tx_id, amount=amt, method=method):
                return existing, False
            raise ServiceError(
                "idempotency_conflict",
                "تم استخدام مفتاح منع التكرار لسداد آخر ببيانات مختلفة.",
                status=409,
            ) from None
        raise


def _add_payment_locked(*, farm, user, tx_id, amt, method, key):
    with db_transaction.atomic():
        # قفل المنشأة يسلسل فحص المفتاح على مستوى المنشأة كلها (المفتاح فريد لكل منشأة)
        _lock_farm(farm)
        tx = _get_locked_tx(farm, tx_id)

        if key:
            existing = Payment.objects.filter(farm=farm, idempotency_key=key).first()
            if existing:
                if not _same_payment(existing, tx_id=tx_id, amount=amt, method=method):
                    raise ServiceError(
                        "idempotency_conflict",
                        "تم استخدام مفتاح منع التكرار لسداد آخر ببيانات مختلفة.",
                        status=409,
                    )
                return existing, False

        if tx.status != TransactionStatus.POSTED or tx.tx_type != TransactionType.SALE or tx.is_return:
            raise ServiceError("not_payable", "لا يمكن السداد إلا لعملية بيع مرحّلة.")
        if tx.has_posted_return():
            raise ServiceError("returned", "تم عمل مرتجع لهذه العملية، فلا يوجد عليها مبلغ آجل.")
        if tx.amount_due <= 0:
            raise ServiceError("nothing_due", "لا يوجد مبلغ آجل على هذه العملية.")
        if amt > tx.amount_due:
            raise ServiceError(
                "payment_exceeds_due",
                f"المبلغ أكبر من المتبقي على العملية ({tx.amount_due} ر.س).",
                extra={"due": str(tx.amount_due)},
            )

        pay = Payment.objects.create(
            farm=farm,
            transaction=tx,
            counterparty=tx.counterparty,
            date=timezone.localdate(),
            amount=amt,
            method=method,
            idempotency_key=key,
            created_by=user,
        )
    return pay, True


def _has_payments(tx: Transaction) -> bool:
    """أي مبلغ مسجّل على العملية، سواء دُفع لحظة البيع أو حُصّل لاحقًا."""
    return tx.payments.exists()


# =========================
# الإلغاء والمرتجع
# =========================
def _stock_effect(tx: Transaction) -> dict[tuple[str, str], Decimal]:
    """أثر العملية على الرصيد لكل (نوع، صنف): موجب يزيد الرصيد، سالب ينقصه."""
    if tx.tx_type == TransactionType.PURCHASE:
        sign = Decimal("1")
    elif tx.tx_type == TransactionType.SALE:
        sign = Decimal("-1")
    else:
        return {}
    if tx.is_return:
        sign = -sign
    out: dict[tuple[str, str], Decimal] = {}
    for ln in tx.lines.all():
        if not ln.livestock_kind:
            continue
        key = (ln.livestock_kind, ln.livestock_class or LivestockClass.NONE)
        out[key] = out.get(key, Decimal("0")) + sign * (ln.quantity or Decimal("0"))
    return out


def _ensure_reversal_keeps_stock(farm, tx: Transaction) -> None:
    """
    إلغاء العملية أو إرجاعها يعكس أثرها على الرصيد.
    يرفض العكس إذا كان سيجعل رصيد أي صنف سالبًا (مثل إلغاء شراء بيعت منه رؤوس).
    """
    current = stock_map(farm)
    for key, effect in _stock_effect(tx).items():
        after = current.get(key, Decimal("0")) - effect
        if after < 0:
            available = current.get(key, Decimal("0"))
            raise ServiceError(
                "insufficient stock",
                f"لا يمكن تنفيذ العملية لأنها ستجعل رصيد {_kind_label(key[0])} سالبًا. "
                f"الرصيد الحالي: {int(available)} رأس.",
                extra={"available": str(available.quantize(MONEY))},
            )


def _get_locked_tx(farm, tx_id) -> Transaction:
    tx = Transaction.objects.select_for_update().filter(id=tx_id, farm=farm).first()
    if not tx:
        raise ServiceError("not_found", "المعاملة غير موجودة.", status=404)
    return tx


def _has_posted_return(tx: Transaction) -> bool:
    return tx.return_txs.filter(status=TransactionStatus.POSTED).exists()


def reversal_options(tx: Transaction) -> dict:
    """
    ما يمكن عرضه للمستخدم على العملية: إلغاء أو مرتجع.
    نفس قواعد cancel_transaction و create_return (عدا فحص الرصيد الذي يتم عند التنفيذ).
    """
    posted = tx.status == TransactionStatus.POSTED
    returned = (not tx.is_return) and _has_posted_return(tx)
    sale_with_payments = (
        tx.tx_type == TransactionType.SALE and not tx.is_return and _has_payments(tx)
    )
    return {
        "can_cancel": posted and not returned and not sale_with_payments,
        "can_return": posted and not tx.is_return and not returned and tx.tx_type in RETURNABLE_TYPES,
        "cancel_blocked_by_payments": posted and not returned and sale_with_payments,
    }


# المرتجع يعكس أثر المواشي على المخزون والذمة؛ لا معنى له للمصروف أو الإيراد أو التسوية
RETURNABLE_TYPES = (TransactionType.SALE, TransactionType.PURCHASE)


def posted_return_of(tx: Transaction) -> Transaction | None:
    """المرتجع المرحّل لهذه العملية إن وُجد (المرتجع كامل، فهو واحد فقط)."""
    if tx.is_return:
        return None
    return tx.return_txs.filter(status=TransactionStatus.POSTED).order_by("id").first()


@stock_writer
def cancel_transaction(*, farm, tx_id) -> Transaction:
    """يلغي عملية مرحّلة بعد قفل المنشأة والتأكد من أن الرصيد لن يصبح سالبًا."""
    with db_transaction.atomic():
        _lock_farm(farm)
        tx = _get_locked_tx(farm, tx_id)

        if tx.status != TransactionStatus.POSTED:
            raise ServiceError("not_posted", "لا يمكن الإلغاء إلا لعملية مرحّلة.")
        if not tx.is_return and _has_posted_return(tx):
            raise ServiceError("has_returns", "لهذه العملية مرتجع مرحّل. ألغِ المرتجع أولًا.")
        if tx.tx_type == TransactionType.SALE and not tx.is_return and _has_payments(tx):
            # الإلغاء يُخرج العملية من التقارير، فتختفي مبالغ استُلمت من العميل.
            # التصحيح يكون بالمرتجع: يعيد الرصيد ويُبقي المبلغ ظاهرًا كمستحق للعميل.
            raise ServiceError(
                "has_payments",
                "على هذه العملية مبالغ مسجّلة من العميل، فلا يمكن إلغاؤها. لتصحيحها استخدم المرتجع.",
            )

        _ensure_reversal_keeps_stock(farm, tx)

        tx.status = TransactionStatus.CANCELED
        tx.save(update_fields=["status", "updated_at"])

        if tx.is_return and tx.original_tx_id:
            # إلغاء المرتجع يعيد ذمة البيع الأصلي (الإجمالي − المحصّل)
            orig = Transaction.objects.select_for_update().get(pk=tx.original_tx_id)
            orig.recalc_financials(save=True)
    return tx


@stock_writer
def create_return(*, farm, user, tx_id) -> Transaction:
    """ينشئ مرتجعًا كاملًا لعملية مرحّلة بعد قفل المنشأة والتحقق من الرصيد."""
    with db_transaction.atomic():
        _lock_farm(farm)
        orig = _get_locked_tx(farm, tx_id)

        if orig.status != TransactionStatus.POSTED:
            raise ServiceError("not_posted", "لا يمكن عمل مرتجع إلا لعملية مرحّلة.")
        if orig.is_return:
            raise ServiceError("return_of_return", "لا يمكن عمل مرتجع لمرتجع. ألغِ المرتجع بدلًا من ذلك.")
        if orig.tx_type not in RETURNABLE_TYPES:
            raise ServiceError("not_returnable", "المرتجع متاح لعمليات البيع والشراء فقط. ألغِ هذه العملية بدلًا من ذلك.")
        if _has_posted_return(orig):
            raise ServiceError("already_returned", "تم عمل مرتجع لهذه العملية مسبقًا.")

        _ensure_reversal_keeps_stock(farm, orig)

        today = timezone.localdate()
        ret = Transaction.objects.create(
            farm=farm,
            created_by=user,
            tx_type=orig.tx_type,
            status=TransactionStatus.POSTED,
            date=today,
            reference="",
            is_return=True,
            original_tx=orig,
            payment_mode=PaymentMode.PAID,
            amount_paid=Decimal("0.00"),
            amount_due=Decimal("0.00"),
            customer_name=orig.customer_name,
            customer_phone=orig.customer_phone,
            counterparty=orig.counterparty,
            notes=f"مرتجع عن {orig.reference}",
            total_amount=orig.total_amount,
            due_date=None,
        )
        ret.reference = _make_reference("RT", today, ret.id)
        ret.save(update_fields=["reference"])

        for ln in orig.lines.all():
            TransactionLine.objects.create(
                transaction=ret,
                line_type=ln.line_type,
                description=f"مرتجع: {ln.description}",
                livestock_kind=ln.livestock_kind,
                livestock_class=ln.livestock_class,
                quantity=ln.quantity,
                unit_price=ln.unit_price,
                animal=ln.animal,
                group=ln.group,
            )

        ret.recalc_total()
        ret.amount_paid = Decimal("0.00")
        ret.amount_due = Decimal("0.00")
        ret.payment_mode = PaymentMode.PAID
        ret.due_date = None
        ret.save(update_fields=["total_amount", "amount_paid", "amount_due", "payment_mode", "due_date", "updated_at"])

        # المرتجع يسوّي ذمة العميل على البيع الأصلي (إشعار دائن).
        # السدادات المحصّلة لا تُحذف ولا تُعدّل، وتظهر كمبلغ مستحق للعميل (refund_due).
        orig.recalc_financials(save=True)
    return ret


def refund_due_for_return(ret: Transaction) -> Decimal:
    """
    المبلغ الذي دفعه العميل على البيع الأصلي ويستحق إرجاعه له بعد المرتجع.
    للمشتريات وغير المرتجعات يرجع صفرًا.
    """
    if not ret.is_return or ret.tx_type != TransactionType.SALE or not ret.original_tx_id:
        return Decimal("0.00")
    paid = Payment.objects.filter(transaction_id=ret.original_tx_id).aggregate(s=Sum("amount"))["s"]
    return Decimal(paid or 0).quantize(MONEY)


def open_receivables(farm):
    """
    مبيعات آجلة مفتوحة: مرحّلة، ليست مرتجعًا، عليها متبقٍ، وليس لها مرتجع مرحّل.
    استبعاد المرتجَع صراحةً يغطي البيانات القديمة التي لم تُصفَّر ذمتها عند الإرجاع.
    """
    return Transaction.objects.filter(
        farm=farm,
        tx_type=TransactionType.SALE,
        status=TransactionStatus.POSTED,
        is_return=False,
        amount_due__gt=0,
    ).exclude(return_txs__status=TransactionStatus.POSTED)


def _check_credit_limit(farm, cp, new_due: Decimal) -> None:
    limit = getattr(cp, "credit_limit", None) if cp else None
    if limit is None:
        return
    outstanding = (
        open_receivables(farm).filter(counterparty=cp).aggregate(s=Sum("amount_due"))["s"]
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
