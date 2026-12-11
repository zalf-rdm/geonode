"""
Tests for /robots.txt and /llms.txt (#752).

The files are served by Django so that every deployment gets the same policy;
the only per-deployment switch is ZALF_ROBOTS_ALLOW_INDEXING. These tests pin
the content type, the crawler groups, the switch and the llm.txt alias.
"""

from types import SimpleNamespace
from unittest import mock

from django.test import TestCase, override_settings

SITE_URL = "https://repository.example.org/"
CONTACT = "data@example.org"

ROBOTS_SETTINGS = {
    "SITEURL": SITE_URL,
    "ZALF_ROBOTS_ALLOW_INDEXING": True,
}


@override_settings(**ROBOTS_SETTINGS)
class TestRobotsTxt(TestCase):
    def get_body(self):
        response = self.client.get("/robots.txt")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/plain; charset=utf-8")
        return response.content.decode()

    def test_is_plain_text_and_allows_public_content(self):
        body = self.get_body()
        self.assertIn("User-agent: *", body)
        self.assertIn("Allow: /", body)

    def test_points_at_the_sitemap(self):
        self.assertIn("Sitemap: https://repository.example.org/sitemap.xml", self.get_body())

    def test_private_paths_are_disallowed(self):
        body = self.get_body()
        for path in ("/admin/", "/account/", "/api/", "/api/o/", "/uploaded/", "/static/", "/cgi-bin/"):
            with self.subTest(path=path):
                self.assertIn(f"Disallow: {path}", body)

    def test_model_training_crawlers_are_disallowed(self):
        body = self.get_body()
        for agent in ("GPTBot", "ClaudeBot", "Google-Extended", "CCBot", "Bytespider", "anthropic-ai"):
            with self.subTest(agent=agent):
                self.assertIn(f"User-agent: {agent}", body)

    def test_a_settings_module_without_the_key_falls_back_to_indexing(self):
        """A deployment that does not derive its settings from geonode.settings
        must still get a robots.txt instead of a 500 (review finding)."""
        stub = SimpleNamespace(SITEURL=SITE_URL)
        with mock.patch("geonode.zalf.views.settings", stub):
            body = self.get_body()
        self.assertIn("Allow: /", body)
        self.assertIn("Sitemap:", body)

    @override_settings(ZALF_ROBOTS_ALLOW_INDEXING=False)
    def test_a_non_production_deployment_disallows_everything(self):
        body = self.get_body()
        self.assertIn("User-agent: *", body)
        self.assertIn("Disallow: /", body)
        # No public allow and no sitemap hint when the instance is kept out of
        # search engines; otherwise the switch would only half work.
        self.assertNotIn("Allow: /", body)
        self.assertNotIn("Sitemap:", body)
        self.assertNotIn("GPTBot", body)


@override_settings(SITEURL=SITE_URL, THEME_ACCOUNT_CONTACT_EMAIL=CONTACT)
class TestLlmsTxt(TestCase):
    def get_body(self):
        response = self.client.get("/llms.txt")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/plain; charset=utf-8")
        return response.content.decode()

    def test_follows_the_llmstxt_shape(self):
        body = self.get_body()
        self.assertTrue(body.startswith("# BonaRes Repository\n"))
        self.assertIn("\n> GeoNode instance", body)

    def test_links_are_absolute_and_cover_the_entry_points(self):
        body = self.get_body()
        for path in ("catalogue/", "sitemap.xml", "data_policy/", "api/v2/", "robots.txt"):
            with self.subTest(path=path):
                self.assertIn(f"https://repository.example.org/{path}", body)
        self.assertIn(CONTACT, body)

    def test_a_settings_module_without_the_contact_email_uses_the_repository_address(self):
        """Review finding: the theme setting is not guaranteed to exist."""
        stub = SimpleNamespace(SITEURL=SITE_URL)
        with mock.patch("geonode.zalf.views.settings", stub):
            body = self.get_body()
        self.assertIn("Contact: repository@zalf.de", body)

    @override_settings(SITEURL="https://repository.example.org")
    def test_siteurl_without_trailing_slash_does_not_produce_double_slashes(self):
        body = self.get_body()
        self.assertIn("https://repository.example.org/sitemap.xml", body)
        self.assertNotIn("example.org//", body)

    def test_singular_alias_redirects_permanently(self):
        response = self.client.get("/llm.txt")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], "/llms.txt")


class TestMissingOptionalSettings(TestCase):
    """Both endpoints must degrade gracefully when a deployment's settings
    module does not derive from geonode.settings (review finding): an empty
    stub must still render, with relative links rather than a 500."""

    def test_endpoints_render_with_an_empty_settings_stub(self):
        with mock.patch("geonode.zalf.views.settings", SimpleNamespace()):
            robots = self.client.get("/robots.txt")
            llms = self.client.get("/llms.txt")

        self.assertEqual(robots.status_code, 200)
        self.assertIn(b"Sitemap: /sitemap.xml", robots.content)

        self.assertEqual(llms.status_code, 200)
        self.assertIn(b"- [Catalogue](/catalogue/)", llms.content)
        self.assertIn(b"repository@zalf.de", llms.content)
