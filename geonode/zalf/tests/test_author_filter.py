"""
Regression test for the Authors catalogue filter (zalf-rdm/geonode#965).

`AuthorFacetProvider` advertises `filter{author.pk.in}`, but ResourceBaseSerializer
declares `author` as a ContactRoleField and ResourceBase.metadata_author is a Python
property over contacts/ContactRole rather than a column. dynamic-rest could not rewrite
the filter into an ORM path, so every click on an author in the catalogue sidebar answered
"metadata_author is not a valid field for ResourceBase" (HTTP 500) -- on
`/api/v2/resources` as well as on the facet endpoints, which prefilter through the same
viewset (facets/views.py: `_prefilter_topics`).

AuthorFilter (geonode/base/api/filters.py) now translates the params into a lookup on the
contacts relation, restricted to the metadata author role.

Kept in the fork's own test package rather than appended to geonode/base/api/tests.py, so
the upstream test module stays untouched.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from geonode.base.populate_test_data import create_single_dataset


class TestAuthorFilter(TestCase):
    def setUp(self):
        User = get_user_model()
        self.author = User.objects.create_user("frank", password="frank", first_name="Frank", last_name="Ewert")
        self.second_author = User.objects.create_user("ada", password="ada", first_name="Ada", last_name="Lovelace")
        self.processor = User.objects.create_user("proc", password="proc")

        self.authored = create_single_dataset("authored_by_frank")
        self.authored.metadata_author = [self.author]

        self.also_authored = create_single_dataset("authored_by_ada")
        self.also_authored.metadata_author = [self.second_author]

        # The same user, but in a role that is not the metadata author.
        self.other_role = create_single_dataset("frank_is_processor")
        self.other_role.processor = [self.author]

        # A user that is a contact of a resource without ever being an author.
        self.never_an_author = create_single_dataset("proc_is_processor")
        self.never_an_author.processor = [self.processor]

        self.assertTrue(self.client.login(username="admin", password="admin"))

    def _pks(self, query):
        response = self.client.get(f"{reverse('base-resources-list')}?{query}")
        self.assertEqual(response.status_code, 200, response.content[:500])
        # pk is a CharField on ResourceBaseSerializer
        return sorted(int(resource["pk"]) for resource in response.json()["resources"])

    def test_filter_by_author_pk_in(self):
        self.assertEqual(
            self._pks(f"filter{{author.pk.in}}={self.author.pk}"),
            [self.authored.pk],
        )

    def test_filter_by_metadata_author_pk_in(self):
        # upstream's name for the same contacts
        self.assertEqual(
            self._pks(f"filter{{metadata_author.pk.in}}={self.author.pk}"),
            [self.authored.pk],
        )

    def test_filter_by_author_equality(self):
        self.assertEqual(
            self._pks(f"filter{{author}}={self.author.pk}"),
            [self.authored.pk],
        )

    def test_repeated_params_or_together(self):
        self.assertEqual(
            self._pks(f"filter{{author.pk.in}}={self.author.pk}&filter{{author.pk.in}}={self.second_author.pk}"),
            sorted([self.authored.pk, self.also_authored.pk]),
        )

    def test_only_the_metadata_author_role_matches(self):
        # `frank` is the processor of one resource; that resource must not be returned.
        self.assertNotIn(self.other_role.pk, self._pks(f"filter{{author.pk.in}}={self.author.pk}"))

    def test_unknown_author_matches_nothing(self):
        self.assertEqual(self._pks(f"filter{{author.pk.in}}={self.processor.pk}"), [])

    def test_author_facet_prefilter_does_not_500(self):
        # facets/views.py reuses ResourceBaseViewSet, so the same params arrive here.
        response = self.client.get(f"{reverse('get_facet', args=['author'])}?filter{{author.pk.in}}={self.author.pk}")
        self.assertEqual(response.status_code, 200, response.content[:500])
        self.assertEqual([item["key"] for item in response.json()["topics"]["items"]], [self.author.pk])

    def test_facet_lists_authors_only_and_counts_authorships(self):
        # The provider used to read the role off `contacts__contactrole__role`, which resolves
        # the role among that user's ContactRole rows anywhere: `frank` was counted twice (author
        # of one resource, processor of another) and `proc`, who is never an author, was listed.
        response = self.client.get(reverse("get_facet", args=["author"]))
        self.assertEqual(response.status_code, 200, response.content[:500])
        counts = {item["key"]: item["count"] for item in response.json()["topics"]["items"]}
        self.assertEqual(counts, {self.author.pk: 1, self.second_author.pk: 1})

    def test_params_are_consumed_before_dynamic_rest(self):
        # Popping must not leak into a second call on the same request (e.g. a viewset
        # that filters twice); the params are simply gone, never half applied.
        from geonode.base.api.filters import AuthorFilter
        from geonode.base.models import ResourceBase
        from django.test import RequestFactory

        request = RequestFactory().get(f"/api/v2/resources?filter{{author.pk.in}}={self.author.pk}")
        queryset = ResourceBase.objects.all()
        filtered = AuthorFilter().filter_queryset(request, queryset, view=None)
        self.assertEqual(list(filtered.values_list("pk", flat=True)), [self.authored.pk])
        self.assertEqual(request.GET, {})
