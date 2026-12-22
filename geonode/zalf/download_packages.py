"""
Download packages for published data collections (zalf-rdm/geonode#659).

A package is one ZIP holding every resource of a map (data collection) that
anonymous users may download: after publication that is exactly the set the
publication made public (see `_build_public_perm_spec` in api/views.py). It is
stored as an Asset linked to the map -- an S3Asset when ZALF_DOWNLOAD_S3_BUCKET
is set, otherwise GeoNode's LocalAsset -- so the asset endpoint, its permission
check and the delete cleanup all apply.

Files come from what GeoNode already keeps, in this order:
  1. the resource's own asset: the original upload of a dataset, a document's file;
  2. for datasets without one, GeoNode's export through GeoServer WPS gs:Download
     (DatasetDownloadHandler), streamed to disk.
"""

import datetime
import hashlib
import logging
import os
import shutil
import zipfile
from dataclasses import dataclass

import requests
from django.conf import settings
from django.db import transaction
from django.template.loader import get_template
from django.utils.text import slugify

from geonode.assets.handlers import asset_handler_registry
from geonode.assets.models import LocalAsset
from geonode.assets.utils import create_asset_and_link, get_default_asset
from geonode.base.enumerations import SOURCE_TYPE_REMOTE
from geonode.layers.download_handler import DatasetDownloadHandler
from geonode.security.permissions import DOWNLOAD_PERMISSIONS
from geonode.security.registry import permissions_registry
from geonode.zalf import external_data
from geonode.zalf.models import DownloadPackage

logger = logging.getLogger(__name__)


def is_enabled():
    """
    Whether the download package feature is switched on (ZALF_DOWNLOAD_PACKAGE_ENABLED).

    Every entry point checks this: publication, the map endpoint, the admin
    action and the management command. Packages built earlier are kept, so
    switching the feature back on makes them available again.
    """
    return bool(getattr(settings, "ZALF_DOWNLOAD_PACKAGE_ENABLED", False))


PACKAGE_ASSET_TYPE = "download_package"
CHUNK = 1024 * 1024


class PackageTooLarge(Exception):
    pass


@dataclass
class SourceFile:
    """A file to add to a package and its path relative to the resource folder."""

    path: str
    arcname: str
    size: int = 0
    sha256: str = ""
    origin: str = ""


@dataclass
class ManifestEntry:
    arcname: str
    resource_id: int
    resource_title: str
    source: str  # "original" | "export" | "external"
    size: int
    sha256: str
    # Where a fetched file came from; empty for original and export. Appended
    # last so an existing reader of the manifest still parses the columns it knows.
    origin: str = ""


def _canonical_arcname(name):
    """Return a relative, canonical ZIP member name or raise ValueError."""
    if name is None:
        raise ValueError("archive path is empty")
    name = str(name).replace("\\", "/")
    if not name or name.startswith("/") or (len(name) > 1 and name[0].isalpha() and name[1] == ":"):
        raise ValueError(f"archive path is not relative: {name!r}")
    parts = []
    for part in name.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError(f"archive path contains traversal: {name!r}")
        if any(ord(character) < 32 for character in part):
            raise ValueError(f"archive path contains a control character: {name!r}")
        parts.append(part)
    if not parts:
        raise ValueError("archive path is empty")
    return "/".join(parts)


def _allocate_arcname(folder, name, used, start):
    """Allocate a unique member name, including file/directory conflict checks."""
    prefix = _canonical_arcname(folder)
    base = _canonical_arcname(name)
    suffix = start
    candidate = _canonical_arcname(f"{prefix}/{base}")
    while any(
        candidate == existing or candidate.startswith(f"{existing}/") or existing.startswith(f"{candidate}/")
        for existing in used
    ):
        candidate = _canonical_arcname(f"{prefix}/{suffix}-{base}")
        suffix += 1
    used.add(candidate)
    return candidate


# ---------------------------------------------------------------------------
# Contents
# ---------------------------------------------------------------------------


def _anonymous_can_download(resource):
    from guardian.utils import get_anonymous_user

    perms = permissions_registry.get_perms(instance=resource.get_self_resource(), user=get_anonymous_user())
    return set(DOWNLOAD_PERMISSIONS).issubset(perms)


