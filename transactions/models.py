from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q, Sum
from django.utils import timezone


class CounterpartyType(models.TextChoices):
    BUYER = "BUYER", "مشتري"
    SELLER = "SELLER", "بائع"
    SUPPLIER = "SUPPLIER", "مورد"
    OTHER = "OTHER", "أخرى"


class Counterparty(models.Model):
    farm = models.ForeignKey("core.Farm", on_delete=models.CASCADE, related_name="counterparties", verbose_name="المنشأة")
    name = models.CharField(max_length=150, verbose_name="الاسم")
    party_type = models.CharField(max_length=20, choices=CounterpartyType.choices, default=CounterpartyType.OTHER, verbose_name="نوع الطرف")
    phone = models.CharField(max_length=30, blank=True, verbose_name="رقم الجوال")
    notes = models.TextField(blank=True, verbose_name="ملاحظات")

    # ✅ حد ائتمان (للتاجر)
    credit_limit = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name="حد الائتمان (ريال)",
        help_text="يستخدم لمنع البيع الآجل إذا تجاوزت مستحقات العميل هذا الحد.",
    )

    class Meta:
        verbose_name = "طرف تعامل"
        verbose_name_plural = "أطراف التعامل"
        constraints = [
            models.UniqueConstraint(fields=["farm", "name", "party_type"], name="uniq_counterparty_per_farm"),
        ]
        indexes = [
            models.Index(fields=["farm", "party_type"]),
            models.Index(fields=["farm", "phone"]),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.get_party_type_display()})"


class TransactionType(models.TextChoices):
    SALE = "SALE", "بيع"
    PURCHASE = "PURCHASE", "شراء"
    EXPENSE = "EXPENSE", "مصروف"
    INCOME = "INCOME", "دخل"
    ADJUSTMENT = "ADJUSTMENT", "تسوية"


class TransactionStatus(models.TextChoices):
    DRAFT = "DRAFT", "مسودة"
    POSTED = "POSTED", "مرحل"
    CANCELED = "CANCELED", "ملغي"


class PaymentMode(models.TextChoices):
    PAID = "PAID", "مدفوع"
    CREDIT = "CREDIT", "بالآجل"


