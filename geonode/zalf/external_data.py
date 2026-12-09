"""
Data that lives outside this GeoNode (zalf-rdm/geonode#659).

A published data collection may reference resources whose bytes are not held by
GeoNode or GeoServer at all: a document whose only content is a `doc_url`, or a
resource carrying an off-site `data` link. This module finds those sources and
fetches the ones that are concrete files, so a download package holds the whole
collection instead of only its locally stored half. Service endpoints -- a
harvested WMS layer, an external map layer -- are reported, not fetched: a
GetMap answer is a picture of the data, not the data.

Everything here runs in a Celery worker inside the cluster, and whatever it
fetches ends up in a world-readable ZIP (see "GeoNode is not an access barrier
for the bytes" in zalf_docs/download_packages.md). A `doc_url` of
http://169.254.169.254/... would therefore be an exfiltration path, so every URL
is validated before a connection is opened, and again at every redirect.

GeoNode's own geonode.utils.is_safe_url is deliberately *not* reused:

  * SAFE_URL_CHECK_ENABLED is a global switch that exists for the upload
    handlers' tests. A deployment flipping it for an unrelated reason would
    silently disarm the only guard standing between an internal HTTP service
    and a published archive.
  * Its or-chain misses carrier-grade NAT: ip_address("100.64.0.1").is_private
    is False, while .is_global is also False. Requiring is_global *as well as*
    the explicit chain closes that and does not depend on a Python version.
  * is_safe_url_with_redirects HEADs the chain and the caller then GETs it with
    allow_redirects=True (geonode/upload/handlers/remote/tiles3d.py), which is a
    time-of-check/time-of-use gap. Here the check happens inside the GET loop.
"""

import ipaddress
import logging
import os
import re
import socket
from dataclasses import dataclass
from email.message import EmailMessage
from urllib.parse import urljoin, urlsplit

import requests
from django.conf import settings

from geonode.base.enumerations import SOURCE_TYPE_REMOTE

logger = logging.getLogger(__name__)

# Own constant rather than download_packages.CHUNK: that module imports this one.
CHUNK = 1024 * 1024
MAX_REDIRECTS = 3
# Checked explicitly instead of response.is_redirect, which is a property a test
# double reports as truthy by accident.
REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
# Nothing about this is a browser; say so, and never accept a compressed body:
# with compression the bytes we count differ from the bytes we write, which is
# how a gzip bomb gets past a size cap.
REQUEST_HEADERS = {
    "Accept-Encoding": "identity",
    "User-Agent": "GeoNode download-package builder",
}
INTERNAL_SUFFIXES = (".local", ".svc", ".cluster.local", ".internal")
# Content types worth a better extension than mimetypes guesses.
EXTENSIONS = {
    "application/zip": ".zip",
    "application/json": ".json",
    "application/geo+json": ".geojson",
    "application/geopackage+sqlite3": ".gpkg",
    "application/netcdf": ".nc",
    "application/x-netcdf": ".nc",
    "application/pdf": ".pdf",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "image/tiff": ".tif",
    "text/csv": ".csv",
    "text/plain": ".txt",
}

# GeoNode writes the external URL of a document, or of an importer-created
# remote dataset, as a `data` link; `original` is never created any more (see
# create_link in geonode/assets/utils.py), only read. An OGC link is a
# capabilities endpoint, so it is reported rather than fetched.
FETCHABLE_LINK_TYPES = ("data",)
SERVICE_LINK_TYPES = ("OGC:WMS", "OGC:WFS", "OGC:WCS")


class ExternalFetchError(Exception):
    """Base class; str(error) is what the manifest and the warnings field show."""


class UnsafeUrl(ExternalFetchError):
    """Validation refused the URL; nothing was requested."""


class FetchFailed(ExternalFetchError):
    """The transfer failed: transport, HTTP status, size or time."""


@dataclass(frozen=True)
class ExternalSource:
    url: str
    kind: str  # document-url | data-link | service-link | remote-service | map-layer
    fetchable: bool
    label: str
    resource_id: int = None


@dataclass(frozen=True)
class FetchedFile:
    path: str
    url: str
    size: int
    content_type: str


def fetch_enabled():
    return bool(getattr(settings, "ZALF_DOWNLOAD_EXTERNAL_FETCH", True))


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _own_hosts():
    """This deployment's own names, which are never an external source."""
    hosts = {str(getattr(settings, "HOSTNAME", "") or "").lower()}
    locations = [
        getattr(settings, "SITEURL", ""),
        (getattr(settings, "OGC_SERVER", {}).get("default") or {}).get("LOCATION", ""),
        (getattr(settings, "OGC_SERVER", {}).get("default") or {}).get("PUBLIC_LOCATION", ""),
    ]
    for location in locations:
        host = urlsplit(location or "").hostname
        if host:
            hosts.add(host.lower())
    hosts.discard("")
    return hosts


def _unwrap(address):
    """An IPv6 address that carries an IPv4 one has to be judged on the inner address."""
    for attribute in ("ipv4_mapped", "sixtofour"):
        inner = getattr(address, attribute, None)
        if inner:
            return inner
    teredo = getattr(address, "teredo", None)
    if teredo:
        return teredo[1]
    return address