def package_resources(map_obj):
    """The map's layers and linked resources that anonymous users may download, in a stable order."""
    seen = set()
    resources = []
    # Map.get_linked_resources chains real links with on-the-fly ones for the map
    # layers, so it is an iterator, not a queryset.
    for link in sorted(map_obj.get_linked_resources(), key=lambda link: link.target_id):
        resource = link.target.get_real_instance()
        if resource.pk in seen or resource.resource_type == "map":
            continue
        seen.add(resource.pk)
        if _anonymous_can_download(resource):
            resources.append(resource)
    return resources


def _local_files(resource):
    """
    Files of the resource's own LocalAsset, as (present, missing).

    Directory locations are expanded recursively and keep their path relative
    to that directory. This preserves layouts such as datapackage.json next to
    data/ and prevents equal basenames in different subdirectories colliding.
    Empty directories contribute no files. Symlinks are reported in `missing`
    and never followed, so packaging cannot read outside the asset tree through
    a link or silently skip a linked directory.

    `missing` matters: an asset that records files none of which are on disk is
    not the same as a resource that never had any, and the difference has to
    reach the report rather than quietly shrinking the package.
    """
    asset = get_default_asset(resource)
    if not isinstance(asset, LocalAsset):
        return [], []
    present, missing = [], []
    for path in asset.location or []:
        if os.path.islink(path):
            missing.append(path)
            continue
        if os.path.isfile(path):
            present.append(SourceFile(path=path, arcname=os.path.basename(path)))
            continue
        if not os.path.isdir(path):
            missing.append(path)
            continue
        directory = os.path.basename(os.path.normpath(path))
        walk_errors = []
        for root, directories, names in os.walk(path, followlinks=False, onerror=walk_errors.append):
            for name in list(directories):
                candidate = os.path.join(root, name)
                if os.path.islink(candidate):
                    missing.append(candidate)
                    directories.remove(name)
            directories.sort()
            for name in sorted(names):
                file_path = os.path.join(root, name)
                if os.path.islink(file_path) or not os.path.isfile(file_path):
                    missing.append(file_path)
                    continue
                relative = os.path.relpath(file_path, path)
                arcname = os.path.join(directory, relative).replace(os.sep, "/")
                present.append(SourceFile(path=file_path, arcname=arcname))
        missing.extend(error.filename or path for error in walk_errors)
    return present, missing


# Subtypes GeoServer can export, i.e. the ones whose data it actually holds.
# Upstream applies the same list before offering a download URL
# (geonode/layers/download_handler.py, Dataset.download_url).
EXPORTABLE_SUBTYPES = ("vector", "raster", "vector_time", "tabular")


def can_export(resource):
    """
    Whether GeoServer can be asked to export this dataset.

    A remote resource is catalogued here but its data lives on somebody else's
    server, so a WPS gs:Download for its `alternate` fails with an
    ExceptionReport -- which used to fail the whole package. `sourcetype` is the
    reliable test: `remote_service` is only filled in on some of the paths that
    create a remote dataset, while every one of them sets sourcetype=REMOTE.
    """
    return (
        resource.resource_type == "dataset"
        and resource.subtype in EXPORTABLE_SUBTYPES
        and resource.sourcetype != SOURCE_TYPE_REMOTE
    )


