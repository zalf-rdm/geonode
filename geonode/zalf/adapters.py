"""ZALF account-claim adapter for central Keycloak authentication."""

import re

from allauth.core.exceptions import ImmediateHttpResponse
from django.conf import settings
from django.contrib.auth import get_user_model
from django.http import HttpResponseRedirect
from django.urls import reverse

from repository_sso.adapters import SilentProbeMixin

from geonode.people.adapters import GenericOpenIDConnectAdapter, get_data_extractor

from .models import ProfileAccountState, account_kind

ORCID_PATTERN = re.compile(r"^\d{4}-\d{4}-\d{4}-\d{3}[\dX]$")

# OIDC claim names for the profile name fields. ``OrcidExtractor`` reads
# ``given_name``/``family_name``; the extra keys cover other Keycloak mappers.
CLAIM_NAME_KEYS = {
    "first_name": ("given_name", "first_name", "firstName"),
    "last_name": ("family_name", "last_name", "lastName"),
}


def _clean_str(value):
    """Return ``value`` as a non-empty stripped string, else an empty string."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return ""


class CentralKeycloakSocialAdapter(SilentProbeMixin, GenericOpenIDConnectAdapter):
    """Route unknown or attribution-only identities to the account-claim page."""

    def _verified_email(self, sociallogin):
        for address in sociallogin.email_addresses or []:
            if address.verified:
                return _clean_str(address.email)
        return _clean_str(sociallogin.user.email)

    def _orcid(self, sociallogin):
        extra_data = sociallogin.account.extra_data or {}
        try:
            extractor = get_data_extractor(sociallogin.account.provider)
            orcid = extractor.extract_orcid_identifier(extra_data)
            if orcid:
                return orcid
        except (AttributeError, NotImplementedError):
            pass
        for key in ("orcid", "preferred_username"):
            value = extra_data.get(key)
            if value and ORCID_PATTERN.match(str(value)):
                return str(value)
        return ""

    def _extract(self, sociallogin, field):
        extra_data = sociallogin.account.extra_data or {}
        try:
            extractor = get_data_extractor(sociallogin.account.provider)
            value = getattr(extractor, f"extract_{field}")(extra_data)
            if value:
                return _clean_str(value)
        except (AttributeError, NotImplementedError):
            pass
        # Do not depend on SOCIALACCOUNT_PROFILE_EXTRACTORS being configured:
        # the standard OIDC claims are enough for the claim page.
        for key in CLAIM_NAME_KEYS.get(field, (field,)):
            value = _clean_str(extra_data.get(key))
            if value:
                return value
        return _clean_str(getattr(sociallogin.user, field, ""))

    def _claim_data(self, sociallogin, reason):
        full_name = _clean_str(sociallogin.user.get_full_name()) or _clean_str(sociallogin.user.username)
        return {
            "reason": reason,
            "provider": sociallogin.account.provider,
            "subject": sociallogin.account.uid,
            "email": self._verified_email(sociallogin),
            "orcid": self._orcid(sociallogin),
            "full_name": full_name,
            "first_name": self._extract(sociallogin, "first_name"),
            "last_name": self._extract(sociallogin, "last_name"),
        }

    def _claim_reason(self, sociallogin):
        policy = getattr(settings, "SOCIALACCOUNT_SIGNUP_POLICY", "open")
        if policy == "closed":
            return "signup_closed"
        if policy != "email_conflict":
            return None
        email = self._verified_email(sociallogin)
        if not email:
            return None
        exists = (
            get_user_model()
            .objects.filter(email__iexact=email, is_active=True)
            .exclude(username="AnonymousUser")
            .exists()
        )
        return "email_conflict" if exists else None

    def _sync_profile(self, sociallogin):
        """Fill missing ORCID fields; keep claimed profiles in sync with ORCID."""
        user = sociallogin.user
        fields = []

        orcid = self._orcid(sociallogin)
        if orcid and not user.orcid_identifier:
            user.orcid_identifier = orcid
            fields.append("orcid_identifier")

        first_name = self._extract(sociallogin, "first_name")
        last_name = self._extract(sociallogin, "last_name")
        claimed = account_kind(user) == ProfileAccountState.Kind.CLAIMED

        if first_name and user.first_name != first_name and (claimed or not user.first_name):
            user.first_name = first_name
            fields.append("first_name")
        if last_name and user.last_name != last_name and (claimed or not user.last_name):
            user.last_name = last_name
            fields.append("last_name")

        if fields:
            user.save(update_fields=fields)

    def pre_social_login(self, request, sociallogin):
        if sociallogin.is_existing:
            # Existing profiles created before OrcidExtractor ran (or imported
            # from another instance) may have empty ORCID/name fields. Claimed
            # profiles follow ORCID; real profiles only fill empty values.
            self._sync_profile(sociallogin)

            if account_kind(sociallogin.user) == ProfileAccountState.Kind.ARTIFICIAL:
                request.session["social_claim"] = self._claim_data(sociallogin, "artificial")
                raise ImmediateHttpResponse(HttpResponseRedirect(reverse("socialaccount_claim")))
            return super().pre_social_login(request, sociallogin)

        reason = self._claim_reason(sociallogin)
        if reason:
            request.session["social_claim"] = self._claim_data(sociallogin, reason)
            raise ImmediateHttpResponse(HttpResponseRedirect(reverse("socialaccount_claim")))
        return super().pre_social_login(request, sociallogin)
