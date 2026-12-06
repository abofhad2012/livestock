from django.contrib import admin, messages
from django.utils.html import format_html

from . import services
from .models import Counterparty, Payment, Transaction, TransactionLine, TransactionStatus


@admin.register(Transaction)
class TransactionAdmin(admin.ModelAdmin):
    list_display = ("reference", "tx_type", "date", "total_amount", "payment_mode", "amount_due", "status", "is_return")
    list_filter = ("tx_type", "status", "payment_mode", "is_return")
    search_fields = ("reference", "customer_name", "customer_phone")
    readonly_fields = ()

    actions = ["cancel_selected"]

    @admin.action(description="إلغاء المعاملات المحددة (بدل التعديل)")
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
class TransactionLineAdmin(admin.ModelAdmin):
    list_display = ("transaction", "livestock_kind", "livestock_class", "quantity", "unit_price", "amount")
    list_filter = ("livestock_kind", "livestock_class")
    readonly_fields = [f.name for f in TransactionLine._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Counterparty)
class CounterpartyAdmin(admin.ModelAdmin):
    list_display = ("name", "party_type", "phone", "farm")
    search_fields = ("name", "phone")
    list_filter = ("party_type",)


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = ("date", "amount", "method", "transaction", "counterparty")
    list_filter = ("method", "date")
    search_fields = ("transaction__reference", "counterparty__name", "counterparty__phone")