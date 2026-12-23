#########################################################################
#
# Copyright (C) 2023 Open Source Geospatial Foundation - all rights reserved
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <http://www.gnu.org/licenses/>.
#
#########################################################################

import logging

from django.utils.translation import gettext_lazy as _
from django.contrib.auth import get_user_model
from django.db.models import Count
from django.db.models import F
from django.db.models import Q

from geonode.facets.models import FacetProvider, DEFAULT_FACET_PAGE_SIZE, FACET_TYPE_USER
from geonode.people import Roles

logger = logging.getLogger(__name__)


def get_display_name(record):
    first_name = (
        record.get("first_name") or record.get("owner__first_name") or record.get("contacts__first_name") or ""
    ).strip()
    last_name = (
        record.get("last_name") or record.get("owner__last_name") or record.get("contacts__last_name") or ""
    ).strip()
    full_name = " ".join(part for part in [first_name, last_name] if part)
    return full_name or record.get("username") or record.get("owner__username") or record.get("contacts__username")


class OwnerFacetProvider(FacetProvider):
    """
    Implements faceting for users owner of the resources
    """

    @property
    def name(self) -> str:
        return "owner"

    def get_info(self, lang="en", **kwargs) -> dict:
        return {
            "name": "owner",
            "filter": "filter{owner.pk.in}",
            "label": _("Owner"),
            "type": FACET_TYPE_USER,
        }

    def get_facet_items(
        self,
        queryset=None,
        start: int = 0,
        end: int = DEFAULT_FACET_PAGE_SIZE,
        lang="en",
        topic_contains: str = None,
        keys: set = {},
        **kwargs,
    ) -> (int, list):
        logger.debug("Retrieving facets for OWNER")

        # zalf-rdm/geonode#863: NOT `queryset or <fallback>`. A Django queryset is
        # falsy when it is *empty*, so on a catalogue with no visible resources the
        # `or` substituted a User queryset and the `.values("owner"|"contacts")`
        # below then raised FieldError -> HTTP 500 on /api/v2/facets/{owner,author}.
        # Guard on None explicitly, and fall back to an empty ResourceBase queryset
        # (the model every other provider is handed) rather than a User one.
        if queryset is None:
            from geonode.base.models import ResourceBase

            queryset = ResourceBase.objects.none()
        q = queryset

        if topic_contains:
            q = q.filter(
                Q(owner__username__icontains=topic_contains)
                | Q(owner__first_name__icontains=topic_contains)
                | Q(owner__last_name__icontains=topic_contains)
            )

        if keys:
            logger.debug("Filtering by keys %r", keys)
            q = q.filter(owner__in=keys)

        q = (
            q.values("owner", "owner__username", "owner__first_name", "owner__last_name")
            .annotate(count=Count("owner"))
            .order_by("-count")
        )

        cnt = q.count()

        logger.info("Found %d facets for %s", cnt, self.name)
        logger.debug(" ---> %s\n\n", q.query)
        logger.debug(" ---> %r\n\n", q.all())

        topics = [
            {
                "key": r["owner"],
                "label": get_display_name(r),
                "count": r["count"],
            }
            for r in q[start:end]
        ]

        return cnt, topics

    def get_topics(self, keys: list, lang="en", **kwargs) -> list:
        q = get_user_model().objects.filter(id__in=keys).values("id", "username", "first_name", "last_name")

        logger.debug(" ---> %s\n\n", q.query)
        logger.debug(" ---> %r\n\n", q.all())

        return [
            {
                "key": r["id"],
                "label": get_display_name(r),
            }
            for r in q.all()
        ]

    @classmethod
    def register(cls, registry, **kwargs) -> None:
        registry.register_facet_provider(OwnerFacetProvider(**kwargs))


class AuthorFacetProvider(FacetProvider):
    """
    Implements faceting for metadata authors of the resources.
    """

    @property
    def name(self) -> str:
        return "author"

    def get_info(self, lang="en", **kwargs) -> dict:
        return {
            "name": "author",
            "filter": "filter{author.pk.in}",
            "label": _("Authors"),
            "type": FACET_TYPE_USER,
        }

    def get_facet_items(
        self,
        queryset=None,
        start: int = 0,
        end: int = DEFAULT_FACET_PAGE_SIZE,
        lang="en",
        topic_contains: str = None,
        keys: set = {},
        **kwargs,
    ) -> (int, list):
        logger.debug("Retrieving facets for AUTHOR")

        # zalf-rdm/geonode#863: NOT `queryset or <fallback>`. A Django queryset is
        # falsy when it is *empty*, so on a catalogue with no visible resources the
        # `or` substituted a User queryset and the `.values("owner"|"contacts")`
        # below then raised FieldError -> HTTP 500 on /api/v2/facets/{owner,author}.
        # Guard on None explicitly, and fall back to an empty ResourceBase queryset
        # (the model every other provider is handed) rather than a User one.
        if queryset is None:
            from geonode.base.models import ResourceBase

            queryset = ResourceBase.objects.none()

        # zalf-rdm/geonode#965: go through the ContactRole rows of *this* resource, not
        # `contacts__contactrole__role`. The reverse join resolves the role among that user's
        # ContactRole rows anywhere, so a user who is only a processor somewhere was counted --
        # and listed -- as an author, with an inflated count. The aliases below keep the
        # `username` / `first_name` / `last_name` keys get_display_name() reads.
        q = queryset.filter(contactrole__role=Roles.METADATA_AUTHOR.role_value)

        if topic_contains:
            q = q.filter(
                Q(contactrole__contact__username__icontains=topic_contains)
                | Q(contactrole__contact__first_name__icontains=topic_contains)
                | Q(contactrole__contact__last_name__icontains=topic_contains)
            )

        if keys:
            logger.debug("Filtering by keys %r", keys)
            q = q.filter(contactrole__contact__in=keys)

        q = (
            q.annotate(
                contact=F("contactrole__contact"),
                username=F("contactrole__contact__username"),
                first_name=F("contactrole__contact__first_name"),
                last_name=F("contactrole__contact__last_name"),
            )
            .values("contact", "username", "first_name", "last_name")
            .annotate(count=Count("contact", distinct=True))
            .order_by("-count")
        )

        cnt = q.count()

        logger.info("Found %d facets for %s", cnt, self.name)
        logger.debug(" ---> %s\n\n", q.query)
        logger.debug(" ---> %r\n\n", q.all())

        topics = [
            {
                "key": r["contact"],
                "label": get_display_name(r),
                "count": r["count"],
            }
            for r in q[start:end]
        ]

        return cnt, topics

    def get_topics(self, keys: list, lang="en", **kwargs) -> list:
        q = get_user_model().objects.filter(id__in=keys).values("id", "username", "first_name", "last_name")

        logger.debug(" ---> %s\n\n", q.query)
        logger.debug(" ---> %r\n\n", q.all())

        return [
            {
                "key": r["id"],
                "label": get_display_name(r),
            }
            for r in q.all()
        ]

    @classmethod
    def register(cls, registry, **kwargs) -> None:
        registry.register_facet_provider(AuthorFacetProvider(**kwargs))
