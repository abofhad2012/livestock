"""
ربط دور العضوية في المنشأة بمجموعات صلاحيات Django.

الصلاحيات في المشروع مبنية على مجموعات Django (يُتحقق منها في الـ views بـ has_perm).
دور «محاسب» يرى العمليات والتقارير والذمم ويسجّل السدادات،
لكنه لا يُنشئ بيعًا أو شراءً ولا يلغي ولا يعمل مرتجعًا (هذه تغيّر المخزون).
"""

from django.contrib.auth.models import Group, Permission
from django.db.models import Q

from .models import FarmMembership, Profile, UserRole

ACCOUNTANT_GROUP = "محاسب"
# مجموعات تمنح صلاحيات الكتابة على العمليات؛ تُزال عند التحول إلى محاسب
OPERATOR_GROUPS = ("Operators", "مشغل")
WRITE_ROLES = (UserRole.OWNER, UserRole.ADMIN, UserRole.STAFF)

ACCOUNTANT_PERMS = (
    ("transaction", "view_transaction"),
    ("transactionline", "view_transactionline"),
    ("counterparty", "view_counterparty"),
    ("payment", "view_payment"),
    ("payment", "add_payment"),
)


def ensure_accountant_group() -> Group:
    group, _ = Group.objects.get_or_create(name=ACCOUNTANT_GROUP)
    query = Q()
    for model, codename in ACCOUNTANT_PERMS:
        query |= Q(content_type__app_label="transactions", content_type__model=model, codename=codename)
    group.permissions.set(Permission.objects.filter(query))
    return group


def ensure_operators_group() -> Group:
    group, _ = Group.objects.get_or_create(name="Operators")
    group.permissions.set(
        Permission.objects.filter(content_type__app_label__in=["transactions", "reports", "herd", "core"])
    )
    return group


def _active_roles(user) -> set[str]:
    roles = set(
        FarmMembership.objects.filter(user=user, is_active=True, farm__is_active=True).values_list("role", flat=True)
    )
    roles |= set(Profile.objects.filter(user=user, is_active=True).values_list("role", flat=True))
    return roles


def sync_user_role_groups(user) -> None:
    """
    يطابق مجموعات المستخدم مع دوره:
    - محاسب في أي منشأة نشطة: مجموعة «محاسب» فقط من مجموعات العمليات (تُزال مجموعات المشغل).
    - خرج من دور المحاسب إلى مالك/مدير/موظف: تُزال «محاسب» وتعود مجموعة المشغل.
    المشرف العام (superuser) لا يتأثر لأن صلاحياته لا تأتي من المجموعات.
    """
    if user is None or user.pk is None:
        return
    roles = _active_roles(user)
    in_accountant = user.groups.filter(name=ACCOUNTANT_GROUP).exists()

    if UserRole.ACCOUNTANT in roles:
        user.groups.remove(*Group.objects.filter(name__in=OPERATOR_GROUPS))
        user.groups.add(ensure_accountant_group())
        return

    if in_accountant:
        user.groups.remove(*Group.objects.filter(name=ACCOUNTANT_GROUP))
        if roles & set(WRITE_ROLES):
            user.groups.add(ensure_operators_group())