def _assert_public(address, host=""):
    try:
        parsed = _unwrap(ipaddress.ip_address(str(address).split("%")[0]))
    except ValueError as error:
        raise UnsafeUrl(f"{address} is not an IP address: {error}")
    private = (
        parsed.is_loopback
        or parsed.is_private
        or parsed.is_link_local
        or parsed.is_multicast
        or parsed.is_reserved
        or parsed.is_unspecified
    )
    # is_global as well as the chain: 100.64.0.0/10 (carrier-grade NAT) is
    # neither private nor global, and a chain alone would let it through.
    if private or not parsed.is_global:
        where = f"{host} resolves to " if host else ""
        raise UnsafeUrl(f"{where}{address}, which is not a public address")


def assert_safe_url(url):
    """Validates one URL and returns its parts. Raises UnsafeUrl; opens no connection."""
    try:
        parsed = urlsplit(url)
    except ValueError as error:
        raise UnsafeUrl(f"{url} is not a URL: {error}")
    if parsed.scheme not in ("http", "https"):
        raise UnsafeUrl(f"{url} is not an http(s) URL")
    try:
        # Both raise ValueError on a malformed authority, so they go together.
        if parsed.username or parsed.password:
            raise UnsafeUrl("a URL carrying credentials is refused; they would end up in the manifest")
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as error:
        raise UnsafeUrl(f"{url} has no usable host or port: {error}")
    if not host:
        raise UnsafeUrl(f"{url} has no host")
    host = host.lower().rstrip(".")

    allowed_ports = [int(port_number) for port_number in getattr(settings, "ZALF_DOWNLOAD_EXTERNAL_ALLOWED_PORTS", ())]
    if allowed_ports and port not in allowed_ports:
        # Without this a public hostname is a hop to an internal service: the
        # address is fine, the port is the attack.
        raise UnsafeUrl(f"port {port} is not in ZALF_DOWNLOAD_EXTERNAL_ALLOWED_PORTS")

    if host == "localhost" or host in _own_hosts() or host.endswith(INTERNAL_SUFFIXES):
        raise UnsafeUrl(f"{host} is this deployment or a cluster-internal name")

    # A URL that already names an address is judged on that address, without
    # asking the resolver: http://169.254.169.254/ must not depend on what DNS
    # says about a name that is not a name.
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        _assert_public(literal)

    allowed_hosts = [entry.lower().strip().strip(".") for entry in _allowed_hosts() if entry.strip()]
    if allowed_hosts and not any(host == entry or host.endswith(f".{entry}") for entry in allowed_hosts):
        # Suffix match on ".entry", never a bare endswith: that would let
        # evil-example.org pass for example.org.
        raise UnsafeUrl(f"{host} is not in ZALF_DOWNLOAD_EXTERNAL_ALLOWED_HOSTS")

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as error:
        raise UnsafeUrl(f"{host} does not resolve: {error}")
    addresses = {info[4][0] for info in infos}
    if not addresses:
        raise UnsafeUrl(f"{host} does not resolve")
    for address in addresses:
        _assert_public(address, host)
    return parsed


def _allowed_hosts():
    hosts = getattr(settings, "ZALF_DOWNLOAD_EXTERNAL_ALLOWED_HOSTS", ())
    if isinstance(hosts, str):
        return [entry for entry in re.split(r"[,\s;]+", hosts) if entry]
    return list(hosts or ())


def _assert_peer_is_public(response):
    """
    Last line of defence against a DNS answer that changed between our lookup
    and urllib3's. Best effort on purpose: the socket is not part of requests'
    public API, so not finding it is not a reason to fail a fetch.
    """
    try:
        peer = response.raw._connection.sock.getpeername()[0]
        address = ipaddress.ip_address(str(peer).split("%")[0])
    except Exception:
        # No socket, or nothing that parses as an address: best effort means we
        # do not fail a fetch over a detail requests does not promise us.
        return
    _assert_public(address, "the connected peer")


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------


def _name_from_disposition(response):
    disposition = response.headers.get("Content-Disposition")
    if not disposition:
        return ""
    try:
        message = EmailMessage()
        # EmailMessage, not cgi.parse_header: cgi was removed in Python 3.13.
        message["Content-Disposition"] = disposition
        return message.get_filename() or ""
    except Exception:
        # A header the parser refuses tells us nothing about the filename, and
        # the URL path is a perfectly good fallback.
        return ""


def _safe_filename(name, fallback):
    """A name fit to be a ZIP arcname: no path, no traversal, no surprises."""
    name = os.path.basename(str(name or "").replace("\\", "/").strip()).replace("\x00", "")
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", name).lstrip(".-")[:100].strip("-")
    return name or fallback


