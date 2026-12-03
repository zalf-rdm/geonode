"""Tests for compact catalogue XML serialisation.

The bug being covered: upstream's ``catalogue_post_save`` pretty-prints the stored record,
which leaves whitespace-only text on ``gmd:code``. GDI-DE reads ``MD_Identifier/code``
directly and reports the result as an empty resource identifier (``gdide_3.1``), because
the node is non-empty but holds no ``gco:CharacterString``.
"""

from lxml import etree

from django.test import SimpleTestCase, TestCase

from geonode.base.models import ResourceBase
from geonode.base.populate_test_data import create_single_dataset
from geonode.zalf.xmlutils import to_compact_xml

GMD = "{http://www.isotc211.org/2005/gmd}"
GCO = "{http://www.isotc211.org/2005/gco}"
NS = {"gmd": GMD[1:-1], "gco": GCO[1:-1]}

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
        self.assertEqual(to_compact_xml(broken), broken)


class CompactSignalTests(TestCase):
    """The post_save receiver must compact the record upstream's save just wrote."""

    def test_saved_record_has_no_whitespace_in_code(self):
        dataset = create_single_dataset("compact_check")
        xml = ResourceBase.objects.get(pk=dataset.pk).metadata_xml

        self.assertTrue(xml, "no catalogue XML generated")
        root = etree.fromstring(xml.encode())

        for code in root.findall(".//gmd:identifier/gmd:MD_Identifier/gmd:code", NS):
            self.assertIsNone(code.text, "gmd:code carries whitespace text")
            self.assertIsNotNone(code.find("gco:CharacterString", NS))

    def test_record_is_not_pretty_printed(self):
        dataset = create_single_dataset("compact_pretty")
        xml = ResourceBase.objects.get(pk=dataset.pk).metadata_xml
        self.assertNotIn("\n  ", xml)