class ZalfDatasetExporter(DatasetDownloadHandler):
    """
    GeoNode's dataset export (WPS gs:Download), for a task instead of a request.

    Reuses the request template and the format rules of
    DatasetDownloadHandler.process_dowload, but takes the resource directly (a task
    has no request whose user permissions could be resolved) and streams the
    response to a file, where upstream reads it fully into memory.
    """

    EXTENSIONS = {
        "application/zip": "zip",
        "application/x-zip-compressed": "zip",
        "application/json": "json",
        "application/geo+json": "geojson",
        "application/vnd.geo+json": "geojson",
        "image/tiff": "tif",
        "application/x-tiff": "tif",
        "text/csv": "csv",
        "application/geopackage+sqlite3": "gpkg",
        "application/x-gpkg": "gpkg",
        "application/gml+xml": "gml",
        "application/netcdf": "nc",
        "application/x-netcdf": "nc",
    }
    # OGC WPS reports a failed execution with HTTP 200 and one of these bodies.
    EXCEPTION_CONTENT_TYPES = {
        "text/xml",
        "application/xml",
        "application/vnd.ogc.se_xml",
        "application/vnd.ogc.se+xml",
    }

    def __init__(self, resource):
        # Guarded here as well as at the call site, so no future caller can send
        # a resource GeoServer does not hold.
        if not can_export(resource):
            raise ValueError(
                f"GeoServer cannot export {resource.resource_type} {resource.pk} "
                f"(subtype {resource.subtype!r}, sourcetype {resource.sourcetype!r})"
            )
        super().__init__(request=None, resource_name=resource.alternate)
        self._resource = resource

    def get_resource(self):
        return self._resource

    def output_format(self):
        resource = self._resource
        if resource.subtype == "tabular":
            return "text/csv"
        if resource.is_vector():
            return getattr(settings, "DEFAULT_VECTOR_DOWNLOAD_FORMAT", "application/json")
        return "image/tiff"

    def export_to(self, directory, basename, max_bytes=None):
        """Stream a GeoServer export to disk, refusing more than `max_bytes`.

        The package budget has to be enforced here as well as in the ZIP writer:
        by the time a large export reached the writer it would already have
        filled the build volume. A partial file is removed on failure.
        """
        _format = self.output_format()
        payload = get_template("geoserver/dataset_download.xml").render(
            {"alternate": self._resource.alternate, "download_format": _format}
        )
        server = settings.OGC_SERVER["default"]
        url = f"{server['LOCATION']}ows?service=WPS&version=1.0.0&REQUEST=Execute"
        with requests.post(
            url,
            data=payload.encode("utf-8"),
            headers={"Content-type": "application/xml"},
            auth=(server.get("USER"), server.get("PASSWORD")),
            stream=True,
            timeout=(30, settings.ZALF_DOWNLOAD_PACKAGE_EXPORT_TIMEOUT),
        ) as response:
            mime = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            # A failed WPS execution still answers 200, with an XML ExceptionReport.
            if response.status_code != 200 or mime in self.EXCEPTION_CONTENT_TYPES:
                raise RuntimeError(
                    f"GeoServer export of '{self._resource.alternate}' failed "
                    f"(HTTP {response.status_code}): {response.text[:500]}"
                )
            declared = response.headers.get("Content-Length") or ""
            if max_bytes is not None and declared.isdigit() and int(declared) > max_bytes:
                raise PackageTooLarge(
                    f"GeoServer export of '{self._resource.alternate}' declares {declared} bytes, "
                    f"more than the {max_bytes} left in the package"
                )
            path = os.path.join(directory, f"{basename}.{self.EXTENSIONS.get(mime, 'zip')}")
            written = 0
            try:
                with open(path, "wb") as target:
                    for chunk in response.iter_content(CHUNK):
                        if not chunk:
                            continue
                        written += len(chunk)
                        if max_bytes is not None and written > max_bytes:
                            raise PackageTooLarge(
                                f"GeoServer export of '{self._resource.alternate}' exceeds "
                                f"the {max_bytes} bytes left in the package"
                            )
                        target.write(chunk)
            except Exception:
                _discard(path)
                raise
        return path


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _discard(path):
    """Scratch file that is now in the archive, or was never going to be."""
    try:
        os.remove(path)
    except OSError:
        logger.debug(f"Could not remove the scratch file {path}", exc_info=True)


def _folder(resource):
    return f"{resource.resource_type}s/{resource.pk}-{slugify(resource.title)[:60] or 'resource'}"


def _prepare_files(resource, files, origins, total, max_bytes):
    """Validate and read every source file before writing any of them."""
    folder = _folder(resource)
    used = set()
    resource_total = 0
    for index, source_file in enumerate(files, start=1):
        path = source_file.path
        if os.path.islink(path) or not os.path.isfile(path):
            raise FileNotFoundError(f"its stored file is not a regular file: {path}")
        source_file.arcname = _allocate_arcname(folder, source_file.arcname, used, index)
        source_file.size = os.path.getsize(path)
        resource_total += source_file.size
        if max_bytes and total + resource_total > max_bytes:
            raise PackageTooLarge(f"Package exceeds ZALF_DOWNLOAD_PACKAGE_MAX_BYTES ({max_bytes} bytes)")
        source_file.sha256 = _sha256(path)
        source_file.origin = origins.get(path, "")
    return resource_total


def package_filename(map_obj):
    return f"{slugify(map_obj.title)[:80] or 'data-collection'}-{map_obj.pk}.zip"


