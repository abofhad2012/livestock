from django.contrib.auth.backends import ModelBackend

from .roles import ACCOUNTANT_PERMS, is_accountant


class RoleAwareModelBackend(ModelBackend):
    """
    مثل ModelBackend، لكن دور المحاسب في المنشأة الحالية يحدد الصلاحيات بالضبط:
    تُستبدل صلاحيات المجموعات والصلاحيات المباشرة بصلاحيات المحاسب فقط.
    يُحسب الدور مرة لكل كائن مستخدم (أي لكل طلب)، فيظهر أي تغيير في الطلب التالي.
    المشرف العام لا يمر من هنا (has_perm يرجع True له قبل الـ backends).
    """

    def get_all_permissions(self, user_obj, obj=None):
        perms = super().get_all_permissions(user_obj, obj)
        if obj is not None or not user_obj.is_active or user_obj.is_anonymous:
            return perms
        if not hasattr(user_obj, "_role_is_accountant"):
            user_obj._role_is_accountant = is_accountant(user_obj)
        if user_obj._role_is_accountant:
            return set(ACCOUNTANT_PERMS)
        return perms
