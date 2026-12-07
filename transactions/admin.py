import uuid

from django import forms
from django.contrib import admin, messages

from accounts.models import UserRole
from accounts.roles import user_farm_ids

from . import services
from .models import (
    Counterparty,
    Payment,
    PaymentMethod,
    Transaction,
    TransactionLine,
    TransactionStatus,
    TransactionType,
)


class FarmScopedAdmin(admin.ModelAdmin):
    """كل مستخدم غير المشرف العام يرى في لوحة الإدارة سجلات منشآته فقط."""

    farm_lookup = "farm_id"

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        ids = user_farm_ids(request.user)
        if ids is None:
            return qs
        return qs.filter(**{f"{self.farm_lookup}__in": ids})


@admin.register(Transaction)
class TransactionAdmin(FarmScopedAdmin):
    list_display = ("reference", "tx_type", "date", "total_amount", "payment_mode", "amount_due", "status", "is_return")
    list_filter = ("tx_type", "status", "payment_mode", "is_return")
    search_fields = ("reference", "customer_name", "customer_phone")
    readonly_fields = ()

    actions = ["cancel_selected"]

    # الإلغاء يغيّر المخزون: يحتاج صلاحية التعديل (المحاسب لا يملكها فلا يرى الإجراء)
    @admin.action(description="إلغاء المعاملات المحددة (بدل التعديل)", permissions=["change"])
    def cancel_selected(self, request, queryset):
        # كل إلغاء يمر عبر الخدمة: قفل المنشأة + منع الرصيد السالب
        done = 0
        for tx in queryset.filter(status=TransactionStatus.POSTED).select_related("farm"):
            try:
                services.cancel_transaction(farm=tx.farm, tx_id=tx.id)
                done += 1
            except services.ServiceError as err:
                self.message_user(request, f"{tx.reference}: {err.message}", level=messages.ERROR)
        if done:
            self.message_user(request, f"تم إلغاء {done} معاملة.", level=messages.SUCCESS)

    def get_readonly_fields(self, request, obj=None):
        if obj and obj.status == TransactionStatus.POSTED:
            # نجعل كل شيء للقراءة فقط (التعديل ممنوع)
            return [f.name for f in self.model._meta.fields]
        return []

    def has_delete_permission(self, request, obj=None):
        # لا حذف من لوحة التحكم
        return False


@admin.register(TransactionLine)
class TransactionLineAdmin(FarmScopedAdmin):
    farm_lookup = "transaction__farm_id"
    list_display = ("transaction", "livestock_kind", "livestock_class", "quantity", "unit_price", "amount")
    list_filter = ("livestock_kind", "livestock_class")
    readonly_fields = [f.name for f in TransactionLine._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Counterparty)
class CounterpartyAdmin(FarmScopedAdmin):
    list_display = ("name", "party_type", "phone", "farm")
    search_fields = ("name", "phone")
    list_filter = ("party_type",)


def _admin_payment_farm_ids(user):
    """المنشآت التي يحق للمستخدم تسجيل سداد عليها (عضويات وملف شخصي)؛ None = كلها للمشرف العام."""
    return user_farm_ids(user, roles=[UserRole.OWNER, UserRole.ADMIN, UserRole.STAFF, UserRole.ACCOUNTANT])


class PaymentAddForm(forms.ModelForm):
    """
    إضافة سداد من لوحة الإدارة تمر عبر services.add_payment:
    نفس القفل وفحوص المتبقي والمرتجع التي يمر بها الويب والتطبيق.
    """

    # مفتاح ثابت لكل نموذج معروض: إعادة إرسال نفس النموذج ترجع السداد نفسه ولا تكرره
    idempotency_key = forms.CharField(widget=forms.HiddenInput, max_length=64)

    class Meta:
        model = Payment
        fields = ("transaction", "amount", "method")

    def __init__(self, *args, request=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.request = request
        self.created_payment = None
        self.allowed_farm_ids = _admin_payment_farm_ids(getattr(request, "user", None))
        qs = (
            Transaction.objects.filter(
                tx_type=TransactionType.SALE,
                is_return=False,
                status=TransactionStatus.POSTED,
                amount_due__gt=0,
            )
            # مثل open_receivables: البيع المُرجع لا يُعرض حتى لو بقي عليه متبقٍ قديم
            .exclude(return_txs__status=TransactionStatus.POSTED)
            .order_by("-date", "-id")
        )
        if self.allowed_farm_ids is not None:
            qs = qs.filter(farm_id__in=self.allowed_farm_ids)
        self.fields["transaction"].queryset = qs
        self.fields["method"].initial = PaymentMethod.CASH
        self.fields["idempotency_key"].initial = uuid.uuid4().hex

    def clean(self):
        cleaned = super().clean()
        tx = cleaned.get("transaction")
        amount = cleaned.get("amount")
        if self.errors or tx is None or amount is None:
            return cleaned
        if self.allowed_farm_ids is not None and tx.farm_id not in self.allowed_farm_ids:
            raise forms.ValidationError("لا تملك صلاحية تسجيل سداد على عمليات هذه المنشأة.")
        try:
            # لوحة الإدارة تنفّذ النموذج داخل معاملة، فالسداد يُحفظ أو يُلغى معها
            self.created_payment, _ = services.add_payment(
                farm=tx.farm,
                user=getattr(self.request, "user", None),
                tx_id=tx.id,
                amount=amount,
                method=cleaned.get("method") or PaymentMethod.CASH,
                idempotency_key=cleaned.get("idempotency_key"),
            )
        except services.ServiceError as err:
            raise forms.ValidationError(err.message) from None
        return cleaned


@admin.register(Payment)
class PaymentAdmin(FarmScopedAdmin):
    list_display = ("date", "amount", "method", "transaction", "counterparty")
    list_filter = ("method", "date")
    search_fields = ("transaction__reference", "counterparty__name", "counterparty__phone")

    def get_form(self, request, obj=None, **kwargs):
        if obj is not None:
            return super().get_form(request, obj, **kwargs)
        base = PaymentAddForm

        class RequestPaymentAddForm(base):
            def __init__(self, *args, **kw):
                super().__init__(*args, request=request, **kw)

        kwargs["form"] = RequestPaymentAddForm
        kwargs["fields"] = (*PaymentAddForm.Meta.fields, "idempotency_key")
        return super().get_form(request, obj, **kwargs)

    def get_readonly_fields(self, request, obj=None):
        # السداد المسجّل لا يُعدّل: التصحيح يكون بمرتجع أو إلغاء عبر الخدمة
        if obj is not None:
            return [f.name for f in self.model._meta.fields]
        return []

    def save_form(self, request, form, change):
        if not change and getattr(form, "created_payment", None) is not None:
            return form.created_payment
        return super().save_form(request, form, change)

    def save_model(self, request, obj, form, change):
        if not change:
            return  # حُفظ بالفعل عبر الخدمة في clean()
        super().save_model(request, obj, form, change)

    def save_related(self, request, form, formsets, change):
        if not change:
            return  # لا علاقات متعددة في السداد، والنموذج لم يُحفظ بالطريقة العادية
        super().save_related(request, form, formsets, change)

    def has_delete_permission(self, request, obj=None):
        # لا حذف للسدادات من لوحة التحكم (يغيّر الأرصدة بدون أثر)
        return False