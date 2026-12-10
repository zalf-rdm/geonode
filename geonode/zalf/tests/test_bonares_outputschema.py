"""Tests for the BonaRes output schema on the CSW endpoint (issue #919).

The BonaRes profile is served as an *additional* ``outputschema``; the default ISO record
must stay untouched. Two layers are covered: the record builder (element mapping, §7/§43
obligations) and the pycsw wiring (schema offered in GetCapabilities, accepted by
GetRecordById/GetRecords, advertised as a metadata link).
"""

from urllib.parse import quote

from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, TestCase, override_settings
from lxml import etree

from geonode.base.models import Funding, Organization, ResourceBase
from geonode.base.populate_test_data import create_single_dataset, create_single_map
from geonode.catalogue import get_catalogue
from geonode.catalogue.backends.bonares import (
    BONARES_NAMESPACE,
    BONARES_SCHEMA_LOCATION,
    build_bonares_record,
)
from geonode.catalogue.templatetags.zalf_data_schema import NO_SPECIFICATION
from geonode.catalogue.views import csw_global_dispatch
from geonode.layers.models import Attribute
from geonode.maps.models import MapLayer

GMD = "http://www.isotc211.org/2005/gmd"
GCO = "http://www.isotc211.org/2005/gco"
XSI = "http://www.w3.org/2001/XMLSchema-instance"

BNR = f"{{{BONARES_NAMESPACE}}}"

# The template under test is ZALF's, not the upstream default.
ZALF_TEMPLATE_SETTINGS = {"CATALOG_METADATA_TEMPLATE": "catalogue/zalf_metadata.xml"}


def make_dataset(name):
    """A dataset with one rich, one hidden and one bare attribute."""
    dataset = create_single_dataset(name)
    Attribute.objects.create(
        dataset=dataset,
        attribute="ph",
        attribute_label="pH value",
        description="Soil pH measured in CaCl2",
        attribute_type="xsd:double",
        attribute_unit="1",
        attribute_method="DIN ISO 10390",
        visible=True,
    )
    Attribute.objects.create(dataset=dataset, attribute="internal_id", attribute_type="xsd:int", visible=False)
    Attribute.objects.create(dataset=dataset, attribute="sampled_at", attribute_type="xsd:date", visible=True)
    return dataset


def add_funding(dataset, organisation="Deutsche Forschungsgemeinschaft", award_number="DFG 1234/56"):
    org = Organization.objects.create(organization=organisation)
    funding = Funding.objects.create(organization=org, award_number=award_number)
    dataset.fundings.add(funding)
    return funding


def columns_of(root):
    return root.findall(f".//{BNR}MD_Column")


def column_text(column, tag):
    element = column.find(f"{BNR}{tag}")
    if element is None:
        return None
    return element.findtext(f"{{{GCO}}}CharacterString")


@override_settings(**ZALF_TEMPLATE_SETTINGS)
class BonaResRecordTest(TestCase):
    """The record builder: what ends up in the document."""

    def setUp(self):
        self.dataset = make_dataset("bonares_record")
        add_funding(self.dataset)
        self.record = build_bonares_record(self.dataset)

    def test_identification_uses_the_bonares_class(self):
        ident = self.record.find(f".//{BNR}MD_DataIdentification")
        self.assertIsNotNone(ident, "identificationInfo does not use bnr:MD_DataIdentification")
        # The standard ISO class must be gone, not merely supplemented.
        self.assertIsNone(self.record.find(f".//{{{GMD}}}MD_DataIdentification"))

    def test_record_stays_a_gmd_md_metadata(self):
        """BonaRes extends ISO 19139: the root element is unchanged."""
        self.assertEqual(f"{{{GMD}}}MD_Metadata", self.record.tag)

    def test_schema_location_points_at_the_bonares_profile(self):
        self.assertEqual(
            f"{BONARES_NAMESPACE} {BONARES_SCHEMA_LOCATION}",
            self.record.get(f"{{{XSI}}}schemaLocation"),
        )

    def test_one_column_per_visible_attribute(self):
        names = [column_text(column, "name") for column in columns_of(self.record)]
        self.assertEqual(["ph", "sampled_at"], names)
        self.assertNotIn("internal_id", names, "hidden attributes must not be published")

    def test_column_obligations_are_all_present(self):
        column = columns_of(self.record)[0]

        self.assertEqual("ph", column_text(column, "name"))
        self.assertEqual("pH value", column_text(column, "longName"))
        self.assertEqual("Soil pH measured in CaCl2", column_text(column, "description"))
        self.assertEqual("1", column_text(column, "unit"))
        self.assertEqual("DIN ISO 10390", column_text(column, "method"))
        self.assertEqual("Numerical", column_text(column, "dataType"))
        self.assertEqual(NO_SPECIFICATION, column_text(column, "domain"))
        self.assertEqual(NO_SPECIFICATION, column_text(column, "missingValue"))

    def test_data_type_uses_the_controlled_list(self):
        self.assertEqual("Date", column_text(columns_of(self.record)[1], "dataType"))

    def test_description_falls_back_to_the_attribute_name(self):
        """§43.3 is mandatory and GeoNode may have neither description nor label."""
        self.assertEqual("sampled_at", column_text(columns_of(self.record)[1], "description"))

    def test_optional_elements_are_omitted_not_empty(self):
        column = columns_of(self.record)[1]
        self.assertIsNone(column.find(f"{BNR}longName"))
        self.assertIsNone(column.find(f"{BNR}unit"))
        self.assertIsNone(column.find(f"{BNR}method"))

    def test_funding_reference_is_rendered(self):
        funding = self.record.find(f".//{BNR}MD_FundingReference")
        self.assertIsNotNone(funding)
        self.assertEqual(
            "Deutsche Forschungsgemeinschaft",
            funding.find(f"{BNR}funderName").findtext(f"{{{GCO}}}CharacterString"),
        )
        self.assertEqual("DFG 1234/56", funding.find(f"{BNR}awardNumber").findtext(f"{{{GCO}}}CharacterString"))

    def test_bnr_elements_come_after_the_iso_sequence(self):
        ident = self.record.find(f".//{BNR}MD_DataIdentification")
        children = [child.tag for child in ident]

        self.assertLess(children.index(f"{{{GMD}}}supplementalInformation"), children.index(f"{BNR}fundingReference"))
        self.assertLess(children.index(f"{BNR}fundingReference"), children.index(f"{BNR}dataSchema"))

    def test_dataset_without_fundings_has_no_funding_block(self):
        plain = build_bonares_record(create_single_dataset("bonares_no_funding"))
        self.assertIsNone(plain.find(f".//{BNR}fundingReference"))

    def test_record_without_attributes_has_no_data_schema(self):
        plain = build_bonares_record(create_single_dataset("bonares_no_attributes"))
        self.assertIsNone(plain.find(f".//{BNR}dataSchema"))


