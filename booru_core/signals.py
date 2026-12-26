"""Signal wiring for booru_core.

Every auth user gets a :class:`~booru_core.models.UserProfile` at creation
time (Moebooru's ``users`` row is created together with the account; the
level is set to ``starting_level``).
"""
from django.contrib.auth.models import User
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver

from .models import Tag, TagAlias, TagDataVersion, UserProfile


@receiver(post_save, sender=User)
def ensure_user_profile(sender, instance: User, created: bool, **kwargs):
    if created:
        UserProfile.objects.get_or_create(user=instance)


# Moebooru bumps its "tag" cache version whenever the tag data changes;
# the client-side completion blob (/tag/summary.json) re-validates against
# it. The hot path (touch_tags) bumps explicitly because bulk_create()/
# update() fire no signals; this receiver covers the instance-based paths
# (tag edit/delete pages, alias approval, ...).
#
# A bump is only worth firing when the blob itself can change — the blob
# embeds tags with post_count > 0 (name, tag_type) and non-pending
# aliases (name, dest). No-op saves (resaving the same type, touching a
# zero-count tag, saving a *pending* alias draft that the blob excludes)
# must not bump: every bump invalidates every worker's summary cache and
# forces a full Tags+TagAliases rescan on the next revalidation.
#
# Detecting "did a relevant field change" needs the pre-save row, which
# post_save no longer has — so a pre_save receiver snapshots it onto the
# instance. One extra PK SELECT per instance save; those saves are
# low-frequency admin paths (per-post tag writes go through
# bulk_create/update(), which fire no signals and bump explicitly).


def _stale_snapshot(sender, instance, **kwargs):
    if instance._state.adding:
        return
    if sender is Tag:
        instance._summary_prev = (
            Tag.objects.filter(pk=instance.pk)
            .values("name", "tag_type", "post_count")
            .first()
        )
    else:  # TagAlias
        instance._summary_prev = (
            TagAlias.objects.filter(pk=instance.pk)
            .values("name", "dest", "is_pending")
            .first()
        )


@receiver(pre_save, sender=Tag)
@receiver(pre_save, sender=TagAlias)
def snapshot_for_version_bump(sender, instance, **kwargs):
    _stale_snapshot(sender, instance)


@receiver(post_save, sender=Tag)
@receiver(post_delete, sender=Tag)
@receiver(post_save, sender=TagAlias)
@receiver(post_delete, sender=TagAlias)
def bump_tag_data_version(sender, instance, **kwargs):
    prev = getattr(instance, "_summary_prev", None)
    if sender is Tag:
        if prev is None:
            # new row (post_save) or delete (no pre_save on delete): the
            # blob only sees post_count > 0
            changed = instance.post_count > 0
        else:
            changed = (
                prev["name"] != instance.name
                or prev["tag_type"] != instance.tag_type
                or (prev["post_count"] > 0) != (instance.post_count > 0)
            )
    else:  # TagAlias — only the non-pending state is embedded
        visible = not instance.is_pending
        if prev is None:
            changed = visible
        else:
            changed = (
                (not prev["is_pending"]) != visible
                or (visible and (prev["name"] != instance.name
                                 or prev["dest"] != instance.dest))
            )
    if changed:
        TagDataVersion.bump()