class Transaction(models.Model):
    farm = models.ForeignKey("core.Farm", on_delete=models.CASCADE, related_name="transactions", verbose_name="المنشأة")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="created_transactions", verbose_name="أنشئت بواسطة"
    )

    tx_type = models.CharField(max_length=20, choices=TransactionType.choices, default=TransactionType.EXPENSE, verbose_name="النوع")
    status = models.CharField(max_length=20, choices=TransactionStatus.choices, default=TransactionStatus.DRAFT, verbose_name="الحالة")

    date = models.DateField(verbose_name="التاريخ")
    reference = models.CharField(max_length=80, blank=True, verbose_name="مرجع/فاتورة")
    counterparty = models.ForeignKey("transactions.Counterparty", on_delete=models.SET_NULL, null=True, blank=True, related_name="transactions", verbose_name="طرف التعامل")

    # ✅ Idempotency (Unique per farm via constraint)
    idempotency_key = models.CharField(max_length=64, null=True, blank=True, verbose_name="مفتاح منع التكرار")

    # ✅ مرتجع بدل تعديل
    is_return = models.BooleanField(default=False, verbose_name="مرتجع")
    original_tx = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="return_txs", verbose_name="مرتجع عن")

    # ✅ الدفع
    payment_mode = models.CharField(max_length=10, choices=PaymentMode.choices, default=PaymentMode.PAID, verbose_name="طريقة الدفع")
    amount_paid = models.DecimalField(max_digits=12, decimal_places=2, default=0, verbose_name="المبلغ المدفوع")
    amount_due = models.DecimalField(max_digits=12, decimal_places=2, default=0, verbose_name="المتبقي (آجل)")

    # ✅ تاريخ الاستحقاق (Aging)
    due_date = models.DateField(
        null=True,
        blank=True,
        verbose_name="تاريخ الاستحقاق",
        help_text="يستخدم لحساب المتأخرات وأعمار الديون (Aging). إذا تركته فارغًا سيتم ضبطه تلقائيًا عند وجود متبقي.",
    )

    # ✅ بيانات عميل مباشرة (اختياري)
    customer_name = models.CharField(max_length=150, blank=True, verbose_name="اسم العميل")
    customer_phone = models.CharField(max_length=30, blank=True, verbose_name="رقم الجوال")

    notes = models.TextField(blank=True, verbose_name="ملاحظات")
    total_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0, verbose_name="الإجمالي")

    created_at = models.DateTimeField(auto_now_add=True, verbose_name="تاريخ الإنشاء")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="آخر تحديث")

    class Meta:
        verbose_name = "معاملة"
        verbose_name_plural = "المعاملات"
        ordering = ["-date", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["farm", "idempotency_key"],
                condition=Q(idempotency_key__isnull=False),
                name="uniq_idem_per_farm",
            ),
        ]
        indexes = [
            models.Index(fields=["farm", "date"]),
            models.Index(fields=["farm", "tx_type", "status"]),
            models.Index(fields=["payment_mode"]),
            models.Index(fields=["is_return"]),
            models.Index(fields=["farm", "counterparty"]),
            models.Index(fields=["farm", "due_date"]),
        ]

    def __str__(self) -> str:
        return f"{self.get_tx_type_display()} #{self.id} @ {self.date}"

    def recalc_total(self) -> Decimal:
        agg = self.lines.aggregate(s=Sum("amount"))
        total = agg["s"] or Decimal("0.00")
        self.total_amount = Decimal(total).quantize(Decimal("0.01"))
        return self.total_amount

    def has_posted_return(self) -> bool:
        """هل لهذه العملية (غير المرتجعة) مرتجع مرحّل؟"""
        if not self.pk or self.is_return:
            return False
        return self.return_txs.filter(status=TransactionStatus.POSTED).exists()

    def recalc_financials(self, *, terms_days: int = 30, save: bool = False) -> None:
        self.recalc_total()

        paid = self.payments.aggregate(s=Sum("amount"))["s"] or Decimal("0.00")
        paid = Decimal(paid).quantize(Decimal("0.01"))
        self.amount_paid = paid

        due = (self.total_amount - paid).quantize(Decimal("0.01"))
        if due < 0:
            due = Decimal("0.00")

        # بيع له مرتجع مرحّل: المرتجع يعمل كإشعار دائن يسوّي الذمة بالكامل.
        # لا نلمس السدادات (amount_paid يبقى كما هو)، ونُبقي طريقة الدفع
        # وتاريخ الاستحقاق الأصليين للتوثيق. إلغاء المرتجع يعيد حساب الذمة.
        if self.has_posted_return():
            self.amount_due = Decimal("0.00")
            if save and self.pk:
                self.save(update_fields=["total_amount", "amount_paid", "amount_due", "updated_at"])
            return
        self.amount_due = due

        self.payment_mode = PaymentMode.CREDIT if self.amount_due > 0 else PaymentMode.PAID

        if self.payment_mode == PaymentMode.PAID:
            self.due_date = None

        if self.payment_mode == PaymentMode.CREDIT and not self.due_date:
            base = self.date or timezone.localdate()
            self.due_date = base + timedelta(days=terms_days)

        if save and self.pk:
            self.save(update_fields=["total_amount", "amount_paid", "amount_due", "payment_mode", "due_date", "updated_at"])


class LivestockKind(models.TextChoices):
    SHEEP = "SHEEP", "غنم"
    GOAT = "GOAT", "ماعز"
    HARRI = "HARRI", "طليان (حري)"
    SAWAKNI = "SAWAKNI", "طليان (سواكني)"
    NAIMI = "NAIMI", "طليان (نعيمي)"
    CAMEL = "CAMEL", "إبل"
    COW = "COW", "بقر"


class LivestockClass(models.TextChoices):
    NONE = "NONE", "—"
    JADH = "JADH", "جذع"
    THANI = "THANI", "ثني"


class LineType(models.TextChoices):
    ANIMAL = "ANIMAL", "حيوان"
    SERVICE = "SERVICE", "خدمة"
    ITEM = "ITEM", "صنف"
    OTHER = "OTHER", "أخرى"


class TransactionLine(models.Model):
    transaction = models.ForeignKey("transactions.Transaction", on_delete=models.CASCADE, related_name="lines", verbose_name="المعاملة")

    line_type = models.CharField(max_length=20, choices=LineType.choices, default=LineType.ANIMAL, verbose_name="نوع البند")
    description = models.CharField(max_length=200, blank=True, verbose_name="الوصف")

    livestock_kind = models.CharField(max_length=20, choices=LivestockKind.choices, default=LivestockKind.SHEEP, verbose_name="نوع المواشي")
    livestock_class = models.CharField(max_length=10, choices=LivestockClass.choices, default=LivestockClass.NONE, verbose_name="الصنف")

    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=1, verbose_name="الكمية")
    unit_price = models.DecimalField(max_digits=12, decimal_places=2, default=0, verbose_name="سعر الوحدة")
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=0, verbose_name="الإجمالي")

    animal = models.ForeignKey("herd.Animal", on_delete=models.SET_NULL, null=True, blank=True, related_name="transaction_lines", verbose_name="الحيوان")
    group = models.ForeignKey("herd.HerdGroup", on_delete=models.SET_NULL, null=True, blank=True, related_name="transaction_lines", verbose_name="المجموعة")

    class Meta:
        verbose_name = "بند معاملة"
        verbose_name_plural = "بنود المعاملات"
        indexes = [
            models.Index(fields=["transaction"]),
            models.Index(fields=["livestock_kind", "livestock_class"]),
        ]

    def __str__(self) -> str:
        return f"بند #{self.id} -> معاملة #{self.transaction_id}"

    def save(self, *args, **kwargs):
        q = self.quantity or Decimal("0.00")
        p = self.unit_price or Decimal("0.00")
        self.amount = (q * p).quantize(Decimal("0.01"))
        super().save(*args, **kwargs)
        if self.transaction_id:
            self.transaction.recalc_financials(save=True)

    def delete(self, *args, **kwargs):
        tx = self.transaction
        res = super().delete(*args, **kwargs)
        if tx:
            tx.recalc_financials(save=True)
        return res


