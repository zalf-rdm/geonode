# ZALF GeoNode vs. upstream GeoNode

This is the map of where `zalf-rdm/geonode` deliberately differs from `GeoNode/geonode`.
It exists so that an upstream merge is a review rather than an archaeology exercise: when a
merge conflicts, this page should tell you *why* our side looks the way it does.

**Keep this file up to date.** Any change to `zalf-rdm/geonode` that adds, removes or alters
a divergence from upstream belongs here, in the same PR as the change.

> Reference point: the current fork base is upstream commit `7a6c46e44` (2025-11-11),
> i.e. GeoNode 5.0.3. Update this line when the fork is rebased or a new upstream release
> is merged.

---

## How the divergences are organised

There are three kinds, and the distinction matters when resolving a merge:

| Kind | Merge strategy |
|---|---|
| **Additive** — new files upstream does not have (`geonode/zalf/`, `zalf_docs/`, …) | Never conflicts. Keep ours. |
| **Configured** — upstream code driven by ZALF settings/env | Prefer upstream code, re-check our env defaults still make sense. |
| **Patched** — upstream files edited in place | The risky ones. Each is listed below with its reason; re-apply deliberately. |

---

## 1. The `geonode.zalf` app (additive)

`geonode/zalf/` is entirely ours, registered via `INSTALLED_APPS += ("geonode.zalf",)`
([settings.py:2390](../geonode/settings.py#L2390)). `UploadAppConfig.run_setup_hooks()` is the
single wiring point — URL patterns, template-dir priority, DataCite config warnings and the
catalogue signals all attach from there.

| Module | Purpose |
|---|---|
| `api/datacite.py` | DOI registration against DataCite; see [data_publication_workflow.md](data_publication_workflow.md) |
| `api/cms_*.py`, `models.py` | Lightweight CMS (highlighted cases, spotlight banners) for the landing page |
| `catalogue.py` | ISO scope codes — see §4 |
| `signals.py` | Catalogue signal wiring — see §4 |
| `templatetags/zalf_iso.py` | Exposes the scope codes to the ISO XML template |
| `management/commands/zalf_sync_csw_scope.py` | Backfills scope codes into existing records |

## 2. BonaRes metadata model (patched — `geonode/base/models.py`)

The fork adds seven models to `geonode.base` for DataCite/BonaRes-grade metadata:

`RelatedIdentifierType`, `RelationType`, `ResourceTypeGeneral`, `RelatedIdentifier`,
`Organization`, `Funding`, `RelatedProject`.

These are surfaced through a custom metadata handler, `geonode.metadata.handlers.zalf.ZalfHandler`,
registered in [metadata/settings.py](../geonode/metadata/settings.py) alongside the upstream handlers,
with its own JSON schema at `geonode/metadata/schemas/zalf.json`. `JSONSCHEMA_BASE` also points
at that schema rather than upstream's.

**Merge note:** upstream changes to `MetadataHandler` interfaces ripple into `zalf.py`.

## 3. ORCID-only login (configured + patched)

Driven by `SOCIALACCOUNT_ONLY`, with ORCID brokered through Keycloak via allauth's
`openid_connect`. Full detail in [orcid_only_login.md](orcid_only_login.md). Touches
`geonode/people/` (profile model gains `orcid_identifier`, profile extractor) and several
templates.

## 4. Catalogue / CSW (patched)

The most heavily diverged area, and the one to read carefully on merge.

### 4.1 Service metadata (`settings.py`)

`PYCSW["CONFIGURATION"]["metadata"]` carries ZALF identification, provider, contact and a
filled-in INSPIRE block, all `os.getenv`-driven from `PYCSW_*` variables so the values live in
the environment rather than in code. Upstream ships placeholders (`"Organization Name"`,
`"YYYY-MM-DD"`); do not let a merge reintroduce them.

INSPIRE specifics worth knowing:
- `languages_supported` uses ISO 639-2/B (`ger`, `eng`).
- `gemet_keywords` must be exact GEMET "INSPIRE themes" labels — pycsw stamps them
  `inspire_common:inspireTheme_eng`, so free text will not validate.
- `temp_extent` needs **both** bounds: pycsw writes `StartingDate` and `EndDate`
  unconditionally, so an open-ended extent cannot be expressed.
- `PYCSW_INSPIRE_DATE` and `PYCSW_INSPIRE_TEMP_EXTENT_END` are manual — bump them when the
  block changes.

### 4.2 Which resources the CSW exposes

```python
PYCSW["FILTER"] = ast.literal_eval(os.getenv("PYCSW_FILTER", "{'resource_type__in': ['dataset', 'map']}"))
```

Upstream's `GeoNodeRepository.query()` falls back to datasets only, which hides maps from
harvesters entirely.

### 4.3 ISO scope codes (issue #707)

FAIRagro harvests our CSW and needs to tell maps from datasets from tables:

| Resource | `gmd:MD_ScopeCode` |
|---|---|
| Map (including `tabular-collection`) | `series` |
| Dataset with `subtype="tabular"` | `nonGeographicDataset` |
| Document (PDF, report, …) — ZALF only | `nonGeographicDataset` |
| Everything else | `dataset` |

**Documents (ZALF only).** ISO 19115 lists no `MD_ScopeCode` for a document — there is no
`document` value in `HIERARCHY_LEVELS` — so a document reports `nonGeographicDataset`,
the nearest honest code, instead of upstream's blanket `dataset`. The branch is
`NON_GEOGRAPHIC_RESOURCE_TYPES` in `iso_scope_code()`, marked `ZALF:` in the source.
Documents also take the extent-suppression path (see `is_non_geographic()`), since a PDF
carries no geometry and its placeholder bbox would otherwise claim world coverage.

The code lives in `geonode/zalf/catalogue.py` and reaches **two** places that must agree:

1. the stored `metadata_xml` (what pycsw dumps verbatim for `elementsetname=full`), via the
   `zalf_iso` template tags in `catalogue/zalf_metadata.xml`;
2. the **`csw_type` column**, which backs `dc:type`, the `apiso:Type` queryable harvesters
   filter on, and `hierarchyLevel` in brief/summary records.

Also in the template:
- **The series lists its members, not the other way round.** A map's record carries one
  `gmd:aggregationInfo/MD_AggregateInformation` per published member **dataset and
  document**, holding the member UUID in `aggregateDataSetIdentifier` with
  `associationType=crossReference`. Dataset records are left completely untouched — no
  `gmd:parentIdentifier`.

  The reason is cardinality: a dataset can belong to several maps, while ISO allows exactly
  one `parentIdentifier`, so a child-side link would have to pick one map arbitrarily and go
  stale for the rest. `aggregationInfo` is `0..n`, so the series side represents the real
  many-to-many shape. It sits between `resourceConstraints` and `spatialRepresentationType`
  in the `AbstractMD_Identification` sequence.

  On the association type: ISO 19115-1 has a precise `isComposedOf`, but these records cite
  the 2005 gmxCodelists `DS_AssociationTypeCode`, which has no whole-to-part value —
  `crossReference` is its generic one. Change `SERIES_ASSOCIATION_TYPE` in
  `geonode/zalf/catalogue.py` if a harvester needs something else.
- The geographic extent is suppressed for anything `is_non_geographic()` reports, which
  covers tabular datasets **and** `tabular-collection` maps (a series of tables is still a
  series by scope code, but the union of its members' placeholder world bboxes is just the
  world again). Keyed on that helper rather than on the scope code for exactly that reason.
- `gmd:hierarchyLevelName` is emitted whenever the scope code is not `dataset`, and
  `DQ_Scope/gmd:levelDescription` whenever it is neither `dataset` nor `series` — both are
  conditionally mandatory in ISO 19115 and both are optional in the XSD, so only a
  conformance check catches their absence.
- The temporal extent uses `gml:` (`http://www.opengis.net/gml`), matching upstream. The fork
  had switched it to a `gml32:` prefix bound to `http://www.opengis.net/gml/3.2`, which made
  every record carrying a temporal extent invalid against the very schema its own
  `xsi:schemaLocation` cites.

**Membership is defined once.** Upstream's two accessors disagree: `Map.datasets` matches on
`MapLayer.name`, while `Dataset.maps` follows the `MapLayer.dataset` FK — so a layer with one
but not the other is visible from one direction and invisible from the other.
`series_member_datasets()` and `owning_series()` in `geonode/zalf/catalogue.py` both accept
FK **or** name, so the series record and the refresh that keeps it current cannot disagree.

**Documents as members (ZALF only).** A document cannot be a `MapLayer` — a layer needs a
`Dataset` — so it reaches a map through `LinkedResource` instead. `series_member_resources()`
unions the layer datasets with the map's published linked documents, and `series_members()`
(the template tag's entry point) reads from it. Without that union a document could sit on a
map and be listed under its own UUID in CSW, yet never appear in the map's series record.

`geonode/zalf/signals.py` connects upstream's `catalogue_post_save` / `catalogue_pre_delete`
for `Map` (upstream wires only `Dataset` and `Document`), keeps `csw_type` in sync, and — since
the dependency runs member → series — regenerates a dataset's owning maps when it is saved or
deleted. Two details:

- The refresh compares a fingerprint of what the series record actually embeds (member uuid
  plus `is_published`). A dataset save that changes nothing else would otherwise cost a pycsw
  dispatch and a full template render per owning map.
- The delete case needs a `pre_delete` stash: `MapLayer.dataset` is `on_delete=SET_NULL`, so
  by `post_delete` the link is already gone.
- **Linked resources refresh their map (ZALF only).** `LinkedResource` has no upstream signal,
  so `refresh_linked_series_map` regenerates the *source* map on `post_save` and `post_delete`
  of a link. This is what keeps a newly attached document in the map's series record.

`sync_csw_type()` skips resources with `metadata_uploaded_preserve`, matching the backfill
command. `csw_type` drives dc:type and brief/summary `hierarchyLevel` while the preserved XML
drives the full record; deriving one without the other makes them contradict.

Backfill existing records with `manage.py zalf_sync_csw_scope` (supports `--dry-run`,
`--type`, `--id`).

### 4.4 ISO XML template

`geonode/catalogue/templates/catalogue/zalf_metadata.xml` is a ZALF fork of upstream's
`full_metadata.xml`, selected via `CATALOG_METADATA_TEMPLATE`. Differences: GDI-DE compliant
role labels (`geonode/catalogue/templatetags/gdi_de.py`), multi-valued contact roles,
`LanguageCode` elements instead of plain strings, a URI-form CRS code, and the scope-code work
above.

**Role labels.** `gdi_de.py` maps a `Roles` *label* to a GDI-DE/ISO role value, and any label
missing from `GDI_DE_ROLE_LABEL_MAPPING` is silently dropped from the record (the template
skips the whole contact). `METADATA_AUTHOR`'s label was renamed `Metadata Author` → `Author`
(commit `b60a56eec`, issue #292) without updating the mapping, so every author role vanished
from ISO output between then and this fix. When renaming a `Roles` label, update the mapping
in the same commit — the tests do not cover it.

### 4.5 pycsw queryable mappings

`pycsw_local_mappings.py` repoints two queryables away from raw related managers, because
pycsw assigns queryables straight into XML and chokes on non-strings:

| Queryable | Points at | Why |
|---|---|---|
| `pycsw:Contacts` | `ResourceBase.csw_contacts()` | was a `ManyRelatedManager`; broke the DataCite output schema (#724) |
| `pycsw:Publisher` | `ResourceBase.publisher_csv` | was a list of Profiles; broke *every* GetRecords response as soon as a matched resource had a publisher |

Unpublished resources are excluded in `GeoNodeRepository._get_repo_filter()` rather than in the
default `PYCSW["FILTER"]`, so a deployment overriding that setting cannot accidentally expose
them (#706).

## 5. Metadata editor saves the concrete instance (patched)

[metadata/api/views.py](../geonode/metadata/api/views.py) — the view holds a bare `ResourceBase`
(`ResourceBase.objects` is *not* a polymorphic manager), while `metadata_manager` rebinds to
`get_real_instance()` internally. Django matches `post_save` receivers on the exact sender
class, so upstream's `resource.save()` only ever fired `sender=ResourceBase` receivers — never
the `sender=Dataset/Document/Map` ones that regenerate the catalogue XML. Every metadata edit
was therefore invisible over CSW. We save `resource.get_real_instance()` instead.

## 6. Tabular / non-spatial data (patched)

Companion to the `contrib_datapackage` importer, which stamps imported tables with
`subtype="tabular"`:

- `Map` gains subtype `tabular-collection` when all its layers are tabular
  ([maps/api/views.py:118](../geonode/maps/api/views.py#L118)).
- WFS links and a proper `download_url` for tabular datasets; GWC calls skipped for
  non-spatial data.

## 7. Operational and UI additions (mostly additive)

- **Landing pages / institutional templates** — `geonode/templates/` (imprint, privacy,
  data policy, how-to-cite, publications, …) and a `zalf/` template tree.
- **AGROVOC importer** — `geonode/base/management/commands/geonode-agrovoc-importer`.
- **GWC management command** — `geonode/geoserver/management/commands/gwc.py`.
- **Upload validation** — `geonode/upload/zip_validation.py`, `geonode/documents/validation.py`.
- **LDAP, Sentry, Slack** settings blocks.
- **CI** — `.github/workflows/checks.yml` plus per-version Docker publish workflows.

---

## Known limitations

- **Person/profile edits do not regenerate catalogue XML.** Contact details
  (`individualName`, `organisationName`, e-mail, …) are baked into each resource's stored
  `metadata_xml` at generation time. Editing a `Profile` updates no resource, so every ISO
  record referencing that person keeps the old details until something else triggers a
  regeneration. Accepted for now; `manage.py zalf_sync_csw_scope` re-renders everything if a
  bulk refresh is needed.
- **Series membership is not queryable.** The member UUIDs live in the series record's XML
  body only; there is no pycsw queryable for `gmd:aggregationInfo`, so harvesters cannot
  filter on it. They can read it out of the record.
- **Saving a dataset costs one CSW dispatch per owning map**, because the map's record embeds
  its member list. Fine at current volumes; move to Celery if dataset saves get slow.
- **Extent suppression only reaches `elementSetName=full`.** pycsw dumps the stored XML only
  for `full`; for `brief`/`summary` (the CSW default) it rebuilds the record and appends
  `EX_GeographicBoundingBox` from `csw_wkt_geometry` unconditionally (`apiso.py`, outside any
  `esn` guard). A tabular record requested as `summary` therefore still comes back declaring
  `nonGeographicDataset` *and* a world bbox, and still matches BBOX queries.

  Not safely fixable at our layer, and all three candidate fixes were tested and rejected:
  an empty string makes PostGIS raise `parse error - invalid geometry` inside
  `st_intersects(st_geomfromtext(...))`, failing every BBOX query; `POLYGON EMPTY` is valid to
  PostGIS and correctly non-intersecting but makes pycsw's `wkt2geom` return
  `(nan, nan, nan, nan)`, emitting `<gco:Decimal>nan</gco:Decimal>`; `NULL` would be clean on
  both sides but the column is `NOT NULL`, so allowing it means a migration on an upstream
  model. Harvesters requesting `full` — QGIS among them — are unaffected.
- **`layer.restriction_code_type` does not exist on any model** (the field is
  `restriction_code`). The `{% if %}` guarding the resource-constraints block in
  `zalf_metadata.xml` is therefore always false, and access constraints never appear in ISO
  records. Django templates swallow the `AttributeError`. Not yet fixed.
- **Child tables carry shadow translation columns.** `maps_map`, `layers_dataset` and
  `documents_document` each have `*_en` columns for six fields inherited from `ResourceBase`,
  because each child's `translation.py` registers inherited fields while
  `base/translation.py` registers `ResourceBase` with none. `Map.objects` reads the shadow
  copy, `ResourceBase.objects` reads `base_resourcebase`. This is upstream behaviour and
  normal writes keep both in sync — but code that writes through the bare parent and then
  saves the child will revert the write.
- **`sparse_field_registry` is a module-level singleton** that tests register into and never
  clean up, so sparse fields leak between tests in a process. A test doing a full metadata
  `PUT` will fail on unrelated registered fields; use `PATCH` instead.
# Upstream divergences

Where `zalf-rdm/geonode` differs from upstream `GeoNode/geonode`, and why.

**Maintenance rule:** every change that adds to, or alters, fork-only code belongs
in this file in the same commit. If a change touches upstream code, say so
explicitly — those are the ones that hurt at merge time.

Each area below names the files involved so a merge conflict can be traced back
to an intentional decision rather than re-litigated from scratch.

---

## 1. DataCite / RDM metadata extension (`geonode.base`)

The fork extends `ResourceBase` with DataCite-aligned metadata so published
datasets can be minted and described to RDM standards.

**Models added** (`geonode/base/models.py`):

| Model | Note |
|---|---|
| `Funder` | |
| `FundingReference` | |
| `RelatedIdentifier` | |
| `RelatedIdentifierType` | **`label` is the primary key**, not an auto id |
| `RelationType` | **`label` is the primary key**, not an auto id |

**`ResourceBase` fields added:** `abstract_translated`, `date_type`, `funders`,
`method_description`, `other_description`, `related_identifier`,
`series_information`, `subtitle`, `table_of_content`, `technical_info`,
`title_translated`, `use_contraints`.

**Migration branch.** This extension runs on its own migration lineage that was
later merged back into upstream's:

```
0086_auto_20230324_1219  →  0087_auto_20230329_1513  →  0088_auto_20230330_0640
  →  0090_auto_20230330_0718  →  0091_auto_20230331_0757
  →  0094_auto_20230331_0918  →  0095_auto_20230331_0923
       ↓ merged with upstream 0088_auto_20231019_1244 at
0096_merge_0088_auto_20231019_1244_0095_auto_20230331_0923
```

Upstream occupies the same numbers with different migrations
(`0086_linkedresource`, `0087_thesauruskeyword_icon`, `0089_resourcebase_advertised`,
`0091_create_link_asset_alter_link_type`, …). **Expect collisions on every
upstream merge that adds `base` migrations** — a new merge migration is the
normal resolution, not renumbering.

**Seed data.** `geonode/base/fixtures/initial_data.json` ships the controlled
vocabularies: 18 `base.relatedidentifiertype` rows and 27 `base.relationtype`
rows. Because `label` is the PK on both models, these rows *are* their own
identity — the integer `pk` values in the fixture are vestigial and ignored on
load.

> **Trap for tests.** `GeoNodeBaseTestSupport` loads `initial_data.json`
> (`geonode/tests/base.py:52`), so `DOI`, `IsSourceOf` and the rest already exist
> before any test body runs. Creating one with `objects.create(label=...)` raises
> `IntegrityError: duplicate key value violates unique constraint
> "base_relatedidentifiertype_pkey"`. Use
> `get_or_create(label=..., defaults={"description": ...})`, and keep
> `description` out of the lookup — several fixture rows carry an empty
> description (e.g. `IsSourceOf`), so matching on it misses and collides anyway.

**API surface:** `geonode/base/api/serializers.py`, `geonode/base/api/views.py`.
Tests: `RelatedIdentifierApiTests` in `geonode/base/api/tests.py` (issue #784).

---

## 2. ORCID-only login via Keycloak (`geonode.people`)

ORCID is brokered through ZALF's Keycloak instance and consumed with
django-allauth's `openid_connect` provider. GeoNode never talks to orcid.org
directly and **does not use the ORCID Members API** — the declared scopes are
`openid`, `email`, `profile`.

- `geonode/settings.py` — the `# ORCID` block, roughly lines 2267–2387, plus
  `INSTALLED_APPS += ("geonode.zalf",)` at the end of the file.
- `geonode/people/models.py:147` — `Profile.orcid_identifier` and
  `get_orcid_url()`.
- `geonode/people/migrations/0031_merge_20210205_0824.py` — adds the field.
- `geonode/people/adapters.py` — login plus the "log out of GeoNode and ORCID"
  flow through Keycloak's `end_session_endpoint`.
- `geonode/people/profileextractors.py` — `OrcidExtractor`.
- `geonode/people/tests_orcid_display.py`.

Full writeup: [`orcid_only_login.md`](orcid_only_login.md), including the
member-integration compliance table.

> **Open question.** `OrcidExtractor.extract_organization`
> (`profileextractors.py:247-263`) parses `affiliation.organization.
> disambiguated-organization.disambiguation-source` — hyphenated keys from the
> ORCID *record API* v3.0, not OIDC claims. The `profile` scope does not supply
> an `affiliation` object, and no test covers this path. Either a Keycloak claim
> mapper fetches the record, or the branch silently returns `None` on every
> login. Unresolved as of 2026-10-05.

---

## 3. `geonode.zalf` application

Fork-only Django app; no upstream counterpart, so it merges cleanly.

- `api/datacite.py` — DataCite integration (tests: `tests/test_datacite.py`)
- `api/cms_views.py`, `api/cms_serializers.py`, `api/cms_utils.py` — CMS endpoints
- `middleware.py` — tests in `tests/test_middleware.py`
- `views.py` `resolve_landing_uuid` — `/landing/<uuid>/`, redirects to the resource's landing
  page; DOI target of the publication workflow (tests: `tests/test_landing_redirect.py`)
- `api/views.py` `count_resource_view` — `POST /api/v2/resources/<pk>/view/`, landing page
  view counter for every resource type (tests: `tests/test_view_counter.py`)
- `api/topic_filters.py` — Topic filter-spec validation against the facets registry
  (tests: `tests/test_cms_topics.py`)
- `tests/test_facets_empty_catalogue.py` — regression test for the upstream
  owner/author facet fix (see the 2026-11-05 change-log entry)
- `models.py`, `migrations/0001_cms_initial.py` … `0007_homepagesection_banners.py`
- `views.py`, `urls.py`, `admin.py`, `templatetags/` (`templatetags/zalf_cms.py` —
  `zalf_navbar_topic_columns`, used by the navbar in
  `templates/geonode-mapstore-client/snippets/header.html`)

---

## 4. Data publication workflow

See [`data_publication_workflow.md`](data_publication_workflow.md).

---

## Change log

| Date | Change | Files |
|---|---|---|
| 2026-11-10 | `download_package_status --errors` fixed. The flag only ever *appended* an error line to rows it was already printing, so on a healthy repository it listed every ready package and looked as though it had done nothing -- reported from a live run showing 4 ready maps. It now narrows the listing to failed builds as well, prints `No failed builds` when there are none, and says `error: none recorded` for a failure that stored no message; the summary line still counts the whole repository rather than the printed rows, so a filtered listing keeps its totals. The test that covered the old behaviour asserted it (it expected a `missing` row under `--errors`) and is split into four. Also documented, because every `manage.py` run shows it: the start-up lines and the `RuntimeWarning: Accessing the database during app initialization` are upstream (`geonode/proxy/apps.py` queries in its `AppConfig.ready()`; `geonode/proxy/` is byte-identical to main), the `fitz` deprecation is PyMuPDF's shim, and the noise goes to stderr while the report goes to stdout. | `geonode/zalf/management/commands/download_package_status.py`, `geonode/zalf/tests/test_download_packages.py`, `zalf_docs/download_packages.md` |
| 2026-11-10 | DataCite env sample fixed, and the group names aligned. **Bug:** `.devcontainer/.env_sample` had `ZALF_DATACITE_BASE_UR` -- missing the `L` -- so any stack copied from it silently fell back to the `https://api.datacite.org/` default, pointing a development deployment at **production** DataCite, where a test publish mints a real DOI. Fixed, with a comment saying why the line matters. The placeholder group is also aligned with the one the dev stacks actually use (`bonares_data_stewards`, previously `data_stewards` in the sample and `zalf_data_stewards` in the admin guide), so the sampled, documented and configured names agree. `PUBLISH_DATA_COLLECTION_ALLOWED_GROUPS` gained a note that it also gates the download packages through `can_publish_data_collection()`: only a manager of one of these groups may build or rebuild a package or see its internal state, while downloading a finished one needs only view on the map. No behaviour change. | `geonode/settings.py`, `.devcontainer/.env_sample`, `zalf_docs/data_publication_workflow.md` |
| 2026-11-09 | **Download packages for published data collections** (#659). Upstream GeoNode offers no map download: `DownloadArrayLinkField` returns `[]` for maps. Researchers clicked through one download per layer and document. A map now gets **one ZIP of everything anonymous visitors may download**, which after publication is exactly what the publication made public. **This replaces the custom Java WPS process sketched in #659**: building is Python and Celery only, and the bytes are served by object storage, not by GeoServer or the institute's uplink. **(1) Contents.** The task reuses what GeoNode already keeps. It takes each resource's own `LocalAsset` (the importer's original upload, a document's file) and falls back to GeoNode's dataset export only for datasets without one. That export is `DatasetDownloadHandler`'s WPS `gs:Download` with the same template and format rules, subclassed to take the resource directly and to **stream to disk**, because upstream `process_dowload` buffers the whole response in memory. `MANIFEST.txt` records each file's origin and SHA-256. **(2) Storage: `S3Asset` and `S3AssetHandler`, new in the fork.** GeoNode ships only `LocalAssetHandler`, whose storage is hard-wired to the filesystem. The new handler is configured only by `ZALF_DOWNLOAD_S3_*`, not the global `AWS_*` settings, so it serves any S3-compatible provider (Hetzner first) and never touches GeoNode's other storage. It sets `request_checksum_calculation`/`response_checksum_validation` to `when_required`, because boto3 ≥ 1.36 sends CRC checksums by default and S3-compatible providers have rejected them. It sets no canned ACL, since public mode relies on a bucket policy. Each upload gets a fresh key, so a rebuild never overwrites the object being served. `clone` copies server-side (GeoNode clones a map's assets with the map), and `post_delete` deletes the object. Without a bucket, the package is a `LocalAsset`. **(3) Authorization is by *view* on the map, through a ZALF endpoint, not GeoNode's asset endpoint.** `get_perms_response` requires `download_resourcebase` on the linked resource, and `_build_public_perm_spec` deliberately grants maps view only. Granting download on maps instead would have changed publication semantics and required re-permissioning every published map. The relaxation is safe because the package is built from publicly downloadable files only. **Consequence to know:** a package is a snapshot, so restricting a resource after a build leaves it in the package until the next rebuild. **Also by design: GeoNode does not gate the bytes.** It checks the map's visibility when it issues the 302, not per byte, so the presigned URL the visitor receives is a forwardable capability for `ZALF_DOWNLOAD_S3_URL_EXPIRY` and is visible in any browser's network log. That is acceptable only because a package contains nothing that is not already publicly downloadable, and the repository's data is open; the endpoint is for discovery and download counting, not access control. S3 cannot be made to enforce GeoNode permissions -- its API has no authorizer hook, so per-request enforcement would need a reverse proxy doing `auth_request` against GeoNode and streaming from the bucket, sited in the bucket's own datacentre to keep the bytes off the institute's uplink. Not built. The expiry stays at an hour on purpose: SigV4 validates it when a request is accepted, so a long transfer finishes, but a shorter window would fail a resumed multi-GB download. **(4) Triggers.** The publish endpoint takes `build_download_package` (default `true`, a checkbox in the client's publish dialog) and queues the build with `transaction.on_commit`, after the public permissions are written. Existing maps are covered by `POST /api/v2/maps/<id>/download_package/` (data stewards), a steward button on published maps, the *Download packages* admin action, and `manage.py build_download_packages`. One build per map at a time; a row stuck in `building` past the task's time limit may be restarted. A rebuild links the new asset before deleting the old one, so the download never disappears. **(5) Activation switch.** `ZALF_DOWNLOAD_PACKAGE_ENABLED` is **off unless a deployment sets it** (changed from defaulting on, 2026-11-10): the feature writes multi-GB archives and uploads them to a bucket, so a deployment with no bucket and no scratch space on a PVC should stay inert rather than fill its disk on the first publication. Nothing in `zalf-project` or `geonode-k8s` set the variable, so **every environment has to add it**, `repository-e`/`fizz` included, or packages silently stop being offered; the dev `.env` files and `.devcontainer/.env_sample` now carry it explicitly. It is checked by every entry point — publication, the map endpoint, the admin action and the management command — and the download endpoints answer 404 while it is off, which is how the client learns to hide its buttons (`enabled` in the state payload). Packages already built are **kept, not deleted**, so switching it back on restores them; `download_package_status` keeps reporting while it is off, and a build queued before the switch was flipped is recorded as failed rather than left pending, which would block the next request until the task's time limit. The `S3AssetHandler` registration and the queue stay in place when the feature is off, so earlier packages remain resolvable (asset admin, deleting a map) and in-flight tasks can drain. **(6) Operations.** The task runs on the new queue `zalf.download_package`. The default worker consumes it, since `celery-cmd` only excludes `harvesting`. Scratch space is `ZALF_DOWNLOAD_PACKAGE_BUILD_ROOT` on the statics PVC, because `/tmp` is an `emptyDir` in the geonode-k8s chart and a multi-GB build there risks pod eviction. The bucket is inspected with `s3cmd` using a config of its own; deleting an object that way leaves the `DownloadPackage` row and the `Asset` behind, so removal goes through the asset admin or a rebuild (`build_download_packages --map <ID>`; there is no `--rebuild` flag, since building a map that already has a package *is* the rebuild). **(7) Validation.** A row records what its last build concluded, so nothing in it notices an object removed, truncated or never uploaded. `download_package_checks.py` asks the storage instead -- object present, size as built, and with `--deep` the ZIP read and the sha256 compared -- and classifies each package as ok, pending, missing, stale (a build whose worker died), failed, no-asset, mismatch, corrupt, gone or unreachable. It also finds objects under the prefix that no asset references and assets no row references, which is how a failed delete or a restored database is caught. One implementation, two front ends: `manage.py validate_download_packages` (with `--fail-on-broken` for cron) and a *Validate storage* page plus a per-row action in the Download packages admin. `S3Asset` is registered in the admin as well, since GeoNode registers only `LocalAsset` and a dangling S3 asset could otherwise not be inspected or removed through the admin at all. Checks never run on the changelist itself: one request per row would make the list as slow as the bucket is far away. `s3_client(for_check=True)` adds a 5 s connect / 15 s read timeout with 2 attempts, so a wrong endpoint fails in seconds instead of minutes. **Documented in** `zalf_docs/download_packages.md`: contents, storage, the switch, every setting, all three management commands with their options, the endpoints, the admin pages, validation and a troubleshooting table. **Verified:** 73 new tests (`test_download_packages.py`, including the activation switch and validation) and all 250 `geonode.zalf` tests pass; the upstream `geonode.assets` suite passes with the second handler registered; `makemigrations --check` is clean. The S3 handler is tested against a mocked boto3 client; A smoke test against a real Hetzner bucket (nbg1) passed: upload, presigned download, delete. **Upstream files touched:** `geonode/settings.py` (the `ZALF_DOWNLOAD_*` block, one `ASSET_HANDLERS` entry, one queue) and `pyproject.toml` (`botocore` declared, as `s3_assets.py` imports it directly; deptry DEP003). | `geonode/settings.py`, `pyproject.toml`, `geonode/zalf/{models.py,admin.py,s3_assets.py,download_packages.py,download_package_checks.py,tasks.py}`, `geonode/zalf/api/{download_package_views.py,serializer.py,urls.py,views.py}`, `geonode/zalf/management/commands/{build_download_packages.py,download_package_status.py,validate_download_packages.py}`, `geonode/templates/zalf/admin/{download_package_change_list.html,download_package_validation.html}`, `geonode/zalf/migrations/0011_download_packages.py`, `geonode/zalf/tests/test_download_packages.py`, `zalf_docs/download_packages.md` (the feature's own document; `data_publication_workflow.md` keeps a summary and links to it) |
| 2026-11-09 | **The fork's pages localised for all four supported languages** (#901). Every earlier i18n change filled German only and left fr/es "absent so gettext falls back to English", so a French or Spanish reader got the chrome translated and every page body in English. **(1) Catalogues.** A gap analysis of every `trans`/`blocktrans` msgid in the fork templates (`zalf/*`, the `geonode-mapstore-client/snippets/*` overrides, about, data_policy, how_to_cite, publications, submit_data) against the `.po` files found **118 missing or empty in fr and es**, and 13 in de (account menu, `metadata_view.html` snippet, two how-to-cite labels and the two page titles below). All are filled: 43 empty msgstrs in place, the rest appended under one marked block. Two upstream de/fr fuzzy guesses that collided with these msgids are resolved ("Dataset title" was "Datensatz Attribute", "Publisher" was "Publiziert"). **Deliberately not translated into fr/es: `privacy.html` and `privacy-cookies.html`**. They have legal effect, and German and English are the authoritative versions, as with the imprint (#731). `upload.html` is skipped because the ingress shadows it. **The fr/es wording is machine-drafted and needs a native-speaker review.** Terminology follows the existing catalogues ("Politique des données", "Política de datos", "jeu de données" as in the client). "BonaRes Repository" stays untranslated as a brand, as in German. **(2) Hardcoded strings.** The `<title>`s of `zalf/cms.html` and `zalf/trainings.html`, and the "Back to home/trainings" labels the case and training detail views passed to `cms_detail.html`, are now translated. **(3) CMS content is per-language**, following `Topic`: `HighlightedCase` (tab label, eyebrow, title, button text, body), `SpotlightBanner` (kicker, title, description, button text) and `TrainingResource` (title, category, duration, body) gain `<field>_{de,fr,es,it}`. `organizer` is a proper name and stays single. A new `LocalizedFieldsMixin.localized(field, lang)` provides the blank-falls-back-to-base rule, and `Topic.localized_name` now delegates to it. Migration `0010` is schema only. As for topics, **the API sends the raw variants and the client resolves them against MapStore's live locale**, which can differ from Django's; the server-rendered detail pages and `body_html` resolve for Django's active language. The client side, including the editors' translation inputs and a fix to editors that filled the form from list rows lacking `body_markdown` (saving an existing case or training blanked its body), is `zalf-rdm/geonode-mapstore-client#206`. **Verified:** zero gaps on re-running the analysis; the `.mo` files compiled with nothing dropped (de 1473→1488 entries, fr 1224→1344, es 1109→1229); `makemigrations zalf --check` reports no changes; 223 `geonode.zalf` tests pass, including the new `test_cms_translations.py`. **Upstream files touched:** `geonode/locale/{de,fr,es}/LC_MESSAGES/django.{po,mo}`. | `geonode/locale/{de,fr,es}/LC_MESSAGES/django.{po,mo}`, `geonode/templates/zalf/{cms,trainings}.html`, `geonode/zalf/{models.py,views.py}`, `geonode/zalf/api/cms_serializers.py`, `geonode/zalf/migrations/0010_cms_content_translations.py`, `geonode/zalf/tests/test_cms_translations.py` |
| 2026-11-06 | **Log out was invisible in the account menu** (#894). The item is a `<button>`, because logging out posts a CSRF-protected form, so the theme's `.zalf-navigation__utilities-slot .dropdown-menu > li > a` rules **cannot reach it** — an element selector mismatch, not a missing style. It carried an inline `color: #fff`, which was right while the dropdown panel was dark but became white-on-white once **#883** recoloured the panel to `--zalf-nav-panel-bg: #ffffff`: a measured contrast ratio of **1.00:1**. The inline style is replaced by rules in the snippet keyed on the same custom properties the sibling links use (`--zalf-nav-panel-text`, `--zalf-nav-panel-hover-bg`), so the button now renders at **9.35:1**, identical to its neighbours, and a future recolour of the panel carries it along instead of stranding it again. Also fixed while there, since the point is that the item should read as a menu item: it gains the hover/focus highlight its siblings have (impossible before — the inline `background: transparent` outranked any stylesheet `:hover`), `font: inherit` (a button takes the UA font, so it rendered a couple of pixels smaller than the links beside it), `cursor: pointer`, and the links' `10px 16px` padding in place of `3px 20px`, which had left it misaligned. Rules live **inline in the snippet**, as the header snippet's own navigation rules do (#866, #863), so the fix ships with the template that needs it rather than splitting across the client theme repo — and a stylesheet rule could not have won against the inline style anyway. `var(--x, inherit)` fallbacks keep it legible if the snippet is ever rendered without the theme loaded. **Verified:** rendered for a real authenticated user (no inline style survives), and both contrast figures measured in headless Chrome. **Upstream files touched:** none — this template is already a fork override. | `geonode/templates/geonode-mapstore-client/snippets/brand_navbar_default_right_menu_items.html` |
| 2026-11-06 | **The imprint now forwards to the operator's own, in the reader's language** (#731). `/imprint/` served a 119-line local copy of ZALF's legal details, and #731 reports it named the **wrong Board of Directors** — the concrete harm a separately maintained second copy invites. It now redirects to ZALF's page, which they keep current. **Configurable:** `ZALF_IMPRINT_URL_DE` / `ZALF_IMPRINT_URL_EN` in `settings.py`, defaulting to `https://www.zalf.de/de/ueber_uns/Seiten/impressum.aspx` and `https://www.zalf.de/en/ueber_uns/Pages/impressum.aspx`. One setting per language rather than one template, because **the two paths are not parallel** — German under `Seiten`, English under `Pages` — so neither can be derived from the other by swapping the language code. The site's other languages (fr, es, it) fall back to the English setting, since ZALF publishes only those two; the German text stays the legally authoritative one. The redirect is placed on the **URL pattern rather than on each link**, so every existing reference forwards from one definition: the server footer, the client footer (`Footer.jsx`, which links the slash-less `/imprint` and so takes an `APPEND_SLASH` 301 first), the cookie notice, and any published bookmark. **302, not 301, on purpose:** a permanent redirect is cached hard, which would both pin anyone who visited once to zalf.de if a local imprint were restored, and freeze the language chosen on their first visit. The view lives in `geonode/zalf/views.py` so the upstream `urls.py` keeps only the route and one import. `geonode/templates/imprint.html` is deleted rather than left unreachable — recoverable via `git show <this commit>^:geonode/templates/imprint.html`; its 24 msgids are left for `makemessages` to prune. **Verified:** 12 tests, plus the live stack returning the German page for `Accept-Language: de`/`de-AT` and the English page for `en`/`fr`/`es`/none. **Upstream files touched:** `geonode/urls.py` (one route, one import) and `geonode/settings.py` (two settings in the existing `ZALF_*` block). | `geonode/settings.py`, `geonode/urls.py`, `geonode/zalf/views.py`, `geonode/templates/imprint.html` (deleted), `geonode/zalf/tests/test_imprint_redirect.py` |
| 2026-11-06 | **Topic tiles restyled, and topics gained an outline icon** (#863). The homepage topic tile dropped its gradient fill, its 24px radius and its drop shadow for a flat white tile with a 1px `#d9dfdf` hairline, an 8px radius and the label and icon in the navigation bar's dark petrol green; hover darkens only the border, so nothing under the cursor moves or repaints. The tile was already a single `<a>`, so the whole area was clickable and stayed so; focus is drawn with `outline` rather than a `box-shadow` ring, to honour "no shadows" in that state too. The petrol green is **`@zalf-nav-bg`, reused, not a second literal** — the brief asks the tiles to match the navigation bar, so one definition has to drive both. **New `Topic.icon` field**, a free-form slug (`^[a-z0-9-]*$`, 40 chars) with **deliberately no `choices` enum**: the icons are SVG geometry living in the client (`themes/zalf/utils/TopicIcons.js`), which also renders the CMS picker, so the client is the single source of the vocabulary and there is no second list to keep in step across two repos — the same drift this model was created to remove. An unknown name renders no icon rather than breaking the card, and the Django admin field is plain text pointing at the CMS picker. Migration `0009` assigns the ten seeded topics their icons, matched on slug and only where the field is still empty, so curated content is never clobbered; a client-side test asserts the shipped icon set still contains every name that migration uses. An uploaded CMS thumbnail **replaces** the icon rather than sitting above it, drawn at 64px with `object-fit: contain` (at icon size a photo is unreadable, and `cover` would crop a logo). **Verified:** 64 backend tests pass. **Upstream files touched:** none. | `geonode/zalf/{models.py,admin.py}`, `geonode/zalf/api/cms_serializers.py`, `geonode/zalf/migrations/{0008_topic_icon.py,0009_seed_topic_icons.py}`, `geonode/zalf/tests/test_cms_topics.py` |
| 2026-11-05 | **Six defects fixed from a review of the topics change** (#863), all in the client (`zalf-rdm/geonode-mapstore-client#202`); no backend code changed. The one worth recording here because it is a data-visibility rule rather than a UI bug: **hiding every homepage section made all four reappear for visitors.** `selectSectionOrder` fell back to the default order on an empty array, but `HomepageSectionListView` strips inactive rows for anonymous users, so "all hidden" arrives as `[]`. Only a failed request falls back now. It was invisible to the admin who hid them, because staff receive every row and filter client-side — a reminder that the staff and anonymous views of these CMS list endpoints differ and the client must not treat an empty list as an error. The other five were a reorder that rolled back the UI but not the server, a React row keyed by index leaking its search text to the next row, focus lost on every reorder, swallowed facet-fetch errors, and a help string recommending a filter the code excludes. **Upstream files touched:** none. | `zalf_docs/upstream_divergences.md` |
| 2026-11-05 | **Topics: three defects found in testing** (#863). **(1) `filter{author.pk.in}` is broken in this fork and now excluded from topics.** A catalogue URL carrying it returns HTTP 500 — `AttributeError: metadata_author is not a valid field for ResourceBase`. `ResourceBaseSerializer` declares `author = ContactRoleField(..., source="metadata_author")` (`base/api/serializers.py:691`), but `ResourceBase.metadata_author` is a Python **property** over the contacts/ContactRole relation, not a column, so dynamic-rest cannot build an ORM path for it. `AuthorFacetProvider` advertises the key regardless. Added to `UNSUPPORTED_FILTER_KEYS` so a topic cannot generate the link; `owner` is a real FK and still works. **This is pre-existing and wider than topics — the catalogue's own "Authors" sidebar facet produces the same 500 — and is NOT fixed here.** A real fix needs a custom filter backend (as `TKeywordsFilter` does for `filter{tkeywords}`) mapping author to `contacts__pk__in` plus `contactrole__role='author'`, since the role restriction cannot be expressed as a dynamic-rest path. **(2) Every failed CMS save showed only "The topic could not be saved."** `errorMessage` understood just `detail` and `message`, while GeoNode's exception handler returns `{success: false, errors: [...], code: "invalid"}`, so the real reason was always discarded. It now reads that shape plus plain DRF field-error dicts, and `cmsRequest` no longer turns a non-JSON error body (an HTML debug page, a proxy failure) into an opaque `SyntaxError`. **(3) Category values could not be selected in the topic editor.** The value picker was a controlled `<select value="">`; React re-applies that empty value after every render, forcing `selectedIndex` back to -1, so a click never stuck and the browser could stop emitting `change` for the same option. Replaced with a list of toggle buttons (click to add, click again to remove, selection shown inline). The add/remove logic moved into the tested `toggleFilterValue` helper, because `values` and `labels` are positional arrays and a desync silently mislabels filters. **Known limitation, not fixed:** the picker only offers values that some resource already uses, so a clean deployment cannot configure topics until data is published. The vocabularies exist independently (`/api/v2/categories` lists all 20 ISO categories), so a fallback is feasible. **Verified:** 62 backend tests, 59 client specs, and the failing catalogue URL reproduced and confirmed fixed in headless Chrome. **Upstream files touched:** none. | `geonode/zalf/api/topic_filters.py`, `geonode/zalf/tests/test_cms_topics.py` |
| 2026-11-05 | **Spotlight Banners restored as an ordinary homepage section** (#863). Commit `09f2524d0` removed the spotlight carousel from the start page but left the `SpotlightBanner` model, its API, its CMS tab and ~500 lines of `.zalf-homepage__spotlight-*` CSS in place, so the content type existed with nowhere to appear. It is now a section like the others: orderable and hideable from the **Homepage Layout** tab. The carousel markup, the 6 s auto-rotate effect and the previous/next index helpers were **recovered verbatim from `09f2524d0`** rather than reconstructed, so the restored section matches the surviving CSS exactly — the only change is the dropped `renderSectionHead('', false)` call, which rendered an empty eyebrow and an empty `h2` and whose helper is gone. The four slide strings (`previousSlide`, `nextSlide`, `spotlightPagination`, `slide`) were removed by that same commit and are restored in all five client catalogues, also verbatim. `.zalf-homepage__spotlight-kicker` has no rule of its own and never did — it inherits from `spotlight-copy`. Migration `0007` adds the `banners` choice and seeds the row **at position 2**, the slot the carousel held before removal, shifting later sections down with an `F()` expression so an order an admin has already chosen is preserved rather than reset. **Verified:** 61 backend tests and 23 client specs pass. **Upstream files touched:** none. | `geonode/zalf/models.py`, `geonode/zalf/migrations/0007_homepagesection_banners.py`, `geonode/zalf/tests/test_cms_topics.py` |
| 2026-11-05 | **Topics follow-up from testing, plus a CMS-ordered homepage** (#863). **(1) `/api/v2/facets/owner` and `/api/v2/facets/author` returned HTTP 500 on an empty catalogue.** Both providers did `queryset = queryset or get_user_model().objects.none()`. A Django queryset is falsy when it is *empty*, so with no visible resources the `or` substituted a **User** queryset and the following `.values("owner")` / `.values("contacts")` raised `FieldError: Cannot resolve keyword 'owner' into field`. Guarded on `None` explicitly and fell back to an empty `ResourceBase` queryset — the model every other provider is handed. `GetFacetView` always passes a real queryset, so the fallback is purely defensive; the bug was the falsy-empty case. This is an **upstream file** and the only one touched; the regression test lives in the fork's own `geonode/zalf/tests/test_facets_empty_catalogue.py` so `geonode/facets/tests.py` stays untouched. Note the remaining "0 values" in the CMS editor is not a bug: this instance has **no resources**, so every facet legitimately reports a zero count. **(2) Featured and Region dropped as topic filters** on request — added to `UNSUPPORTED_FILTER_KEYS` beside `filter{date}`, so the API rejects them and the editor hides them (the editor now keys its exclusions on the filter param rather than the facet type, to stay in step with the server list). Both facets remain available to the catalogue's own sidebar; this is a topic-level policy only. **(3) `filters[].field` is now always re-derived** from the validated key instead of honouring a client-supplied value that could disagree with it. **(4) Navbar dropdown column count made adaptive.** `is-wide` is a 520px two-track grid, so a short list left the right half empty: `zalf_navbar_topic_columns` now takes `max_per_column=5` and returns one column for up to five topics, two beyond (ten topics still split 5/5, as the hardcoded markup did), and the template applies `is-wide` only when there is more than one column. **(5) Homepage section order is CMS content.** New `HomepageSection` model — a fixed, migration-seeded row set (`cases`, `topics`, `trainings`) that the CMS reorders and hides but never creates or deletes, so the API exposes no create/delete and `key` is read-only. `SpotlightBanner` was initially left out here and added in the follow-up below. `Homepage.jsx` was refactored so the hero stays fixed at the top and the CMS-driven sections render from a keyed map in the configured order, each still hiding itself when it has no content. **(6) Start-page cosmetics:** the "Browse by topic" heading and the per-card "View topic" label are gone (the cards name their own topic), which also retired `renderSectionHead` and the `.zalf-homepage__topic-link` rule. **Verified:** 60 backend tests pass (1 skipped — the thesaurus case, which only applies where thesauri exist). The API write tests use **basic auth, not `force_login`**: `KeycloakSilentSSOMiddleware` invalidates a test-client session, so session login leaves `request.user` anonymous; basic auth is one of the views' own `AUTH_CLASSES` and exercises the same `IsAuthenticated + IsAdminUser` chain. Anonymous writes return **403, not 401**, because `SessionAuthentication` is first in `AUTH_CLASSES` and offers no `WWW-Authenticate` header. Running the suite also needs `CREATE EXTENSION postgis` in `test_geonode` as the `postgres` superuser (the `geonode` role lacks the right) plus `--keepdb`. **Upstream files touched:** `geonode/facets/providers/users.py` only. | `geonode/facets/providers/users.py`, `geonode/zalf/{models.py,admin.py}`, `geonode/zalf/api/{topic_filters.py,cms_serializers.py,cms_views.py,urls.py}`, `geonode/zalf/migrations/0006_homepagesection.py`, `geonode/zalf/templatetags/zalf_cms.py`, `geonode/zalf/tests/{test_cms_topics.py,test_facets_empty_catalogue.py}`, `geonode/templates/geonode-mapstore-client/snippets/header.html` |
| 2026-11-05 | **Topics became CMS content, and the client navbar was deleted** (#863). Topics were hardcoded in **three** places — `snippets/header.html` (the server navbar, the one actually displayed), `themes/zalf/components/navigation/Navigation.jsx` and the homepage grid — and the lists had already drifted: 10 entries in the navbar, 8 on the homepage (no *Water*, no *LTE*). Every topic was also only ever a free-text `?q=` search, which is why the LTE entry carried the brittle `?q=Long%20Term%20Field%20Experiment` string. **New `Topic` model** with a name per locale (`name`/`name_de`/`name_fr`/`name_es`/`name_it`, blank falling back to `name`), an optional thumbnail (homepage card only), `search_term`, a `filters` JSONField, and `show_in_navbar`/`show_on_homepage` — the last two reproduce the pre-existing 10-vs-8 split so the deploy is a visual no-op and the difference becomes an editable choice instead of an invisible divergence. **Filters are facet-driven:** `api/topic_filters.py` validates each row against `facet_registry.get_providers()`, which is the same vocabulary the catalogue's filter sidebar uses, so the key is re-derived server-side and never trusted from the client. Rows AND together, values within a row OR. `filter{date}` is rejected (a range, not a value picker, over a `DateTimeField`); `filter{tkeywords}` stays registry-driven, so it is offered only where thesauri exist, and its ids are database-specific — prefer category/keyword/region. **One URL builder:** `models.topic_catalogue_href` is the single source of that string, reached by the template tag, the serializer (`catalogue_href`) and the admin; the homepage never builds a URL. It uses `urlencode(quote_via=quote)` so a space is `%20`, not `+` — byte-identical to the links it replaces and to `encodeURIComponent` in the client helper. The JS mirror in `themes/zalf/utils/TopicUtils.js` exists only for the editor's live preview and is held to the same literals by paired tests. **API** `/api/v2/cms/topics/` follows the existing CMS pattern (GET public and active-only, writes staff-only); the write serializer accepts `filters` as a **JSON string**, which is required rather than defensive because `buildFormData` stringifies every multipart value. The navbar is served by a cached template tag (language-independent rows, one key, invalidated by `post_save`/`post_delete` like `THEME_CACHE_KEY`, plus a 60 s TTL because `CACHES["default"]` is LocMemCache unless `MEMCACHED_ENABLED` and a per-process delete cannot reach sibling workers). Migration `0005` seeds the 10 existing topics with their previous `?q=` terms and all four locale labels taken verbatim from the client catalogues, guarded by `objects.exists()` and with slugs set explicitly (a historical model has no custom `save()`, and `bulk_create` skips it anyway). **#836 (hide Topics without datasets) remains open** but is now cheap: each topic's filter maps onto a facet count. The 10 topic msgids (`"Animals"`, `"Climate"`, …) are now unreferenced in `geonode/` but are **left in the ~40 `django.po` catalogues** — `makemessages` prunes them on the next extraction, and a hand-edit would be a 40-file diff for no runtime effect. The matching client work (navbar deletion, homepage grid, CMS editor tab) is in `zalf-rdm/geonode-mapstore-client`. **Upstream files touched:** none. | `geonode/zalf/{models.py,admin.py}`, `geonode/zalf/api/{topic_filters.py,cms_serializers.py,cms_views.py,urls.py}`, `geonode/zalf/migrations/{0004_topic.py,0005_seed_topics.py}`, `geonode/zalf/templatetags/{__init__.py,zalf_cms.py}`, `geonode/zalf/tests/test_cms_topics.py`, `geonode/templates/geonode-mapstore-client/snippets/header.html` |
| 2026-10-26 | German localisation of the institutional pages completed, and the document language made locale-aware. Two separate defects, both found reviewing the site as an anonymous visitor. **(1) Only page titles translated.** Every institutional template was already fully marked up with `{% trans %}`/`{% blocktrans %}`, but **133 of those msgids had never reached `de/django.po`**, so the shared chrome (titles, navigation, footer labels) translated while the entire page body stayed English: About 16, Data Policy 9, How to Cite 17, Imprint 20, Privacy 57, Publications 10, section nav 1, footer 2, What is ORCID 1. The templates are therefore **unchanged** — this is a catalogue gap, not a markup gap. The 133 entries are appended to `de/django.po` under a marked block and `de/django.mo` is rebuilt; `msgfmt --check --check-format` is clean (1471 translated, 159 fuzzy, 111 untranslated — the remainder are pre-existing upstream strings, untouched). **The Impressum and Datenschutzerklärung wordings are machine-drafted and carry a note in the `.po` requiring sign-off from ZALF legal / the Datenschutzbeauftragte(r) before launch** — they are the two pages with legal effect, and §5 TMG / Art. 13–14 DSGVO text should not ship on a translator's authority. Only `de` was filled: it/es/fr are left absent so gettext falls back to English, as #848 and #867 did. **(2) `lang` attribute ignored the active locale.** `base.html` hard-coded `lang="en"`, so a German page announced itself as English to screen readers (WCAG 3.1.1 / BITV 2.0, which applies to public bodies); the four fork-only full-document templates carried **no `lang` at all**. All five now emit `{% get_current_language as LANGUAGE_CODE %}` + `lang="{{ LANGUAGE_CODE }}"`; `django.template.context_processors.i18n` is already enabled (`settings.py:754`), and `index.html`/`cms.html`/`cms_detail.html`/`trainings.html` gained `{% load i18n %}`. **Two content defects were found and deliberately left alone**, since both are wording decisions rather than translation ones: `imprint.html` and `privacy.html` both call the site "the ZALF Repository (repository.zalf.de)" while it brands itself **BonaRes Repository** everywhere else, and the English source for both was translated as written. **Upstream files touched:** `geonode/templates/base.html` (one attribute), `geonode/locale/de/LC_MESSAGES/django.{po,mo}`. | `geonode/templates/base.html`, `geonode/templates/zalf/{index,cms,cms_detail,trainings}.html`, `geonode/locale/de/LC_MESSAGES/django.{po,mo}` |
| 2026-10-05 | `RelatedIdentifierApiTests.setUp` switched from `objects.create` to `get_or_create` for `RelatedIdentifierType`/`RelationType`. Both labels are PKs already present in `initial_data.json`, so `setUp` raised `IntegrityError` on every run and the class could never pass. | `geonode/base/api/tests.py` |
| 2026-10-12 | ORCID devcontainer fixed: overrode `redis` instead of the removed `rabbitmq` service (Compose rejected the project), and pointed `django`'s `env_file` at `.devcontainer/.env_orcid`. **Upstream file touched:** `.gitignore` now ignores `.devcontainer/.env_orcid`, which holds the Keycloak client secret and matched neither existing pattern. | `.devcontainer/docker-compose-orcid.yml`, `.gitignore` |
| 2026-10-12 | `_diff_sync_user_groups` (DIFF_SYNC group strategy) simplified and commented: new members join with their role in one step (one permission recalculation instead of join + promote), and role changes compare manager/not-manager, so memberships stored with an empty role by older joins are not demoted needlessly. **Upstream code touched:** only this helper in `adapters.py`; the cherry-picked FULL/SAFE/NO_SYNC code is unchanged. | `geonode/people/adapters.py` |
| 2026-10-15 | UI review fixes (#828): the header gets a skip link, Escape closes its dropdowns, the search field and its icon buttons get accessible names, and an informational cookie notice is shown (dismissal kept in localStorage). `/privacy_cookies/` rewritten as a ZALF cookie page on the institutional layout, listing the three strictly necessary cookies. The upstream text named no controller and claimed JetPack analytics. Section headings on the institutional pages changed from h3 to h2. Header, facet and cookie strings added to the de/it/es/fr `.po` files (appended at the end, `.mo` recompiled); German "Keyword" changed to "Schlagwort". **Upstream files touched:** `base.html` wraps `{% block middle %}` in `<main id="main-content">`; `privacy-cookies.html` replaced; `locale/*/django.po` extended. | `geonode/templates/base.html`, `geonode/templates/geonode-mapstore-client/snippets/header.html`, `geonode/templates/privacy-cookies.html`, `geonode/templates/{imprint,privacy,developer,ogc_and_api,data_policy,how_to_cite,publications}.html`, `geonode/locale/{de,it,es,fr}/LC_MESSAGES/django.{po,mo}` |
| 2026-10-15 | Plain devcontainer fixed like the ORCID one: the 3-space-indented `rabbitmq:` override broke YAML parsing and the service no longer exists, now overrides `redis`. | `.devcontainer/docker-compose.yml` |
| 2026-10-15 | DOI target (#823): DataCite `url` is now `{SITEURL}/landing/<uuid>/`, a fork-only route that redirects to the landing page (`#/landing/<map|tabular-collection|dataset|document>/<pk>`). GeoNode's `/catalogue/uuid/<uuid>` (previous target) redirects to the viewer, so a data collection DOI opened the map instead of its landing page. Fork-only files only. | `geonode/zalf/views.py`, `geonode/zalf/urls.py`, `geonode/zalf/api/datacite.py`, `geonode/zalf/tests/test_landing_redirect.py`, `geonode/zalf/tests/test_datacite.py` |
| 2026-10-15 | Landing page counters (#823): `popular_count` and `download_count` are returned again by the resource API as read-only fields (the 5.0.3 merge had dropped them, so the landing page always showed none). New fork-only endpoint `POST /api/v2/resources/<pk>/view/` counts landing page visits for all resource types — GeoNode only counted the dataset embed page, so maps/data collections stayed at 0. Owner and superusers are not counted, each resource once per browser session. **Upstream file touched:** `geonode/base/api/serializers.py` (two read-only fields). | `geonode/base/api/serializers.py`, `geonode/zalf/api/views.py`, `geonode/zalf/api/urls.py`, `geonode/zalf/tests/test_view_counter.py` |
| 2026-10-15 | Metadata editor (#810): "Metadata License" added to the GN5 editor right after License — `zalf.json` entry handled by `ZalfHandler`, reusing `LicenseSubHandler` and the existing licenses autocomplete (the model field existed but was never in the schema). Category made optional (`geonode:required: false` in `zalf.json`). **Upstream file touched:** `locale/de/LC_MESSAGES/django.po/.mo` — the German description "license of the metadata" was a fuzzy guess ("Lizenz des Datensatzes") and is now "Lizenz der Metadaten". The obsolete entry `#~ msgid "Search"` was removed: it duplicated the new "Search" from #828 and made `msgfmt` fail, so the `.mo` could not be compiled from the `.po`. | `geonode/metadata/schemas/zalf.json`, `geonode/metadata/handlers/zalf.py`, `geonode/metadata/tests/test_zalf_handler.py`, `geonode/locale/de/LC_MESSAGES/django.po`, `django.mo` |
| 2026-10-21 | Data Policy page replaced (#846). The page reproduced a whole invented policy (nine numbered sections) that was never an actual ZALF or BonaRes document; it is now a short overview of the two real policies, each section linking to the published original rather than restating it. Both documents were verified against DataCite. **The ZALF link uses the Zenodo concept DOI** `10.5281/zenodo.7634986` rather than the version DOI `…7634987` given in the issue, so the page follows the policy when ZALF publishes a revision instead of pinning to the 2023 version (both resolve to the same record today). The official title of that document is German ("Richtlinie 01/2023 zum Umgang mit Forschungsdaten …"), so it is shown next to the English label — otherwise an English-page reader opens a German PDF unannounced. Hero renamed to the plural "Data Policies" per the issue's proposed content, while the navigation entry stays "Data Policy". Fork-only file; template-only, no theme CSS. | `geonode/templates/data_policy.html` |
| 2026-10-20 | Publications page rewritten (#841, #820). The previous five entries were placeholders — invented authors, journals and DOIs (#821) — and are replaced by the five real publications the issue lists, grouped into Scientific Publications, Guidelines and Technical Publications & Documentation, newest first, each title linking to its DOI. Every title, author list, year and venue was checked against Crossref (3) and DataCite (2), and the titles are reproduced as the registries hold them; **the Guidelines entry's author order was corrected** to the DataCite record (Svoboda, Hoffmann, Specka, Schmidt, Atemkeng, Meier — the issue listed the same six people in a different order). The hero keeps the short title "Publications" with a subtitle scoping the page to the repository and its services, which is what #820 asked for; the long `<h2>` in `.page-header` is reworded to match but stays invisible, since the theme sets `.zalf-institutional-content .page-header { display: none }`. Fork-only file, and template-only on purpose — the entry separators reuse the existing `hr` style rather than adding theme CSS, so the page does not wait on a `geonode-mapstore-client` package rebuild. | `geonode/templates/publications.html` |
| 2026-10-21 | "How to Cite Data" page rewritten (#849). The page was a five-section "How to Cite Us" that mixed platform citation with dataset citation and restated guidance; it is now the three short sections the issue specifies — why cite, the citation elements, and a callout linking the published guidelines (`https://doi.org/10.20387/BonaRes-0nz6-1v51`, verified against DataCite: "Citing soil and agricultural research data", Svoboda et al., 2024) rather than reproducing them. **The label is also unified**: this one page was called "How to Cite Data" in the navigation (#832) but "How to Cite" in the footer (#839) and the side panel, so the footer and panel are renamed to match the navigation and the page title. That deliberately overrides the footer wording #839 asked for. "How to Cite Data" was already in the Resources dropdown from #832, so that acceptance criterion needed no change. Fork-only files; template-only, no theme CSS. | `geonode/templates/how_to_cite.html`, `geonode/templates/zalf/institutional_footer.html`, `geonode/templates/zalf/institutional_nav.html` |
| 2026-10-21 | `/what_is_orcid/` restyled (#865). The page read as plain prose and the Login button sat alone between paragraphs. The ORCID treatment from the original allauth login panel is brought back — the iD icon and the benefits as a checklist in ORCID's own green (`#a6ce39`) — and sign-in is now one self-contained call-to-action block holding the lead line and the button, instead of a lone button. The button still points straight at `openid_connect_login`, never `/account/login/`. CSS is inline, as on the other static pages. Fork-only file. | `geonode/templates/zalf/what_is_orcid.html` |
| 2026-10-22 | Publications: the Specka et al. (2019) entry now lists all nine authors instead of abbreviating to "et al." (#841, reopened). Checked against Crossref, which gives the same nine in the same order; **author 7 is printed as "Senkler, K."** — Crossref has the given name in full as "Kristian", where the request said "C.". Author 8 stays "Zoarder, M." (Crossref: "M.A. Muqit"). No other entry on the page abbreviated its authors. Fork-only file. | `geonode/templates/publications.html` |
| 2026-10-22 | Trainings hidden for the initial release (#850), **data-driven rather than deleted**. `trainings_list` now raises `Http404` when no `TrainingResource` is active, so the overview is published only while there is content; `training_detail` already 404s for missing or inactive resources. The homepage's "Training Resources" section is made conditional in `zalf-rdm/geonode-mapstore-client#189` — it rendered unconditionally, so an empty CMS left a heading over an empty grid plus four skeleton cards on every load, and emptying the CMS did *not* hide it. The two gates use the same condition, so the homepage cards and the page they link to are always in step. **Nothing was deleted:** the `TrainingResource` model, its three migrations, the Django admin registration, the CMS API and the CMS editor tab are untouched, so existing records survive and the content can be developed before the reassessment the issue asks for. Adding active resources in the CMS republishes both the section and the page with no code change. Fork-only files. | `geonode/zalf/views.py` |
| 2026-10-22 | Temporary **Submit Data** page (#867) while the submission process is revised. New fork-only route `/submit_data/` and `templates/submit_data.html`, pointing researchers at the Data Stewards (`dataservice@zalf.de`) instead of an upload form. **It is deliberately not at `/upload/`**: the ingress routes that path as a `Prefix` to the separate `django-upload-tool` deployment, so a page there would never be reached in production — Django never sees the request. The `/upload/` route and `upload.html` are left untouched and stay shadowed as before. Three links were repointed: the navigation bar, the footer (whose entry is also **relabelled from "Upload" to "Submit Data"**, overriding the wording #839 asked for), and the FAQ answer's link — that answer's text still describes signing in and uploading files, which **contradicts this page** and was left as #848 worded it, by request. Five strings added to de/it/es/fr, translated in German and left untranslated elsewhere so gettext falls back to English, as for the FAQ. The client-side navigation is repointed in `zalf-rdm/geonode-mapstore-client#185`. **Replace this page once the new submission workflow exists.** | `geonode/urls.py`, `geonode/templates/submit_data.html`, `geonode/templates/geonode-mapstore-client/snippets/header.html`, `geonode/templates/zalf/{institutional_footer,faq}.html`, `geonode/locale/{de,it,es,fr}/LC_MESSAGES/django.{po,mo}` |
| 2026-10-22 | "OGC Services and API" removed for the initial release (#845, #816). The `^ogc_and_api/$` route and `templates/ogc_and_api.html` are deleted outright, as with the Developers page (#844): the content was flagged for review and is not needed at launch. Links removed from the footer, the side panel and the client footer (`zalf-rdm/geonode-mapstore-client#187`, which also drops the now-unused `zalfTheme.footer.apiServices` key), and the stale comment in `header.html` corrected. Sub-issue #816 is closed with it, **which drops its second request**: prominent direct WFS/WMS endpoints on *dataset* pages, which was independent of this static page and would survive it. Re-raise that separately if it is still wanted. The `#: .../ogc_and_api.html` source-reference comments remain in the `.po` files and are pruned by the next `makemessages`. **Upstream files touched:** `geonode/urls.py` (one route removed), `geonode/templates/ogc_and_api.html` (deleted). | `geonode/urls.py`, `geonode/templates/ogc_and_api.html` (deleted), `geonode/templates/zalf/{institutional_footer,institutional_nav}.html`, `geonode/templates/geonode-mapstore-client/snippets/header.html` |
| 2026-10-21 | Navigation "Resources" and "About" merged into one **Information** dropdown (#864), with a separator between the two halves. Six entries across two menus, and the extra toggle widened a bar that is already tight in German. Measured effect: the German menu row shrinks ~70px, which cuts the search-overlay overlap from ~97px to ~26px — **it does not remove it**, so the overlay still needs the fix in `zalf-rdm/geonode-mapstore-client#183`. The separator CSS sits in `header.html`'s inline `<style>` rather than the theme stylesheet, so it ships with this template instead of waiting on a client package rebuild. All seven labels were already translated in de/it/es/fr, "Information" included. The side panel keeps its Resources / About / Legal grouping: it is an index of the static pages, where the split still reads well. | `geonode/templates/geonode-mapstore-client/snippets/header.html` |
| 2026-10-21 | FAQ moved out of the client and rewritten (#848). It was the only "static" page that was not static: a React page (`FaqPage.jsx`) in `geonode-mapstore-client`, mounted through the `zalf_faq` plugin config from a standalone `zalf/faq.html` shell. That left it outside the institutional layout — no side panel, its own hero and CSS — and meant every wording change waited on a client package rebuild. `zalf/faq.html` is now an ordinary institutional page and FAQ is listed in the side panel's About group. **The accordion is `<details>`/`<summary>`**: collapsed by default, keyboard-operable and exposed to assistive technology by the browser, so the accessibility criteria need no JavaScript. Content is the fifteen questions from the issue; three claims were checked against the running configuration — anonymous download holds (`DEFAULT_ANONYMOUS_VIEW/DOWNLOAD_PERMISSION` are `True`), as does "contact the team to update a dataset" (the workflow has no self-service versioning), while the submit answer does **not** mention that `RESOURCE_PUBLISHING`/`ADMIN_MODERATE_UPLOADS` make submissions reviewed before publication, and the CC BY claim is **unverified**. **Upstream files touched:** `locale/{de,it,es,fr}/django.po/.mo` — 36 FAQ strings added, translated in German and left untranslated elsewhere so gettext falls back to English; this is the first institutional page with real translations. The client-side removal is `zalf-rdm/geonode-mapstore-client#181` and must be deployed *after* this, or `/faq/` renders a shell with no plugin. | `geonode/templates/zalf/faq.html`, `geonode/templates/zalf/institutional_nav.html`, `geonode/locale/{de,it,es,fr}/LC_MESSAGES/django.{po,mo}` |
| 2026-10-21 | About page rewritten (#847). It carried GeoNode's generic product blurb ("GeoNode is a geospatial content management system …") and said nothing about this repository; it is replaced by four sections — what the repository is, its history as a timeline, who operates it, and how to reach support. **The "On this page" navigation the issue asks for is implemented as section anchors nested under the active entry in the side panel (#858) rather than as a second navigation block below the introduction**, so the page has one navigation element instead of two; `institutional_nav.html` renders that sublist only when `url_name == 'about'`, and its items mirror the `h2` ids in `about.html` — the two must be kept in step. The contact address `dataservice@zalf.de` is taken from the issue and is **unverified**; it appears nowhere else in the fork, which uses `info@zalf.de` (imprint) and `datenschutz@zalf.de` (privacy). Timeline CSS is inline, for the same reason the panel's is. Fork-only files. | `geonode/templates/about.html`, `geonode/templates/zalf/institutional_nav.html` |
| 2026-10-21 | Section navigation on the static pages (#858). The institutional pages were dead ends — each overrode `body_outer` with one full-width column, so the only way between them was the navigation bar or the footer. `zalf/institutional_base.html` now owns a two-column layout and the pages fill a new `institutional_body` block instead of `body_outer`; a page left on `body_outer` would silently render without the panel, which is why all ten were switched in one go. The panel (`zalf/institutional_nav.html`) is grouped Resources / About / Legal to match the navigation bar and footer, marks the current page from `request.resolver_match.url_name`, and gives the URL-only pages (API & Services, Cookies) a way in. **Its CSS is inline in the snippet**, as in `snippets/header.html`, rather than in the theme stylesheet: the theme ships from the `geonode-mapstore-client` package, so keeping it here means the pages render correctly without waiting for that package to be rebuilt. Fork-only files. | `geonode/templates/zalf/institutional_base.html`, `geonode/templates/zalf/institutional_nav.html` (new), `geonode/templates/{about,data_policy,how_to_cite,imprint,ogc_and_api,privacy-cookies,privacy,publications,upload}.html`, `geonode/templates/zalf/what_is_orcid.html` |
| 2026-10-20 | "Information for Developers" removed for the initial release (#844). The `^developer/$` route and `templates/developer.html` are deleted outright — the content was not reviewed for this repository and the issue asks for it to stay non-public until it is. Every link went with it: the "Developer Access" section, its sidebar entry and the `{% url 'developer' %}` lookup in `help.html`, and the `/developer/` item in the client's `snippets/footer.html` (`zalf-rdm/geonode-mapstore-client#177`). Editing that `help.html` `blocktrans` costs no translations: its msgid is `#, fuzzy` in de/it/es/fr and therefore absent from every `.mo`, so the help body already rendered in English. The `#: .../developer.html` source-reference comments remain in the `.po` files and are pruned by the next `makemessages`. **Upstream files touched:** `geonode/urls.py` (one route removed), `geonode/templates/help.html` (Developer section removed), `geonode/templates/developer.html` (deleted). | `geonode/urls.py`, `geonode/templates/help.html`, `geonode/templates/developer.html` (deleted), `geonode/templates/geonode-mapstore-client/snippets/header.html` |
| 2026-10-20 | Navigation bar rework (#832 and sub-issues #835, #840, #842, #843, #851). **Branding:** the BonaRes logo is replaced by the white ZALF mark plus a "BonaRes Repository" wordmark — one asset (`logo_zalf_white_mark.png`, added in the client repo) and one label, so the dedicated repository logo can replace it in two edits. **Menus:** "Tools & Services" → "Tools" (Trainings dropped), "LTE Maps" → "LTE Map", "Long Term Field Experiment" → "Long Term Experiments (LTE)" (the `?q=` term is unchanged — that is what the catalogue matches), "Upload" → "Submit Data"; new "Resources" dropdown (Publications, Data Policy, How to Cite Data); "About" reduced to About + FAQ, so `/developer/` and `/ogc_and_api/` are now reachable by URL only. **Login:** "Register / Login via ORCID" + "What is ORCID?" collapsed into one "Login" button, still pointing straight at the openid_connect provider — with Keycloak enabled (`KEYCLOAK_SSO_ENABLED` forces `SOCIALACCOUNT_ONLY`/`SOCIALACCOUNT_LOGIN_ON_GET`) login must not detour via `/account/login/`. The ORCID icon is kept for the same reason the label was shortened. "What is ORCID?" moves out of the bar into the **About** dropdown (so About holds About, FAQ and What is ORCID?, one more than #842 lists) and points at a new fork-only page `/what_is_orcid/` (`templates/zalf/what_is_orcid.html`) carrying the benefits text and a login button. It must not point at `/account/login/`: `repository_sso.middleware` redirects `account_login` straight to the provider when Keycloak SSO is on, so the ORCID panel in `templates/account/login.html` never renders and is effectively dead. #843's "remove What is ORCID?" item is deliberately **not** applied. **Upstream files touched:** `locale/{de,it,es,fr}/django.po/.mo` — seven navigation strings added, and 56 duplicate `msgid` definitions removed (45 it, 2 es, 3 fr, plus 6 wrap-only twins) that had made `msgfmt` refuse to rebuild those three catalogues since before this change; no msgid and no translation was lost. The matching stylesheet, client-side navigation and logo asset live in `zalf-rdm/geonode-mapstore-client#173`. #836 (hide Topics without datasets) is **not** part of this change — it needs a backend query. | `geonode/templates/geonode-mapstore-client/snippets/{header,brand_navbar_default_right_menu_items}.html`, `geonode/templates/zalf/what_is_orcid.html`, `geonode/urls.py`, `geonode/locale/{de,it,es,fr}/LC_MESSAGES/django.{po,mo}` |
| 2026-10-20 | Footer rework (#839). Description replaced with "A repository for publishing, discovering, and reusing agricultural research data." The two link columns are regrouped from "Quick Links"/"Resources" into **Repository** (About the Repository, Upload, API & Services, Data Policy, How to Cite) plus a **Legal** group (Imprint, Privacy Policy) that sits underneath the repository description in the first column, as in the issue's mockup, leaving three columns of `col-md-4`; "Research Data Management" and "Publications" dropped. "Certified By" → "Certification" with the CoreTrustSeal logo now linked to the certification record (`https://doi.org/10.34894/YPU0UO`, valid to 2028-06-12, taken from the repository's re3data entry), and "Powered by" → "Operated by ZALF" with the logo linked to zalf.de. "Upload" keeps pointing at `/upload/`, which the ingress routes to the separate Upload Tool deployment. **Upstream files touched:** `locale/{de,it,es,fr}/django.po` — ten footer strings added and all four `.mo` rebuilt — possible once #832 merged and removed the duplicate `msgid`s that had made `msgfmt` refuse it/es/fr. The client-side copy of this footer is `zalf-rdm/geonode-mapstore-client#175`. | `geonode/templates/zalf/institutional_footer.html`, `geonode/locale/{de,it,es,fr}/LC_MESSAGES/django.{po,mo}` |
| 2026-10-22 | Merged navigation menu named and grouped (#866). The single dropdown from #864 was called **Information** and split by a bare separator; it is now **Help & Information** with the two halves under labelled **Resources** (Publications, Data Policy, How to Cite Data) and **About** (About the Repository, What is ORCID?, FAQ) headings, in the order the issue specifies. The separator CSS is replaced by heading rules, still inline in `header.html` rather than in the theme stylesheet so they ship with this template instead of waiting on a client package rebuild; the headings are **not** `aria-hidden`, since the label is what tells a screen reader which group the links below belong to. The **Legal** group (Imprint, Privacy Policy, Cookies) is removed from the static pages' side panel, which reverses the grouping #858 and #864 chose for it. **That made `/privacy_cookies/` unreachable**: its only other link is the cookie notice, which is gone once dismissed — so **Cookies was added to the footer's Legal list**, in both this footer and the client's. Note the path is `/privacy_cookies/` while the URL name is `privacy-cookies`. The three legal pages still render the panel, now with no entry of their own in it. "Remove API & Services" was already done in #845. One new string ("Help & Information") added to de/it/es/fr and translated in all four; "Resources", "About" and "Cookies" were already translated. Verified by rendering `/about/` in English and German. The client-side navigation and footer are `zalf-rdm/geonode-mapstore-client#193`. | `geonode/templates/geonode-mapstore-client/snippets/header.html`, `geonode/templates/zalf/{institutional_nav,institutional_footer}.html`, `geonode/locale/{de,it,es,fr}/LC_MESSAGES/django.{po,mo}` |
| 2026-10-26 | **PyMuPDF pinned to 1.28.2** (was 1.26.3) and the `MAX_DOCUMENT_SIZE` lookup fixed, both for CVE-2026-111497 (HTTP2Shell, an out-of-bounds write in the Brotli decoder). PyMuPDF's wheel statically bundles MuPDF, which bundles Brotli, so neither pip-audit nor an image scanner reports it: MuPDF 1.26.3 pins its Brotli submodule to a February 2025 upstream commit, while every 1.28.x pins the Artifex fork commit of 2026-04-06 that carries the fix. **The bundled version string stays `1.2.0` in both**, so it is not evidence either way -- the marker is the `BLOCK_SWITCH` error code the fix adds, absent from `libmupdf.so.26.3` and present in `libmupdf.so.28.2`. The path that reaches the decoder is document thumbnailing: `DocumentRenderer.render` calls `fitz.open()` on uploaded PDFs. 1.28.2 rather than the current 2.0 keeps the jump to a patch release; `import fitz` still works there but warns it is deprecated. `settings.py` read `os.getenv("MAX_DOCUMENT_SIZE ", "2")` -- **trailing space inside the variable name**, so the configured limit was never read and every instance capped documents at 2 MB. `.env.sample` and the local `.env` both set 200, so fixing the lookup raises the effective cap from 2 MB to 200 MB: set a deliberate value in each deployment's `.env` before rolling this out. Verified by rendering a PDF through the exact `DocumentRenderer` call chain on 1.28.2. **Upstream files touched:** both. | `pyproject.toml`, `geonode/settings.py` |
| 2026-10-26 | Base image **digest-pinned** and an explicit `apt-get upgrade` layer added, plus a weekly rebuild. `FROM geonode/geonode-base:latest-ubuntu-24.04` was a moving tag, so OS packages changed between builds with nothing to review, and Dependabot's docker ecosystem had nothing to diff. Pinning alone would freeze the OS layer, so the upgrade layer sits directly after `FROM` (everything below still caches): **60 packages are upgradable in the base as pinned today**, and `libbrotli1` stays at 1.1.0-2build2 because Ubuntu has released no fix for CVE-2026-111497 yet -- the layer picks it up when it does. `docker-publish_5.0.3.yml` gains a Tuesday cron with `no-cache` on scheduled runs only (a restored cache would skip exactly the apt and PyPI re-resolution the run exists for) and a date-stamped tag to roll back to. The security audit is scoped to **this repository's image only** -- it previously read `docker-compose.yml`, which is not how these instances are deployed (geonode-k8s is), so it was auditing images that do not run: the cluster runs `zalf/geonode:v5.0.3-zalf001.58`, official `nginx:1.31.2` rather than `geonode/nginx`, and Spilo rather than `geonode/postgis`. hadolint 2.12 does not flag DL3005, so the upgrade layer needs no inline ignore and `checks.yml` stays green. **Upstream files touched:** `Dockerfile`, `Makefile`. | `Dockerfile`, `Makefile`, `.github/workflows/{security-audit,docker-publish_5.0.3}.yml`, `security/pip-audit-known.txt` |
| 2026-10-26 | Base image refresh turned into a **reviewed weekend cycle**, replacing the Tuesday cron added earlier the same day. That cron published a new image on a timer, which takes the rollout decision away from whoever operates the cluster, so the schedule is gone from `docker-publish_5.0.3.yml`: publishing happens only on merge to main. Instead `base-image-refresh.yml` runs each Saturday, compares the pinned digest against what the base tag resolves to now, and counts the Ubuntu updates pending inside the pinned base (simulated with `apt-get -s upgrade`, so the number describes the image we actually ship from). It then updates the pin if the digest moved, records both findings in `security/base-image.lock`, pushes a branch and opens a pull request for Monday -- **every week, unconditionally**: a rebuild always re-resolves apt and PyPI, so there is always something to ship, and a review item on a predictable day is the point. **The lockfile exists to create a diff**: a week in which Ubuntu published updates but upstream did not republish the base changes no file in the repository, so there would be nothing to open a pull request against even though a rebuild would install those updates; `last_refresh_run` keeps that true on a week when nothing moved at all. **`ARG APT_CACHE_BUST` is what makes the merge actually deliver patches** -- without it a build whose Dockerfile is unchanged restores the apt layer from cache and installs nothing; CI passes a per-run value, mirroring `PYTHON_DEPENDENCY_CACHE_BUST`. The suites are dispatched onto the refresh branch explicitly because GitHub starts no workflows for pull requests opened with `GITHUB_TOKEN`; a PAT would make them appear as checks instead. **A failed run files an issue** (reusing the open one rather than filing weekly), since the only other sign would be a red Saturday run nobody is watching, and a week that failed looks exactly like a week with no pull request. Dependabot's docker updates moved to Saturday for the same review rhythm. Verified: `bash -n` over each `run:` block, the embedded lockfile updater executed against a copy, actionlint and hadolint clean. **Upstream files touched:** `Dockerfile`. | `Dockerfile`, `security/base-image.lock` (new), `.github/workflows/{base-image-refresh,docker-publish_5.0.3}.yml`, `.github/dependabot.yml` |
| 2026-10-27 | **API permission hardening after an application security audit.** `REST_FRAMEWORK` gained a `DEFAULT_PERMISSION_CLASSES` of `IsAuthenticatedOrReadOnly` (`settings.py`): without it DRF's own default, `AllowAny`, applied, so any viewset or `@api_view` omitting `permission_classes` was reachable anonymously, writes included. `AUTH_PASSWORD_VALIDATORS` was likewise absent, which made the `validate_password()` call in the users API accept anything; the list now wires up the four validators upstream already ships in `geonode/people/password_validators.py`, matching the configuration `geonode/people/tests.py` asserts against. Permission checks were added to the two ZALF endpoints that lacked them (`datacite_metadata_view`, and the GET branch of `sync_metadata_view`, whose caller-supplied `resource_pk` was unchecked), and `count_resource_view` now declares `AllowAny` explicitly because anonymous view counting is intended. **Upstream files touched:** `assets/views.py` (owner filtering moved from `list()` into `get_queryset()`, so `retrieve`/`update`/`destroy` are covered too), `catalogue/views.py` + `geonode_metadata_full.html` (the attribute table is rendered from data by the template instead of HTML built in the view, and the view no longer logs the record), `harvesting/api/views.py` (`HarvestableResourceViewSet` gated like its sibling), `people/api/serializers.py` (address and staff flags no longer serialized to unprivileged callers, matching `SHOW_PROFILE_EMAIL`). | `geonode/settings.py`, `geonode/zalf/api/views.py`, `geonode/assets/views.py`, `geonode/catalogue/views.py`, `geonode/catalogue/templates/geonode_metadata_full.html`, `geonode/harvesting/api/views.py`, `geonode/people/api/serializers.py`, plus two upstream tests that encoded the old behaviour: `geonode/security/tests.py` (used a password equal to the username, which the new validators reject) and `geonode/harvesting/tests/test_api_views.py` (read harvesting sessions unauthenticated) |
| 2026-10-27 | **Dead template removed, and the harvesting-session endpoint gated.** `AsynchronousHarvestingSessionViewSet` (`/api/v2/harvesting-sessions`) set no permission class, so anyone could read which remote endpoint was harvested, when and with what result; it is read-only, so the project-wide `IsAuthenticatedOrReadOnly` default would not have closed it. Now `IsAdminUser`, which matches harvesting being administrative -- creating a harvester is superuser-only -- and nothing in the frontend consumes the route.  `geonode/templates/metadata_detail.html` loaded the `sanitize_html` tag that upstream deleted in `137849625`, so the page could only raise `TemplateSyntaxError`, and nothing in the tree referenced it. It carried ~30 `|safe` renders of owner-editable metadata fields, so reviving it without restoring a real sanitiser would have produced unescaped output -- removing it is safer than leaving it to be rediscovered. | `geonode/templates/metadata_detail.html` (removed) |
| 2026-11-02 | Navigation bar recoloured (#883). The bright brand green (`#4e9c18`) is replaced by a solid dark petrol green (`#244e43`) taken from the ZALF slide deck, white labels and icons, hovered and active items on one subtle lighter green (`#3a695d`), and the dropdowns turned into **white panels with dark green text** (`#ffffff` / `#244e43`, `#e0eee7` on hover) — the search suggestions and the language and account menus with them, so every panel in the bar matches. The bar is one flat colour: the gradient (which had the same colour at both stops), the `backdrop-filter` (which did nothing behind an opaque background) and the bottom hairline are gone — the server-rendered header already suppressed that border, so only the client-rendered navigation ever showed it. **The bright green stays everywhere else** — buttons, links, the hero call to action — as the mockup on the issue shows; `--zalf-green-nav` is still that green despite its name and is now commented to say so. In this repo only the two inline fallbacks in `snippets/header.html` change (the group headings in the Help & Information menu, which sit inside the now-white panel); **the colours themselves live in `zalf-rdm/geonode-mapstore-client#200`**, so the client package has to ship first or those two labels fall back to dark-on-dark for one release. Fork-only file. | `geonode/templates/geonode-mapstore-client/snippets/header.html` |
| 2026-11-02 | External links marked in the Tools menu (#863). Every entry in that menu leaves the repository and nothing said so. Each one now carries an "open in new" marker and, appended visually hidden, **"(opens in a new tab)"**, so a screen reader reads "LTE Map (opens in a new tab)" — the links already opened in a new tab, which was equally unannounced. The marker is a decorative `::after` with a masked data URI rather than an icon in the markup: it needs no element of its own in either navigation, and `currentColor` keeps it in step with the link, so it survived #883 recolouring the panel without a second rule. **Both of its selectors name the base class as well as the modifier** — in the built theme those rules carry a `.msgapi` prefix and so weigh two classes, and a lone modifier lost to their `display: block`, which left the marker an inline box ignoring its own width and height. As in #866 the rules are inline in the snippet rather than in the theme stylesheet, so they ship with the template; the theme carries the same rules for the client-rendered navigation (`zalf-rdm/geonode-mapstore-client#201`). **Upstream files touched:** `locale/{de,it,es,fr}/django.po/.mo` — one string added and translated in all four, and **"DQ Kit" renamed to "DQ-Kit"** as the issue asks, msgid and msgstr, in all four plus all five client locales. | `geonode/templates/geonode-mapstore-client/snippets/header.html`, `geonode/locale/{de,it,es,fr}/LC_MESSAGES/django.{po,mo}` |
---

## Not yet catalogued

This file was started on 2026-10-05 and is **incomplete**. The four areas above
are the ones confirmed by inspection; the following are known or suspected
divergences that still need writing up:

- `geonode/upload/` — the fork carries `validation/datasets.py` and
  `UploadPermissionsFilter`; unclear how much is fork-only.
- `contrib_datapackage` — the datapackage contrib module and its GeoNode-side
  hooks (recent work under issue #38).
- `geonode-mapstore-client` — any fork patches in the client repo.
- `geonode/settings.py` beyond the ORCID block.
- Templates and static assets under `geonode/templates/`, `geonode/static/`.
- Anything in the `gn_worktrees/` branches not yet merged to `main`.

When adding an area, record *why* the divergence exists, not just what changed —
that is what a future merge needs in order to decide whether to keep it.
