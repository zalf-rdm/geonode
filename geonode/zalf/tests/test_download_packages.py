"""
Tests for map download packages (zalf-rdm/geonode#659).

The packages are built and stored as LocalAssets here (no S3 bucket configured);
the S3 handler is tested on its own against a mocked boto3 client, since moto is
not a dependency and real providers (Hetzner) are smoke-tested by hand.
"""

import base64
import datetime
import hashlib
import io
import os
import shutil
import tempfile
import unittest
import zipfile
from unittest import mock

import requests
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from geonode.assets.utils import copy_assets_and_links, create_asset_and_link, get_default_asset
from geonode.base.enumerations import SOURCE_TYPE_REMOTE
from geonode.base.models import Link, LinkedResource, ResourceBase
from geonode.base.populate_test_data import create_single_dataset, create_single_doc
from geonode.documents.models import Document
from geonode.layers.models import Dataset
from geonode.maps.models import Map, MapLayer
from geonode.zalf import download_package_checks as checks
from geonode.zalf import download_packages
from geonode.zalf import external_data
from geonode.zalf.api.serializer import PublishSerializer
from geonode.zalf.api.views import _build_public_perm_spec
from geonode.zalf.models import DownloadPackage, S3Asset
from geonode.zalf.s3_assets import S3AssetDownloadHandler, S3AssetHandler

User = get_user_model()

ENV = {
    "RESOURCE_PUBLISHING": False,
    "ADMIN_MODERATE_UPLOADS": False,
    # Nothing is public unless a test publishes it, as the workflow does.
    "DEFAULT_ANONYMOUS_VIEW_PERMISSION": False,
    "DEFAULT_ANONYMOUS_DOWNLOAD_PERMISSION": False,
    "KEYCLOAK_SSO_ENABLED": False,
    "ZALF_DOWNLOAD_S3_BUCKET": "",
    "ZALF_DOWNLOAD_PACKAGE_ENABLED": True,
}

# A fixed timestamp for mocked S3 listings, which the report formats as a date.
NOW = datetime.datetime(2026, 11, 10, 12, 0, tzinfo=datetime.timezone.utc)


def basic_auth(username, password="pw"):
    token = base64.b64encode(f"{username}:{password}".encode()).decode()
    return {"HTTP_AUTHORIZATION": f"Basic {token}"}


def publish(resource):
    """What the publication workflow does to a resource's permissions."""
    ResourceBase.objects.filter(pk=resource.pk).update(is_published=True, is_approved=True)
    resource.refresh_from_db()
    resource.set_permissions(_build_public_perm_spec(resource))


def fake_response(body=b"x,y\n1,2\n", status=200, headers=None, chunks=None):
    """A requests response double shaped like the ones external_data consumes."""
    response = mock.MagicMock()
    response.status_code = status
    response.headers = {"Content-Type": "text/csv", "Content-Length": str(len(body))}
    response.headers.update(headers or {})
    response.iter_content.return_value = [body] if chunks is None else chunks
    # No socket: the peer re-check is best effort and has to tolerate that.
    response.raw = None
    return response


def safe_dns(address="93.184.216.34"):
    """
    DNS patched to one public address.

    93.184.216.34 rather than 192.0.2.1: TEST-NET-1 is reserved, so the
    validator would rightly refuse it and the test would pass for the wrong reason.
    """
    return mock.patch.object(external_data.socket, "getaddrinfo", return_value=[(2, 1, 6, "", (address, 443))])


class PackageTestBase(TestCase):
    fixtures = ["initial_data.json", "group_test_data.json", "default_oauth_apps.json"]

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.build_root = os.path.join(self.tmp, "builds")
        self.settings_override = override_settings(**ENV, ZALF_DOWNLOAD_PACKAGE_BUILD_ROOT=self.build_root)
        self.settings_override.enable()
        self.owner = User.objects.create_user("pkg-owner", "o@example.test", "pw")
        self.admin = User.objects.create_superuser("pkg-admin", "a@example.test", "pw")
        self.map = Map.objects.create(owner=self.owner, title="Soil Collection")
        self.map.set_default_permissions()

    def tearDown(self):
        for package in DownloadPackage.objects.select_related("asset"):
            if package.asset_id:
                package.asset.get_real_instance().delete()
        self.settings_override.disable()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def file(self, name, content=b"data"):
        directory = tempfile.mkdtemp(dir=self.tmp)
        path = os.path.join(directory, name)
        with open(path, "wb") as target:
            target.write(content)
        return path

    def dataset(self, name, files=None):
        dataset = create_single_dataset(name, owner=self.owner)
        MapLayer.objects.create(map=self.map, dataset=dataset, name=dataset.alternate)
        if files:
            create_asset_and_link(dataset, self.owner, files, title="Original", clone_files=False)
        return dataset

    def document(self, name):
        # create_single_doc stores the document's file as its asset, as an upload does.
        document = create_single_doc(name, owner=self.owner)
        LinkedResource.objects.create(source=self.map, target=document)
        return document

    def remote_dataset(self, name, ows_url="https://data.example.test/geoserver/ows"):
        """A harvested dataset: catalogued here, its data on somebody else's server."""
        dataset = self.dataset(name)
        # subtype/sourcetype live on ResourceBase, so they are updated there.
        ResourceBase.objects.filter(pk=dataset.pk).update(
            subtype="remote", sourcetype=SOURCE_TYPE_REMOTE, remote_typename="remote-service"
        )
        Dataset.objects.filter(pk=dataset.pk).update(ows_url=ows_url)
        dataset.refresh_from_db()
        return dataset

    def external_document(self, name, url="https://data.example.test/report.pdf"):
        """
        A document whose only content is a URL.

        Built from create_single_doc and then stripped of its asset: that helper
        always stores a file, and with a file present nothing would ever look at
        the URL.
        """
        document = self.document(name)
        asset = get_default_asset(document)
        if asset:
            asset.delete()  # cascades its Link, so the URL is all that is left
        Document.objects.filter(pk=document.pk).update(doc_url=url, extension="pdf")
        ResourceBase.objects.filter(pk=document.pk).update(sourcetype=SOURCE_TYPE_REMOTE)
        document.refresh_from_db()
        return document

    def data_link(self, resource, url, link_type="data", name="External data", asset=None):
        return Link.objects.create(
            resource=resource.get_self_resource(),
            url=url,
            link_type=link_type,
            extension="csv",
            name=name,
            mime="text/csv",
            asset=asset,
        )

    def external_layer(self, name="external_wms", ows_url="https://maps.example.test/geoserver/ows"):
        """A layer of the map that is not a GeoNode resource at all."""
        return MapLayer.objects.create(map=self.map, dataset=None, name=name, ows_url=ows_url, local=False)

    def build(self):
        DownloadPackage.objects.get_or_create(map=self.map)
        return download_packages.run_build(self.map.pk, task_id="test")

    def archive(self, package):
        asset = package.asset.get_real_instance()
        return zipfile.ZipFile(asset.location[0])


