"""Tests for the ZALF account-claim flow (issue #954)."""

from unittest import mock

from allauth.core.exceptions import ImmediateHttpResponse
from allauth.socialaccount.models import SocialAccount
from django.contrib.auth import get_user_model
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse

from geonode.zalf import adapters
from geonode.zalf.claims import ClaimError, link_claim
from geonode.zalf.models import ClaimRequest, ProfileAccountState


class LinkClaimTests(TestCase):
    def setUp(self):
        self.profile = get_user_model().objects.create_user(
            username="Placeholder.User",
            email="old@example.org",
            first_name="Old",
            last_name="Name",
        )
        self.admin = get_user_model().objects.create_superuser(
            username="claim-admin", email="admin@example.org", password="admin"
        )
        self.claim = ClaimRequest.objects.create(
            provider="ORCID",
            subject="7c33bc5c-445c-4ce0-9715-40bb1daeff9d",
            email="new@example.org",
            orcid="0000-0002-3494-0258",
            full_name="Marcel Wallschläger",
            first_name="Marcel",
            last_name="Wallschläger",
            profile=self.profile,
        )

    @mock.patch("geonode.zalf.claims._refresh_resource_metadata")
    def test_link_claim_renames_and_links(self, mock_refresh):
        link_claim(self.claim, self.admin)

        self.profile.refresh_from_db()
        self.claim.refresh_from_db()
        mock_refresh.assert_called_once()

        self.assertEqual(self.profile.username, "0000-0002-3494-0258")
        self.assertEqual(self.profile.orcid_identifier, "0000-0002-3494-0258")
        self.assertEqual(self.profile.first_name, "Marcel")
        self.assertEqual(self.profile.last_name, "Wallschläger")
        self.assertEqual(self.profile.account_state.kind, ProfileAccountState.Kind.CLAIMED)
        self.assertEqual(self.claim.status, ClaimRequest.Status.APPROVED)
        self.assertEqual(self.claim.handled_by, self.admin)
        self.assertEqual(self.claim.old_username, "Placeholder.User")
        self.assertEqual(self.claim.old_email, "old@example.org")
        self.assertEqual(self.claim.old_first_name, "Old")
        self.assertEqual(self.claim.old_last_name, "Name")
        self.assertTrue(
            SocialAccount.objects.filter(
                provider="ORCID",
                uid="7c33bc5c-445c-4ce0-9715-40bb1daeff9d",
                user=self.profile,
            ).exists()
        )

    def test_link_claim_refuses_username_collision(self):
        get_user_model().objects.create_user(username="0000-0002-3494-0258")

        with self.assertRaises(ClaimError):
            link_claim(self.claim, self.admin)

        self.profile.refresh_from_db()
        self.assertEqual(self.profile.username, "Placeholder.User")
        self.assertFalse(SocialAccount.objects.filter(user=self.profile).exists())


class SocialAccountClaimViewTests(TestCase):
    def test_post_creates_claim_request(self):
        client = Client()
        session = client.session
        session["social_claim"] = {
            "provider": "ORCID",
            "subject": "7c33bc5c-445c-4ce0-9715-40bb1daeff9d",
            "email": "new@example.org",
            "orcid": "0000-0002-3494-0258",
            "full_name": "Marcel Wallschläger",
            "first_name": "Marcel",
            "last_name": "Wallschläger",
        }
        session.save()

        response = client.post(reverse("socialaccount_claim"), {"message": "Please link my profile."})

        self.assertEqual(response.status_code, 200)
        claim = ClaimRequest.objects.get(subject="7c33bc5c-445c-4ce0-9715-40bb1daeff9d")
        self.assertEqual(claim.email, "new@example.org")
        self.assertEqual(claim.message, "Please link my profile.")
        self.assertEqual(claim.first_name, "Marcel")
        self.assertEqual(claim.last_name, "Wallschläger")
        self.assertEqual(claim.status, ClaimRequest.Status.PENDING)
        self.assertNotIn("social_claim", client.session)

    def test_duplicate_request_is_reused(self):
        client = Client()
        payload = {
            "provider": "ORCID",
            "subject": "7c33bc5c-445c-4ce0-9715-40bb1daeff9d",
            "email": "new@example.org",
            "orcid": "0000-0002-3494-0258",
            "full_name": "Marcel Wallschläger",
            "first_name": "Marcel",
            "last_name": "Wallschläger",
        }

        for _ in range(2):
            session = client.session
            session["social_claim"] = payload
            session.save()
            response = client.post(reverse("socialaccount_claim"), {"message": "Please link my profile."})
            self.assertEqual(response.status_code, 200)

        self.assertEqual(ClaimRequest.objects.count(), 1)
        self.assertContains(response, "Your linking request is already open")