class PaymentMethod(models.TextChoices):
    CASH = "CASH", "نقدي"
    TRANSFER = "TRANSFER", "تحويل"
    OTHER = "OTHER", "أخرى"


class Payment(models.Model):
    farm = models.ForeignKey("core.Farm", on_delete=models.CASCADE, related_name="payments", verbose_name="المنشأة")
    transaction = models.ForeignKey("transactions.Transaction", on_delete=models.CASCADE, related_name="payments", verbose_name="المعاملة")
    counterparty = models.ForeignKey("transactions.Counterparty", on_delete=models.SET_NULL, null=True, blank=True, related_name="payments", verbose_name="طرف التعامل")

    date = models.DateField(verbose_name="التاريخ")
    amount = models.DecimalField(max_digits=12, decimal_places=2, verbose_name="المبلغ")
    method = models.CharField(max_length=20, choices=PaymentMethod.choices, default=PaymentMethod.CASH, verbose_name="طريقة السداد")
    notes = models.CharField(max_length=200, blank=True, verbose_name="ملاحظات")
    idempotency_key = models.CharField(
        max_length=64, null=True, blank=True, verbose_name="مفتاح منع التكرار"
    )
    # الدفعة التي أنشأها النظام مع عملية البيع/الشراء نفسها (ليست تحصيلًا لاحقًا)
    is_auto = models.BooleanField(default=False, editable=False, verbose_name="دفعة تلقائية")

    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="أُنشئ بواسطة")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="تاريخ الإنشاء")

    class Meta:
        verbose_name = "سداد"
        verbose_name_plural = "السداد"
        constraints = [
            models.UniqueConstraint(
                fields=["farm", "idempotency_key"],
                condition=Q(idempotency_key__isnull=False),
                name="uniq_payment_idem_per_farm",
            ),
        ]
        indexes = [
            models.Index(fields=["farm", "date"]),
            models.Index(fields=["transaction"]),
            models.Index(fields=["counterparty"]),
        ]

    def __str__(self) -> str:
        return f"{self.amount} @ {self.date} (Tx {self.transaction_id})"

    RETURNED_SALE_ERROR = "تم عمل مرتجع لهذه العملية، فلا يمكن تسجيل سداد عليها."

    def _is_new_payment_on_returned_sale(self) -> bool:
        if self.pk or not self.transaction_id:
            return False
        tx = self.transaction
        return tx.tx_type == TransactionType.SALE and tx.has_posted_return()

    def clean(self):
        # لوحة الإدارة: رسالة واضحة في النموذج بدل خطأ خادم
        super().clean()
        if self._is_new_payment_on_returned_sale():
            raise ValidationError(self.RETURNED_SALE_ERROR)

    def save(self, *args, **kwargs):
        # نموذج لوحة الإدارة يرسل "" للمفتاح الفارغ؛ نخزنه NULL حتى لا يتعارض مع القيد الفريد
        if not (self.idempotency_key or "").strip():
            self.idempotency_key = None
        # آخر خط دفاع لأي كاتب مباشر (الإدارة، سكربتات): لا سداد على بيع مُرجع
        if self._is_new_payment_on_returned_sale():
            raise ValidationError(self.RETURNED_SALE_ERROR)
        if self.transaction_id:
            self.farm = self.transaction.farm
            if self.counterparty_id is None:
                self.counterparty = self.transaction.counterparty
        super().save(*args, **kwargs)
        if self.transaction_id:
            self.transaction.recalc_financials(save=True)

    def delete(self, *args, **kwargs):
        tx = self.transaction
        res = super().delete(*args, **kwargs)
        if tx:
            tx.recalc_financials(save=True)
        return res