class TestPackageContents(PackageTestBase):
    def test_packages_the_original_files_of_published_resources_only(self):
        shp = self.file("soil.shp", b"shape")
        public_dataset = self.dataset("public_ds", [shp, self.file("soil.dbf", b"table")])
        private_dataset = self.dataset("private_ds", [self.file("secret.shp")])
        document = self.document("report")
        document_file = os.path.basename(get_default_asset(document).location[0])
        for resource in (self.map, public_dataset, document):
            publish(resource)

        package = self.build()

        self.assertEqual(package.state, DownloadPackage.STATE_READY, package.error)
        names = self.archive(package).namelist()
        self.assertIn(f"datasets/{public_dataset.pk}-public_ds/soil.shp", names)
        self.assertIn(f"datasets/{public_dataset.pk}-public_ds/soil.dbf", names)
        self.assertIn(f"documents/{document.pk}-report/{document_file}", names)
        self.assertIn("MANIFEST.txt", names)
        self.assertFalse(any(str(private_dataset.pk) + "-" in name for name in names))

    def test_directory_backed_original_files_keep_their_relative_paths(self):
        asset_dir = tempfile.mkdtemp(dir=self.tmp)
        data_dir = os.path.join(asset_dir, "data")
        os.makedirs(os.path.join(data_dir, "nested"))
        datapackage = os.path.join(asset_dir, "datapackage.json")
        with open(datapackage, "wb") as target:
            target.write(b"{}")
        contents = {
            "one.csv": b"one",
            "nested/two.csv": b"two",
            "nested/one.csv": b"three",
        }
        for name, content in contents.items():
            with open(os.path.join(data_dir, name), "wb") as target:
                target.write(content)
        dataset = self.dataset("directory_ds", [datapackage, data_dir])
        publish(self.map)
        publish(dataset)

        package = self.build()

        self.assertEqual(package.state, DownloadPackage.STATE_READY, package.error)
        self.assertEqual(package.warnings, "")
        archive = self.archive(package)
        prefix = f"datasets/{dataset.pk}-directory_ds"
        expected = {f"{prefix}/datapackage.json": b"{}"}
        expected.update({f"{prefix}/data/{name}": content for name, content in contents.items()})
        names = archive.namelist()
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(set(names), set(expected) | {"MANIFEST.txt"})
        for name, content in expected.items():
            self.assertEqual(archive.read(name), content)
        manifest = archive.read("MANIFEST.txt").decode()
        for name in expected:
            self.assertIn(name, manifest)

    def test_manifest_lists_checksums_and_the_package_is_linked_to_the_map(self):
        dataset = self.dataset("ds", [self.file("a.csv", b"x,y\n1,2\n")])
        publish(self.map)
        publish(dataset)

        package = self.build()

        manifest = self.archive(package).read("MANIFEST.txt").decode()
        self.assertIn("original", manifest)
        self.assertIn(hashlib.sha256(b"x,y\n1,2\n").hexdigest(), manifest)
        self.assertTrue(self.map.link_set.filter(asset=package.asset, link_type="data").exists())
        self.assertEqual(package.size, os.path.getsize(package.asset.get_real_instance().location[0]))

    def test_datasets_without_an_original_are_exported_through_geoserver(self):
        dataset = self.dataset("no_original")
        publish(self.map)
        publish(dataset)
        response = mock.MagicMock(status_code=200, headers={"Content-Type": "application/zip"})
        response.iter_content.return_value = [b"PK-export"]
        response.__enter__.return_value = response

        with mock.patch.object(download_packages.requests, "post", return_value=response) as post:
            package = self.build()

        self.assertEqual(package.state, DownloadPackage.STATE_READY, package.error)
        self.assertIn("gs:Download", post.call_args.kwargs["data"].decode())
        archive = self.archive(package)
        self.assertEqual(archive.read(f"datasets/{dataset.pk}-no_original/{dataset.pk}.zip"), b"PK-export")
        self.assertIn("export", archive.read("MANIFEST.txt").decode())

    def test_a_geoserver_exception_report_is_a_warning_not_a_failure(self):
        """
        A failed export loses one resource, not the collection: one bad layer
        out of twelve must not deny visitors the other eleven.
        """
        dataset = self.dataset("export_ds")
        good = self.dataset("good_ds", [self.file("soil.shp", b"shape")])
        publish(self.map)
        publish(dataset)
        publish(good)
        response = mock.MagicMock(status_code=200, headers={"Content-Type": "text/xml"}, text="<ExceptionReport/>")
        response.__enter__.return_value = response

        with mock.patch.object(download_packages.requests, "post", return_value=response):
            package = self.build()

        self.assertEqual(package.state, DownloadPackage.STATE_READY, package.error)
        self.assertIn(str(dataset.pk), package.warnings)
        names = self.archive(package).namelist()
        self.assertIn(f"datasets/{good.pk}-good_ds/soil.shp", names)
        self.assertFalse(any(f"{dataset.pk}-" in name for name in names))

    def test_an_ogc_exception_content_type_is_a_warning_too(self):
        """GeoServer may label an ExceptionReport application/vnd.ogc.se_xml."""
        dataset = self.dataset("export_ogc_ds")
        good = self.dataset("good_ogc_ds", [self.file("soil.shp", b"shape")])
        publish(self.map)
        publish(dataset)
        publish(good)
        response = mock.MagicMock(
            status_code=200, headers={"Content-Type": "application/vnd.ogc.se_xml"}, text="<ExceptionReport/>"
        )
        response.__enter__.return_value = response

        with mock.patch.object(download_packages.requests, "post", return_value=response):
            package = self.build()

        self.assertEqual(package.state, DownloadPackage.STATE_READY, package.error)
        self.assertIn(str(dataset.pk), package.warnings)
        self.assertIn(f"datasets/{good.pk}-good_ogc_ds/soil.shp", self.archive(package).namelist())

    def test_a_geoserver_export_is_bounded_by_the_package_limit(self):
        dataset = self.dataset("huge_export_ds")
        publish(self.map)
        publish(dataset)
        response = mock.MagicMock(
            status_code=200, headers={"Content-Type": "application/zip", "Content-Length": "2048"}
        )
        response.iter_content.return_value = [b"x" * 64]
        response.__enter__.return_value = response

        with (
            override_settings(ZALF_DOWNLOAD_PACKAGE_MAX_BYTES=1024),
            mock.patch.object(download_packages.requests, "post", return_value=response),
        ):
            package = self.build()

        self.assertEqual(package.state, DownloadPackage.STATE_FAILED)
        self.assertIn("more than the 1024", package.error)

    def test_a_geoserver_export_gets_the_extension_its_mime_type_implies(self):
        dataset = self.dataset("geojson_export_ds")
        publish(self.map)
        publish(dataset)
        response = mock.MagicMock(status_code=200, headers={"Content-Type": "application/geo+json"})
        response.iter_content.return_value = [b"{}"]
        response.__enter__.return_value = response

        with mock.patch.object(download_packages.requests, "post", return_value=response):
            package = self.build()

        self.assertEqual(package.state, DownloadPackage.STATE_READY, package.error)
        self.assertIn(f"datasets/{dataset.pk}-geojson_export_ds/{dataset.pk}.geojson", self.archive(package).namelist())

    def test_nothing_public_fails_instead_of_storing_an_empty_package(self):
        self.dataset("unpublished", [self.file("x.shp")])
        publish(self.map)

        package = self.build()

        self.assertEqual(package.state, DownloadPackage.STATE_FAILED)
        self.assertIsNone(package.asset_id)

    def test_size_limit(self):
        dataset = self.dataset("big", [self.file("big.bin", b"0" * 2048)])
        publish(self.map)
        publish(dataset)

        with override_settings(ZALF_DOWNLOAD_PACKAGE_MAX_BYTES=1024):
            package = self.build()

        self.assertEqual(package.state, DownloadPackage.STATE_FAILED)
        self.assertIn("ZALF_DOWNLOAD_PACKAGE_MAX_BYTES", package.error)

    def test_rebuild_replaces_the_previous_asset_and_removes_its_file(self):
        dataset = self.dataset("ds", [self.file("a.shp")])
        publish(self.map)
        publish(dataset)
        first = self.build().asset.get_real_instance()
        first_file = first.location[0]

        second = self.build()

        self.assertNotEqual(second.asset_id, first.pk)
        self.assertFalse(S3Asset.objects.filter(pk=first.pk).exists())
        self.assertFalse(type(first).objects.filter(pk=first.pk).exists())
        self.assertFalse(os.path.exists(first_file))
        self.assertFalse(os.listdir(self.build_root))

    def test_an_unwritable_build_root_records_a_failure_instead_of_sticking(self):
        dataset = self.dataset("ds", [self.file("a.shp")])
        publish(self.map)
        publish(dataset)

        with mock.patch.object(download_packages.os, "makedirs", side_effect=OSError("read-only filesystem")):
            package = self.build()

        self.assertEqual(package.state, DownloadPackage.STATE_FAILED)
        self.assertIn("read-only filesystem", package.error)

    def test_a_remote_dataset_is_skipped_instead_of_failing_the_build(self):
        """
        Its data lives on another server, so GeoServer cannot export it. Asking
        anyway answered an ExceptionReport and failed the whole package.
        """
        local = self.dataset("local_ds", [self.file("soil.shp", b"shape")])
        remote = self.remote_dataset("remote_ds")
        publish(self.map)
        publish(local)
        publish(remote)

        with mock.patch.object(download_packages.requests, "post") as post:
            package = self.build()

        self.assertEqual(package.state, DownloadPackage.STATE_READY, package.error)
        post.assert_not_called()
        archive = self.archive(package)
        names = archive.namelist()
        self.assertIn(f"datasets/{local.pk}-local_ds/soil.shp", names)
        self.assertFalse(any(f"{remote.pk}-" in name for name in names))
        # It is not in the archive, so the manifest has to say it was left out.
        self.assertIn(str(remote.pk), archive.read("MANIFEST.txt").decode())

    def test_a_collection_of_only_remote_datasets_fails_as_empty(self):
        remote = self.remote_dataset("remote_only")
        publish(self.map)
        publish(remote)
        package = self.build()
        self.assertEqual(package.state, DownloadPackage.STATE_FAILED)
        self.assertIn("no publicly downloadable files", package.error)

    def test_the_exporter_refuses_a_resource_geoserver_does_not_hold(self):
        remote = self.remote_dataset("remote_guard")
        with self.assertRaises(ValueError):
            download_packages.ZalfDatasetExporter(remote)


class TestArchiveNames(PackageTestBase):
    def test_unsafe_arcnames_are_rejected(self):
        for name in (
            None,
            "",
            ".",
            "../outside",
            "data/../outside",
            "..\\outside",
            "/absolute",
            "C:\\outside",
            "data/\x00bad",
            "data/\n_bad",
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                download_packages._canonical_arcname(name)
        self.assertEqual(
            download_packages._canonical_arcname("data/./nested//file.csv"),
            "data/nested/file.csv",
        )

    def test_collision_allocation_is_unique_and_avoids_file_directory_conflicts(self):
        used = set()
        first = download_packages._allocate_arcname("datasets/1", "data/foo", used, 1)
        second = download_packages._allocate_arcname("datasets/1", "data/foo", used, 2)
        third = download_packages._allocate_arcname("datasets/1", "data/foo", used, 3)
        self.assertEqual(
            (first, second, third), ("datasets/1/data/foo", "datasets/1/2-data/foo", "datasets/1/3-data/foo")
        )
        self.assertEqual(len(used), 3)

        used = {"datasets/1/data/foo", "datasets/1/3-data/foo"}
        self.assertEqual(
            download_packages._allocate_arcname("datasets/1", "data/foo", used, 3),
            "datasets/1/4-data/foo",
        )

        used = {"datasets/1/data"}
        self.assertEqual(
            download_packages._allocate_arcname("datasets/1", "data/file", used, 2),
            "datasets/1/2-data/file",
        )
        used = {"datasets/1/data/file"}
        self.assertEqual(
            download_packages._allocate_arcname("datasets/1", "data", used, 2),
            "datasets/1/2-data",
        )


class TestTriggers(PackageTestBase):
    def test_request_build_queues_once_on_commit(self):
        with mock.patch("geonode.zalf.tasks.build_download_package.apply_async") as apply_async:
            with self.captureOnCommitCallbacks(execute=True):
                package, started = download_packages.request_build(self.map, user=self.admin)
            again, started_again = download_packages.request_build(self.map, user=self.admin)

        self.assertTrue(started)
        self.assertFalse(started_again)
        self.assertEqual(package.pk, again.pk)
        self.assertEqual(package.state, DownloadPackage.STATE_PENDING)
        apply_async.assert_called_once_with(args=[self.map.pk])

    def test_a_broker_failure_marks_the_package_failed_without_raising(self):
        with mock.patch(
            "geonode.zalf.tasks.build_download_package.apply_async", side_effect=RuntimeError("broker down")
        ):
            with self.captureOnCommitCallbacks(execute=True):
                package, started = download_packages.request_build(self.map, user=self.admin)

        self.assertTrue(started)
        package.refresh_from_db()
        self.assertEqual(package.state, DownloadPackage.STATE_FAILED)
        self.assertIn("broker down", package.error)

    def test_a_stale_build_can_be_restarted(self):
        DownloadPackage.objects.create(map=self.map, state=DownloadPackage.STATE_BUILDING)
        with (
            override_settings(ZALF_DOWNLOAD_PACKAGE_TIME_LIMIT=0),
            mock.patch("geonode.zalf.tasks.build_download_package.apply_async"),
        ):
            _, started = download_packages.request_build(self.map)
        self.assertTrue(started)

    def test_publish_serializer_builds_by_default(self):
        data = {"owner": 1, "resources": [1], "doi_prefix": "10.1234"}
        self.assertTrue(PublishSerializer(data=data).is_valid())
        serializer = PublishSerializer(data=data)
        serializer.is_valid()
        self.assertTrue(serializer.validated_data["build_download_package"])
        serializer = PublishSerializer(data={**data, "build_download_package": False})
        serializer.is_valid()
        self.assertFalse(serializer.validated_data["build_download_package"])

    def _publish(self, build):
        from geonode.zalf.api import views

        dataset = self.dataset("pub", [self.file("a.shp")])
        ResourceBase.objects.filter(pk=dataset.pk).update(is_approved=True)
        dataset.refresh_from_db()
        payload = {"owner": self.owner.pk, "resources": [dataset.pk], "doi_prefix": "10.1234"}
        if build is not None:
            payload["build_download_package"] = build
        serializer = PublishSerializer(data=payload)
        serializer.is_valid(raise_exception=True)
        with (
            mock.patch.object(views, "validate_doi_prefix"),
            mock.patch.object(views, "get_datacite_account_for_prefix"),
            mock.patch.object(views, "register_doi", return_value="10.1234/x"),
            mock.patch.object(download_packages, "request_build") as request_build,
        ):
            views._publish_data_collection(self.map, serializer.validated_data, user=self.admin)
        return request_build

    def test_publication_queues_the_build_by_default(self):
        self._publish(build=None).assert_called_once_with(self.map, user=self.admin)

    def test_publication_can_skip_the_build(self):
        self._publish(build=False).assert_not_called()


class TestDownloadPackageApi(PackageTestBase):
    def url(self, suffix=""):
        return f"/api/v2/maps/{self.map.pk}/download_package/{suffix}"

    def test_get_before_any_build(self):
        publish(self.map)
        response = self.client.get(self.url())
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["state"])
        self.assertTrue(response.json()["enabled"])

    def test_invisible_map_is_404(self):
        self.assertEqual(self.client.get(self.url()).status_code, 404)

    def test_post_requires_a_data_steward(self):
        publish(self.map)
        User.objects.create_user("visitor", "v@example.test", "pw")
        self.assertEqual(self.client.post(self.url()).status_code, 403)
        self.assertEqual(self.client.post(self.url(), **basic_auth("visitor")).status_code, 403)

    def test_post_requires_a_published_map(self):
        # Without RESOURCE_PUBLISHING a new map is published on save.
        ResourceBase.objects.filter(pk=self.map.pk).update(is_published=False)
        response = self.client.post(self.url(), **basic_auth("pkg-admin"))
        self.assertEqual(response.status_code, 409)

    def test_post_queues_a_build(self):
        publish(self.map)
        with mock.patch("geonode.zalf.tasks.build_download_package.apply_async") as apply_async:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(self.url(), **basic_auth("pkg-admin"))
        self.assertEqual(response.status_code, 202)
        self.assertTrue(response.json()["started"])
        apply_async.assert_called_once()

    def test_anonymous_downloads_a_ready_package(self):
        dataset = self.dataset("ds", [self.file("a.shp", b"shape")])
        publish(self.map)
        publish(dataset)
        package = self.build()

        state = self.client.get(self.url()).json()
        self.assertTrue(state["ready"])
        self.assertTrue(state["download_url"].endswith(self.url("download/")))
        self.assertNotIn("error", state)  # internal fields are for data stewards only

        response = self.client.get(self.url("download/"))
        self.assertEqual(response.status_code, 200)
        body = b"".join(response.streaming_content) if response.streaming else response.content
        self.assertTrue(zipfile.ZipFile(io.BytesIO(body)).namelist())
        self.assertEqual(ResourceBase.objects.get(pk=self.map.pk).download_count, 1)
        self.assertEqual(package.state, DownloadPackage.STATE_READY)

    def test_download_without_package_is_404(self):
        publish(self.map)
        self.assertEqual(self.client.get(self.url("download/")).status_code, 404)


