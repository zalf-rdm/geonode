"""Tests for the fork-only metadata download endpoint (zalf-rdm/geonode#385)."""

from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.urls import reverse

from geonode.base.models import ResourceBase
from geonode.catalogue.backends.pycsw_local import CatalogueBackend as LocalCatalogueBackend
from geonode.maps.models import Map
from geonode.zalf.api.metadata_download import get_bonares_xml, get_dublin_core_xml

User = get_user_model()

# Keep the resource visible to anonymous visitors, as the landing page expects.
ENV = {
    "RESOURCE_PUBLISHING": False,
    "ADMIN_MODERATE_UPLOADS": False,
    "DEFAULT_ANONYMOUS_VIEW_PERMISSION": True,
    "KEYCLOAK_SSO_ENABLED": False,
}

ISO_XML = '<gmd:MD_Metadata xmlns:gmd="http://www.isotc211.org/2005/gmd"><gmd:fileIdentifier>test</gmd:fileIdentifier></gmd:MD_Metadata>'


def _create_map(owner, title="Böden & Wasser"):
    the_map = Map.objects.create(owner=owner, title=title)
    the_map.set_default_permissions()
    # Set the stored record after save so the catalogue signal cannot replace it.
    ResourceBase.objects.filter(pk=the_map.pk).update(metadata_xml=ISO_XML)
    the_map.refresh_from_db()
    return the_map


@override_settings(**ENV)
class TestMetadataDownloadView(TestCase):
    fixtures = ["initial_data.json", "group_test_data.json", "default_oauth_apps.json"]

    def setUp(self):
        self.owner = User.objects.create_user(username="metadata_owner", password="pw")
        self.map = _create_map(self.owner)
        self.url = reverse("metadata_download", kwargs={"pk": self.map.pk, "metadata_format": "iso"})

    def test_iso_download_returns_stored_record(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/xml")
        self.assertEqual(response["Content-Disposition"], 'attachment; filename="boden-wasser-iso.xml"')
        self.assertIn(b"gmd:MD_Metadata", response.content)

    def test_iso_download_anonymous_with_view_permission(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)

    def test_iso_download_anonymous_without_view_permission(self):
        anonymous_group, _ = Group.objects.get_or_create(name="anonymous")
        self.map.set_permissions({"users": {}, "groups": {anonymous_group.name: []}})

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 404)

    def test_unknown_resource_returns_404(self):
        response = self.client.get(reverse("metadata_download", kwargs={"pk": 99999999, "metadata_format": "iso"}))

        self.assertEqual(response.status_code, 404)

    def test_unsupported_format_returns_404(self):
        response = self.client.get(reverse("metadata_download", kwargs={"pk": self.map.pk, "metadata_format": "pdf"}))

        self.assertEqual(response.status_code, 404)

    def test_missing_iso_record_returns_404(self):
        ResourceBase.objects.filter(pk=self.map.pk).update(metadata_xml="")

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 404)

    def test_bonares_download_uses_bonares_record(self):
        with patch(
            "geonode.zalf.api.views.get_bonares_xml",
            return_value='<gmd:MD_Metadata xmlns:gmd="http://www.isotc211.org/2005/gmd">'
            '<bnr:dataSchema xmlns:bnr="http://www.bonares.de/gmd"/></gmd:MD_Metadata>',
        ) as get_bonares_xml:
            response = self.client.get(
                reverse("metadata_download", kwargs={"pk": self.map.pk, "metadata_format": "bonares"})
            )

        get_bonares_xml.assert_called_once()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Disposition"], 'attachment; filename="boden-wasser-bonares.xml"')
        self.assertIn(b"dataSchema", response.content)

    def test_datacite_download_uses_datacite_record(self):
        with patch(
            "geonode.zalf.api.views.get_datacite_xml",
            return_value="<resource><identifier>10.1/test</identifier></resource>",
        ) as get_datacite_xml:
            response = self.client.get(
                reverse("metadata_download", kwargs={"pk": self.map.pk, "metadata_format": "datacite"})
            )

        get_datacite_xml.assert_called_once()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Disposition"], 'attachment; filename="boden-wasser-datacite.xml"')
        self.assertIn(b"10.1/test", response.content)

    def test_dublin_core_download_uses_dublin_core_record(self):
        with patch(
            "geonode.zalf.api.views.get_dublin_core_xml",
            return_value='<csw:SummaryRecord xmlns:csw="http://www.opengis.net/cat/csw/2.0.2">'
            '<dc:title xmlns:dc="http://purl.org/dc/elements/1.1/">Böden</dc:title>'
            "</csw:SummaryRecord>",
        ) as get_dublin_core_xml:
            response = self.client.get(
                reverse("metadata_download", kwargs={"pk": self.map.pk, "metadata_format": "dublin-core"})
            )

        get_dublin_core_xml.assert_called_once()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Disposition"], 'attachment; filename="boden-wasser-dublin-core.xml"')
        self.assertIn("Böden".encode(), response.content)

    def test_unavailable_datacite_record_returns_404(self):
        with patch("geonode.zalf.api.views.get_datacite_xml", return_value=None):
            response = self.client.get(
                reverse("metadata_download", kwargs={"pk": self.map.pk, "metadata_format": "datacite"})
            )

        self.assertEqual(response.status_code, 404)


