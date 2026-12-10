"""Attribute-table metadata for the BonaRes output schema (``bnr:dataSchema``).

Implements BonaRes metadata schema 1.0, element **43 "Attributes"** (see
https://tools.bonares.de/media/bonares_series/BonaRes-5PGG-8YRP.pdf §43, and the XML
instance at https://maps.bonares.de/finder/resources/dataform/xml/). GeoNode already keeps
this data dictionary per dataset in ``layers.Attribute``; none of it reaches CSW otherwise.

Used by ``geonode/catalogue/backends/bonares.py``. It cannot go into the default ISO record:
``gmd:MD_DataIdentification`` is a closed ``xs:sequence``, so ``bnr:dataSchema`` there makes
the document invalid against ``gmd.xsd``. See issue #919.

The spec's obligations and how they map onto GeoNode fields:

===  ==============  ==========  =====================================================
ID   Element         Obligation  Source
===  ==============  ==========  =====================================================
43.1 name            mandatory   Attribute.attribute (the field name in WFS/GeoJSON)
43.2 longName        optional    Attribute.attribute_label
43.3 description     mandatory   Attribute.description  (falls back to the label/name)
43.4 unit            optional    Attribute.attribute_unit
43.5 method          optional    Attribute.attribute_method
43.6 quality         optional    no GeoNode equivalent -> omitted
43.7 dataType        mandatory   Attribute.attribute_type, mapped to the controlled list
43.8 domain          mandatory   no GeoNode equivalent -> "no specification"
43.9 missingValue    mandatory   no GeoNode equivalent -> "no specification"
43.10 foreignKey     optional    no GeoNode equivalent -> omitted
===  ==============  ==========  =====================================================

Fields the spec makes mandatory but GeoNode has no data for are emitted with the spec's own
"no specification" wording rather than omitted: a missing element breaks consumers that
require [1], an explicit placeholder does not.
"""

import logging

from django import template

logger = logging.getLogger(__name__)

register = template.Library()

# §43.7 controlled list. GeoNode stores XSD/WFS types ("xsd:int", "xsd:double",
# "xsd:dateTime", ...), which map onto these five values.
_DATA_TYPE_MAP = {
    "string": "Text",
    "char": "Text",
    "text": "Text",
    "int": "Numerical",
    "integer": "Numerical",
    "short": "Numerical",
    "long": "Numerical",
    "float": "Numerical",
    "double": "Numerical",
    "decimal": "Numerical",
    "number": "Numerical",
    "boolean": "Boolean",
    "bool": "Boolean",
    "date": "Date",
    "datetime": "Date",
    "time": "Time",
}

# The spec's placeholder for "nothing to say" (§43.8, §43.9).
NO_SPECIFICATION = "no specification"


def bona_res_data_type(attribute_type):
    """Map a GeoNode attribute type onto the §43.7 controlled list."""
    value = (attribute_type or "").strip().lower()
    if value.startswith("xsd:"):
        value = value[4:]

    # Geometry columns are not covered by the controlled list; they are not attribute
    # values a consumer can query, so they are reported as Text rather than omitted.
    return _DATA_TYPE_MAP.get(value, "Text")


@register.simple_tag
def zalf_attribute_columns(resource):
    """Visible attributes of a dataset as BonaRes §43 column dicts.

    Only ``Dataset`` instances have an attribute table; anything else returns ``[]`` so the
    caller can guard the whole block. Hidden attributes are skipped: they are excluded from
    WFS/feature output, so publishing them would describe data a consumer cannot see.
    """
    if getattr(resource, "resource_type", None) != "dataset":
        return []

    attributes = getattr(resource, "attribute_set", None)
    if attributes is None:
        return []

    try:
        rows = attributes.all()
    except AttributeError:
        logger.debug("attribute_set is not a manager on %s", resource)
        return []

    columns = []
    for attr in rows:
        if not getattr(attr, "visible", True):
            continue

        name = (getattr(attr, "attribute", None) or "").strip()
        if not name:
            continue

        label = (getattr(attr, "attribute_label", None) or "").strip()
        description = (getattr(attr, "description", None) or "").strip()

        columns.append(
            {
                "name": name,
                # 43.2: omit rather than emit an empty element.
                "long_name": label,
                # 43.3 is mandatory; fall back to whatever is human readable.
                "description": description or label or name,
                "unit": (getattr(attr, "attribute_unit", None) or "").strip(),
                "method": (getattr(attr, "attribute_method", None) or "").strip(),
                "data_type": bona_res_data_type(getattr(attr, "attribute_type", None)),
            }
        )

    return columns
