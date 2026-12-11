"""
Tests for the plain-text conversion of rich-text metadata (#685).

`raw_abstract` and the other `raw_*` fields feed the CSW records, the server
metadata page and the client landing page. Converting HTML to text used to drop
`<sub>`/`<sup>` entirely, so "ET0", "1st" and "θv" lost their meaning; the
conversion now keeps them as Unicode sub/superscripts.
"""

from django.contrib.auth import get_user_model
from django.test import RequestFactory, SimpleTestCase, TestCase

from geonode.base.models import ResourceBase
from geonode.catalogue.views import csw_render_extra_format_html
from geonode.maps.models import Map


class TestRawMetadataText(SimpleTestCase):
    """The conversion itself, without a database."""

    def raw(self, value):
        return ResourceBase(abstract=value).raw_abstract

    def test_subscript_is_kept_as_unicode(self):
        self.assertEqual(self.raw("ET<sub>0</sub>"), "ET₀")

    def test_superscript_is_kept_as_unicode(self):
        self.assertEqual(self.raw("1<sup>st</sup> January"), "1ˢᵗ January")

    def test_greek_letter_with_subscript(self):
        self.assertEqual(self.raw("(θ<sub>v</sub>)"), "(θᵥ)")

    def test_entities_are_still_decoded(self):
        self.assertEqual(self.raw("52&deg;41&prime;31&Prime;N"), "52°41′31″N")

    def test_numeric_entity_inside_subscript(self):
        self.assertEqual(self.raw("CO<sub>&#50;</sub>"), "CO₂")

    def test_uppercase_tags_are_handled(self):
        self.assertEqual(self.raw("ET<SUB>0</SUB>"), "ET₀")

    def test_inline_tags_are_still_stripped(self):
        self.assertEqual(self.raw("<p>Test <b>HTML</b> abstract</p>"), "Test HTML abstract")

    def test_markup_inside_subscript_is_removed_before_translation(self):
        self.assertEqual(self.raw("CO<sub><b>2</b></sub>"), "CO₂")

    def test_escaped_angle_brackets_inside_subscript_survive(self):
        # Regression from review: unescaping first would turn &lt;x&gt; into a
        # tag that the generic strip then drops.
        self.assertEqual(self.raw("a<sub>&lt;x&gt;</sub>"), "a<ₓ>")

    def test_block_boundaries_do_not_glue_words(self):
        self.assertEqual(self.raw("<p>one</p><p>two<br>three</p>"), "one two three")

    def test_other_raw_fields_use_the_same_conversion(self):
        resource = ResourceBase(purpose="H<sub>2</sub>O")
        self.assertEqual(resource.raw_purpose, "H₂O")


class TestFullMetadataPage(TestCase):
    """The page from the issue renders the converted text end to end."""

    def test_full_metadata_page_shows_subscript(self):
        user = get_user_model().objects.create_superuser("probe", "probe@example.org", "probe")
        resource = Map.objects.create(
            title="sub-sup-probe",
            abstract="grass reference evapotranspiration (ET<sub>0</sub>), "
            "between 1<sup>st</sup> January and 31<sup>st</sup> December",
            owner=user,
        )
        # The fork's Keycloak middleware invalidates test-client sessions, so
        # call the view with the user already on the request.
        request = RequestFactory().get("/catalogue/csw_to_extra_format/")
        request.user = user
        response = csw_render_extra_format_html(request, resource.uuid, "sub-sup-probe")
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("ET₀", body)
        self.assertIn("1ˢᵗ January", body)