def _manifest(map_obj, entries, skipped, references, warnings):
    lines = [
        f"Data collection: {map_obj.title}",
        f"Map ID: {map_obj.pk}",
        f"DOI: {map_obj.doi or '-'}",
        f"Built: {datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')}",
        "",
        "Each file, the resource it belongs to, how it was obtained (original = as deposited,",
        "export = generated by the repository, external = fetched from the URL in the last",
        "column) and its SHA-256 checksum:",
        "",
    ]
    for e in entries:
        lines.append(f"{e.arcname}\t{e.resource_id}\t{e.resource_title}\t{e.source}\t{e.size}\t{e.sha256}\t{e.origin}")
    if skipped:
        lines += ["", "Resources without downloadable files:"]
        lines += [f"{r.pk}\t{r.title}" for r in skipped]
    if references:
        lines += [
            "",
            "External sources not included in this package (the data stays at its origin):",
        ]
        lines += [
            f"{s.kind}\t{s.resource_id if s.resource_id else '-'}\t{s.label}\t{s.url}\t{reason}"
            for s, reason in references
        ]
    if warnings:
        lines += ["", "Could not be packaged:"] + list(warnings)
    return "\n".join(lines) + "\n"


def _resource_files(resource, work_dir, remaining_bytes, references, fetched):
    """
    One resource's bytes, as (paths, source, origins).

    Precedence: the deposited original, then a fetchable external URL, then a
    GeoServer export. For a document the URL *is* the content; for a dataset an
    external original is deposited data while an export is a derivative.

    `references` and `fetched` are accumulators the caller owns: whatever was
    discovered or downloaded before a later source failed still has to reach the
    manifest and still has to be cleaned up, which a return value cannot
    guarantee once an exception is in play.
    """
    files, missing = _local_files(resource)
    if missing:
        # A partially missing asset is worse than a missing one: packaging the
        # remaining files would produce an archive that looks complete but is
        # unusable (a shapefile without its .dbf, for example).
        raise FileNotFoundError(f"its stored file(s) are not on disk: {', '.join(missing)}")
    if files:
        return files, "original", {}

    sources = external_data.external_sources(resource)
    max_external = settings.ZALF_DOWNLOAD_EXTERNAL_MAX_BYTES

    # Everything that stays at its origin is recorded first, in one pass: what
    # the manifest says about a service endpoint cannot depend on whether some
    # other source of the same resource happened to be fetched first and failed.
    fetchable = []
    for source in sources:
        if not source.fetchable:
            references.append((source, "a service endpoint, not a file"))
        elif not external_data.fetch_enabled():
            references.append((source, "fetching external data is switched off"))
        else:
            fetchable.append(source)

    for index, source in enumerate(fetchable, start=1):
        # Measured against the package budget, not just the per-file cap: the
        # cumulative check happens when a file is written into the ZIP, which is
        # too late to stop a huge download from filling the build volume first.
        # `remaining_bytes is None` means no package cap at all; nought left is
        # the end of the build, not a licence to fetch anything.
        if remaining_bytes is None:
            cap = max_external
        elif remaining_bytes <= 0:
            raise PackageTooLarge(
                f"Package exceeds ZALF_DOWNLOAD_PACKAGE_MAX_BYTES "
                f"({settings.ZALF_DOWNLOAD_PACKAGE_MAX_BYTES} bytes)"
            )
        else:
            cap = min(max_external, remaining_bytes) if max_external else remaining_bytes
        # A directory per source: two resources -- or two sources of one --
        # whose URLs end in the same filename would otherwise overwrite each
        # other on disk before either reached the archive.
        target = os.path.join(work_dir, f"{resource.pk}-{index}")
        os.makedirs(target, exist_ok=True)
        fetched.append(external_data.fetch(source.url, target, str(resource.pk), max_bytes=cap))
        if remaining_bytes is not None:
            remaining_bytes -= fetched[-1].size

    if fetched:
        files = [SourceFile(path=item.path, arcname=os.path.basename(item.path)) for item in fetched]
        return files, "external", {item.path: item.url for item in fetched}

    if can_export(resource):
        if remaining_bytes is not None and remaining_bytes <= 0:
            raise PackageTooLarge(
                f"Package exceeds ZALF_DOWNLOAD_PACKAGE_MAX_BYTES "
                f"({settings.ZALF_DOWNLOAD_PACKAGE_MAX_BYTES} bytes)"
            )
        path = ZalfDatasetExporter(resource).export_to(work_dir, f"{resource.pk}", max_bytes=remaining_bytes)
        fetched.append(external_data.FetchedFile(path=path, url="", size=0, content_type=""))
        return [SourceFile(path=path, arcname=os.path.basename(path))], "export", {}
    return [], "", {}


