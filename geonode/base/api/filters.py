#########################################################################
#
# Copyright (C) 2020 OSGeo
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
import ast
import logging
import operator
from distutils.util import strtobool
from functools import reduce
from itertools import groupby

from rest_framework.filters import SearchFilter, BaseFilterBackend

from django.core.exceptions import FieldDoesNotExist
from django.db import models
from django.db.models import Exists, OuterRef, Subquery
from django.db.models.constants import LOOKUP_SEP

from geonode.base.models import ContactRole, ThesaurusKeyword
from geonode.favorite.models import Favorite
from geonode.people import Roles
from geonode.base.bbox_utils import filter_bbox

logger = logging.getLogger(__name__)


class DynamicSearchFilter(SearchFilter):
    def get_search_fields(self, view, request):
        return request.GET.getlist("search_fields", [])

    def _relation_root(self, queryset, search_field):
        """Return the first relation traversed by a dynamic search field."""
        field_name = str(search_field)
        if field_name and field_name[0] in self.lookup_prefixes:
            field_name = field_name[1:]
        root = field_name.split(LOOKUP_SEP, 1)[0]
        try:
            field = queryset.model._meta.get_field(root)
        except FieldDoesNotExist:
            return None
        return root if field.is_relation else None

    def filter_queryset(self, request, queryset, view):
        """
        Search related field groups with independent EXISTS clauses.

        DRF's default SearchFilter puts all related lookups in one subquery. When
        a resource search spans contacts, keywords, projects, and funding, those
        joins multiply each other before duplicate elimination. A correlated
        subquery per relation keeps the same OR-across-fields and AND-across-terms
        semantics without building that Cartesian intermediate result.
        """
        search_fields = self.get_search_fields(view, request)
        search_terms = self.get_search_terms(request)

        if not search_fields or not search_terms:
            return queryset

        direct_lookups = []
        related_lookups = {}
        for search_field in search_fields:
            orm_lookup = self.construct_search(str(search_field), queryset)
            relation_root = self._relation_root(queryset, search_field)
            if relation_root:
                related_lookups.setdefault(relation_root, []).append(orm_lookup)
            else:
                direct_lookups.append(orm_lookup)

        for term_index, term in enumerate(search_terms):
            conditions = [models.Q(**{lookup: term}) for lookup in direct_lookups]
            for relation_index, lookups in enumerate(related_lookups.values()):
                related_condition = reduce(
                    operator.or_,
                    (models.Q(**{lookup: term}) for lookup in lookups),
                )
                related_queryset = queryset.model._default_manager.filter(pk=OuterRef("pk")).filter(related_condition)
                alias = f"_dynamic_search_{term_index}_{relation_index}"
                queryset = queryset.alias(**{alias: Exists(related_queryset)})
                conditions.append(models.Q(**{alias: True}))
            queryset = queryset.filter(reduce(operator.or_, conditions))

        return queryset


class ExtentFilter(BaseFilterBackend):
    """
    Filter that only allows users to see their own objects.
    """

    def filter_queryset(self, request, queryset, view):
        if request.query_params.get("extent"):
            return filter_bbox(queryset, request.query_params.get("extent"))
        return queryset


class TKeywordsFilter(BaseFilterBackend):
    """
    TKeywords are a ManyToMany relation but DREST can't handle AND filtering the way we need.
    When the filter has more than one tkeyword, DREST by default will return Resources associated at least to one
    of the keywords.
    """

    def filter_queryset(self, request, queryset, view):
        # we must make the GET mutable since in the filters, some queryparams are popped
        request.GET._mutable = True
        try:
            return (
                self.filter_queryset_GROUP(request, queryset, view)
                if "force_and" not in request.GET
                else self.filter_queryset_AND(request, queryset, view)
            )
        finally:
            request.GET._mutable = False

    def filter_queryset_AND(self, request, queryset, view):
        """
        This implementation requires all the tkeywords to be assigned to the Resource
        """
        for v in request.GET.pop("filter{tkeywords}", []):
            queryset = queryset.filter(tkeywords__id=v)
        return queryset

    def filter_queryset_GROUP(self, request, queryset, view):
        """
        This implementation requires that at least one tkeyword for each thesaurus is assigned to the Resource
        """
        if tklist := request.GET.pop("filter{tkeywords}", None):
            if len(tklist) == 1:
                # if there's only one filtering keyword we don't need to tell to which thesaurus it belongs to
                return queryset.filter(tkeywords__id=tklist[0])

            tkinfo = (
                ThesaurusKeyword.objects.filter(id__in=tklist).values("id", "thesaurus__id").order_by("thesaurus__id")
            )

            for t, tk in groupby(tkinfo, lambda r: r["thesaurus__id"]):
                tklist_by_t = [x["id"] for x in tk]
                logger.info("Filtering by %s - %r keywords", t, tklist_by_t)
                queryset = queryset.filter(tkeywords__id__in=tklist_by_t)

        return queryset