@override_settings(**ZALF_TEMPLATE_SETTINGS)
class BonaResParentIdentifierTest(TestCase):
    """§gmd:parentIdentifier names the series a dataset belongs to, if any."""

    def setUp(self):
        self.dataset = make_dataset("bonares_parent")
        self.map = create_single_map("bonares_parent_map")

    def test_standalone_dataset_has_no_parent_identifier(self):
        self.assertIsNone(build_bonares_record(self.dataset).find(f"{{{GMD}}}parentIdentifier"))

    def test_series_member_points_at_the_map(self):
        MapLayer.objects.create(map=self.map, dataset=self.dataset, name=self.dataset.alternate, order=0)

        parent = build_bonares_record(self.dataset).find(f"{{{GMD}}}parentIdentifier")
        self.assertIsNotNone(parent)
        self.assertEqual(self.map.uuid, parent.findtext(f"{{{GCO}}}CharacterString"))

    def test_parent_identifier_precedes_hierarchy_level(self):
        """MD_Metadata is a sequence: parentIdentifier sits before hierarchyLevel."""
        MapLayer.objects.create(map=self.map, dataset=self.dataset, name=self.dataset.alternate, order=0)

        record = build_bonares_record(self.dataset)
        children = [child.tag for child in record]
        self.assertLess(children.index(f"{{{GMD}}}parentIdentifier"), children.index(f"{{{GMD}}}hierarchyLevel"))


@override_settings(**ZALF_TEMPLATE_SETTINGS)
class BonaResCswTest(TestCase):
    """The pycsw wiring: the schema is offered, accepted and linked."""

    def setUp(self):
        self.dataset = make_dataset("bonares_csw")
        self.factory = RequestFactory()
        self.query = quote(BONARES_NAMESPACE, safe="")

    def get(self, **params):
        params.setdefault("service", "CSW")
        params.setdefault("version", "2.0.2")
        request = self.factory.get("/catalogue/csw", params)
        request.user = AnonymousUser()
        return csw_global_dispatch(request)

    def test_capabilities_list_the_schema(self):
        response = self.get(request="GetCapabilities")

        self.assertEqual(200, response.status_code)
        self.assertIn(BONARES_NAMESPACE, response.content.decode())

    def test_getrecordbyid_serves_a_bonares_record(self):
        response = self.get(
            request="GetRecordById",
            id=self.dataset.uuid,
            outputschema=BONARES_NAMESPACE,
            elementsetname="full",
        )

        self.assertEqual(200, response.status_code)
        root = etree.fromstring(response.content)

        self.assertIsNone(root.find(".//{http://www.opengis.net/ows}ExceptionText"))
        self.assertIsNotNone(root.find(f".//{BNR}MD_DataIdentification"))
        self.assertIsNotNone(root.find(f".//{BNR}dataSchema"))
        self.assertTrue(columns_of(root), "no MD_Column in the served record")

    def test_default_getrecordbyid_stays_iso(self):
        response = self.get(request="GetRecordById", id=self.dataset.uuid, elementsetname="full")

        self.assertEqual(200, response.status_code)
        body = response.content.decode()

        self.assertNotIn(BONARES_NAMESPACE, body)
        self.assertNotIn("dataSchema", body)

    def test_getrecords_with_the_bonares_schema(self):
        response = self.get(
            request="GetRecords",
            typenames="gmd:MD_Metadata",
            outputschema=BONARES_NAMESPACE,
            elementsetname="full",
            resulttype="results",
            maxrecords="10",
        )

        body = response.content.decode()
        self.assertIsNone(etree.fromstring(response.content).find(".//{http://www.opengis.net/ows}ExceptionText"))
        self.assertIn("bnr:dataSchema", body)
        self.assertIn("bnr:MD_DataIdentification", body)

    def test_metadata_links_include_bonares(self):
        record = get_catalogue().get_record(self.dataset.uuid)

        links = {name: url for _, name, url in record.links["metadata"]}
        self.assertIn("BonaRes", links)
        self.assertIn(f"outputschema={self.query}", links["BonaRes"])

    def test_stored_iso_xml_is_not_touched(self):
        """Building the BonaRes record must not rewrite what every other consumer gets."""
        before = ResourceBase.objects.get(pk=self.dataset.pk).metadata_xml
        build_bonares_record(self.dataset)

        self.assertEqual(before, ResourceBase.objects.get(pk=self.dataset.pk).metadata_xml)