def build_package_file(map_obj, build_dir):
    """Writes the ZIP into `build_dir`; returns (path, size, sha256, warnings)."""
    max_bytes = settings.ZALF_DOWNLOAD_PACKAGE_MAX_BYTES
    work_dir = os.path.join(build_dir, "exports")
    # The ZIP gets a directory of its own, because storing it as a LocalAsset
    # clones its *whole directory* into ASSETS_ROOT
    # (LocalAssetHandler.create -> _clone_data copytree's os.path.dirname of the
    # file), which would carry every scratch file beside it into the media volume.
    package_dir = os.path.join(build_dir, "package")
    os.makedirs(work_dir, exist_ok=True)
    os.makedirs(package_dir, exist_ok=True)
    zip_path = os.path.join(package_dir, package_filename(map_obj))

    entries, skipped, references, warnings, total = [], [], [], [], 0
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
        for resource in package_resources(map_obj):
            remaining = (max_bytes - total) if max_bytes else None
            # Owned here, so that a source discovered or a file downloaded before
            # a later one failed still reaches the manifest and still gets cleaned up.
            found, fetched = [], []
            files, source, origins = [], "", {}
            try:
                files, source, origins = _resource_files(resource, work_dir, remaining, found, fetched)
                resource_total = _prepare_files(resource, files, origins, total, max_bytes)
            except PackageTooLarge:
                raise
            except Exception as error:
                # One resource whose data cannot be obtained -- most often because
                # it lives on somebody else's server -- must not deny visitors the
                # rest of the collection.
                logger.warning(f"Could not package resource {resource.pk} of map {map_obj.pk}: {error}")
                warnings.append(f"{resource.pk}\t{resource.title}\t{error}")
                skipped.append(resource)
                for item in fetched:
                    _discard(item.path)
                references.extend(found)
                continue
            total += resource_total
            references.extend(found)
            if not files:
                skipped.append(resource)
                continue
            for source_file in files:
                archive.write(source_file.path, source_file.arcname)
                entries.append(
                    ManifestEntry(
                        source_file.arcname,
                        resource.pk,
                        resource.title,
                        source,
                        source_file.size,
                        source_file.sha256,
                        source_file.origin,
                    )
                )
            for item in fetched:
                _discard(item.path)
        references.extend(
            (source, "a layer of the map, not a resource of it") for source in external_data.map_layer_sources(map_obj)
        )
        if not entries:
            raise ValueError("The data collection has no publicly downloadable files")
        archive.writestr("MANIFEST.txt", _manifest(map_obj, entries, skipped, references, warnings))

    return zip_path, os.path.getsize(zip_path), _sha256(zip_path), warnings


def store_package(map_obj, zip_path, size, sha256):
    """Registers the ZIP as an asset linked to the map, in S3 when configured."""
    from geonode.zalf.s3_assets import S3AssetHandler, s3_configured

    if s3_configured():
        handler = asset_handler_registry.get_handler(S3AssetHandler.handled_asset_class())
        asset = handler.create(
            title="Download package",
            description=f"All publicly downloadable data of map {map_obj.pk}",
            type=PACKAGE_ASSET_TYPE,
            owner=map_obj.owner,
            files=[zip_path],
            content_type="application/zip",
            download_name=os.path.basename(zip_path),
            size=size,
            sha256=sha256,
        )
        from geonode.assets.utils import create_link

        create_link(
            map_obj,
            asset,
            asset_handler=handler,
            link_type="data",
            extension="zip",
            name="Download package",
            mime="application/zip",
        )
        return asset

    asset, _ = create_asset_and_link(
        map_obj,
        map_obj.owner,
        [zip_path],
        title="Download package",
        description=f"All publicly downloadable data of map {map_obj.pk}",
        link_type="data",
        extension="zip",
        asset_type=PACKAGE_ASSET_TYPE,
        mime="application/zip",
        clone_files=True,
    )
    return asset


def _delete_asset(asset):
    """Removes an old package asset; its post_delete signal removes the stored file."""
    from geonode.base.models import Link

    Link.objects.filter(asset=asset).delete()
    asset.delete()