class AuthorFilter(BaseFilterBackend):
    """
    Apply `filter{author...}` against the ContactRole rows of a resource.

    ResourceBaseSerializer declares `author` -- and upstream's `metadata_author` -- as a
    ContactRoleField, and ResourceBase.metadata_author is a Python property over
    contacts/ContactRole rather than a column. DynamicFilterBackend therefore cannot rewrite
    the filter into an ORM path and the request dies with "metadata_author is not a valid field
    for ResourceBase" (HTTP 500, zalf-rdm/geonode#965). The params are popped before it runs,
    the same way TKeywordsFilter handles filter{tkeywords}.

    The lookup goes through ContactRole rather than `contacts__contactrole__role`: the latter
    resolves the role among *that user's* ContactRole rows anywhere, so the same filter also
    matched resources where the user holds a different role. Matching on a subquery of the
    through model keeps both conditions on the same (resource, contact) pair.

    Only the positive forms the facets emit are handled: `filter{author.pk.in}` as advertised
    by AuthorFacetProvider, and the bare `filter{author}` equality form.
    """

    # Both names address the same contacts; `author` is this fork's, `metadata_author` upstream's.
    FIELDS = ("author", "metadata_author")
    SHAPES = ("{}.pk.in", "{}")
    ROLE = Roles.METADATA_AUTHOR.role_value

    def filter_queryset(self, request, queryset, view):
        # we must make the GET mutable since the params are popped
        request.GET._mutable = True
        try:
            values = []
            for field in self.FIELDS:
                for shape in self.SHAPES:
                    values.extend(request.GET.pop(f"filter{{{shape.format(field)}}}", []))
        finally:
            request.GET._mutable = False

        pks = set()
        for value in values:
            try:
                pks.add(int(str(value).strip()))
            except ValueError:
                # not a user pk, so it cannot match one
                logger.info("Ignoring non numeric author filter value %r", value)
        if not pks:
            return queryset

        return queryset.filter(pk__in=ContactRole.objects.filter(role=self.ROLE, contact_id__in=pks).values("resource"))


class FavoriteFilter(BaseFilterBackend):
    """
    Filter that only allows users to see their own objects.
    """

    def filter_queryset(self, request, queryset, _):
        if strtobool(request.query_params.get("favorite", "False")):
            c_types = list({r.polymorphic_ctype.model for r in queryset})
            return queryset.filter(
                pk__in=Subquery(
                    Favorite.objects.values_list("object_id", flat=True)
                    .filter(user=request.user)
                    .filter(content_type__model__in=c_types)
                )
            )
        return queryset


class FacetVisibleResourceFilter(BaseFilterBackend):
    """
    Return Only elements that have a resource assigned.
    """

    def filter_queryset(self, request, queryset, _):
        _filter = {}

        _with_resources = ast.literal_eval(request.GET.get("with_resources", "False"))

        if _with_resources:
            _filter["id__in"] = [_facet.id for _facet in queryset if _facet.resourcebase_set.exists()]
        elif "with_resources" in request.GET and not _with_resources:
            # check that the facet has been passed and is false
            _filter["id__in"] = [_facet.id for _facet in queryset if not _facet.resourcebase_set.exists()]

        return queryset.filter(**_filter)


class AdvertisedFilter(BaseFilterBackend):
    def filter_queryset(self, request, queryset, view):
        # advertised
        # if superuser, all resources will be visible, otherwise only the advertised one and
        # the resource which the user is owner will be returned

        if getattr(view, "action", None) == "retrieve":
            return queryset

        user = request.user
        try:
            _filter = request.query_params.get("advertised", "None")
            advertised = strtobool(_filter) if _filter.lower() != "all" else "all"
        except Exception:
            advertised = None

        if advertised == "all":
            pass
        elif advertised is not None:
            queryset = queryset.filter(advertised=advertised)
        else:
            is_admin = user.is_superuser if user and user.is_authenticated else False
            if not is_admin and user and not user.is_anonymous:
                queryset = (queryset.filter(advertised=True) | queryset.filter(owner=user)).distinct()
            elif not user or user.is_anonymous:
                queryset = queryset.filter(advertised=True)

        return queryset
