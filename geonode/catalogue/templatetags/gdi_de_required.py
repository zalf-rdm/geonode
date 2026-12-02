"""Template tags for GDI-DE required elements that GeoNode does not guarantee.

Kept beside `gdi_de.py` because both encode the same thing: rules the GDI-DE testsuite
enforces and that a stock GeoNode profile can leave empty.
"""

import logging

from django import template
from django.conf import settings

logger = logging.getLogger(__name__)

register = template.Library()

# GDI-DE requires a non-empty gmd:contact/organisationName. A GeoNode profile may have no
# organisation set (the default `admin` account never does), so fall back to the instance's
# own organisation -- the same value pycsw publishes as the catalogue's provider.
DEFAULT_ORGANISATION = "Leibniz Centre for Agricultural Landscape Research (ZALF) e. V."


@register.simple_tag
def get_responsible_organisation(profile) -> str:
    """Organisation name for a profile, never empty.

    Prefers the profile's own organisation, then its group/organisation, then the
    instance-wide PYCSW_ORGANIZATION, then a ZALF default.
    """
    for candidate in (
        getattr(profile, "organization", None),
        getattr(getattr(profile, "organization", None), "title", None),
        getattr(settings, "DEFAULT_ORGANIZATION", None),
    ):
        if candidate and str(candidate).strip():
            return str(candidate).strip()

    return DEFAULT_ORGANISATION
