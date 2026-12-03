"""Tests for compact catalogue XML serialisation.

The bug being covered: upstream's ``catalogue_post_save`` pretty-prints the stored record,
which leaves whitespace-only text on ``gmd:code``. GDI-DE reads ``MD_Identifier/code``
directly and reports the result as an empty resource identifier (``gdide_3.1``), because
the node is non-empty but holds no ``gco:CharacterString``.

The signal tests pin the template explicitly. Under the upstream default
(``catalogue/full_metadata.xml``) the identifier is only emitted when a DOI is set, so
without ``override_settings`` the assertions would silently iterate over an empty list.
"""

from django.test import SimpleTestCase, TestCase, override_settings
from lxml import etree

from geonode.base.models import ResourceBase
from geonode.base.populate_test_data import create_single_dataset, create_single_map
from geonode.layers.models import Dataset
from geonode.zalf.signals import compact_catalogue_xml
from geonode.zalf.xmlutils import to_compact_xml

GMD = "{http://www.isotc211.org/2005/gmd}"
GCO = "{http://www.isotc211.org/2005/gco}"
NS = {"gmd": GMD[1:-1], "gco": GCO[1:-1]}

ZALF_TEMPLATE_SETTINGS = {"CATALOG_METADATA_TEMPLATE": "catalogue/zalf_metadata.xml"}

PRETTY = """<gmd:MD_Metadata xmlns:gmd="http://www.isotc211.org/2005/gmd" xmlns:gco="http://www.isotc211.org/2005/gco">
  <gmd:fileIdentifier>
    <gco:CharacterString>abc</gco:CharacterString>
  </gmd:fileIdentifier>
  <gmd:identificationInfo>
    <gmd:MD_DataIdentification>
      <gmd:citation>
        <gmd:CI_Citation>
          <gmd:identifier>
            <gmd:MD_Identifier>
              <gmd:code>
                <gco:CharacterString>abc-123</gco:CharacterString>
              </gmd:code>
            </gmd:MD_Identifier>
          </gmd:identifier>
        </gmd:CI_Citation>
      </gmd:citation>
    </gmd:MD_DataIdentification>
    </gmd:identificationInfo>
</gmd:MD_Metadata>"""

# An uploaded document as a user would supply it: note the encoding declaration, which
# lxml refuses to parse from a ``str``.
UPLOADED = '<?xml version="1.0" encoding="UTF-8"?>\n' + PRETTY


def stored_xml(resource):
    return ResourceBase.objects.get(pk=resource.pk).metadata_xml


def identifier_codes(xml):
    root = etree.fromstring(xml.encode())
    return root.findall(".//gmd:identifier/gmd:MD_Identifier/gmd:code", NS)


class ToCompactXmlTests(SimpleTestCase):
    def test_removes_whitespace_text_from_code(self):
        """The regression: code.text must be None so the identifier reads as a value."""
        root = etree.fromstring(to_compact_xml(PRETTY).encode())
        code = root.find(".//gmd:identifier/gmd:MD_Identifier/gmd:code", NS)

        self.assertIsNone(code.text, "whitespace-only text left on gmd:code")
        self.assertEqual(code.find("gco:CharacterString", NS).text, "abc-123")

    def test_removes_whitespace_between_elements(self):
        out = to_compact_xml(PRETTY)
        self.assertNotIn("\n", out)
        self.assertNotIn("  ", out)

    def test_preserves_real_text(self):
        self.assertIn("abc-123", to_compact_xml(PRETTY))
        self.assertIn("<gco:CharacterString>abc</gco:CharacterString>", to_compact_xml(PRETTY))

    def test_idempotent(self):
        once = to_compact_xml(PRETTY)
        self.assertEqual(to_compact_xml(once), once)

    def test_unparsable_input_is_returned_unchanged(self):
        broken = "<not-xml"
        with self.assertLogs("geonode.zalf.xmlutils", level="WARNING"):
            self.assertEqual(to_compact_xml(broken), broken)

    def test_encoding_declaration_is_not_an_error(self):
        """lxml raises ValueError here; a receiver must not fail the save that fired it."""
        with self.assertLogs("geonode.zalf.xmlutils", level="WARNING"):
            self.assertIs(to_compact_xml(UPLOADED), UPLOADED)


@override_settings(**ZALF_TEMPLATE_SETTINGS)
class CompactSignalTests(TestCase):
    """The post_save receiver must compact the record upstream's save just wrote."""

    def test_saved_record_has_no_whitespace_in_code(self):
        dataset = create_single_dataset("compact_check")
        xml = stored_xml(dataset)

        self.assertTrue(xml, "no catalogue XML generated")
        codes = identifier_codes(xml)
        self.assertTrue(codes, "record carries no identifier, so nothing was asserted")

        for code in codes:
            self.assertIsNone(code.text, "gmd:code carries whitespace text")
            self.assertIsNotNone(code.find("gco:CharacterString", NS))

    def test_record_is_not_pretty_printed(self):
        dataset = create_single_dataset("compact_pretty")
        self.assertNotIn("\n", stored_xml(dataset))

    def test_map_record_is_compacted_too(self):
        """Maps get catalogue_post_save from our own connect(), so the order is implicit."""
        map_obj = create_single_map("compact_map")
        xml = stored_xml(map_obj)

        self.assertNotIn("\n", xml)
        codes = identifier_codes(xml)
        self.assertTrue(codes, "map record carries no identifier")
        for code in codes:
            self.assertIsNone(code.text)

    def test_preserved_xml_is_not_rewritten(self):
        """User-uploaded XML is not ours to reformat, even for whitespace."""
        dataset = create_single_dataset("compact_preserved")
        ResourceBase.objects.filter(pk=dataset.pk).update(metadata_xml=PRETTY)
        dataset.metadata_uploaded = True
        dataset.metadata_uploaded_preserve = True

        compact_catalogue_xml(instance=dataset, sender=Dataset)

        self.assertEqual(stored_xml(dataset), PRETTY)
