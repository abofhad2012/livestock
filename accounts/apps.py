from django.apps import AppConfig


class AccountsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "accounts"
    verbose_name = "الحسابات"

    def ready(self):
        from . import signals  # noqa: F401  ربط مجموعات الصلاحيات بدور العضوية
