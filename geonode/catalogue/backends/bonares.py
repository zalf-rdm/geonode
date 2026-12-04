"""BonaRes metadata output schema for the ZALF CSW (issue #919).

ZALF extension. BonaRes (the German soil-research data centre) publishes an ISO 19139
application profile that adds a data dictionary and funding references to the standard
record. It cannot be merged into the default ISO output: ``gmd:MD_DataIdentification`` is
a closed ``xs:sequence`` with no ``xs:any`` and no extension point, so putting
``bnr:dataSchema`` inside it makes the document invalid against ``gmd.xsd``::

    Element '{http://www.bonares.de/gmd}dataSchema': This element is not expected.

It is therefore served as an *additional* output schema, the same way DataCite already is
(``outputschema=http://datacite.org/schema/kernel-4``). The default request is unchanged:
without ``outputschema`` a harvester still receives the GDI-DE ISO record rendered from
``CATALOG_METADATA_TEMPLATE``.

Why this builds on the ISO record instead of shipping a second template
-----------------------------------------------------------------------
The BonaRes record *is* the ISO record with three differences: the identification class is
``bnr:MD_DataIdentification``, and it carries ``bnr:fundingReference`` and
``bnr:dataSchema``. Re-implementing the ISO template (650 lines of GDI-DE-driven contact,
constraint and extent rendering) would let the two outputs drift apart silently. So the
configured ISO template is rendered, then extended in place.

Element mapping
---------------
BonaRes metadata schema 1.0, §7 "Funding reference" and §43 "Attributes"
(https://tools.bonares.de/media/bonares_series/BonaRes-5PGG-8YRP.pdf)::

    §7.1  funderName      Funding.organization.name
    §7.4  awardNumber     Funding.award_number
    §43   dataSchema      layers.Attribute, see templatetags/zalf_data_schema.py

Element order follows the schema's sequence. Fields the spec marks mandatory but GeoNode has
no source for (``domain``, ``missingValue``) carry the spec's own ``"no specification"``
wording, so consumers that require the element are satisfied.

Not emitted, because GeoNode has no data and the schema element name could not be confirmed
against the published XSD (the host was unreachable when this was written): §7.2/§7.3
(funder identifier and its type), §7.5 (award URI), §7.6 (award title), §43.6 (quality) and
§43.10 (foreign key).
"""

import logging
import sys

from lxml import etree

from django.conf import settings

logger = logging.getLogger(__name__)

BONARES_NAMESPACE = "http://www.bonares.de/gmd"

# The profile the BonaRes records validate against. n.b. *not* gmd.xsd: the bnr elements
# are an extension, which is why this is a separate output schema at all.
BONARES_SCHEMA_LOCATION = "https://web.bonares.de/md_schema/apiso/apiso.xsd"

# pycsw reads ``NAMESPACE`` off the module to register it and to list it in GetCapabilities.
NAMESPACE = BONARES_NAMESPACE

_GMD = "http://www.isotc211.org/2005/gmd"
_GCO = "http://www.isotc211.org/2005/gco"
_XSI = "http://www.w3.org/2001/XMLSchema-instance"

GMD_IDENTIFICATION = f"{{{_GMD}}}MD_DataIdentification"
BNR_IDENTIFICATION = f"{{{BONARES_NAMESPACE}}}MD_DataIdentification"
GMD_HIERARCHY_LEVEL = f"{{{_GMD}}}hierarchyLevel"

# Serialise our elements with the conventional ``bnr`` prefix rather than lxml's
# generated ``ns0``. The ISO template already declares gmd/gco/... itself.
etree.register_namespace("bnr", BONARES_NAMESPACE)


def _text_element(parent, tag, value):
    """Append ``<tag><gco:CharacterString>value</gco:CharacterString></tag>``.

    BonaRes wraps every free-text value in ``gco:CharacterString``, exactly like ISO.
    """
    element = etree.SubElement(parent, f"{{{BONARES_NAMESPACE}}}{tag}")
    code = etree.SubElement(element, f"{{{_GCO}}}CharacterString")
    code.text = value
    return element


def resource_columns(resource):
    """The visible attribute columns of ``resource`` as BonaRes §43 dicts.

    Delegates to the ``zalf_attribute_columns`` template tag so the mapping (mandatory
    fallbacks, controlled ``dataType`` list, hidden attributes) has one implementation.
    """
    from geonode.catalogue.templatetags.zalf_data_schema import zalf_attribute_columns

    return zalf_attribute_columns(resource)


def resource_fundings(resource):
    """Funding references of ``resource`` as plain dicts, ready to render."""
    manager = getattr(resource, "fundings", None)
    if manager is None:
        return []

    try:
        rows = manager.select_related("organization").all()
    except AttributeError:
        logger.debug("fundings is not a manager on %s", resource)
        return []

    fundings = []
    for funding in rows:
        organisation = getattr(funding, "organization", None)
        funder_name = (getattr(organisation, "organization", None) or "").strip()
        award_number = (getattr(funding, "award_number", None) or "").strip()
        if not funder_name and not award_number:
            continue
        fundings.append({"funder_name": funder_name, "award_number": award_number})
    return fundings


