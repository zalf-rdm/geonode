# robots.txt and llms.txt

Issue: [#752](https://github.com/zalf-rdm/geonode/issues/752) — *Task: Add robots.txt and llm.txt to our geonode repository*.

This document records the policy and the maintenance decision, so the next
person does not have to reconstruct them from the files.

## Current state (before this change)

- `geonode/urls.py` already routed `/robots.txt` to a `TemplateView` rendering
  `geonode/templates/robots.txt`, an upstream default. There was no `llms.txt`.
- The upstream template disallowed `/cgi-bin/`, `/api/`, `/static/` and
  `/uploaded/`, and said nothing about AI agents, crawler lists or the sitemap.
- `TemplateView` served it as `text/html`, not `text/plain`.
- Nothing tested either file.

## Decision: where the files are maintained

Both files live in **this repository**, are served by **Django**, and are
versioned and tested with the application. A deployment only decides whether
the instance may be indexed at all.

| Option | Verdict |
|---|---|
| **GeoNode repository (chosen)** | Content changes with the code it describes (APIs, pages, licences), is reviewed in the same PRs and is covered by tests. Every environment gets the same policy by default. |
| geonode-k8s ConfigMap or ingress snippet | A second copy per cluster, edited by people who do not see this repository's pages, and it drifts silently. It also bypasses the tests. An ingress snippet is still the right tool for a per-cluster **override**, not for the canonical file. |
| Separate repository, sideloaded | The file is small and stable; a third repository adds a release process for a text file. Rejected. |

Per-deployment behaviour is a single boolean: `ZALF_ROBOTS_ALLOW_INDEXING`
(environment variable, default `True`). A staging or demo deployment sets it to
`False` in its own values; production keeps the default. When it is off,
`/robots.txt` serves `Disallow: /` and no `Sitemap:` line.

## Policy for AI agents

- **Search engines and AI answer engines:** allowed. The default `*` group
  allows the public catalogue; the repository is publicly funded research data
  and being findable is part of its purpose.
- **Model-training crawlers:** asked to opt out. The template names the current
  well-known training crawlers (`GPTBot`, `ClaudeBot`, `Google-Extended`,
  `CCBot`, `Bytespider`, `anthropic-ai`) and disallows them. This is a policy
  default, not a technical control; see *Limitations*.
- **Never crawled:** `/admin/`, `/account/`, `/api/` (including `/api/o/`),
  `/uploaded/`, `/static/`, `/cgi-bin/` — the upstream list plus the login and
  admin paths.
- **`/llms.txt`** follows the [llmstxt.org](https://llmstxt.org/) proposal. It
  summarises the repository and links the catalogue, sitemap, data policy and
  API, and asks agents to cite datasets and respect the licence. It is not a
  crawler rule; it is the page an agent reads to understand the site.

To change the training policy, edit `geonode/templates/robots.txt` in one PR
(the alternative — allowing training crawlers — is to delete the explicit
group). No deployment change is involved.

## File names

`llms.txt` (plural) is the name in the llmstxt.org proposal. The issue title
says `llm.txt`; a permanent redirect from `/llm.txt` to `/llms.txt` keeps both
spellings working.

## Implementation

| File | Change |
|---|---|
| `geonode/templates/robots.txt` | rewritten: index switch, AI-crawler groups, current private paths, `Sitemap:` line |
| `geonode/templates/llms.txt` | new: llmstxt.org-format summary with absolute links from `SITEURL` |
| `geonode/zalf/views.py` | `robots_txt` and `llms_txt` render the templates as `text/plain`, reading settings per request |
| `geonode/urls.py` | the existing robots route points at the view; new `/llms.txt`; `/llm.txt` redirects |
| `geonode/settings.py` | `ZALF_ROBOTS_ALLOW_INDEXING` env switch in the `ZALF_*` block |
| `geonode/zalf/tests/test_robots_llms.py` | responses for both files, both switch states, the alias redirect and SITEURL normalisation |

## Verification

- `curl -sI https://<host>/robots.txt` → `200`, `Content-Type: text/plain; charset=utf-8`
- `curl -s https://<host>/robots.txt` → `Sitemap: https://<host>/sitemap.xml`
- `curl -sI https://<host>/llm.txt` → `301` to `/llms.txt`
- tests: `python manage.py test geonode.zalf.tests.test_robots_llms`

## Limitations

- robots.txt is advisory. A crawler can ignore it; a misbehaving AI agent will.
  It is **not** access control: private resources must stay protected by
  GeoNode's permissions, and that is unchanged.
- The training-crawler list is a moving target; it is deliberately a short
  explicit list that is easy to review, not an exhaustive registry.
- `llms.txt` describes the site; it does not generate a per-resource index.
  A generated `llms-full.txt` or a metadata endpoint index is a possible
  follow-up, not part of this change.