def _extension_for(content_type):
    import mimetypes

    return EXTENSIONS.get(content_type) or mimetypes.guess_extension(content_type or "") or ".bin"


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _stream_to_file(response, url, directory, basename, max_bytes):
    content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    declared = response.headers.get("Content-Length") or ""
    if max_bytes and declared.isdigit() and int(declared) > max_bytes:
        raise FetchFailed(f"{url} declares {declared} bytes, more than the {max_bytes} allowed")

    filename = _safe_filename(_name_from_disposition(response) or urlsplit(url).path.rsplit("/", 1)[-1], basename)
    if "." not in filename:
        filename += _extension_for(content_type)
    path = os.path.join(directory, filename)

    written = 0
    try:
        with open(path, "wb") as target:
            for chunk in response.iter_content(CHUNK):
                if not chunk:
                    continue
                written += len(chunk)
                if max_bytes and written > max_bytes:
                    # The server may have lied about Content-Length, or not sent one.
                    raise FetchFailed(f"{url} sent more than the {max_bytes} bytes allowed")
                target.write(chunk)
    except FetchFailed:
        _remove(path)
        raise
    except (requests.RequestException, OSError) as error:
        _remove(path)
        raise FetchFailed(f"{url} failed mid-transfer: {error}")
    return FetchedFile(path=path, url=url, size=written, content_type=content_type)


def fetch(url, directory, basename, max_bytes=None):
    """
    Downloads `url` into `directory` and returns a FetchedFile.

    Validates every hop itself and follows redirects manually: a response hook
    would fire only after urllib3 had already issued the request to the redirect
    target, by which time an SSRF has happened -- discarding the body does not
    undo a request.
    """
    if max_bytes is None:
        max_bytes = getattr(settings, "ZALF_DOWNLOAD_EXTERNAL_MAX_BYTES", 0)
    timeout = (
        getattr(settings, "ZALF_DOWNLOAD_EXTERNAL_CONNECT_TIMEOUT", 10),
        getattr(settings, "ZALF_DOWNLOAD_EXTERNAL_READ_TIMEOUT", 60),
    )
    current, seen = url, set()
    for _ in range(MAX_REDIRECTS + 1):
        if current in seen:
            raise FetchFailed(f"redirect loop at {current}")
        seen.add(current)
        assert_safe_url(current)
        try:
            response = requests.get(
                current, stream=True, timeout=timeout, allow_redirects=False, headers=REQUEST_HEADERS
            )
        except requests.RequestException as error:
            raise FetchFailed(f"{current} could not be fetched: {error}")
        try:
            if response.status_code in REDIRECT_CODES:
                location = response.headers.get("Location")
                if not location:
                    raise FetchFailed(f"{current} answered {response.status_code} without a Location")
                current = urljoin(current, location)
                continue
            if response.status_code != 200:
                raise FetchFailed(f"{current} answered HTTP {response.status_code}")
            _assert_peer_is_public(response)
            return _stream_to_file(response, current, directory, basename, max_bytes)
        finally:
            response.close()
    raise FetchFailed(f"more than {MAX_REDIRECTS} redirects starting at {url}")


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def _is_off_site(url):
    parsed = urlsplit(url or "")
    if parsed.scheme not in ("http", "https"):
        return False
    try:
        host = parsed.hostname
    except ValueError:
        return False
    return bool(host) and host.lower().rstrip(".") not in _own_hosts()


def external_sources(resource):
    """Every off-site source of one resource, fetchable ones first in discovery order."""
    sources, seen = [], set()

    def add(url, kind, fetchable, label):
        url = (url or "").strip()
        if not url or url in seen or not _is_off_site(url):
            return
        seen.add(url)
        sources.append(
            ExternalSource(url=url, kind=kind, fetchable=fetchable, label=label or "", resource_id=resource.pk)
        )

    # Read doc_url directly rather than through its Link: GeoNode only creates
    # that link when the URL path carries an extension, so a doc_url such as
    # https://example.org/download?id=42 has no link at all.
    add(getattr(resource, "doc_url", None), "document-url", True, resource.title)

    # asset__isnull: an asset-backed link carries a *local* URL built by the
    # asset handler, whatever its link_type says.
    for link in resource.link_set.filter(asset__isnull=True):
        if link.link_type in FETCHABLE_LINK_TYPES:
            add(link.url, "data-link", True, link.name or resource.title)
        elif link.link_type in SERVICE_LINK_TYPES:
            add(link.url, "service-link", False, link.name or link.link_type)

    service = getattr(resource, "remote_service", None)
    if service is not None:
        add(service.base_url, "remote-service", False, service.name or resource.title)
    elif getattr(resource, "sourcetype", None) == SOURCE_TYPE_REMOTE:
        add(getattr(resource, "ows_url", None), "remote-service", False, resource.title)
    return sources


def map_layer_sources(map_obj):
    """
    Layers of the map that are not GeoNode resources at all.

    A MapLayer with no `dataset` is an external OGC layer added straight to the
    map, so get_linked_resources() never yields it and the package would not
    mention it at all.
    """
    sources, seen = [], set()
    for layer in map_obj.maplayers.filter(dataset__isnull=True):
        url = (layer.ows_url or "").strip()
        if not url or url in seen or not _is_off_site(url):
            continue
        seen.add(url)
        sources.append(
            ExternalSource(url=url, kind="map-layer", fetchable=False, label=layer.name or "layer", resource_id=None)
        )
    return sources