def _parent_identifier(resource):
    """UUID of the series (data collection) that aggregates ``resource``, if any.

    Imported lazily: the ZALF catalogue helpers themselves import from
    ``geonode.catalogue``, so a module-level import would be circular.
    """
    from geonode.layers.models import Dataset
    from geonode.zalf.catalogue import owning_series

    # owning_series() is defined for datasets: MapLayer.dataset is a FK to Dataset, so a
    # map or document has no member rows to look up.
    if not isinstance(resource, Dataset):
        return None

    try:
        series = owning_series(resource).first()
    except Exception:
        logger.exception("Could not resolve the owning series of resource %s", resource.pk)
        return None
    return series.uuid if series is not None else None


def _append_parent_identifier(root, parent_uuid):
    """Insert ``gmd:parentIdentifier`` in schema order.

    ``MD_Metadata`` is a sequence: parentIdentifier sits between ``characterSet`` and
    ``hierarchyLevel``. Appending it at the end would be schema-invalid.
    """
    element = etree.Element(f"{{{_GMD}}}parentIdentifier")
    code = etree.SubElement(element, f"{{{_GCO}}}CharacterString")
    code.text = parent_uuid

    hierarchy_level = root.find(GMD_HIERARCHY_LEVEL)
    if hierarchy_level is not None:
        root.insert(root.index(hierarchy_level), element)
    else:  # pragma: no cover - every rendered record has a hierarchyLevel
        root.append(element)


def _funding_element(funding):
    reference = etree.Element(f"{{{BONARES_NAMESPACE}}}fundingReference")
    md_funding = etree.SubElement(reference, f"{{{BONARES_NAMESPACE}}}MD_FundingReference")

    if funding["funder_name"]:
        _text_element(md_funding, "funderName", funding["funder_name"])
    if funding["award_number"]:
        _text_element(md_funding, "awardNumber", funding["award_number"])
    return reference


def _data_schema_element(columns):
    from geonode.catalogue.templatetags.zalf_data_schema import NO_SPECIFICATION

    schema = etree.Element(f"{{{BONARES_NAMESPACE}}}dataSchema")
    md_schema = etree.SubElement(schema, f"{{{BONARES_NAMESPACE}}}MD_DataSchema")

    for column in columns:
        column_element = etree.SubElement(md_schema, f"{{{BONARES_NAMESPACE}}}column")
        md_column = etree.SubElement(column_element, f"{{{BONARES_NAMESPACE}}}MD_Column")

        # §43 sequence. Optional elements are omitted entirely rather than emitted empty.
        _text_element(md_column, "name", column["name"])
        if column["long_name"]:
            _text_element(md_column, "longName", column["long_name"])
        _text_element(md_column, "description", column["description"])
        if column["unit"]:
            _text_element(md_column, "unit", column["unit"])
        if column["method"]:
            _text_element(md_column, "method", column["method"])
        _text_element(md_column, "dataType", column["data_type"])

        # §43.8 and §43.9 are mandatory, and GeoNode has no equivalent field.
        _text_element(md_column, "domain", NO_SPECIFICATION)
        _text_element(md_column, "missingValue", NO_SPECIFICATION)

    return schema


def build_bonares_record(resource):
    """Render ``resource`` as the BonaRes profile, as an lxml element.

    The ISO document comes from ``CATALOG_METADATA_TEMPLATE`` -- i.e. the same GDI-DE
    record every other consumer gets -- and is then extended. The stored
    ``metadata_xml`` is not touched.
    """
    from geonode.catalogue import get_catalogue

    template = settings.CATALOG_METADATA_TEMPLATE
    raw = get_catalogue().catalogue.csw_gen_xml(resource, template)

    root = etree.fromstring(
        raw.encode("utf-8") if isinstance(raw, str) else raw,
        parser=etree.XMLParser(remove_blank_text=True),
    )
    root.set(f"{{{_XSI}}}schemaLocation", f"{BONARES_NAMESPACE} {BONARES_SCHEMA_LOCATION}")

    parent_uuid = _parent_identifier(resource)
    if parent_uuid:
        _append_parent_identifier(root, parent_uuid)

    columns = resource_columns(resource)
    fundings = resource_fundings(resource)

    for identification in root.iter(GMD_IDENTIFICATION):
        identification.tag = BNR_IDENTIFICATION
        for funding in fundings:
            identification.append(_funding_element(funding))
        if columns:
            identification.append(_data_schema_element(columns))

    return root


def write_record(result, esn, context, url=None):
    """pycsw output-schema hook: return the record as a BonaRes lxml element.

    ``result`` is a pycsw record, not a Django object, so the resource is looked up by the
    UUID pycsw knows as ``pycsw:Identifier``.
    """
    from pycsw.core import util

    from geonode.base.models import ResourceBase

    identifier = util.getqattr(result, context.md_core_model["mappings"]["pycsw:Identifier"])
    resource = ResourceBase.objects.filter(uuid=identifier).first()
    if resource is None:
        # Should be impossible: pycsw reads the same rows. Failing loudly beats serving a
        # record that silently belongs to nothing.
        raise RuntimeError(f"BonaRes output: no ResourceBase for pycsw identifier {identifier!r}")

    return build_bonares_record(resource.get_real_instance())


def register_outputschema(csw):
    """Teach an initialised pycsw ``Csw`` instance about the BonaRes schema.

    pycsw builds its output-schema list from ``csw.outputschemas`` in ``dispatch()``, so
    registering here both accepts ``outputschema=...`` and lists it in GetCapabilities.
    Called from the two places that construct ``Csw``: the HTTP CSW view and the
    in-process dispatcher.
    """
    csw.outputschemas[BONARES_NAMESPACE] = sys.modules[__name__]
