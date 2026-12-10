# Verifying the CSW output before the GDI-DE testsuite

Runbook for the #707 deployment to the test server. The goal is to hand the GDI-DE
testsuite a CSW endpoint whose records are structurally sound, and to be able to tell
*our* faults from *theirs* when a test fails.

Test the endpoint QGIS and the testsuite both use:

```
https://repository.test.dataservice.zalf.de/catalogue/csw
```

## 1. After deploying: backfill once

Existing records keep the `dataset` scope code and never had their XML regenerated for
maps, so run the backfill before testing anything:

```bash
# see what would change first
manage.py zalf_sync_csw_scope --dry-run

# then apply — datasets, maps and documents
manage.py zalf_sync_csw_scope
```

Expect `skip (custom XML preserved)` for anything with uploaded-and-preserved XML; that
is intentional, not a failure.

## 2. Capture the records

`scripts/csw_snapshot.py` dumps every record the endpoint returns to one directory, plus
an `index.txt` summarising scope code, bbox and title. Keep this directory with the test
report — a GDI-DE failure is almost always easier to read against the XML than against
the testsuite's message.

```bash
python scripts/csw_snapshot.py \
    --csw https://repository.test.dataservice.zalf.de/catalogue/csw \
    --out /tmp/csw-snapshot
```

Records are fetched twice: once via `GetRecords` (what a harvester sees) and once via
`GetRecordById` for each identifier found. A record that appears in the second but not the
first is filtered out of discovery by `PYCSW["FILTER"]` — expected for documents, a bug for
maps.

## 3. What to check before blaming the testsuite

Print the per-record checks:

```bash
python scripts/csw_snapshot.py ... --check
```

Each record is checked for the things that are conditionally mandatory in ISO 19115 and
easy to get wrong. Anything reported `MISSING` here is ours to fix; anything present here
but still rejected by the testsuite is worth a targeted question.

| Check | Where it comes from |
|---|---|
| `gmd:contact` with `organisationName`, not just an individual | ISO requires a responsible party; a bare profile link is thin |
| `gmd:dateStamp` | mandatory metadata element |
| `gmd:hierarchyLevelName` when scope ≠ `dataset` | ISO 19115, §5.3 |
| `DQ_Scope.levelDescription` when scope ∉ {`dataset`, `series`} | ISO 19115, §5.3 |
| `gmd:EX_GeographicBoundingBox` | expected absent for non-geographic resources |
| `gmd:citation/gmd:date` + `dateType` | mandatory identification element |
| topic category, language, abstract | mandatory in the GDI-DE profile |

## 4. Known gaps that GDI-DE will likely flag

These are understood and deliberate for this PR — do not "fix" them mid-run without
recording why:

- **No `gmd:DQ_ConformanceResult`.** `conformity_results` defaults to `Unknown` and the
  template emits no conformity block at all. A profile requiring a declared conformity
  statement will fail here.
- **Contact has no `organisationName`.** The template renders the profile's fields
  verbatim; an `admin` account with no organisation yields
  `organisationName gco:nilReason="missing"`. Real ZALF users with a filled-in profile are
  fine — this only bites on test data.
- **Documents are not in `GetRecords`.** `PYCSW["FILTER"]` lists `dataset` and `map` only,
  so a document is retrievable by ID but not discoverable. Intentional.
- **Series members are UUIDs only,** with no member titles — `crossReference` to a record
  the harvester can dereference.

## 5. Recording the result

Note the endpoint, the `zalf_sync_csw_scope` summary line, the snapshot directory and the
testsuite version in the PR. If the testsuite fails, attach the specific record XML rather
than a description of it — the difference between a placement error and a missing element
is invisible in prose.

## 6. BonaRes output schema (#919)

A separate representation, not part of the GDI-DE run. Ask for it explicitly:

```
https://repository.test.dataservice.zalf.de/catalogue/csw?service=CSW&request=GetRecordById
  &version=2.0.2&id=<uuid>&outputschema=http://www.bonares.de/gmd&elementsetname=full
```

`GetCapabilities` lists the schema under both `GetRecords` and `GetRecordById`; a request
without `outputschema` must still return the ISO record with no `bnr:` elements at all.

What to check in the BonaRes record:

| Check | Expected |
|---|---|
| identification class | `bnr:MD_DataIdentification`, not `gmd:MD_DataIdentification` |
| `xsi:schemaLocation` | `http://www.bonares.de/gmd https://web.bonares.de/md_schema/apiso/apiso.xsd` |
| `bnr:dataSchema` | one `bnr:MD_Column` per **visible** dataset attribute; hidden ones are absent |
| mandatory §43 fields | `name`, `description`, `dataType`, `domain`, `missingValue` on every column |
| `domain` / `missingValue` | the literal `no specification` — GeoNode has no equivalent field |
| `bnr:fundingReference` | present when the resource has fundings; absent otherwise |
| `gmd:parentIdentifier` | the owning data collection's UUID, for a dataset that is a member of one |

Do **not** run this record through the GDI-DE testsuite: it validates against the BonaRes
APISO profile, not `gmd.xsd`, and fails the latter by design (that is why it is a separate
output schema).

