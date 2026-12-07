from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import FarmMembership, Profile
from .roles import sync_user_role_groups


@receiver(post_save, sender=FarmMembership)
@receiver(post_save, sender=Profile)
def sync_groups_on_role_change(sender, instance, **kwargs):
    sync_user_role_groups(instance.user)