class SignupPolicyTests(TestCase):
    def setUp(self):
        self.request = RequestFactory().get("/")
        self.request.session = {}
        self.adapter = adapters.CentralKeycloakSocialAdapter(self.request)
        self.sociallogin = mock.MagicMock()
        self.sociallogin.is_existing = False
        self.sociallogin.account.provider = "ORCID"
        self.sociallogin.account.uid = "7c33bc5c-445c-4ce0-9715-40bb1daeff9d"
        self.sociallogin.account.extra_data = {
            "orcid": "0000-0002-3494-0258",
            "preferred_username": "0000-0002-3494-0258",
            "given_name": "Marcel",
            "family_name": "Wallschläger",
        }
        self.sociallogin.email_addresses = [mock.Mock(verified=True, email="existing@example.org")]
        self.sociallogin.user.get_full_name.return_value = "Marcel Wallschläger"
        self.sociallogin.user.username = "placeholder"

    @override_settings(SOCIALACCOUNT_SIGNUP_POLICY="closed")
    @mock.patch.object(adapters, "get_data_extractor", return_value=None)
    def test_closed_policy_redirects_new_login(self, _mock_extractor):
        with self.assertRaises(ImmediateHttpResponse):
            self.adapter.pre_social_login(self.request, self.sociallogin)
        self.assertEqual(self.request.session["social_claim"]["email"], "existing@example.org")
        self.assertEqual(self.request.session["social_claim"]["first_name"], "Marcel")
        self.assertEqual(self.request.session["social_claim"]["last_name"], "Wallschläger")

    @override_settings(SOCIALACCOUNT_SIGNUP_POLICY="email_conflict")
    def test_email_conflict_policy_redirects_existing_email(self):
        get_user_model().objects.create_user(username="existing", email="existing@example.org")
        with self.assertRaises(ImmediateHttpResponse):
            self.adapter.pre_social_login(self.request, self.sociallogin)

    @override_settings(SOCIALACCOUNT_SIGNUP_POLICY="email_conflict")
    def test_email_conflict_policy_allows_new_email(self):
        self.sociallogin.email_addresses = [mock.Mock(verified=True, email="new@example.org")]
        with mock.patch.object(adapters.GenericOpenIDConnectAdapter, "pre_social_login"):
            self.adapter.pre_social_login(self.request, self.sociallogin)

    @override_settings(SOCIALACCOUNT_SIGNUP_POLICY="open")
    def test_open_policy_does_not_redirect(self):
        with mock.patch.object(adapters.GenericOpenIDConnectAdapter, "pre_social_login"):
            self.adapter.pre_social_login(self.request, self.sociallogin)

    def test_existing_user_orcid_identifier_is_backfilled(self):
        user = get_user_model().objects.create_user(username="0000-0002-3494-0258", email="existing@example.org")
        user.orcid_identifier = ""
        user.save(update_fields=["orcid_identifier"])

        self.sociallogin.is_existing = True
        self.sociallogin.user = user
        self.sociallogin.account.extra_data = {"preferred_username": "0000-0002-3494-0258"}

        with mock.patch.object(adapters.GenericOpenIDConnectAdapter, "pre_social_login"):
            self.adapter.pre_social_login(self.request, self.sociallogin)

        user.refresh_from_db()
        self.assertEqual(user.orcid_identifier, "0000-0002-3494-0258")
