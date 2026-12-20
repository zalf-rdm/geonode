# Image builds and the production patch cycle

Two workflows publish images, both from `.github/workflows/` and both configured through
**repository variables** so the branch and image names are not hardcoded:

| Variable | Used by | Meaning | Example |
| --- | --- | --- | --- |
| `MAIN_IMAGE_NAME` | `docker-publish-main.yml` | image repository built from `main` | `zalf/geonode` |
| `PRODUCTION_BRANCH` | `docker-publish-production.yml`, `base-image-refresh.yml` | the long-lived production branch | `production` |
| `PRODUCTION_IMAGE_NAME` | `docker-publish-production.yml` | image repository built from the production branch | `zalf/geonode` |
| `PRODUCTION_VERSION` | `docker-publish-production.yml` | tag prefix for production images (no run number) | `v5.0.3-zalf001` |

They are read with `vars.*`. GitHub does **not** allow expressions in `on.push.branches`, which
is why the production workflow starts on every branch push and filters inside the job instead
(see below); the refresh workflow reads its branch the same way.

Set them with (run once per repository, not stored in the code):

```bash
gh variable set MAIN_IMAGE_NAME        --repo zalf-rdm/geonode --body "zalf/geonode"
gh variable set PRODUCTION_IMAGE_NAME  --repo zalf-rdm/geonode --body "zalf/geonode"
gh variable set PRODUCTION_BRANCH      --repo zalf-rdm/geonode --body "production"
gh variable set PRODUCTION_VERSION     --repo zalf-rdm/geonode --body "v5.0.3-zalf001"
```

Bump `PRODUCTION_VERSION` for the next release (e.g. `v5.0.4-zalf001`); no workflow file has to
change. The workflow validates that the value is a legal Docker tag prefix before building.

## `docker-publish-main.yml` — development images

- Trigger: every push to `main` (plus manual dispatch).
- Repository: `MAIN_IMAGE_NAME`, currently **`zalf/geonode`**, shared with production.
  Development and production are separated by tags, not repositories: main publishes
  `<version>-dev` tags, while production publishes `latest` and release tags. A development
  deployment must use an `allowTags` filter for the immutable dev tags so it never follows
  `latest` or a production release.
- Tags: `<version>-dev` (floating), `<version>-dev.<run-number>` (immutable), and
  `sha-<short>-dev`. `<version>` is the GeoNode version from `geonode/__init__.py`
  (`__version_str__`, currently `5.0.3`), the same literal `pyproject.toml` uses for its
  dynamic project version. The workflow parses it instead of importing GeoNode, so the build
  image needs no extra tooling. The `-dev` suffix on the SHA tag keeps it distinct from the
  production workflow's `sha-<short>` tag in the shared repository.
- Serialised per branch: a newer commit cancels an in-flight build, so the moving
  `<version>-dev` tag never lands on an older commit than one already running.
- Cache is scoped `main`, so main and production builds do not evict each other's layers.
- The fizz image updater follows `zalf/geonode` with an `allowTags` filter for immutable
  `<version>-dev.<run>` tags (`newest-build`). Draven deployments use the same repository
  with production release tags.

## `docker-publish-production.yml` — production images

- Trigger: pushes to `GeoNode-v*` release branches and `production`. The static pattern keeps
  feature branches (and therefore pull requests) from starting the workflow at all, so no
  skipped production check appears on PRs. The job still runs only when
  `github.ref_name == vars.PRODUCTION_BRANCH`; a push to another matching branch (for example
  the old 4.4.3 line) skips before a runner is allocated. If `PRODUCTION_BRANCH` moves outside
  those patterns, add it to `on.push.branches` too. Manual dispatch from a non-production ref
  fails the configuration step on purpose, so a development commit can never be published as
  `latest`.
- Tags: `latest` (floating; what a production deployment pulls), `v5.0.3-zalf001.<run>` from
  `PRODUCTION_VERSION` (immutable release tag, for pinning and rollback), `sha-<short>`.
- **No concurrency group**: GitHub drops queued runs that share one, and every commit on
  production should leave an image behind.
- Both workflows pass `APT_CACHE_BUST`/`PYTHON_DEPENDENCY_CACHE_BUST` with the run id, so each
  published image re-resolves apt and PyPI instead of restoring those layers from the cache.
- Pull requests targeting `main`, a `GeoNode-v*` release branch or `production` run the same
  `GeoNode Test Suites` and `Code formatting` workflows as main. Diff coverage compares against
  the pull request's base branch, not `origin/main`, so a backport report reflects the prod diff.

## Weekly OS updates in production — `base-image-refresh.yml`

Every Saturday the workflow resolves the base image tag to its current digest, counts pending
Ubuntu updates, and opens a pull request **against the production branch**:

- The branch is cut from the production branch, so the pull request contains the
  `security/base-image.lock` change alone — never unreleased `main` commits.
- The branch name is date-stamped (`base-image-refresh/<YYYY-MM-DD>`), so each week gets a fresh
  pull request rather than a reused one.
- The test, static-check and security-audit workflows are dispatched on that branch (GitHub does
  not start workflows for pull requests opened with `GITHUB_TOKEN`).
- Merging it is a commit on production, which triggers `docker-publish-production.yml`; the
  rebuild re-resolves the base tag and applies `apt-get upgrade`, so OS updates arrive in a
  reviewed, tested image.
- **Rolling the image out stays manual** — nothing deploys on merge.
- `main` deliberately gets no weekly refresh: its image is rebuilt whenever code lands.
- A failed run comments on a single reused issue, so a missed Saturday is visible.

## Release flow

1. Development lands on `main`; `docker-publish-main.yml` publishes a
   `<version>-dev.<run>` image per commit.
2. When a release is ready, merge `main` into the production branch (variable
   `PRODUCTION_BRANCH`). The merge is a commit on that branch, so a
   `v5.0.3-zalf001.<run>` image and `latest` are published.
3. Deploy by pinning the deployment to a `v5.0.3-zalf001.<run>` (or `sha-<short>`) tag;
   `latest` is the convenient rolling pointer.
4. Between releases, merge the weekly refresh pull requests into the production branch to keep the
   OS packages patched without shipping new application code.

The legacy `docker-publish_4.4.3.yml` is untouched: it serves the old
`GeoNode-v4.4.3-zalf00X` branch only and does not run on `main` or the production branch.
