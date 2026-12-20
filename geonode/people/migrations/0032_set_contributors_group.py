# Assign the contributors group to users according to #7364
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType

from django.db import migrations
from django.db.migrations.operations import RunPython


def forwards_func(apps, schema_editor):
    from geonode.groups.conf import settings as groups_settings

    Profile = apps.get_model("people", "Profile")

    # assign contributors group to users
    cont_group, _ = Group.objects.get_or_create(name="contributors")
    registeredmembers_group, _ = Group.objects.get_or_create(name=groups_settings.REGISTERED_MEMBERS_GROUP_NAME)
    ctype = ContentType.objects.get_for_model(cont_group)
    perm, _ = Permission.objects.get_or_create(
        codename="base_addresourcebase",
        name="Can add resources",
        content_type=ctype,
    )
    if perm:
        cont_group.permissions.add(perm)
    # Work with primary keys only: the historical Profile model still has the
    # old `organization` CharField, while databases created with the ZALF 4.4.3
    # branch already store it as `organization_id`. Selecting full Profile
    # instances would query the non-existent `organization` column.
    registered_pks = Profile.objects.filter(pk__gt=0).values_list("pk", flat=True)
    registeredmembers_group.user_set.add(*registered_pks)
    # Exclude admins and anonymous user.
    contributor_pks = (
        Profile.objects.filter(pk__gt=0)
        .exclude(is_staff=True, is_superuser=True)
        .values_list("pk", flat=True)
    )
    cont_group.user_set.add(*contributor_pks)


def reverse_func(apps, schema_editor):
    Profile = apps.get_model("people", "Profile")
    # remove contributors group from users
    try:
        cont_group = Group.objects.get(name="contributors")
        user_pks = Profile.objects.filter(
            pk__gt=0, is_staff=False, is_superuser=False
        ).values_list("pk", flat=True)
        cont_group.user_set.remove(*user_pks)
    except Exception:
        pass


class Migration(migrations.Migration):

    dependencies = [
        ('people', '0031_merge_20210205_0824'),
    ]

    operations = [
        RunPython(forwards_func, reverse_func)
    ]
