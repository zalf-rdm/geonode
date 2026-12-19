"""Account-claim linking helpers (issue #954)."""

import logging

from allauth.socialaccount.models import SocialAccount
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import ProfileAccountState

logger = logging.getLogger(__name__)


class ClaimError(Exception):
    """A claim cannot be linked; the message is shown to the administrator."""


def _refresh_resource_metadata(profile):
    """Regenerate stored metadata for resources owned by or crediting the profile.

    The API reads owner/contacts live, but the stored ISO/CSW metadata is
    generated on resource save. Renaming the profile does not trigger that, so
    refresh it explicitly after a claim.
    """
    try:
        from geonode.base.models import ResourceBase
        from geonode.catalogue.models import catalogue_post_save
    except Exception:
        logger.exception("Could not import catalogue metadata helpers after claim")
        return

    resources = ResourceBase.objects.filter(Q(owner=profile) | Q(contacts=profile)).distinct()
    for resource in resources:
        real = resource.get_real_instance()
        try:
            catalogue_post_save(instance=real, sender=real.__class__)
        except Exception:
            logger.exception("Could not refresh metadata for resource %s after claim", resource.pk)


def link_claim(claim, admin_user):
    """Link ``claim`` to its selected profile and return the profile.

    The caller is responsible for verifying that the profile belongs to the
    authenticated identity. This function only enforces the technical
    invariants (unique username/subject, one provider account per profile).
    """
    if claim.status != claim.Status.PENDING:
        raise ClaimError("Only pending claim requests can be linked.")

    if not claim.profile_id:
        raise ClaimError("Select the local profile that should be linked.")

    orcid = (claim.orcid or "").strip().rstrip("/").rsplit("/", 1)[-1]
    if not orcid:
        raise ClaimError("The claim has no ORCID iD. Add it before linking.")

    Profile = get_user_model()

    with transaction.atomic():
        profile = Profile.objects.select_for_update().get(pk=claim.profile_id)

        if Profile.objects.filter(username=orcid).exclude(pk=profile.pk).exists():
            raise ClaimError(f"The username {orcid} is already used by another profile.")

        if (
            SocialAccount.objects.filter(provider=claim.provider, uid=claim.subject)
            .exclude(user=profile)
            .exists()
        ):
            raise ClaimError("This Keycloak subject is already linked to another profile.")

        if SocialAccount.objects.filter(provider=claim.provider, user=profile).exists():
            raise ClaimError("This profile already has a social account for this provider.")

        SocialAccount.objects.create(
            provider=claim.provider,
            uid=claim.subject,
            user=profile,
            extra_data={"email": claim.email, "orcid": orcid},
        )

        claim.old_username = profile.username
        claim.old_email = profile.email
        claim.old_first_name = profile.first_name
        claim.old_last_name = profile.last_name

        profile.username = orcid
        profile.orcid_identifier = orcid
        profile.first_name = claim.first_name or profile.first_name
        profile.last_name = claim.last_name or profile.last_name
        profile.save(update_fields=["username", "orcid_identifier", "first_name", "last_name"])

        ProfileAccountState.objects.update_or_create(
            profile=profile,
            defaults={"kind": ProfileAccountState.Kind.CLAIMED},
        )

        claim.profile = profile
        claim.orcid = orcid
        claim.status = claim.Status.APPROVED
        claim.handled_by = admin_user
        claim.handled_at = timezone.now()
        claim.save(
            update_fields=[
                "profile",
                "orcid",
                "old_username",
                "old_email",
                "old_first_name",
                "old_last_name",
                "status",
                "handled_by",
                "handled_at",
            ]
        )

    _refresh_resource_metadata(profile)
    return profile
