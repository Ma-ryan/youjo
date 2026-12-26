"""Align UserProfile.use_browser default with Moebooru (false, opt-in).

Previously ``use_browser`` defaulted to ``True`` while unimplemented in the
frontend, so every existing account silently had ``use_browser=True``. Once
``initBrowserLinks()`` started honouring the preference, clicking any post
thumbnail redirected logged-in users to ``/post/browse/#<id>`` instead of
``/post/<id>/``.

Reset existing rows to ``False`` and change the schema default to ``False``;
users who want post-browser navigation can opt in under ``/user/settings/``.
"""

from django.db import migrations, models


def _reset_use_browser_false(apps, schema_editor):
    UserProfile = apps.get_model("booru_core", "UserProfile")
    UserProfile.objects.filter(use_browser=True).update(use_browser=False)


class Migration(migrations.Migration):

    dependencies = [
        ("booru_core", "0043_moebooru_feature_parity"),
    ]

    operations = [
        migrations.AlterField(
            model_name="userprofile",
            name="use_browser",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(
            _reset_use_browser_false,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