class TestActivationSwitch(PackageTestBase):
    """ZALF_DOWNLOAD_PACKAGE_ENABLED=False takes the whole feature out of use."""

    def setUp(self):
        # After super(), which enables ENV with the feature on.
        super().setUp()
        self.switch_off = override_settings(ZALF_DOWNLOAD_PACKAGE_ENABLED=False)
        self.switch_off.enable()

    def tearDown(self):
        self.switch_off.disable()
        super().tearDown()

    def url(self, suffix=""):
        return f"/api/v2/maps/{self.map.pk}/download_package/{suffix}"

    def test_request_build_queues_nothing(self):
        with mock.patch("geonode.zalf.tasks.build_download_package.apply_async") as apply_async:
            with self.captureOnCommitCallbacks(execute=True):
                package, started = download_packages.request_build(self.map, user=self.admin)
        self.assertFalse(started)
        self.assertIsNone(package)
        self.assertFalse(DownloadPackage.objects.exists())
        apply_async.assert_not_called()

    def test_a_build_queued_before_the_switch_was_flipped_is_dropped(self):
        DownloadPackage.objects.create(map=self.map, state=DownloadPackage.STATE_PENDING)
        package = download_packages.run_build(self.map.pk, task_id="test")
        self.assertEqual(package.state, DownloadPackage.STATE_FAILED)
        self.assertIn("ZALF_DOWNLOAD_PACKAGE_ENABLED", package.error)
        self.assertIsNone(package.asset_id)

    def test_publication_does_not_queue_a_build(self):
        from geonode.zalf.api import views

        dataset = self.dataset("pub", [self.file("a.shp")])
        ResourceBase.objects.filter(pk=dataset.pk).update(is_approved=True)
        dataset.refresh_from_db()
        serializer = PublishSerializer(
            data={"owner": self.owner.pk, "resources": [dataset.pk], "doi_prefix": "10.1234"}
        )
        serializer.is_valid(raise_exception=True)
        with (
            mock.patch.object(views, "validate_doi_prefix"),
            mock.patch.object(views, "get_datacite_account_for_prefix"),
            mock.patch.object(views, "register_doi", return_value="10.1234/x"),
            mock.patch.object(download_packages, "request_build") as request_build,
        ):
            response = views._publish_data_collection(self.map, serializer.validated_data, user=self.admin)
        request_build.assert_not_called()
        self.assertNotIn("download_package", response)

    def test_the_api_reports_the_feature_as_off(self):
        publish(self.map)
        response = self.client.get(self.url())
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["enabled"])
        self.assertIsNone(response.json()["state"])
        self.assertEqual(self.client.post(self.url(), **basic_auth("pkg-admin")).status_code, 409)

    def test_a_package_built_before_is_not_served(self):
        dataset = self.dataset("ds", [self.file("a.shp", b"shape")])
        publish(self.map)
        publish(dataset)
        with override_settings(ZALF_DOWNLOAD_PACKAGE_ENABLED=True):
            package = self.build()
        self.assertEqual(package.state, DownloadPackage.STATE_READY)
        self.assertEqual(self.client.get(self.url("download/")).status_code, 404)
        self.assertIsNone(self.client.get(self.url()).json()["state"])

    def test_the_build_command_declines(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError

        with self.assertRaisesMessage(CommandError, "ZALF_DOWNLOAD_PACKAGE_ENABLED"):
            call_command("build_download_packages", "--all-published")

    def test_the_status_command_still_reports(self):
        from django.core.management import call_command

        publish(self.map)
        out = io.StringIO()
        call_command("download_package_status", stdout=out)
        self.assertIn("1 published data collections: 1 missing", out.getvalue())
        self.assertIn("switched off", out.getvalue())

    def test_the_admin_action_queues_nothing(self):
        from django.contrib.admin.sites import AdminSite
        from django.test import RequestFactory

        from geonode.zalf.admin import DownloadPackageAdmin

        DownloadPackage.objects.create(map=self.map)
        request = RequestFactory().post("/admin/")
        request.user = self.admin
        request._messages = mock.MagicMock()
        with mock.patch("geonode.zalf.tasks.build_download_package.apply_async") as apply_async:
            DownloadPackageAdmin(DownloadPackage, AdminSite()).rebuild(request, DownloadPackage.objects.all())
        apply_async.assert_not_called()
        self.assertIn("switched off", str(request._messages.add.call_args))


@override_settings(
    ZALF_DOWNLOAD_S3_BUCKET="packages",
    ZALF_DOWNLOAD_S3_ENDPOINT_URL="https://fsn1.your-objectstorage.com",
    ZALF_DOWNLOAD_S3_REGION="fsn1",
    ZALF_DOWNLOAD_S3_PREFIX="download-packages",
    ZALF_DOWNLOAD_S3_PUBLIC=False,
    ZALF_DOWNLOAD_S3_URL_EXPIRY=600,
)
class TestS3AssetHandler(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("s3-owner", "s@example.test", "pw")
        self.client_mock = mock.MagicMock()
        self.client_mock.generate_presigned_url.return_value = "https://signed.example/obj"
        patcher = mock.patch("geonode.zalf.s3_assets.s3_client", return_value=self.client_mock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.handler = S3AssetHandler()

    def create(self):
        with tempfile.NamedTemporaryFile(suffix=".zip") as tmp:
            return self.handler.create(
                "Download package",
                "",
                "download_package",
                self.owner,
                files=[tmp.name],
                content_type="application/zip",
                download_name="collection-1.zip",
                size=10,
                sha256="abc",
            )

    def test_create_uploads_under_a_fresh_key_as_an_attachment(self):
        asset = self.create()
        args, kwargs = self.client_mock.upload_file.call_args
        self.assertEqual(args[1], "packages")
        self.assertTrue(args[2].startswith("download-packages/") and args[2].endswith("/collection-1.zip"))
        self.assertEqual(kwargs["ExtraArgs"]["ContentDisposition"], 'attachment; filename="collection-1.zip"')
        self.assertNotIn("ACL", kwargs["ExtraArgs"])
        self.assertEqual((asset.bucket, asset.key, asset.size, asset.sha256), ("packages", args[2], 10, "abc"))

    def test_download_redirects_to_a_presigned_url(self):
        asset = self.create()
        response = S3AssetDownloadHandler().create_response(asset, attachment=True)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "https://signed.example/obj")
        self.client_mock.generate_presigned_url.assert_called_once_with(
            "get_object", Params={"Bucket": "packages", "Key": asset.key}, ExpiresIn=600
        )

    def test_public_mode_redirects_to_the_object_url(self):
        asset = self.create()
        self.client_mock.meta.endpoint_url = "https://fsn1.your-objectstorage.com"
        with override_settings(ZALF_DOWNLOAD_S3_PUBLIC=True):
            response = S3AssetDownloadHandler().create_response(asset)
        self.assertEqual(response["Location"], f"https://fsn1.your-objectstorage.com/packages/{asset.key}")

    def test_deleting_the_asset_deletes_the_object(self):
        asset = self.create()
        key = asset.key
        asset.delete()
        self.client_mock.delete_object.assert_called_once_with(Bucket="packages", Key=key)

    def test_clone_copies_server_side(self):
        asset = self.create()
        clone = self.handler.clone(asset)
        self.assertNotEqual(clone.key, asset.key)
        self.assertEqual(self.client_mock.copy.call_args.args[0], {"Bucket": "packages", "Key": asset.key})


@override_settings(
    ZALF_DOWNLOAD_S3_BUCKET="packages",
    ZALF_DOWNLOAD_S3_ENDPOINT_URL="https://fsn1.your-objectstorage.com",
    ZALF_DOWNLOAD_S3_REGION="fsn1",
    ZALF_DOWNLOAD_S3_ADDRESSING_STYLE="virtual",
)
class TestS3Client(TestCase):
    def test_client_targets_the_endpoint_and_sends_checksums_only_when_required(self):
        from geonode.zalf import s3_assets

        with mock.patch("boto3.client") as boto_client:
            s3_assets.s3_client()
        kwargs = boto_client.call_args.kwargs
        self.assertEqual(kwargs["endpoint_url"], "https://fsn1.your-objectstorage.com")
        self.assertEqual(kwargs["region_name"], "fsn1")
        self.assertEqual(kwargs["config"].signature_version, "s3v4")
        self.assertEqual(kwargs["config"].request_checksum_calculation, "when_required")
        self.assertEqual(kwargs["config"].response_checksum_validation, "when_required")


class TestBuildCommand(PackageTestBase):
    def test_sync_builds_published_maps_and_skips_unpublished_ones(self):
        from django.core.management import call_command

        dataset = self.dataset("ds", [self.file("a.shp")])
        publish(self.map)
        publish(dataset)
        other = Map.objects.create(owner=self.owner, title="Draft")
        ResourceBase.objects.filter(pk=other.pk).update(is_published=False)
        out, err = io.StringIO(), io.StringIO()

        call_command(
            "build_download_packages", "--map", str(self.map.pk), str(other.pk), "--sync", stdout=out, stderr=err
        )

        self.assertIn(f"Map {self.map.pk}: ready", out.getvalue())
        self.assertIn(str(other.pk), err.getvalue())
        self.assertTrue(DownloadPackage.objects.get(map=self.map).is_ready)
        self.assertFalse(DownloadPackage.objects.filter(map=other).exists())

    def test_requires_a_selection(self):
        from django.core.management import call_command
        from django.core.management.base import CommandError

        with self.assertRaises(CommandError):
            call_command("build_download_packages")


class TestStatusCommand(PackageTestBase):
    def two_collections(self):
        """One published map with no package, one with a failed build, one unpublished."""
        publish(self.map)
        failed = Map.objects.create(owner=self.owner, title="Broken Collection")
        publish(failed)
        DownloadPackage.objects.create(map=failed, state=DownloadPackage.STATE_FAILED, error="Traceback\nboom")
        draft = Map.objects.create(owner=self.owner, title="Draft")
        ResourceBase.objects.filter(pk=draft.pk).update(is_published=False)
        return failed

    def status(self, *args):
        out = io.StringIO()
        call_command("download_package_status", *args, stdout=out)
        return out.getvalue()

    def build_one(self):
        DownloadPackage.objects.get_or_create(map=self.map)
        package = download_packages.run_build(self.map.pk)
        self.assertEqual(package.state, DownloadPackage.STATE_READY, package.error)
        return package

    def test_lists_published_maps_with_their_package_state(self):
        failed = self.two_collections()

        output = self.status()

        self.assertRegex(output, rf"{self.map.pk}\s+missing .*Soil Collection")
        self.assertRegex(output, rf"{failed.pk}\s+failed .*Broken Collection")
        self.assertNotIn("Draft", output)
        self.assertIn("2 published data collections: 1 missing, 1 failed", output)

    def test_broken_only_lists_just_the_rows_needing_attention(self):
        failed = self.two_collections()

        output = self.status("--broken-only")

        self.assertRegex(output, rf"{failed.pk}\s+failed .*Broken Collection")
        self.assertIn("boom", output)
        # A map with no package has not failed, so it does not need attention.
        self.assertNotIn("Soil Collection", output)
        # The summary still describes every collection, not the printed rows.
        self.assertIn("2 published data collections: 1 missing, 1 failed", output)

    def test_broken_only_says_so_when_nothing_is_broken(self):
        publish(self.map)

        output = self.status("--broken-only")

        self.assertIn("No packages need attention", output)
        self.assertIn("1 published data collections: 1 missing", output)

    def test_a_failure_that_recorded_no_message_still_reports(self):
        failed = Map.objects.create(owner=self.owner, title="Quietly Broken")
        publish(failed)
        DownloadPackage.objects.create(map=failed, state=DownloadPackage.STATE_FAILED, error="")

        output = self.status("--broken-only")

        self.assertIn("no error recorded", output)

    def test_state_filters_to_one_status(self):
        dataset = self.dataset("ds", [self.file("a.shp", b"shape")])
        publish(self.map)
        publish(dataset)
        DownloadPackage.objects.create(map=self.map)
        download_packages.run_build(self.map.pk)
        other = Map.objects.create(owner=self.owner, title="No Package Here")
        publish(other)

        output = self.status("--state", "missing")

        self.assertIn("No Package Here", output)
        self.assertNotIn("Soil Collection", output)
        self.assertIn("2 published data collections: 1 ok, 1 missing", output)

    def test_db_only_skips_the_storage_and_says_so(self):
        """The cheap listing: the row's own view, with no request to the bucket."""
        dataset = self.dataset("ds", [self.file("a.shp", b"shape")])
        publish(self.map)
        publish(dataset)
        package = self.build_one()
        # The file is gone, but --db-only cannot know that and must not claim to.
        os.remove(package.asset.get_real_instance().location[0])

        output = self.status("--db-only")

        self.assertIn("ready", output)
        self.assertNotIn("gone", output)
        self.assertIn("storage was not asked", output)

        # Without --db-only the same repository reports the truth.
        self.assertIn("gone", self.status())

    def test_db_only_refuses_the_flags_that_need_the_storage(self):
        from django.core.management.base import CommandError

        publish(self.map)
        for flag in ("--deep", "--orphans"):
            with self.assertRaisesMessage(CommandError, "both need the storage"):
                self.status("--db-only", flag)


class TestValidation(PackageTestBase):
    """
    `download_package_checks`: the storage, not the row, decides whether a
    package is available (zalf-rdm/geonode#659). Local assets here; the S3 path
    has its own class below.
    """

    def ready_package(self):
        dataset = self.dataset("ds", [self.file("a.shp", b"shape")])
        publish(self.map)
        # The package holds what the publication made public, so the dataset has
        # to be published too or the build has nothing to put in it.
        publish(dataset)
        package = self.build()
        self.assertEqual(package.state, DownloadPackage.STATE_READY, package.error)
        return package

    def path_of(self, package):
        return package.asset.get_real_instance().location[0]

    def check(self, package=None, **kwargs):
        return checks.check_package(package or DownloadPackage.objects.get(map=self.map), **kwargs)

    def test_a_built_package_is_available(self):
        package = self.ready_package()
        result = self.check(package)
        self.assertEqual(result.status, checks.OK)
        self.assertTrue(result.is_ok)
        self.assertFalse(result.is_broken)
        self.assertEqual(result.stored_size, package.size)
        self.assertEqual(result.location, self.path_of(package))

    def test_a_file_that_is_gone_is_reported_gone(self):
        package = self.ready_package()
        os.remove(self.path_of(package))
        result = self.check(package)
        self.assertEqual(result.status, checks.GONE)
        self.assertTrue(result.is_broken)
        self.assertIn("not on disk", result.detail)

    def test_a_size_that_disagrees_with_the_build_is_a_mismatch(self):
        package = self.ready_package()
        with open(self.path_of(package), "ab") as target:
            target.write(b"appended")
        result = self.check(package)
        self.assertEqual(result.status, checks.MISMATCH)
        self.assertIn(str(package.size), result.detail)

    def test_an_empty_file_is_a_mismatch(self):
        package = self.ready_package()
        open(self.path_of(package), "wb").close()
        DownloadPackage.objects.filter(pk=package.pk).update(size=None)
        result = self.check()
        self.assertEqual(result.status, checks.MISMATCH)
        self.assertIn("empty", result.detail)

    def test_a_deep_check_verifies_the_zip_and_the_checksum(self):
        package = self.ready_package()
        result = self.check(package, deep=True)
        self.assertEqual(result.status, checks.OK)
        self.assertIn("sha256 matches", result.detail)

    def test_a_rewritten_package_fails_the_deep_check_only(self):
        package = self.ready_package()
        path = self.path_of(package)
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("other.txt", "not what was built")
        # Same bookkeeping, different bytes: only reading it notices.
        DownloadPackage.objects.filter(pk=package.pk).update(size=os.path.getsize(path))
        self.assertEqual(self.check().status, checks.OK)
        result = self.check(deep=True)
        self.assertEqual(result.status, checks.MISMATCH)
        self.assertIn("sha256", result.detail)

    def test_a_file_that_is_not_a_zip_is_corrupt(self):
        package = self.ready_package()
        path = self.path_of(package)
        with open(path, "wb") as target:
            target.write(b"not a zip at all")
        DownloadPackage.objects.filter(pk=package.pk).update(size=os.path.getsize(path), sha256="")
        result = self.check(deep=True)
        self.assertEqual(result.status, checks.CORRUPT)
        self.assertIn("not a readable ZIP", result.detail)

    def test_a_deep_check_skips_a_package_over_the_size_limit(self):
        package = self.ready_package()
        result = self.check(package, deep=True, max_deep_bytes=1)
        self.assertEqual(result.status, checks.OK)
        self.assertIn("deep check skipped", result.detail)

    def test_ready_without_an_asset_is_broken(self):
        package = self.ready_package()
        asset = package.asset.get_real_instance()
        DownloadPackage.objects.filter(pk=package.pk).update(asset=None)
        asset.delete()
        result = self.check()
        self.assertEqual(result.status, checks.NO_ASSET)
        self.assertIn("no asset is linked", result.detail)

    def test_a_failed_build_is_reported_with_its_error(self):
        DownloadPackage.objects.create(
            map=self.map, state=DownloadPackage.STATE_FAILED, error="Traceback…\nboom: it broke"
        )
        result = self.check()
        self.assertEqual(result.status, checks.FAILED)
        self.assertEqual(result.detail, "boom: it broke")

    def test_a_running_build_is_pending_not_broken(self):
        DownloadPackage.objects.create(map=self.map, state=DownloadPackage.STATE_BUILDING)
        result = self.check()
        self.assertEqual(result.status, checks.PENDING)
        self.assertFalse(result.is_broken)

    def test_a_build_whose_worker_died_is_stale(self):
        package = DownloadPackage.objects.create(map=self.map, state=DownloadPackage.STATE_BUILDING)
        dead = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
            seconds=settings.ZALF_DOWNLOAD_PACKAGE_TIME_LIMIT + 60
        )
        DownloadPackage.objects.filter(pk=package.pk).update(updated_at=dead)
        result = self.check()
        self.assertEqual(result.status, checks.STALE)
        self.assertTrue(result.is_broken)
        self.assertIn("the worker died", result.detail)

    def test_a_published_collection_without_a_package_is_missing(self):
        publish(self.map)
        results = checks.check_packages(include_missing=True)
        self.assertEqual([(r.map_id, r.status) for r in results], [(self.map.pk, checks.MISSING)])
        # Without include_missing there is simply nothing to report.
        self.assertEqual(checks.check_packages(), [])

    def test_the_report_puts_the_worst_rows_first(self):
        other = Map.objects.create(owner=self.owner, title="Second")
        other.set_default_permissions()
        self.ready_package()
        DownloadPackage.objects.create(map=other, state=DownloadPackage.STATE_FAILED, error="boom")
        statuses = [result.status for result in checks.check_packages()]
        self.assertEqual(statuses, [checks.FAILED, checks.OK])
        self.assertEqual(checks.summarize(checks.check_packages()), {checks.OK: 1, checks.FAILED: 1})

    def status(self, *args):
        out = io.StringIO()
        call_command("download_package_status", *args, stdout=out)
        return out.getvalue()

    def test_the_command_checks_the_storage_by_default(self):
        self.ready_package()
        output = self.status()
        self.assertIn(f"{self.map.pk}", output)
        self.assertIn("ok", output)
        self.assertIn("1 published data collections: 1 ok", output)
        self.assertIn("every package is available", output)

    def test_the_command_can_fail_on_broken_for_cron(self):
        package = self.ready_package()
        os.remove(self.path_of(package))
        # Without the flag it reports and still exits cleanly.
        self.assertIn("need attention", self.status())
        with self.assertRaises(SystemExit):
            self.status("--fail-on-broken")

    def test_the_command_can_show_only_what_needs_attention(self):
        self.ready_package()
        other = Map.objects.create(owner=self.owner, title="Second")
        publish(other)
        DownloadPackage.objects.create(map=other, state=DownloadPackage.STATE_FAILED, error="boom")
        output = self.status("--broken-only")
        self.assertIn("Second", output)
        self.assertNotIn("Soil Collection", output)
        # The summary still counts everything that was checked.
        self.assertIn("2 published data collections", output)

    def test_the_command_checks_one_map_only(self):
        self.ready_package()
        other = Map.objects.create(owner=self.owner, title="Second")
        publish(other)
        DownloadPackage.objects.create(map=other, state=DownloadPackage.STATE_FAILED)
        self.assertIn("1 published data collections: 1 failed", self.status("--map", str(other.pk)))

    def test_the_command_still_reports_while_the_feature_is_off(self):
        self.ready_package()
        with override_settings(ZALF_DOWNLOAD_PACKAGE_ENABLED=False):
            output = self.status()
        self.assertIn("switched off", output)
        self.assertIn("1 ok", output)

    def test_the_admin_page_lists_every_package(self):
        self.ready_package()
        self.client.force_login(self.admin)
        response = self.client.get(reverse("admin:zalf_downloadpackage_validation"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("Download package validation", body)
        self.assertIn("Soil Collection", body)
        self.assertIn("status-ok", body)

    def test_the_admin_page_marks_a_broken_package(self):
        package = self.ready_package()
        os.remove(self.path_of(package))
        self.client.force_login(self.admin)
        response = self.client.get(reverse("admin:zalf_downloadpackage_validation"))
        body = response.content.decode()
        self.assertIn("status-broken", body)
        self.assertIn("need attention", body)

    def test_the_admin_page_is_staff_only(self):
        """
        A user who may not use the admin gets no report. This deployment answers
        404 rather than redirecting to the admin login the way the changelist
        does; what matters is that no row reaches them either way.
        """
        self.client.force_login(self.owner)
        response = self.client.get(reverse("admin:zalf_downloadpackage_validation"))
        self.assertNotEqual(response.status_code, 200)
        self.assertNotIn(b"Download package validation", response.content)

    def test_the_admin_action_reports_each_package(self):
        from django.contrib.admin.sites import AdminSite
        from django.contrib.messages.storage.fallback import FallbackStorage
        from django.test import RequestFactory

        from geonode.zalf.admin import DownloadPackageAdmin

        package = self.ready_package()
        os.remove(self.path_of(package))
        request = RequestFactory().post("/admin/")
        request.user = self.admin
        request.session = self.client.session
        request._messages = FallbackStorage(request)
        DownloadPackageAdmin(DownloadPackage, AdminSite()).validate(
            request, DownloadPackage.objects.filter(pk=package.pk)
        )
        reported = [str(message) for message in request._messages]
        self.assertEqual(len(reported), 1)
        self.assertIn("gone", reported[0])


class TestValidationWithS3(PackageTestBase):
    """The S3 side of validation, against a mocked client (as TestS3AssetHandler does)."""

    def setUp(self):
        super().setUp()
        self.client_mock = mock.MagicMock()
        patcher = mock.patch("geonode.zalf.s3_assets.s3_client", return_value=self.client_mock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.bucket_override = override_settings(ZALF_DOWNLOAD_S3_BUCKET="packages")
        self.bucket_override.enable()
        self.addCleanup(self.bucket_override.disable)

        self.asset = S3Asset.objects.create(
            title="Download package",
            type=download_packages.PACKAGE_ASSET_TYPE,
            owner=self.owner,
            bucket="packages",
            key="download-packages/abc/soil-collection-1.zip",
            size=1024,
            sha256="a" * 64,
        )
        self.package = DownloadPackage.objects.create(
            map=self.map, state=DownloadPackage.STATE_READY, asset=self.asset, size=1024, sha256="a" * 64
        )

    def client_error(self, code):
        from botocore.exceptions import ClientError

        return ClientError({"Error": {"Code": code, "Message": code}}, "HeadObject")

    def check(self, **kwargs):
        return checks.check_package(DownloadPackage.objects.get(pk=self.package.pk), **kwargs)

    def test_an_object_in_the_bucket_is_available(self):
        self.client_mock.head_object.return_value = {
            "ContentLength": 1024,
            "ContentType": "application/zip",
            "ContentDisposition": 'attachment; filename="soil-collection-1.zip"',
        }
        result = self.check()
        self.assertEqual(result.status, checks.OK)
        self.assertEqual(result.location, "s3://packages/download-packages/abc/soil-collection-1.zip")
        self.assertEqual(result.stored_size, 1024)
        self.client_mock.head_object.assert_called_once_with(
            Bucket="packages", Key="download-packages/abc/soil-collection-1.zip"
        )

    def test_a_check_uses_the_short_timeout_client(self):
        self.client_mock.head_object.return_value = {"ContentLength": 1024, "ContentType": "application/zip"}
        self.check()
        from geonode.zalf.s3_assets import s3_client

        s3_client.assert_called_with(for_check=True)

    def test_an_object_that_is_gone_is_reported_gone(self):
        self.client_mock.head_object.side_effect = self.client_error("404")
        result = self.check()
        self.assertEqual(result.status, checks.GONE)
        self.assertIn("not in the bucket", result.detail)

    def test_wrong_credentials_are_unreachable_not_gone(self):
        self.client_mock.head_object.side_effect = self.client_error("AccessDenied")
        result = self.check()
        self.assertEqual(result.status, checks.UNREACHABLE)
        self.assertIn("credentials", result.detail)

    def test_a_bucket_that_cannot_be_reached_is_unreachable(self):
        from botocore.exceptions import EndpointConnectionError

        self.client_mock.head_object.side_effect = EndpointConnectionError(endpoint_url="https://nope.example")
        result = self.check()
        self.assertEqual(result.status, checks.UNREACHABLE)
        self.assertTrue(result.is_broken)

    def test_a_truncated_object_is_a_mismatch(self):
        self.client_mock.head_object.return_value = {"ContentLength": 10, "ContentType": "application/zip"}
        result = self.check()
        self.assertEqual(result.status, checks.MISMATCH)
        self.assertIn("10 bytes", result.detail)

    def test_the_wrong_content_type_is_noted_but_not_broken(self):
        self.client_mock.head_object.return_value = {"ContentLength": 1024, "ContentType": "binary/octet-stream"}
        result = self.check()
        self.assertEqual(result.status, checks.OK)
        self.assertIn("content-type", result.detail)
        self.assertIn("content-disposition", result.detail)

    def test_orphans_are_the_keys_no_asset_references(self):
        self.client_mock.get_paginator.return_value.paginate.return_value = [
            {
                "Contents": [
                    {"Key": self.asset.key, "Size": 1024, "LastModified": "now"},
                    {"Key": "download-packages/stale/old.zip", "Size": 99, "LastModified": "then"},
                    {"Key": "download-packages/", "Size": 0, "LastModified": "then"},
                ]
            }
        ]
        orphans, truncated = checks.find_orphans()
        self.assertFalse(truncated)
        self.assertEqual([orphan["key"] for orphan in orphans], ["download-packages/stale/old.zip"])

    def test_dangling_assets_are_those_no_package_references(self):
        self.assertEqual(checks.find_dangling_assets(), [])
        orphan_asset = S3Asset.objects.create(
            title="Download package",
            type=download_packages.PACKAGE_ASSET_TYPE,
            owner=self.owner,
            bucket="packages",
            key="download-packages/left/behind.zip",
        )
        self.assertEqual([asset.pk for asset in checks.find_dangling_assets()], [orphan_asset.pk])

    def test_the_command_lists_orphans(self):
        self.client_mock.head_object.return_value = {"ContentLength": 1024, "ContentType": "application/zip"}
        self.client_mock.get_paginator.return_value.paginate.return_value = [
            {"Contents": [{"Key": "download-packages/stale/old.zip", "Size": 99, "LastModified": NOW}]}
        ]
        out = io.StringIO()
        call_command("download_package_status", "--orphans", stdout=out)
        output = out.getvalue()
        self.assertIn("download-packages/stale/old.zip", output)
        self.assertIn("no asset references", output)


class TestMapDeletion(PackageTestBase):
    """
    What becomes of a package when its map goes away (zalf-rdm/geonode#659).

    `ResourceBase.delete()` deletes every asset reachable through a `Link` on
    the resource, and `store_package` creates that link, so the normal path
    cleans up after itself. A queryset delete skips that override.
    """

    def built(self):
        dataset = self.dataset("ds", [self.file("a.shp", b"shape")])
        publish(self.map)
        publish(dataset)
        DownloadPackage.objects.get_or_create(map=self.map)
        package = download_packages.run_build(self.map.pk)
        self.assertEqual(package.state, DownloadPackage.STATE_READY, package.error)
        return package

    def test_deleting_a_map_takes_its_package_and_the_file_with_it(self):
        from geonode.assets.models import Asset

        package = self.built()
        asset_pk = package.asset_id
        path = package.asset.get_real_instance().location[0]
        map_pk = self.map.pk

        self.map.delete()

        self.assertFalse(DownloadPackage.objects.filter(map_id=map_pk).exists())
        self.assertFalse(Asset.objects.filter(pk=asset_pk).exists())
        self.assertFalse(os.path.isfile(path))
        self.assertEqual(checks.find_dangling_assets(), [])

    def test_a_queryset_delete_orphans_the_asset_and_the_check_finds_it(self):
        """
        Django's admin "delete selected" deletes through a queryset, which never
        calls ResourceBase.delete() and so never runs its asset cleanup. The
        package row goes (database cascade) but the file stays, which is the
        realistic way a bucket accumulates packages nothing references.
        """
        from geonode.assets.models import Asset

        package = self.built()
        asset_pk = package.asset_id
        path = package.asset.get_real_instance().location[0]
        map_pk = self.map.pk

        Map.objects.filter(pk=map_pk).delete()

        self.assertFalse(DownloadPackage.objects.filter(map_id=map_pk).exists())
        self.assertTrue(Asset.objects.filter(pk=asset_pk).exists())
        self.assertTrue(os.path.isfile(path))

        dangling = checks.find_dangling_assets()
        self.assertEqual([asset.pk for asset in dangling], [asset_pk])
        self.assertEqual(dangling[0].report_location, path)

    def test_the_admin_page_names_the_orphaned_asset_without_a_bucket(self):
        """
        A local deployment is exactly where an orphaned local asset shows up, so
        "no bucket configured" must not swallow the list.
        """
        package = self.built()
        asset_id = package.asset_id
        Map.objects.filter(pk=self.map.pk).delete()
        self.assertTrue(checks.find_dangling_assets())

        self.client.force_login(self.admin)
        response = self.client.get(reverse("admin:zalf_downloadpackage_validation") + "?orphans=1")
        body = response.content.decode()
        self.assertIn("Package assets no row references", body)
        self.assertIn(f"asset {asset_id}", body)

    def test_the_command_says_no_bucket_rather_than_no_orphans(self):
        self.built()
        output = io.StringIO()
        call_command("download_package_status", "--orphans", stdout=output)
        printed = output.getvalue()
        self.assertIn("No bucket is configured", printed)
        self.assertNotIn("No orphaned objects under the prefix", printed)

    def test_the_report_names_the_orphaned_asset(self):
        package = self.built()
        asset_pk = package.asset_id
        Map.objects.filter(pk=self.map.pk).delete()

        out = io.StringIO()
        call_command("download_package_status", "--orphans", stdout=out)

        output = out.getvalue()
        self.assertIn(f"asset {asset_pk}", output)
        self.assertIn("no DownloadPackage row references", output)


class TestMapCopy(PackageTestBase):
    """A package is derived data: cloning a map must not clone it."""

    def built(self):
        dataset = self.dataset("copy_ds", [self.file("a.shp", b"shape")])
        publish(self.map)
        publish(dataset)
        package = self.build()
        self.assertEqual(package.state, DownloadPackage.STATE_READY, package.error)
        return package

    def test_map_copy_succeeds_with_a_local_package(self):
        from geonode.resource.manager import resource_manager

        package = self.built()

        cloned = resource_manager.copy(self.map, owner=self.owner)

        self.assertIsNotNone(cloned)
        self.assertFalse(cloned.link_set.filter(asset__type=download_packages.PACKAGE_ASSET_TYPE).exists())
        self.assertFalse(DownloadPackage.objects.filter(map=cloned).exists())
        self.assertTrue(DownloadPackage.objects.filter(asset_id=package.asset_id).exists())

    def test_an_s3_package_is_not_copied(self):
        asset = S3Asset.objects.create(
            title="Download package",
            type=download_packages.PACKAGE_ASSET_TYPE,
            owner=self.owner,
            bucket="packages",
            key="download-packages/abc/soil-1.zip",
        )
        Link.objects.create(
            resource=self.map,
            asset=asset,
            url="http://example.test/assets/1/link",
            link_type="data",
            extension="zip",
            name="Download package",
            mime="application/zip",
        )
        target = Map.objects.create(owner=self.owner, title="copy-target")

        with mock.patch("geonode.zalf.s3_assets.s3_client") as s3_client:
            copied = copy_assets_and_links(self.map, target=target)

        self.assertEqual(copied, [])
        s3_client.return_value.copy.assert_not_called()
        self.assertFalse(target.link_set.filter(asset__type=download_packages.PACKAGE_ASSET_TYPE).exists())
        self.assertEqual(asset.location, [])


@override_settings(
    ZALF_DOWNLOAD_EXTERNAL_FETCH=True,
    ZALF_DOWNLOAD_EXTERNAL_ALLOWED_HOSTS=[],
    ZALF_DOWNLOAD_EXTERNAL_ALLOWED_PORTS=[80, 443],
)
class TestExternalUrlValidation(TestCase):
    """
    What may be fetched at all.

    The guard matters because a fetched file ends up in a world-readable
    package, so an internal URL would be an exfiltration path, not a broken link.
    """

    def test_only_http_and_https(self):
        for url in ("file:///etc/passwd", "ftp://example.test/x", "gopher://example.test", "data:text/plain,x"):
            with self.subTest(url=url):
                with self.assertRaises(external_data.UnsafeUrl):
                    external_data.assert_safe_url(url)

    def test_an_address_in_the_url_is_judged_without_the_resolver(self):
        """
        A URL that already names an address must not depend on what DNS says
        about it -- here DNS deliberately lies and claims a public one.
        """
        with safe_dns():
            for url in ("http://169.254.169.254/latest/meta-data/", "http://127.0.0.1:80/x", "http://[::1]:80/x"):
                with self.subTest(url=url):
                    with self.assertRaises(external_data.UnsafeUrl):
                        external_data.assert_safe_url(url)

    def test_a_non_public_address_is_refused(self):
        # 100.64.0.1 is the one GeoNode's own is_safe_url lets through: carrier
        # grade NAT is neither private nor global.
        for address in (
            "127.0.0.1",
            "10.0.0.5",
            "192.168.1.1",
            "169.254.169.254",
            "100.64.0.1",
            "0.0.0.0",
            "::1",
            "fd00::1",
            "::ffff:169.254.169.254",
        ):
            with self.subTest(address=address):
                with safe_dns(address):
                    with self.assertRaises(external_data.UnsafeUrl):
                        external_data.assert_safe_url("https://data.example.test/x.csv")

    def test_a_public_address_passes(self):
        with safe_dns():
            self.assertEqual(
                external_data.assert_safe_url("https://data.example.test/x.csv").hostname, "data.example.test"
            )

    def test_a_host_resolving_to_both_public_and_private_is_refused(self):
        infos = [(2, 1, 6, "", ("93.184.216.34", 443)), (2, 1, 6, "", ("10.0.0.5", 443))]
        with mock.patch.object(external_data.socket, "getaddrinfo", return_value=infos):
            with self.assertRaises(external_data.UnsafeUrl):
                external_data.assert_safe_url("https://data.example.test/x.csv")

    def test_a_host_that_does_not_resolve_is_refused(self):
        with mock.patch.object(external_data.socket, "getaddrinfo", side_effect=external_data.socket.gaierror("nope")):
            with self.assertRaises(external_data.UnsafeUrl):
                external_data.assert_safe_url("https://data.example.test/x.csv")

    def test_credentials_in_the_url_are_refused(self):
        # They would be written into the published manifest.
        with safe_dns():
            with self.assertRaises(external_data.UnsafeUrl):
                external_data.assert_safe_url("https://user:pw@data.example.test/x.csv")

    def test_an_unusual_port_is_refused_and_the_setting_widens_it(self):
        with safe_dns():
            with self.assertRaises(external_data.UnsafeUrl):
                external_data.assert_safe_url("https://data.example.test:9200/x.csv")
            with override_settings(ZALF_DOWNLOAD_EXTERNAL_ALLOWED_PORTS=[80, 443, 9200]):
                external_data.assert_safe_url("https://data.example.test:9200/x.csv")

    def test_the_allowlist_narrows_to_a_host_and_its_subdomains(self):
        with safe_dns():
            with override_settings(ZALF_DOWNLOAD_EXTERNAL_ALLOWED_HOSTS=["example.test"]):
                external_data.assert_safe_url("https://example.test/x.csv")
                external_data.assert_safe_url("https://data.example.test/x.csv")
                # A bare endswith would let this through.
                with self.assertRaises(external_data.UnsafeUrl):
                    external_data.assert_safe_url("https://evil-example.test/x.csv")

    def test_cluster_internal_names_are_refused(self):
        for host in ("localhost", "django.svc", "geoserver.cluster.local", "db.internal"):
            with self.subTest(host=host):
                with safe_dns():
                    with self.assertRaises(external_data.UnsafeUrl):
                        external_data.assert_safe_url(f"https://{host}/x.csv")

    def test_our_own_hostname_is_refused(self):
        with safe_dns():
            with override_settings(SITEURL="https://repository.example.test/"):
                with self.assertRaises(external_data.UnsafeUrl):
                    external_data.assert_safe_url("https://repository.example.test/x.csv")


@override_settings(
    ZALF_DOWNLOAD_EXTERNAL_ALLOWED_HOSTS=[],
    ZALF_DOWNLOAD_EXTERNAL_ALLOWED_PORTS=[80, 443],
    ZALF_DOWNLOAD_EXTERNAL_MAX_BYTES=1024,
)
class TestExternalFetch(TestCase):
    URL = "https://data.example.test/data.csv"

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        patcher = safe_dns()
        self.dns = patcher.start()
        self.addCleanup(patcher.stop)

    def fetch(self, response, url=None, **kwargs):
        with mock.patch.object(external_data.requests, "get", return_value=response) as get:
            self.get = get
            return external_data.fetch(url or self.URL, self.tmp, "fallback", **kwargs)

    def test_streams_to_disk_and_reports_what_it_got(self):
        fetched = self.fetch(fake_response(b"x,y\n1,2\n"))
        self.assertEqual(open(fetched.path, "rb").read(), b"x,y\n1,2\n")
        self.assertEqual(fetched.size, 8)
        self.assertEqual(fetched.content_type, "text/csv")
        self.assertEqual(os.path.basename(fetched.path), "data.csv")

    def test_compression_is_refused_so_the_size_cap_means_something(self):
        self.fetch(fake_response())
        self.assertEqual(self.get.call_args.kwargs["headers"]["Accept-Encoding"], "identity")
        self.assertFalse(self.get.call_args.kwargs["allow_redirects"])

    def test_the_filename_comes_from_content_disposition(self):
        response = fake_response(headers={"Content-Disposition": 'attachment; filename="soil values.csv"'})
        fetched = self.fetch(response)
        self.assertEqual(os.path.basename(fetched.path), "soil-values.csv")

    def test_a_filename_cannot_escape_the_directory(self):
        for name in ("../../etc/cron.d/x", "/etc/passwd", "C:\\x.csv", "a\nb.csv"):
            with self.subTest(name=name):
                response = fake_response(headers={"Content-Disposition": f'attachment; filename="{name}"'})
                fetched = self.fetch(response)
                self.assertEqual(os.path.dirname(fetched.path), self.tmp)
                self.assertNotIn("..", os.path.basename(fetched.path))

    def test_an_extension_is_derived_when_the_url_has_none(self):
        fetched = self.fetch(fake_response(), url="https://data.example.test/download?id=42")
        self.assertTrue(os.path.basename(fetched.path).endswith(".csv"), os.path.basename(fetched.path))

    def test_a_public_redirect_is_followed(self):
        redirect = fake_response(status=302, headers={"Location": "https://data.example.test/final.csv"})
        final = fake_response(b"final")
        with mock.patch.object(external_data.requests, "get", side_effect=[redirect, final]) as get:
            fetched = external_data.fetch(self.URL, self.tmp, "fallback")
        self.assertEqual(get.call_count, 2)
        self.assertEqual(fetched.url, "https://data.example.test/final.csv")

    def test_a_redirect_to_a_private_address_is_refused_before_it_is_requested(self):
        """
        The point of validating inside the GET loop: the second request must
        never be made. Discarding a response body would not undo the request.
        """
        redirect = fake_response(status=302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})
        with mock.patch.object(external_data.requests, "get", return_value=redirect) as get:
            with self.assertRaises(external_data.UnsafeUrl):
                external_data.fetch(self.URL, self.tmp, "fallback")
        self.assertEqual(get.call_count, 1)

    def test_a_redirect_loop_is_refused(self):
        loop = fake_response(status=302, headers={"Location": self.URL})
        with mock.patch.object(external_data.requests, "get", return_value=loop):
            with self.assertRaises(external_data.FetchFailed):
                external_data.fetch(self.URL, self.tmp, "fallback")

    def test_too_many_redirects(self):
        hops = [
            fake_response(status=302, headers={"Location": f"https://data.example.test/hop-{index}.csv"})
            for index in range(external_data.MAX_REDIRECTS + 2)
        ]
        with mock.patch.object(external_data.requests, "get", side_effect=hops):
            with self.assertRaises(external_data.FetchFailed):
                external_data.fetch(self.URL, self.tmp, "fallback")

    def test_a_declared_size_over_the_cap_is_refused_without_reading_the_body(self):
        response = fake_response(headers={"Content-Length": "99999"})
        with self.assertRaises(external_data.FetchFailed):
            self.fetch(response)
        response.iter_content.assert_not_called()

    def test_a_body_that_outgrows_the_cap_is_aborted_and_the_partial_file_removed(self):
        # The server understated Content-Length, so only counting while
        # streaming catches it.
        response = fake_response(headers={"Content-Length": "10"}, chunks=[b"a" * 600, b"b" * 600])
        with self.assertRaises(external_data.FetchFailed):
            self.fetch(response)
        self.assertEqual(os.listdir(self.tmp), [])

    def test_a_timeout_is_a_fetch_failure(self):
        with mock.patch.object(external_data.requests, "get", side_effect=requests.exceptions.ReadTimeout("slow")):
            with self.assertRaises(external_data.FetchFailed):
                external_data.fetch(self.URL, self.tmp, "fallback")

    def test_an_http_error_is_a_fetch_failure(self):
        with self.assertRaises(external_data.FetchFailed):
            self.fetch(fake_response(status=404))


class TestExternalSources(PackageTestBase):
    """Which URLs count as external data, and which are only a service endpoint."""

    def test_a_document_that_is_only_a_url(self):
        document = self.external_document("report")
        sources = external_data.external_sources(document)
        self.assertEqual([(s.kind, s.fetchable) for s in sources], [("document-url", True)])
        self.assertEqual(sources[0].url, "https://data.example.test/report.pdf")

    def test_an_off_site_data_link_is_fetchable(self):
        dataset = self.dataset("linked_ds")
        self.data_link(dataset, "https://data.example.test/soil.csv")
        sources = external_data.external_sources(dataset)
        self.assertIn(("data-link", True), [(s.kind, s.fetchable) for s in sources])

    def test_an_asset_backed_link_is_not_external(self):
        """Its URL is local, built by the asset handler, whatever the link_type says."""
        dataset = self.dataset("asset_ds", [self.file("soil.shp", b"shape")])
        asset = get_default_asset(dataset)
        self.data_link(dataset, "https://data.example.test/not-really.csv", asset=asset)
        self.assertEqual(external_data.external_sources(dataset), [])

    def test_a_link_on_our_own_host_is_not_external(self):
        dataset = self.dataset("local_link_ds")
        self.data_link(dataset, f"{settings.SITEURL.rstrip('/')}/documents/1/download")
        self.assertEqual(external_data.external_sources(dataset), [])

    def test_an_ogc_link_is_a_service_not_a_file(self):
        dataset = self.dataset("ows_ds")
        self.data_link(dataset, "https://maps.example.test/geoserver/ows", link_type="OGC:WMS")
        sources = external_data.external_sources(dataset)
        self.assertEqual([(s.kind, s.fetchable) for s in sources], [("service-link", False)])

    def test_a_remote_dataset_is_a_service(self):
        remote = self.remote_dataset("remote_src")
        sources = external_data.external_sources(remote)
        self.assertEqual([(s.kind, s.fetchable) for s in sources], [("remote-service", False)])

    def test_a_map_layer_without_a_resource_is_reported(self):
        self.external_layer()
        sources = external_data.map_layer_sources(self.map)
        self.assertEqual([(s.kind, s.fetchable) for s in sources], [("map-layer", False)])

    def test_a_layer_backed_by_a_dataset_is_not_reported(self):
        self.dataset("normal_ds")
        self.assertEqual(external_data.map_layer_sources(self.map), [])


class TestExternalDataInPackages(PackageTestBase):
    """The whole point: a collection's external files end up in the ZIP."""

    def published_external_document(self, name="report", url="https://data.example.test/report.pdf"):
        document = self.external_document(name, url)
        publish(self.map)
        publish(document)
        return document

    def build_with(self, response=None, side_effect=None):
        response = fake_response(b"%PDF-1.4 report") if response is None and side_effect is None else response
        kwargs = {"side_effect": side_effect} if side_effect else {"return_value": response}
        with safe_dns():
            with mock.patch.object(external_data.requests, "get", **kwargs) as get:
                self.get = get
                return self.build()

    def test_an_external_document_is_fetched_into_the_package(self):
        document = self.published_external_document()
        package = self.build_with()

        self.assertEqual(package.state, DownloadPackage.STATE_READY, package.error)
        self.assertEqual(package.warnings, "")
        archive = self.archive(package)
        self.assertIn(f"documents/{document.pk}-report/report.pdf", archive.namelist())
        manifest = archive.read("MANIFEST.txt").decode()
        self.assertIn("external", manifest)
        self.assertIn("https://data.example.test/report.pdf", manifest)
        self.assertIn(hashlib.sha256(b"%PDF-1.4 report").hexdigest(), manifest)

    def test_a_failed_fetch_leaves_a_ready_package_with_a_warning(self):
        document = self.published_external_document()
        other = self.dataset("good_ds", [self.file("soil.shp", b"shape")])
        publish(other)

        package = self.build_with(response=fake_response(status=500))

        self.assertEqual(package.state, DownloadPackage.STATE_READY, package.error)
        self.assertIn(str(document.pk), package.warnings)
        self.assertIn("HTTP 500", package.warnings)
        archive = self.archive(package)
        # The rest of the collection is still there -- the whole reason for
        # isolating a resource's failure.
        self.assertIn(f"datasets/{other.pk}-good_ds/soil.shp", archive.namelist())
        self.assertIn("Could not be packaged:", archive.read("MANIFEST.txt").decode())

    def test_an_internal_url_is_refused_without_failing_the_build(self):
        self.published_external_document(url="http://169.254.169.254/latest/meta-data/")
        other = self.dataset("good_ds", [self.file("soil.shp", b"shape")])
        publish(other)

        with mock.patch.object(external_data.requests, "get") as get:
            package = self.build()

        get.assert_not_called()
        self.assertEqual(package.state, DownloadPackage.STATE_READY, package.error)
        self.assertIn("not a public address", package.warnings)

    def test_switching_fetching_off_records_a_reference_instead(self):
        self.published_external_document()
        other = self.dataset("good_ds", [self.file("soil.shp", b"shape")])
        publish(other)

        with override_settings(ZALF_DOWNLOAD_EXTERNAL_FETCH=False):
            with mock.patch.object(external_data.requests, "get") as get:
                package = self.build()

        get.assert_not_called()
        manifest = self.archive(package).read("MANIFEST.txt").decode()
        self.assertIn("External sources not included in this package", manifest)
        self.assertIn("switched off", manifest)

    def test_a_remote_dataset_and_an_external_layer_are_listed_as_references(self):
        remote = self.remote_dataset("remote_ds")
        self.external_layer()
        local = self.dataset("good_ds", [self.file("soil.shp", b"shape")])
        publish(self.map)
        publish(remote)
        publish(local)

        with mock.patch.object(download_packages.requests, "post") as post:
            package = self.build()

        post.assert_not_called()
        manifest = self.archive(package).read("MANIFEST.txt").decode()
        self.assertIn("remote-service", manifest)
        self.assertIn("map-layer", manifest)
        self.assertIn("https://maps.example.test/geoserver/ows", manifest)

    def test_a_fetch_counts_towards_the_package_size_limit(self):
        self.published_external_document()
        with override_settings(ZALF_DOWNLOAD_PACKAGE_MAX_BYTES=8):
            package = self.build_with(response=fake_response(b"a" * 64))
        # The per-file cap is huge; the package budget is what stopped it, and
        # it stopped it during the fetch rather than after writing 64 bytes.
        self.assertEqual(package.state, DownloadPackage.STATE_FAILED)

    def test_two_sources_with_the_same_filename_do_not_collide(self):
        """
        Both end in report.pdf: they must not overwrite each other on disk, nor
        share an arcname.
        """
        document = self.published_external_document(url="https://a.example.test/report.pdf")
        self.data_link(document, "https://b.example.test/report.pdf")

        package = self.build_with(side_effect=[fake_response(b"first"), fake_response(b"second")])

        self.assertEqual(package.state, DownloadPackage.STATE_READY, package.error)
        names = [name for name in self.archive(package).namelist() if name.endswith(".pdf")]
        self.assertEqual(len(names), 2, names)
        self.assertEqual(len(set(names)), 2, names)
        contents = {self.archive(package).read(name) for name in names}
        self.assertEqual(contents, {b"first", b"second"})

    def test_a_reference_survives_a_later_fetch_failing(self):
        """
        The service endpoint was discovered before the fetch that failed; it
        still belongs in the manifest.
        """
        document = self.published_external_document()
        self.data_link(document, "https://maps.example.test/geoserver/ows", link_type="OGC:WMS")
        other = self.dataset("good_ds", [self.file("soil.shp", b"shape")])
        publish(other)

        package = self.build_with(response=fake_response(status=502))

        self.assertEqual(package.state, DownloadPackage.STATE_READY, package.error)
        manifest = self.archive(package).read("MANIFEST.txt").decode()
        self.assertIn("https://maps.example.test/geoserver/ows", manifest)
        self.assertIn("HTTP 502", package.warnings)

    def test_a_partly_fetched_resource_leaves_nothing_behind(self):
        """
        The first file is already on disk when the second fails. It is not going
        into the archive, so it must not travel into the asset store either --
        storing the ZIP clones its whole directory.
        """
        document = self.published_external_document(url="https://a.example.test/one.pdf")
        self.data_link(document, "https://b.example.test/two.pdf")
        other = self.dataset("good_ds", [self.file("soil.shp", b"shape")])
        publish(other)

        package = self.build_with(side_effect=[fake_response(b"first"), fake_response(status=500)])

        self.assertEqual(package.state, DownloadPackage.STATE_READY, package.error)
        stored = package.asset.get_real_instance().location[0]
        siblings = os.listdir(os.path.dirname(stored))
        self.assertEqual(siblings, [os.path.basename(stored)], siblings)

    def test_a_vanished_local_file_is_a_warning_not_a_silent_omission(self):
        dataset = self.dataset("gone_ds", [self.file("soil.shp", b"shape")])
        good = self.dataset("good_ds", [self.file("other.shp", b"shape")])
        publish(self.map)
        publish(dataset)
        publish(good)
        os.remove(get_default_asset(dataset).location[0])

        package = self.build()

        self.assertEqual(package.state, DownloadPackage.STATE_READY, package.error)
        self.assertIn("not on disk", package.warnings)
        self.assertEqual(checks.check_package(package).status, checks.INCOMPLETE)

    def test_a_partially_missing_local_asset_is_not_packaged(self):
        """
        A .shp without its .dbf is unusable; packaging the surviving files
        silently would be worse than skipping the resource with a warning.
        """
        dataset = self.dataset("partial_ds", [self.file("soil.shp", b"shape"), self.file("soil.dbf", b"table")])
        good = self.dataset("good_ds", [self.file("other.shp", b"shape")])
        publish(self.map)
        publish(dataset)
        publish(good)
        os.remove(get_default_asset(dataset).location[1])

        package = self.build()

        self.assertEqual(package.state, DownloadPackage.STATE_READY, package.error)
        self.assertIn("soil.dbf", package.warnings)
        names = self.archive(package).namelist()
        self.assertFalse(any(f"datasets/{dataset.pk}-" in name for name in names), names)
        self.assertIn(f"datasets/{good.pk}-good_ds/other.shp", names)
        self.assertEqual(checks.check_package(package).status, checks.INCOMPLETE)

    def test_a_missing_asset_directory_is_not_silently_ignored(self):
        asset_dir = tempfile.mkdtemp(dir=self.tmp)
        datapackage = os.path.join(asset_dir, "datapackage.json")
        with open(datapackage, "wb") as target:
            target.write(b"{}")
        missing_dir = os.path.join(asset_dir, "data")
        dataset = self.dataset("missing_dir_ds", [datapackage, missing_dir])
        good = self.dataset("good_ds", [self.file("other.shp", b"shape")])
        publish(self.map)
        publish(dataset)
        publish(good)

        package = self.build()

        self.assertEqual(package.state, DownloadPackage.STATE_READY, package.error)
        self.assertIn(missing_dir, package.warnings)
        names = self.archive(package).namelist()
        self.assertFalse(any(f"datasets/{dataset.pk}-" in name for name in names), names)
        self.assertIn(f"datasets/{good.pk}-good_ds/other.shp", names)
        self.assertEqual(checks.check_package(package).status, checks.INCOMPLETE)

    def test_an_unreadable_asset_directory_is_not_silently_ignored(self):
        asset_dir = tempfile.mkdtemp(dir=self.tmp)
        datapackage = os.path.join(asset_dir, "datapackage.json")
        with open(datapackage, "wb") as target:
            target.write(b"{}")
        data_dir = os.path.join(asset_dir, "data")
        os.makedirs(data_dir)
        dataset = self.dataset("unreadable_dir_ds", [datapackage, data_dir])

        def fail_walk(path, followlinks=None, onerror=None):
            onerror(PermissionError(13, "Permission denied", path))
            return iter(())

        with mock.patch.object(download_packages.os, "walk", side_effect=fail_walk):
            present, missing = download_packages._local_files(dataset)

        self.assertEqual([item.arcname for item in present], ["datapackage.json"])
        self.assertEqual(missing, [data_dir])

    @unittest.skipUnless(os.name == "posix", "requires POSIX symbolic links")
    def test_symlinks_are_reported_and_not_followed(self):
        asset_dir = tempfile.mkdtemp(dir=self.tmp)
        data_dir = os.path.join(asset_dir, "data")
        os.makedirs(data_dir)
        datapackage = os.path.join(asset_dir, "datapackage.json")
        with open(datapackage, "wb") as target:
            target.write(b"{}")
        outside_dir = tempfile.mkdtemp(dir=self.tmp)
        secret = os.path.join(outside_dir, "secret.csv")
        with open(secret, "wb") as target:
            target.write(b"secret")
        file_link = os.path.join(data_dir, "file-link.csv")
        os.symlink(secret, file_link)
        dir_link = os.path.join(data_dir, "dir-link")
        os.symlink(outside_dir, dir_link)
        dataset = self.dataset("links_ds", [datapackage, data_dir])

        present, missing = download_packages._local_files(dataset)

        self.assertEqual([item.arcname for item in present], ["datapackage.json"])
        self.assertEqual(set(missing), {file_link, dir_link})

        top_level = self.dataset("top_link_ds", [file_link])
        present, missing = download_packages._local_files(top_level)
        self.assertEqual(present, [])
        self.assertEqual(missing, [file_link])

    def test_a_read_error_is_a_resource_warning(self):
        asset_dir = tempfile.mkdtemp(dir=self.tmp)
        data_dir = os.path.join(asset_dir, "data")
        os.makedirs(data_dir)
        bad_file = os.path.join(data_dir, "bad.csv")
        with open(bad_file, "wb") as target:
            target.write(b"bad")
        bad = self.dataset("bad_read_ds", [data_dir])
        good = self.dataset("good_ds", [self.file("other.shp", b"shape")])
        publish(self.map)
        publish(bad)
        publish(good)
        real_sha256 = download_packages._sha256

        def fail_read(path):
            if path == bad_file:
                raise OSError("read failed")
            return real_sha256(path)

        with mock.patch.object(download_packages, "_sha256", side_effect=fail_read):
            package = self.build()

        self.assertEqual(package.state, DownloadPackage.STATE_READY, package.error)
        self.assertIn("read failed", package.warnings)
        names = self.archive(package).namelist()
        self.assertFalse(any(f"datasets/{bad.pk}-" in name for name in names), names)
        self.assertIn(f"datasets/{good.pk}-good_ds/other.shp", names)
        self.assertEqual(checks.check_package(package).status, checks.INCOMPLETE)

    def test_a_collection_of_only_unfetchable_references_still_fails(self):
        remote = self.remote_dataset("remote_only")
        publish(self.map)
        publish(remote)
        package = self.build()
        self.assertEqual(package.state, DownloadPackage.STATE_FAILED)
        self.assertIn("no publicly downloadable files", package.error)


class TestWarningsReporting(PackageTestBase):
    """An incomplete package is downloadable, so it is reported, not alarmed about."""

    def incomplete_package(self):
        document = self.external_document("report")
        dataset = self.dataset("good_ds", [self.file("soil.shp", b"shape")])
        publish(self.map)
        publish(document)
        publish(dataset)
        with safe_dns():
            with mock.patch.object(external_data.requests, "get", return_value=fake_response(status=503)):
                package = self.build()
        self.assertEqual(package.state, DownloadPackage.STATE_READY, package.error)
        self.assertTrue(package.warnings)
        return package

    def test_the_check_reports_incomplete_and_not_broken(self):
        package = self.incomplete_package()
        result = checks.check_package(package)
        self.assertEqual(result.status, checks.INCOMPLETE)
        self.assertFalse(result.is_broken)
        self.assertFalse(result.is_ok)
        self.assertTrue(package.is_ready)
        self.assertIn("HTTP 503", result.detail)

    def test_db_only_reports_it_too(self):
        package = self.incomplete_package()
        self.assertEqual(checks.check_package(package, storage=False).status, checks.INCOMPLETE)

    def test_incomplete_is_not_broken_for_fail_on_broken(self):
        self.incomplete_package()
        output = io.StringIO()
        # It exits 1 only on a broken package; an unreachable provider is not one.
        call_command("download_package_status", "--fail-on-broken", stdout=output)
        self.assertIn("incomplete", output.getvalue())

    def test_the_status_command_prints_the_reason(self):
        self.incomplete_package()
        output = io.StringIO()
        call_command("download_package_status", stdout=output)
        self.assertIn("HTTP 503", output.getvalue())

    def test_the_state_filter_accepts_incomplete(self):
        self.incomplete_package()
        output = io.StringIO()
        call_command("download_package_status", "--state", "incomplete", stdout=output)
        self.assertIn("incomplete", output.getvalue())

    def test_the_endpoint_shows_warnings_to_a_steward_only(self):
        package = self.incomplete_package()
        url = reverse("download_package", args=(self.map.pk,))
        self.assertNotIn("warnings", self.client.get(url).json())
        response = self.client.get(url, **basic_auth("pkg-admin"))
        self.assertIn(package.warnings, response.json()["warnings"])


class TestExternalDocumentDownload(PackageTestBase):
    """
    The Download button on an external document's landing page.

    Upstream walks into get_handler(None).get_download_handler() for a document
    that has no stored file, which is every document whose content is only a
    doc_url, and answers 500 (reported from a live stack).
    """

    def test_an_external_document_redirects_to_its_url(self):
        document = self.external_document("external_doc")
        publish(document)

        response = self.client.get(reverse("document_download", args=(document.pk,)))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "https://data.example.test/report.pdf")

    def test_a_document_with_neither_file_nor_url_is_404_not_500(self):
        document = self.external_document("no_content_doc")
        Document.objects.filter(pk=document.pk).update(doc_url="")
        publish(document)

        response = self.client.get(reverse("document_download", args=(document.pk,)))

        self.assertEqual(response.status_code, 404)

    def test_a_stored_document_is_unaffected(self):
        document = self.document("stored_doc")
        publish(document)

        response = self.client.get(reverse("document_download", args=(document.pk,)))

        self.assertEqual(response.status_code, 200)