class TestGetBonaresXml(TestCase):
    @patch("geonode.catalogue.backends.bonares.build_bonares_record")
    def test_serializes_the_bonares_builder_element(self, build_bonares_record):
        from lxml import etree

        build_bonares_record.return_value = etree.fromstring(
            b'<gmd:MD_Metadata xmlns:gmd="http://www.isotc211.org/2005/gmd" '
            b'xmlns:bnr="http://www.bonares.de/gmd">'
            b"<bnr:dataSchema/></gmd:MD_Metadata>"
        )
        resource = SimpleNamespace(pk=1, get_real_instance=lambda: "real-resource")

        xml = get_bonares_xml(resource)

        build_bonares_record.assert_called_once_with("real-resource")
        self.assertIn("dataSchema", xml)


class TestGetDublinCoreXml(TestCase):
    @patch("geonode.zalf.api.metadata_download._local_dispatch")
    def test_unwraps_csw_summary_record(self, local_dispatch):
        local_dispatch.return_value = lambda **kwargs: (
            b'<csw:GetRecordByIdResponse xmlns:csw="http://www.opengis.net/cat/csw/2.0.2" '
            b'xmlns:dc="http://purl.org/dc/elements/1.1/">'
            b"<csw:SummaryRecord><dc:title>Boden</dc:title></csw:SummaryRecord>"
            b"</csw:GetRecordByIdResponse>"
        )

        xml = get_dublin_core_xml(SimpleNamespace(uuid="resource-uuid", pk=1))

        self.assertIn("<csw:SummaryRecord", xml)
        self.assertIn("<dc:title>Boden</dc:title>", xml)
        self.assertNotIn("GetRecordByIdResponse", xml)

    @patch("geonode.zalf.api.metadata_download._local_dispatch")
    def test_returns_none_when_csw_has_no_record(self, local_dispatch):
        local_dispatch.return_value = lambda **kwargs: (
            b'<csw:GetRecordByIdResponse xmlns:csw="http://www.opengis.net/cat/csw/2.0.2"/>'
        )

        self.assertIsNone(get_dublin_core_xml(SimpleNamespace(uuid="resource-uuid", pk=1)))

    @patch("geonode.zalf.api.metadata_download._local_dispatch")
    def test_returns_none_when_dispatch_raises(self, local_dispatch):
        local_dispatch.return_value = lambda **kwargs: (_ for _ in ()).throw(RuntimeError("catalogue failed"))

        self.assertIsNone(get_dublin_core_xml(SimpleNamespace(uuid="resource-uuid", pk=1)))


class TestDataCiteRecordUnwrapping(TestCase):
    def test_unqualified_resource_element_is_read(self):
        # pycsw's DataCite output plugin emits an unqualified <resource>; the
        # parser used to look only for the namespaced element and answered 404.
        backend = LocalCatalogueBackend.__new__(LocalCatalogueBackend)
        backend._csw_local_dispatch = lambda **kwargs: (
            b'<csw:GetRecordByIdResponse xmlns:csw="http://www.opengis.net/cat/csw/2.0.2">'
            b"<resource><titles><title>Boden</title></titles></resource>"
            b"</csw:GetRecordByIdResponse>"
        )

        xml = backend.get_datacite_record("resource-uuid")

        self.assertIn("<resource ", xml)
        self.assertIn("<title>Boden</title>", xml)
        self.assertNotIn("GetRecordByIdResponse", xml)

    def test_namespaced_resource_element_still_reads(self):
        namespace = "http://datacite.org/schema/kernel-4"
        backend = LocalCatalogueBackend.__new__(LocalCatalogueBackend)
        backend._csw_local_dispatch = lambda **kwargs: (
            f'<csw:GetRecordByIdResponse xmlns:csw="http://www.opengis.net/cat/csw/2.0.2">'
            f'<resource xmlns="{namespace}"><titles><title>Boden</title></titles></resource>'
            f"</csw:GetRecordByIdResponse>"
        ).encode()

        xml = backend.get_datacite_record("resource-uuid")

        self.assertIn("<title>Boden</title>", xml)
