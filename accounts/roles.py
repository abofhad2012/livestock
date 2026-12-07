"""
أدوار العضوية وأثرها على الصلاحيات.

الصلاحيات تُحسب في كل طلب من دور المستخدم في **منشأته الحالية** (نفس منشأة
_get_farm_for_user في الـ views)، عبر accounts.backends.RoleAwareModelBackend.
لا مزامنة لمجموعات Django: تغيير الدور أو حذف العضوية أو تعطيل المنشأة
يظهر أثره فورًا في الطلب التالي، ولا تبقى صلاحيات قديمة.

دور «محاسب» يرى العمليات والتقارير والذمم ويسجّل السداد فقط،
ولا يُنشئ بيعًا أو شراءً ولا يلغي ولا يعمل مرتجعًا (هذه تغيّر المخزون).
"""

from django.contrib.auth.models import Group, Permission

from .models import FarmMembership, Profile, UserRole

# صلاحيات المحاسب بالضبط (تحل محل أي صلاحيات أخرى: مجموعات أو مباشرة)
ACCOUNTANT_PERMS = frozenset({
    "transactions.view_transaction",
    "transactions.view_transactionline",
    "transactions.view_counterparty",
    "transactions.view_payment",
    "transactions.add_payment",
})


def ensure_operators_group() -> Group:
    group, _ = Group.objects.get_or_create(name="Operators")
    group.permissions.set(
        Permission.objects.filter(content_type__app_label__in=["transactions", "reports", "herd", "core"])
    )
    return group


def current_farm_and_role(user):
    """
    المنشأة الحالية للمستخدم ودوره فيها، بنفس ترتيب _get_farm_for_user:
    منشأة الملف الشخصي النشط إن كانت نشطة، وإلا أول عضوية نشطة.
    الدور: عضوية المستخدم في تلك المنشأة إن وُجدت، وإلا دور الملف الشخصي.
    """
    if user is None or not user.is_authenticated:
        return None, None

    profile = (
        Profile.objects.select_related("farm")
        .filter(user=user, is_active=True, farm__isnull=False, farm__is_active=True)
        .first()
    )
    if profile:
        membership = FarmMembership.objects.filter(user=user, farm=profile.farm, is_active=True).first()
        return profile.farm, (membership.role if membership else profile.role)

    membership = (
        FarmMembership.objects.select_related("farm")
        .filter(user=user, is_active=True, farm__is_active=True)
        .order_by("id")
        .first()
    )
    if membership:
        return membership.farm, membership.role
    return None, None


def is_accountant(user) -> bool:
    return current_farm_and_role(user)[1] == UserRole.ACCOUNTANT


def user_farm_ids(user, roles=None):
    """
    منشآت المستخدم النشطة (عضويات + الملف الشخصي)، مع تصفية اختيارية بالدور.
    None = كل المنشآت (للمشرف العام).
    """
    if user is None or not user.is_authenticated:
        return []
    if user.is_superuser:
        return None
    memberships = FarmMembership.objects.filter(user=user, is_active=True, farm__is_active=True)
    profiles = Profile.objects.filter(user=user, is_active=True, farm__isnull=False, farm__is_active=True)
    if roles is not None:
        memberships = memberships.filter(role__in=roles)
        profiles = profiles.filter(role__in=roles)
    ids = set(memberships.values_list("farm_id", flat=True)) | set(profiles.values_list("farm_id", flat=True))
    return sorted(ids)
