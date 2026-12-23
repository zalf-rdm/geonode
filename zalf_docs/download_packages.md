# Download packages

One ZIP per published data collection, holding every file of the collection that
anonymous visitors may download. Built by a Celery task, stored as an Asset on
the map, and served from S3-compatible object storage so the bytes never cross
the institute's uplink.

Upstream GeoNode offers no download for a map at all (`DownloadArrayLinkField`
returns `[]`), so researchers had to click through one download per layer and per
document. This feature replaces that, and replaces the custom Java WPS process
sketched in zalf-rdm/geonode#659: building is Python and Celery only.

Part of the [data publication workflow](data_publication_workflow.md) — a map is
the container of a publication, and its package is what the publication made
public. See also the change-log row in
[`upstream_divergences.md`](upstream_divergences.md).

**Contents**

- [What a visitor sees](#what-a-visitor-sees)
- [What goes into a package](#what-goes-into-a-package)
- [Fetching external data](#fetching-external-data) — and what is only recorded
- [How a package comes to exist](#how-a-package-comes-to-exist)
- [Storage](#storage)
- [Sharing a bucket, and what happens when a map is deleted](#sharing-a-bucket-and-what-happens-when-a-map-is-deleted)
- [Authorization](#authorization) — and why GeoNode is not an access barrier
- [The activation switch](#the-activation-switch)
- [Configuration](#configuration)
- [Management commands](#management-commands)
- [API endpoints](#api-endpoints)
- [Django admin](#django-admin)
- [Validation](#validation)
- [Inspecting the bucket with s3cmd](#inspecting-the-bucket-with-s3cmd)
- [Operations and troubleshooting](#operations-and-troubleshooting)

---

## What a visitor sees

After publication, a map's landing page offers **Download all (ZIP, size)**. The
button appears only once a package exists; there is no placeholder and no
disabled button, because a map has no other download links to offer.

Data stewards additionally get **Build download package** / **Rebuild download
package** in the map viewer's **Edit** dropdown, in the slot the Publish button
uses before publication. It shows the package state and polls every 10 s while a
build is pending or running.

## What goes into a package

Every resource linked to the map that **anonymous visitors may download** —
which, after publication, is exactly what the publication made public. A
resource restricted again later stays in the package until the next rebuild.

| source | used for |
|---|---|
| the resource's own `LocalAsset` | the importer's original upload of a dataset, a document's file |
| GeoNode's GeoServer export (WPS `gs:Download`) | datasets with no original file, e.g. created before 5.x. Never a remote one: GeoServer does not hold it |
| **fetched from an external URL** | a document whose only content is a `doc_url`, or a resource with an off-site `data` link. See [Fetching external data](#fetching-external-data) |
| **recorded, not fetched** | service endpoints: a harvested remote dataset, an external layer of the map. A `GetMap` answer is a picture of the data, not the data |

Per resource the order is: the deposited original, then a fetchable external
URL, then an export. For a document the URL *is* the content; for a dataset an
external original is deposited data while an export is a derivative.

Layout inside the ZIP — a fetched file sits in the resource's own folder, so a
consumer never has to care whether a document's PDF was uploaded or linked.
Directory-backed `LocalAsset` locations are expanded recursively and keep their
relative paths, so `datapackage.json` and `data/` remain siblings and nested
files with the same basename cannot overwrite one another:

```
datasets/<pk>-<slug>/<original files and directories>
documents/<pk>-<slug>/<file>
MANIFEST.txt
```

`MANIFEST.txt` has three sections. Per file: its path in the archive, the
resource, its title, whether it is an `original`, an `export` or `external`, its
size, its SHA-256 and — for a fetched file — the URL it came from. Then the
resources with no downloadable files, the external sources that stay at their
origin, and anything the build could not obtain, with the reason. The collection
DOI is in the header.

A build that would produce an empty package fails, and one that would exceed
`ZALF_DOWNLOAD_PACKAGE_MAX_BYTES` fails rather than filling the volume. A single
resource that cannot be obtained does **not**: it becomes a warning on an
otherwise ready package, because one unreachable third-party server must not
deny visitors the rest of the collection. `download_package_status` reports such
a package as [`incomplete`](#validation).

### Data that stays where it is

| shape | how GeoNode holds it | in the package |
|---|---|---|
| document whose only content is a URL | `Document.doc_url` | **fetched** |
| off-site `data` link on any resource | `Link(link_type="data")`, which is what GeoNode writes for an external document and for an importer-created remote dataset | **fetched** |
| harvested or remote dataset | `subtype="remote"`, `sourcetype="REMOTE"`, a `Service.base_url` | recorded |
| external layer of the map | a `MapLayer` with no `dataset`, carrying an `ows_url` | recorded |

The last two are service endpoints, not files. WMS can only return a rendered
image; WFS `GetFeature` and ArcGIS `query` could return data, but that is a
protocol client — typename resolution, output format negotiation, CRS, paging —
and republishing a third party's full feature dump under our DOI is a licensing
question before it is a technical one. So the manifest names the endpoint and a
user can fetch it themselves.

An asset-backed link is never treated as external, whatever its `link_type`
says: its URL is a local one built by the asset handler.

Downloading such a document **outside** the package goes to its URL: a document
with no stored file redirects to its `doc_url`, and 404s when it has neither.
Upstream crashed with a 500 there, which is reachable from any external
document's landing page.

## How a package comes to exist

| trigger | who | when |
|---|---|---|
| the publish endpoint | the publishing steward | automatically, unless the dialog's *Build download package after publication* checkbox is cleared |
| **Build / Rebuild** in the map viewer | data stewards, superusers | published maps only |
| `POST /api/v2/maps/<id>/download_package/` | data stewards, superusers | published maps only |
| *Download packages* → **Rebuild the download package** | admin users | any selected row |
| [`manage.py build_download_packages`](#build_download_packages) | operators | backfill, or one map |

Publication queues the build with `transaction.on_commit`, so the task starts
only after the public permissions have been written — otherwise it would package
the pre-publication permissions and produce an empty archive.

Only one build per map runs at a time. A row left in `building` by a worker that
died may be restarted once the task's time limit has passed; until then a new
request answers `started: false`. A rebuild links the new asset **before**
deleting the old one, so a working download is never interrupted.

## Fetching external data

Fetching happens in the Celery worker, and whatever it retrieves ends up in a
world-readable archive — the same fact as [GeoNode is not an access barrier for
the bytes](#geonode-is-not-an-access-barrier-for-the-bytes), seen from the other
side: because a fetched file becomes public, the cluster's own internals must
never be fetchable. A `doc_url` of `http://169.254.169.254/latest/meta-data/`
would otherwise be an exfiltration path, not a broken link.

`geonode/zalf/external_data.py` therefore validates every URL before a
connection is opened, and again at **every redirect hop**. Refused outright:

- anything that is not `http`/`https`;
- a URL carrying credentials — they would be written into the published manifest;
- a port outside `ZALF_DOWNLOAD_EXTERNAL_ALLOWED_PORTS` (80 and 443), since
  otherwise a perfectly public hostname is a hop to an internal service on 9200;
- `localhost`, this deployment's own names, and anything ending in `.local`,
  `.svc`, `.cluster.local` or `.internal`;
- a host that does not resolve, or resolves to **any** address that is not
  public — loopback, private, link-local, multicast, reserved, unspecified, or
  carrier-grade NAT;
- a host outside `ZALF_DOWNLOAD_EXTERNAL_ALLOWED_HOSTS`, when that is set.

An allowlist is **additive, never an alternative**: an allowlisted host can
still resolve to `10.x` or redirect to `169.254.169.254`, so the address check
applies in both modes. That is also why the default is empty — a deny-private
default works on day one, while an allowlist-only feature would package nothing
until someone edited the environment, and because the build is a background task
that failure would be silent.

Redirects are followed manually with `allow_redirects=False`. This is the point
rather than a style choice: a `requests` response hook fires only after urllib3
has already issued the request to the redirect target, by which time the SSRF
has happened — discarding the body does not undo a request. At most three hops,
and a repeated URL is a loop.

The transfer asks for `Accept-Encoding: identity`, because with compression the
bytes counted against the cap would differ from the bytes written — which is how
a gzip bomb gets past a size check. A declared `Content-Length` over the cap is
refused before the body is read, and the count is enforced again while
streaming, since a server may understate it; an overrun deletes the partial file.
The filename comes from `Content-Disposition`, else the URL path, else the
resource id, and is always sanitised — it becomes a ZIP member name.

Once the response headers are in, the connected peer's address is re-checked
against the same rules, which narrows the window in which a DNS answer could
change between our lookup and urllib3's. It is best effort: the socket is not
part of `requests`' public API, so a peer that cannot be read is not a reason to
fail a fetch, and a residual rebinding window remains.

**GeoNode's own `is_safe_url` is deliberately not reused.** Three reasons:
`SAFE_URL_CHECK_ENABLED` is a global switch that exists for the upload handlers'
tests, and a deployment flipping it for an unrelated reason would silently
disarm the only guard standing here; its check misses carrier-grade NAT
(`100.64.0.0/10` is neither private nor global, so an or-chain lets it through —
requiring `is_global` as well closes that); and `is_safe_url_with_redirects`
validates the chain with `HEAD` and leaves the caller to `GET` it with
`allow_redirects=True`, which is a time-of-check/time-of-use gap.

## Storage

The archive is an `Asset` linked to the map, plus a `Link` so it appears among
the map's links.

- **With `ZALF_DOWNLOAD_S3_BUCKET` set** (production): an `S3Asset`, handled by
  `S3AssetHandler` — new in this fork, since GeoNode ships only
  `LocalAssetHandler` whose storage is hard-wired to the filesystem. Downloads
  answer 302 to a presigned URL (or the public object URL with
  `ZALF_DOWNLOAD_S3_PUBLIC`), so the bytes go from the provider straight to the
  browser.
- **Without a bucket** (the dev default): a GeoNode `LocalAsset` on the media
  volume, served by GeoNode itself.

The handler is configured **only** by `ZALF_DOWNLOAD_S3_*`, never the global
`AWS_*` settings, so it cannot interfere with GeoNode's other storage. Each
upload gets a fresh key (`<prefix>/<uuid>/<map-slug>-<map-pk>.zip`), so a
rebuild never overwrites the object still being served. Objects are stored with
`Content-Type: application/zip` and an `attachment` content disposition, which
is what makes the browser save the file under its proper name after the
redirect.

### Sharing a bucket, and what happens when a map is deleted

**Sharing a bucket is safe, as long as the prefix is set.** Everything is keyed
`<ZALF_DOWNLOAD_S3_PREFIX>/<uuid>/<map-slug>-<map-pk>.zip`, with a fresh UUID
per upload, so packages cannot collide with each other or with anything else in
the bucket. Reads and deletes address one exact key. Two GeoNode instances can
share one bucket under different prefixes — the dev stack uses
`dev/download-packages` beside production's `download-packages` — and neither
sees the other, because the orphan scan lists only `<prefix>/` (with the
trailing slash, so `download-packages/` does not match `download-packages-old/`
either).

Two ways to break that isolation:

- **An empty `ZALF_DOWNLOAD_S3_PREFIX`** makes the orphan scan list the *whole
  bucket*, so everything else stored in it is reported as an orphan — next to
  advice about deleting orphans. The command warns when the prefix is empty.
  Only leave it empty for a bucket of its own.
- **Two instances sharing one prefix** would each report the other's packages as
  orphans, for the same reason: an object is an orphan when no asset *in this
  database* references it. Give each instance its own prefix.

**Deleting a map deletes its package**, including the stored object.
`ResourceBase.delete()` deletes every asset reachable through a `Link` on the
resource, `store_package` creates exactly that link, and the asset's
`post_delete` hands off to the storage handler, which removes the object from
the bucket (or the file from disk). Nothing is left behind.

> **Except through a queryset delete.** `Map.objects.filter(...).delete()` never
> calls `ResourceBase.delete()`, so the asset cleanup inside it never runs —
> and that is what Django's admin **"delete selected"** does. The database
> cascades the `DownloadPackage` row away, but the asset and the stored object
> stay. This is the realistic way a bucket accumulates packages nothing
> references. Deleting one map at a time from its own page runs the override and
> cleans up properly.

**To find packages no longer connected to any map:**

```bash
manage.py download_package_status --orphans
```

It reports two kinds, and they are different problems:

| | what it means |
|---|---|
| *assets that no `DownloadPackage` row references* | the database still knows about the file but nothing points at it — a map deleted through a queryset, or a rebuild whose cleanup did not finish. Remove it under **Zalf → S3 assets** (or Local assets), which deletes the stored object too |
| *objects under the prefix that no asset references* | the database has forgotten the file entirely — a restored database, or a delete that failed and was only logged. Nothing in GeoNode can remove these; confirm what they are and use `s3cmd del` |

## Authorization

Whoever may **view** the map may download its package.

This is deliberately looser than GeoNode's own asset endpoint, which requires
`download_resourcebase` on the linked resource — the publication grants maps
`view` only, and granting download on maps instead would change publication
semantics and require re-permissioning every published map. It is safe because a
package only ever contains files that are already publicly downloadable.

| operation | authorization |
|---|---|
| build / rebuild (POST) | `can_publish_data_collection()`; the map must be published |
| state (GET) and the file | `base.view_resourcebase` on the map |

### GeoNode is not an access barrier for the bytes

Worth being blunt about, because the download endpoint looks like access control
and is not. GeoNode checks the map's visibility when it **issues** the redirect,
not per byte. What the visitor then holds is a presigned URL: a forwardable
capability, valid for `ZALF_DOWNLOAD_S3_URL_EXPIRY`, that anyone can use without
authenticating. It is plainly visible in the browser's network log, or in
`curl -D -` against the endpoint.

That is **by design**, and acceptable because of what a package contains: only
files anonymous visitors may already download, which `package_resources`
enforces by selecting nothing else. The repository publishes free and open data;
the endpoint exists for discovery and for counting downloads
(`increment_download_count`), not to gate anything.

Two things follow:

- **Never put non-public data in a package.** There is no mechanism here that
  would keep it private. If a collection must stay restricted, it must not have
  a package — `POST` already refuses unpublished maps, and the switch exists to
  take the feature out of use entirely.
- **S3 cannot enforce GeoNode's permissions**, and no configuration will make it.
  The S3 API has no authorizer hook: it knows identities (keys plus bucket
  policy), capabilities (presigned URLs) and public objects, none of which can
  see a GeoNode user. Per-request enforcement would require a reverse proxy in
  the byte path doing an `auth_request` against GeoNode and streaming from the
  bucket with its own credentials — which would also have to sit in the bucket's
  own datacentre to keep the bytes off the institute's uplink. Not built, and not
  needed for open data.

`ZALF_DOWNLOAD_S3_URL_EXPIRY` stays at an hour deliberately. SigV4 checks expiry
when a request is *accepted*, so a long transfer that starts in time finishes
regardless — but a client resuming after a network blip sends a **new** request
with the same query string, and a short lifetime would turn a recoverable hiccup
in a multi-gigabyte download into a failure.

## The activation switch

`ZALF_DOWNLOAD_PACKAGE_ENABLED` is **off unless a deployment sets it**. The
feature writes multi-gigabyte archives to a volume and uploads them to a bucket,
so a deployment that has not been set up for it — no bucket, no scratch space on
a PVC — does nothing rather than fill its disk on the first publication. Turning
it on is one line in the environment:

```
ZALF_DOWNLOAD_PACKAGE_ENABLED=True
```

With it off, which is the default, every entry point declines:

| entry point | with the switch off |
|---|---|
| publication | queues nothing, and reports no `download_package` |
| `POST …/download_package/` | 409 with a reason |
| `GET …/download_package/` | 200 with `enabled: false` and an empty state |
| `GET …/download_package/download/` | 404, even for a package built earlier |
| the admin rebuild action | a warning; nothing queued |
| `build_download_packages` | `CommandError` |
| `download_package_status` | still reports, with a note that the feature is off |
| the client | hides the publish checkbox, the steward button and the ZIP link |

Packages already built are **kept, not deleted**, so switching it back on makes
them available again. The `S3AssetHandler` registration and the Celery queue
stay in place while it is off, so earlier packages remain resolvable (the asset
admin, deleting a map) and in-flight tasks can drain. A build queued *before*
the switch was flipped is recorded as **failed** rather than left pending, which
would block the next request until the task's time limit.

## Configuration

Optional as a whole: without a bucket, packages are stored locally.

```
ZALF_DOWNLOAD_PACKAGE_ENABLED=True            # the switch for the whole feature; off unless set

# --- Object storage ---
ZALF_DOWNLOAD_S3_ENDPOINT_URL=https://fsn1.your-objectstorage.com   # Hetzner; location = region
ZALF_DOWNLOAD_S3_REGION=fsn1
ZALF_DOWNLOAD_S3_BUCKET=bonares-download-packages
ZALF_DOWNLOAD_S3_ACCESS_KEY_ID=...                                  # SOPS-encrypted
ZALF_DOWNLOAD_S3_SECRET_ACCESS_KEY=...                              # SOPS-encrypted
ZALF_DOWNLOAD_S3_PREFIX=download-packages
ZALF_DOWNLOAD_S3_ADDRESSING_STYLE=virtual     # or path
ZALF_DOWNLOAD_S3_URL_EXPIRY=3600              # presigned URL lifetime, seconds
ZALF_DOWNLOAD_S3_PUBLIC=False                 # True: redirect to the public URL (needs a public-read bucket policy)

# --- Building ---
ZALF_DOWNLOAD_PACKAGE_BUILD_ROOT=/mnt/volumes/statics/download_packages   # scratch on a PVC, not /tmp (emptyDir)
ZALF_DOWNLOAD_PACKAGE_MAX_BYTES=53687091200   # 50 GiB
ZALF_DOWNLOAD_PACKAGE_TIME_LIMIT=21600        # Celery time limit, seconds
ZALF_DOWNLOAD_PACKAGE_EXPORT_TIMEOUT=3600     # read timeout of one GeoServer export

# --- External data ---
ZALF_DOWNLOAD_EXTERNAL_FETCH=True             # False: record external sources, fetch nothing
ZALF_DOWNLOAD_EXTERNAL_ALLOWED_HOSTS=         # empty = any *public* host; narrows to these and their subdomains
ZALF_DOWNLOAD_EXTERNAL_ALLOWED_PORTS=80,443
ZALF_DOWNLOAD_EXTERNAL_MAX_BYTES=1099511627776  # 1 TiB, one file
ZALF_DOWNLOAD_EXTERNAL_CONNECT_TIMEOUT=10
ZALF_DOWNLOAD_EXTERNAL_READ_TIMEOUT=60        # between chunks, not for the whole transfer
```

Notes that have bitten us:

- **`ZALF_DOWNLOAD_PACKAGE_BUILD_ROOT` must be on a PVC.** `/tmp` is an
  `emptyDir` in the geonode-k8s chart, and a multi-GB build there risks evicting
  the pod.
- **Nothing works until `ZALF_DOWNLOAD_PACKAGE_ENABLED=True` is in the
  environment.** It is the one variable with no useful default: every other one
  has a sane fallback, this one is deliberately off so an unprepared deployment
  stays inert. A stack that looks configured but reports `enabled: false` is
  missing this line.
- **Empty `ZALF_DOWNLOAD_S3_ENDPOINT_URL` means AWS S3 itself**, not "no S3"; it
  is `ZALF_DOWNLOAD_S3_BUCKET` that decides local versus object storage.
- **`ZALF_DOWNLOAD_S3_PUBLIC=True` needs a bucket policy**, not a canned ACL:
  the handler sets no ACL, because support for them varies across S3-compatible
  providers.
- **An empty `ZALF_DOWNLOAD_EXTERNAL_ALLOWED_HOSTS` means *any publicly
  resolvable host*, not *none*.** Private, loopback, link-local, CGNAT and
  reserved addresses are refused either way; the list only narrows further. See
  [Fetching external data](#fetching-external-data).
- **`ZALF_DOWNLOAD_EXTERNAL_MAX_BYTES` is an emergency brake, not the working
  limit.** A fetch is measured against whatever is left of
  `ZALF_DOWNLOAD_PACKAGE_MAX_BYTES`, so at the 1 TiB default the package cap is
  what actually stops a download. Raise that one too — along with the build
  volume and `ZALF_DOWNLOAD_PACKAGE_TIME_LIMIT` — before expecting a collection
  that size to build.
- Every variable is commented in `geonode/settings.py`; this table is the
  deployment view of the same block.

## Management commands

Two commands: one makes packages, one tells you about them.

| command | question |
|---|---|
| [`build_download_packages`](#build_download_packages) | build or rebuild them |
| [`download_package_status`](#download_package_status) | what can visitors actually download? |

All three run as `python manage.py <command>`; in a container, that is
`docker exec <django container> python manage.py <command>`.

### `build_download_packages`

Builds, or rebuilds, the package of published data collections. Queues a Celery
task per map unless `--sync` is given. Declines with a `CommandError` while the
feature is switched off.

| option | meaning |
|---|---|
| `--map ID [ID …]` | these maps only. Unknown or unpublished IDs are reported on stderr and skipped |
| `--all-published` | every published map |
| `--missing-only` | with `--all-published`: skip maps whose package is already `ready` |
| `--sync` | build in this process instead of queuing. No worker needed; blocks until done |

One of `--map` or `--all-published` is required. There is **no `--rebuild`
flag**: building a map that already has a package *is* the rebuild.

```bash
# backfill everything that has no package yet
manage.py build_download_packages --all-published --missing-only

# rebuild two collections
manage.py build_download_packages --map 12 34

# build one in the foreground, e.g. to watch it fail
manage.py build_download_packages --map 12 --sync
```

Output is one line per map: `Map 12: queued`, `Map 12: already building`, or
with `--sync` the resulting state and error.

### `download_package_status`

The state of every published data collection's package, **checked against the
storage**. A `DownloadPackage` row only records what its last build concluded,
so by default this asks the bucket (or the disk) whether the file is really
there. See [Validation](#validation) for what each status means.

| option | meaning |
|---|---|
| `--map ID [ID …]` | these maps only |
| `--state STATUS [STATUS …]` | only packages in these states (`ok`, `ready`, `pending`, `missing`, `incomplete`, `stale`, `failed`, `no-asset`, `mismatch`, `corrupt`, `gone`, `unreachable`) |
| `--broken-only` | only the rows needing attention |
| `--db-only` | do not ask the storage: the recorded build state alone. Fast, and works with no credentials |
| `--deep` | download each package, read its ZIP and compare its sha256 with the build's |
| `--max-deep-bytes N` | with `--deep`, skip packages larger than N bytes (default 2 GiB) |
| `--orphans` | also list objects under the prefix that no asset references, and package assets no row references |
| `--fail-on-broken` | exit 1 if anything is broken, for cron and monitoring |

```bash
manage.py download_package_status                   # every collection, storage checked
manage.py download_package_status --broken-only     # only what needs attention
manage.py download_package_status --db-only         # fast; no bucket requests
manage.py download_package_status --deep            # verify checksums
manage.py download_package_status --orphans         # leaked objects
manage.py download_package_status --fail-on-broken  # cron
manage.py download_package_status --state missing   # collections with no package
```

Published collections with no package are listed too, as `missing` — "what is
the state of the packages" includes the ones that do not exist yet. Build them
with `build_download_packages --all-published --missing-only`.

The summary line always counts every collection, not the rows that were
printed, so a filtered listing still gives you the totals. Checks are
read-only: nothing here builds, deletes or rewrites. Rebuild whatever it flags
with `build_download_packages --map <ID>`.

**An `incomplete` package is downloadable.** Its file is sound; what is missing
is a resource *inside* it, almost always an external URL that could not be
fetched. The reason is on the row and in the package's `MANIFEST.txt`, and the
`DownloadPackage` row keeps it in `warnings`, so nobody has to download 50 GB to
find out. `--fail-on-broken` deliberately ignores it: a third-party server being
down is not a repository fault and must not page anyone. Rebuilding is worth a
try once the provider is back.

**`--db-only` reports `ready`, never `ok`.** The distinction is deliberate:
`ok` means the object was found and its size matches what the build wrote,
while `ready` means only that the row says so and nothing checked. Use it when
the bucket is slow or unreachable, or when the question really is "what did the
builds conclude". It cannot be combined with `--deep` or `--orphans`, which
both need the storage.

## API endpoints

Under `/api/v2/`, accepting Session, Basic and OAuth2 authentication. Both
answer 404 if the map is not visible to the caller.

### `GET / POST /api/v2/maps/{mapid}/download_package/`

**GET** returns `{enabled, state, ready, asset_id, download_url, size, sha256,
built_at}`. `state` is `null` before the first build, then `pending`,
`building`, `ready` or `failed`. Data stewards also see `error`, `warnings`,
`task_id`, `requested_by` and `updated_at` — `warnings` names the resources the
build could not obtain, and is internal because the steward who asked for the
build needs it and a visitor does not. The previous package stays downloadable
while a rebuild runs.

`enabled` is `false` while the feature is switched off, with an empty state; the
client hides its buttons on that.

**POST** queues a (re)build and returns 202, with `started: false` while a build
is already pending or running.

| status | condition |
|---|---|
| 403 | not a data-steward manager or superuser |
| 409 | the map is not published, or the feature is switched off |
| 404 | the map is not visible to the caller |

### `GET /api/v2/maps/{mapid}/download_package/download/`

The package itself: 302 to the S3 object (presigned unless
`ZALF_DOWNLOAD_S3_PUBLIC`), or the local file. Counts as a download of the map.
404 until a package exists, and while the feature is switched off.

### `POST /api/v2/publish/{mapid}/`

Takes `"build_download_package": false` to skip the automatic build; the default
is `true`. The response carries `"download_package": "queued"` when one was
queued. Documented in full in
[data_publication_workflow.md](data_publication_workflow.md#post-apiv2publishmapid).

## Django admin

Under **Zalf → Download packages**. Rows are read-only: a package is created by
building one, never by hand.

| | |
|---|---|
| the changelist | map, state, size, built at, updated at; filter by state, search by map title |
| **Rebuild the download package** (action) | queues a build per selected row; warns and queues nothing while the feature is off |
| **Validate the stored package** (action) | checks the selected rows and reports each as a message |
| **Validate storage** (button) | the full report page, `/admin/zalf/downloadpackage/validation/` |

The validation page checks every package, links each row to its package, and has
buttons for the deep check and the orphan listing. Validation deliberately never
runs on the changelist itself: one request per row to the bucket would make the
list as slow as the bucket is far away, and unusable when it cannot be reached.

The changelist's **Incomplete** column flags a package whose build left a
resource behind; the row's read-only `warnings` field says which and why.

**Zalf → S3 assets** lists the stored objects themselves — bucket, key, size
and owner — and is where a dangling asset is removed; deleting a row there
removes the object from the bucket too. Rows are read-only otherwise: one
describes a stored object, so a build writes it, not a person. (GeoNode registers
only `LocalAsset`, so this admin is part of the fork.)

## Validation

A `DownloadPackage` row records what its last build *concluded*. It cannot say
whether the file is still there: a bucket lifecycle rule, a manual `s3cmd del`,
a delete that failed (which is only logged, since an orphan beats a failed
delete) or a restored database all leave a row saying `ready` while the download
is 404 — or, worse, truncated.

`geonode/zalf/download_package_checks.py` asks the storage instead, and is the
single implementation behind both `download_package_status` and the admin's
**Validate storage** page, so the two cannot disagree.

Statuses, least to most urgent:

| status | means |
|---|---|
| `ok` | the object is there and its size matches the build. With `--deep`, its ZIP reads and its sha256 matches too. A note is added, without failing the check, if the content type is not `application/zip` or the attachment disposition is missing |
| `ready` | `--db-only` only: the build recorded a package and nothing checked the storage. Not the same claim as `ok` |
| `pending` | a build is queued or running. Not a fault |
| `missing` | a published collection that never had a package. Listed by default; build it with `build_download_packages --missing-only` |
| `incomplete` | the package is there and downloadable, but the build could not obtain one or more resources — see the row's reason and `warnings`. **Not** counted as broken |
| `stale` | still `pending`/`building` past `ZALF_DOWNLOAD_PACKAGE_TIME_LIMIT`: the worker died. A rebuild may be requested |
| `failed` | the build itself failed; the last line of its error is shown |
| `no-asset` | the row says `ready` but no asset is linked — the asset was deleted under it |
| `mismatch` | the stored size differs from what the build recorded, the object is empty, or (`--deep`) the sha256 differs |
| `corrupt` | `--deep`: not a readable ZIP, or a member fails its CRC — which is what catches a truncated upload that still has a valid central directory |
| `gone` | the object or file is not there at all |
| `unreachable` | the storage could not be asked: wrong credentials, wrong endpoint, network. Counted as broken, because downloads are failing for visitors too |

Everything from `stale` down counts as broken for `--fail-on-broken` and for the
admin page's warning.

`--orphans` covers the other direction: objects under the configured prefix that
no asset references, and package assets — local as well as S3 — that no
`DownloadPackage` row references. Both are bytes being paid for that nothing
will ever serve. See [what happens when a map is
deleted](#sharing-a-bucket-and-what-happens-when-a-map-is-deleted) for how they
come about.

Checks use a client with a 5 s connect and 15 s read timeout and two attempts
(`s3_client(for_check=True)`), so a wrong endpoint fails in seconds rather than
the default minute per attempt.

## Inspecting the bucket with s3cmd

GeoNode never serves the ZIPs itself, so `s3cmd` is the way to see what is
actually stored.

**Configure.** Write a config of its own rather than `~/.s3cfg`, so it does not
collide with other buckets:

```ini
# ~/.s3cfg-packages   (chmod 600)
[default]
access_key = <ZALF_DOWNLOAD_S3_ACCESS_KEY_ID>
secret_key = <ZALF_DOWNLOAD_S3_SECRET_ACCESS_KEY>
host_base = fsn1.your-objectstorage.com
host_bucket = %(bucket)s.fsn1.your-objectstorage.com
bucket_location = fsn1
use_https = True
signature_v2 = False
human_readable_sizes = True
```

`host_base`/`host_bucket` are `ZALF_DOWNLOAD_S3_ENDPOINT_URL` without the scheme
and `bucket_location` is `ZALF_DOWNLOAD_S3_REGION`, so adjust both for another
region or provider. Keep the `%(bucket)s` placeholder — hardcoding a bucket name
there pins the config to that single bucket. With
`ZALF_DOWNLOAD_S3_ADDRESSING_STYLE=path`, drop the `%(bucket)s.` prefix instead.

The two keys are the ones from the SOPS-encrypted env, not the global `AWS_*`
credentials. Against a running stack they can be read from the container:

```bash
docker exec <django container> printenv ZALF_DOWNLOAD_S3_ACCESS_KEY_ID
docker exec <django container> printenv ZALF_DOWNLOAD_S3_SECRET_ACCESS_KEY
```

**Use.** `$B` below is
`s3://<ZALF_DOWNLOAD_S3_BUCKET>/<ZALF_DOWNLOAD_S3_PREFIX>`:

```bash
alias s3p='s3cmd -c ~/.s3cfg-packages'
B=s3://bonares-download-packages/download-packages

s3p ls --recursive "$B/"                    # every package, with size and build time
s3p du "$B/"                                # total space the packages take up
s3p info "$B/<uuid>/<slug>.zip"             # size, MD5, content-type, content-disposition
s3p get "$B/<uuid>/<slug>.zip"              # download one to inspect it
s3p signurl "$B/<uuid>/<slug>.zip" +3600    # presigned URL, as the API hands out
```

One object per package, keyed `<prefix>/<uuid>/<map-slug>-<map-pk>.zip`, where
the UUID is fresh for every upload.

> **Deleting with `s3cmd` leaves the database behind.** The `DownloadPackage`
> row and the `Asset` still point at the gone object, and the API keeps
> reporting the package as `ready` until something tries to serve it —
> `download_package_status` reports it as `gone`. Remove packages through the
> Django admin (S3 assets, which deletes the object too) or rebuild them with
> `build_download_packages --map <ID>`, and reach for `s3cmd del` only for
> orphans that no asset references any more.
> `download_package_status --orphans` is what lists those.

## Operations and troubleshooting

**Celery.** Builds run on the queue `zalf.download_package`, which exists so a
long build can be moved to a dedicated worker. The default worker consumes it as
long as `celery-cmd` only excludes `harvesting`, so no extra worker is needed
out of the box.

**GeoServer.** Datasets that need an export are subject to GeoServer's
`download.properties` limits (`maxFeatures`, `hardOutputLimit`, raster limits).
Raise them for large layers, or the export fails and the build fails with it.

**Startup noise.** Every `manage.py` command, not just these, prints GeoNode's
own start-up lines first — *Metadata handlers from config*, *FileValidation
registry installed*, *Registered Asset handlers*, *Loaded N DataCite
account(s)* — plus two warnings from upstream code:

- `RuntimeWarning: Accessing the database during app initialization` comes from
  `geonode/proxy/apps.py` → `geonode/proxy/utils.py`, which queries in its
  `AppConfig.ready()`. Upstream, unmodified in this fork, and harmless.
- `warning: The 'fitz' API is deprecated` comes from PyMuPDF's compatibility
  shim.

All of it is noise, none of it is these commands. The logging and the
`RuntimeWarning` go to **stderr** while the report goes to **stdout**, so
redirecting separates them; the `fitz` line is a bare `print` to stdout and has
to be filtered:

```bash
manage.py download_package_status 2>/dev/null | grep -v fitz
```

| symptom | likely cause |
|---|---|
| build fails with *no publicly downloadable files* | the linked resources are not published, only the map is. The package holds what the publication made public |
| the row sits in `building` forever | the worker died. After `ZALF_DOWNLOAD_PACKAGE_TIME_LIMIT` it may be rebuilt; `download_package_status` reports it as `stale` |
| a package is `incomplete` | the build could not obtain a resource. Read `warnings` on the row (`manage.py download_package_status --map <ID>`, or the admin's Incomplete column); usually a provider that was down or an external URL that was refused. Rebuild once it is reachable |
| every external fetch is refused | the worker has no egress, or `ZALF_DOWNLOAD_EXTERNAL_ALLOWED_HOSTS` does not list the provider. If the URL is an internal one, the fix is the resource's URL, not the allowlist — an internal address is refused on purpose |
| the state endpoint answers `enabled: false` | `ZALF_DOWNLOAD_PACKAGE_ENABLED` is off in that environment |
| the download 404s although the state is `ready` | the object is gone. `download_package_status` says `gone`; rebuild it |
| the browser saves the ZIP under a random name | the object has no `attachment` content disposition — it was not uploaded by this handler. Rebuild it |
| the build fails on upload against a non-AWS provider | boto3 ≥ 1.36 sends CRC checksums by default and some providers reject them. The handler sets `when_required`; check it has not been overridden |
| `unreachable` for everything | credentials or endpoint. `s3cmd info` with the same values will say which |
| the pod is evicted mid-build | `ZALF_DOWNLOAD_PACKAGE_BUILD_ROOT` points at `/tmp`, which is an `emptyDir` |

**Monitoring.** `download_package_status --fail-on-broken` is meant for
cron: it exits 1 when anything is broken, and `unreachable` counts as broken
because visitors' downloads are failing too.

---

## Implementation map (developers)

| file | holds |
|---|---|
| `geonode/zalf/download_packages.py` | building: resource selection, `can_export`, `_resource_files`, the ZIP, `MANIFEST.txt`, `request_build`, `run_build`, `is_enabled` |
| `geonode/zalf/external_data.py` | external URLs: `assert_safe_url`, `fetch`, `external_sources`, `map_layer_sources` |
| `geonode/zalf/download_package_checks.py` | validation: `check_package`, `check_packages`, `find_orphans`, `find_dangling_assets` |
| `geonode/zalf/s3_assets.py` | `S3AssetHandler`, `S3AssetDownloadHandler`, `s3_client` |
| `geonode/zalf/models.py` | `DownloadPackage`, `S3Asset` |
| `geonode/zalf/tasks.py` | the Celery task |
| `geonode/zalf/api/download_package_views.py` | the two endpoints |
| `geonode/zalf/admin.py` | the changelist, both actions, the validation page |
| `geonode/templates/zalf/admin/` | the changelist override and the validation page |
| `geonode/zalf/tests/test_download_packages.py` | the whole feature, 150 tests |

Client side (`geonode-mapstore-client`):
`js/plugins/PublishDataCollection.jsx` (the dialog checkbox and the steward
button), `themes/zalf/utils/DownloadPackageUtils.js`,
`themes/zalf/components/content/DatasetLandingPage.jsx` (the ZIP link), and the
`PublishDataCollection` entries in `static/mapstore/configs/localConfig.json`.