def run_build(map_id, task_id=""):
    """The task body: build, store, swap the package's asset. Raises nothing; records failures."""
    package = DownloadPackage.objects.select_related("map").get(map_id=map_id)
    if not is_enabled():
        # The switch was turned off after this build was queued. Record it as a
        # failure rather than leaving the row pending, which would block the
        # next request until the task time limit has passed.
        logger.info(f"Download packages are switched off; dropping the queued build of map {map_id}")
        package.state = DownloadPackage.STATE_FAILED
        package.error = "Download packages are switched off (ZALF_DOWNLOAD_PACKAGE_ENABLED)"
        package.save(update_fields=["state", "error", "updated_at"])
        return package
    package.state, package.task_id, package.error, package.warnings = (
        DownloadPackage.STATE_BUILDING,
        task_id,
        "",
        "",
    )
    package.save(update_fields=["state", "task_id", "error", "warnings", "updated_at"])

    map_obj = package.map
    build_dir = os.path.join(settings.ZALF_DOWNLOAD_PACKAGE_BUILD_ROOT, f"{map_obj.pk}-{task_id or 'manual'}")
    try:
        # Inside the try: an unwritable build root is a build failure with an
        # error on the row, not a row left in "building" with no explanation.
        os.makedirs(build_dir, exist_ok=True)
        zip_path, size, sha256, warnings = build_package_file(map_obj, build_dir)
        asset = store_package(map_obj, zip_path, size, sha256)
        previous = package.asset.get_real_instance() if package.asset_id else None
        package.asset = asset
        package.state, package.size, package.sha256 = DownloadPackage.STATE_READY, size, sha256
        # Ready, and downloadable: a resource that could not be obtained is a
        # warning on an otherwise usable package, not a failed build.
        package.warnings = "\n".join(warnings)[:4000]
        package.built_at = datetime.datetime.now(datetime.timezone.utc)
        package.save()
        # Only now: until the new asset is linked, the old one keeps being served.
        if previous is not None:
            _delete_asset(previous)
    except Exception as error:
        logger.exception(f"Building the download package of map {map_id} failed")
        package.state, package.error = DownloadPackage.STATE_FAILED, str(error)[:4000]
        package.save(update_fields=["state", "error", "updated_at"])
    finally:
        shutil.rmtree(build_dir, ignore_errors=True)
    return package


# ---------------------------------------------------------------------------
# Triggering
# ---------------------------------------------------------------------------


def _is_running(package):
    if package.state not in (DownloadPackage.STATE_PENDING, DownloadPackage.STATE_BUILDING):
        return False
    # A worker that died mid-build leaves the row in "building"; after the task's
    # own time limit has passed it cannot still be running.
    stale_after = datetime.timedelta(seconds=settings.ZALF_DOWNLOAD_PACKAGE_TIME_LIMIT)
    return package.updated_at > datetime.datetime.now(datetime.timezone.utc) - stale_after


def request_build(map_obj, user=None):
    """
    Queues a (re)build of the map's package, unless one is pending or running,
    or the feature is switched off. Returns (package, started); package is None
    when the feature is off and the map never had one. The task is sent on
    commit, so it sees the caller's writes -- after publication, the public
    permissions.
    """
    from geonode.zalf.tasks import build_download_package

    if not is_enabled():
        # Belt and braces: every caller checks first, and gets to say so in its
        # own words. Nothing is queued and no row is created here.
        logger.info(f"Download packages are switched off; not building one for map {map_obj.pk}")
        return DownloadPackage.objects.filter(map=map_obj).first(), False

    with transaction.atomic():
        package, created = DownloadPackage.objects.select_for_update().get_or_create(map=map_obj)
        if not created and _is_running(package):
            return package, False
        package.state, package.error, package.requested_by = DownloadPackage.STATE_PENDING, "", user
        package.save(update_fields=["state", "error", "requested_by", "updated_at"])

    def queue_build():
        try:
            build_download_package.apply_async(args=[map_obj.pk])
        except Exception as error:
            # A broker outage must not fail the publication that just committed,
            # and must not leave the row pending (which would block every retry
            # until the task time limit had passed).
            logger.exception(f"Could not queue the download package build of map {map_obj.pk}")
            DownloadPackage.objects.filter(pk=package.pk, state=DownloadPackage.STATE_PENDING).update(
                state=DownloadPackage.STATE_FAILED,
                error=f"Could not queue the build: {error}"[:4000],
                updated_at=datetime.datetime.now(datetime.timezone.utc),
            )

    transaction.on_commit(queue_build)
    return package, True
