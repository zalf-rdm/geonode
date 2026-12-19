# Account claims — no self-signup, manual ORCID linking

Issue: [#954](https://github.com/zalf-rdm/geonode/issues/954)

Administrator-facing wiki guide: [account_claims_admin.md](account_claims_admin.md).

## Goal

Stop new social logins from creating a second GeoNode account when the verified
email or ORCID identity already belongs to an existing profile. The existing
profile stays the canonical account; an administrator links the Keycloak/ORCID
identity to it and renames the username to the ORCID iD. Ownership, contacts,
`ContactRole`, group memberships and authorship stay on the same profile row.

## Model placement

Everything claim-specific lives in the additive `geonode.zalf` app so the
upstream `people` app and its migrations stay clean:

| Model | Purpose |
|---|---|
| `geonode.zalf.models.ProfileAccountState` | OneToOne to `Profile`; `kind = real / artificial / claimed` |
| `geonode.zalf.models.ClaimRequest` | One request per `provider + subject`, with reference, old/new identity fields, status and handling metadata |

There is **no** `Profile.kind` field and no `people` claim migration. The only
`people` edits are:

- `CentralKeycloakSocialAdapter` moved to `geonode.zalf.adapters` (removed from
  `people/adapters.py`);
- `orcid_identifier` added to `ProfileAdmin.search_fields` for the claim
  autocomplete.

Migrations: `zalf.0013_profileaccountstate_claimrequest` and
`zalf.0014_claimrequest_first_name...`.

## Settings

```bash
# open | email_conflict | closed
SOCIALACCOUNT_SIGNUP_POLICY="email_conflict"

# Address shown on the claim page and used for admin notifications
SOCIALACCOUNT_CLAIM_CONTACT_EMAIL="repository@zalf.de"

SOCIALACCOUNT_AUTO_SIGNUP="True"
ACCOUNT_OPEN_SOCIALSIGNUP="True"

# Must stay False; see below
SOCIALACCOUNT_EMAIL_AUTHENTICATION="False"
SOCIALACCOUNT_EMAIL_AUTHENTICATION_AUTO_CONNECT="False"
```

- `open` — old allauth behaviour; new identities may sign up.
- `email_conflict` — new identities go to the claim page when their verified
  email already exists in GeoNode; genuinely new emails may sign up.
- `closed` — every new social identity goes to the claim page. Use this if new
  accounts must be created only by the repository team.

`SOCIALACCOUNT_AUTO_SIGNUP` and `ACCOUNT_OPEN_SOCIALSIGNUP` must be true for
`email_conflict` to allow genuinely new users. With `closed`, set them false.

`SOCIALACCOUNT_EMAIL_AUTHENTICATION` must stay `False`. With allauth 65 even
`AUTO_CONNECT=False` logs into an existing local account when the provider email
matches; it only skips attaching the `SocialAccount`. Email is never used as
automatic proof of ownership.

## User flow

1. User starts ORCID login via Keycloak.
2. Keycloak/ORCID authentication succeeds.
3. `geonode.zalf.adapters.CentralKeycloakSocialAdapter.pre_social_login` checks:
   - an existing `SocialAccount` → normal login;
   - no matching account and the policy applies → redirect to `/account/claim/`.
4. The claim page shows the authenticated name, ORCID iD and email, explains
   that no second account is created, offers a claim request form and the
   contact address, and links **Back to homepage**.
5. A `ClaimRequest` is created with a reference such as `CR-20261219-810D8B`.
   A Keycloak subject can have only one request
   (`unique_claim_request_per_social_identity`); resubmitting returns the
   existing reference instead of creating a duplicate. Admins are notified on
   first creation only.
6. An administrator reviews the request under **Zalf → Claim requests**,
   selects the existing profile, ticks the confirmation checkbox and clicks
   **Approve and link**.
7. The link action:
   - keeps the existing `Profile` row;
   - attaches `SocialAccount(provider=ORCID, uid=<keycloak-sub>)`;
   - renames the username to the ORCID iD;
   - sets `orcid_identifier`;
   - overwrites `first_name` / `last_name` from ORCID;
   - sets `ProfileAccountState.kind = claimed`;
   - records the old username, email, first name and last name on the claim;
   - refreshes stored ISO/CSW metadata for resources where the profile is
     owner or contact (`catalogue_post_save`), so the metadata XML and
     `csw_anytext` no longer show the placeholder identity.
8. The user logs out and in again; the existing `SocialAccount` matches, so the
   claim page does not reappear.

The claim action does **not** change `Profile.email`; the profile keeps its
existing address.

## Admin

Django admin → **Zalf → Claim requests**:

- filter by status/provider/date, search by reference/email/ORCID/subject/name
- select the local profile with autocomplete (search includes `orcid_identifier`)
- `orcid`, `first_name` and `last_name` can be corrected before linking
- `status` is read-only; use **Approve and link** for approval, or
  **Reject** / **Mark duplicate** for the other outcomes. Approval requires the
  confirmation checkbox and works on pending requests only.

The link implementation is `geonode.zalf.claims.link_claim`. It enforces:

- the username (ORCID iD) is not used by another profile
- the Keycloak subject is not linked to another profile
- the profile has no other social account for the same provider
- an ORCID iD is present on the claim

The claim request keeps the original username, email, first name and last name
(`old_username`, `old_email`, `old_first_name`, `old_last_name`) for reference.
`ProfileAccountState` can be inspected under **Zalf → Profile account states**.

## Login sync

- Existing profiles with an empty `orcid_identifier` get it filled from the
  authenticated ORCID claims on login.
- Claimed profiles follow ORCID first/last names on every login.
- Real profiles only fill empty first/last names, so manually curated names are
  not silently overwritten.

## Deployment settings

Set in each GeoNode environment (encrypted `extraEnvVars` in `zalf-project`):

```yaml
SOCIALACCOUNT_SIGNUP_POLICY: "email_conflict"
SOCIALACCOUNT_CLAIM_CONTACT_EMAIL: "repository@zalf.de"
SOCIALACCOUNT_AUTO_SIGNUP: "True"
ACCOUNT_OPEN_SOCIALSIGNUP: "True"
```

Fizz uses `dataservice@zalf.de` as the contact. Production/staging use
`repository@zalf.de`.

## Local development

The devcontainer is aligned with the fizz/test Keycloak:

```bash
SOCIALACCOUNT_PROVIDER_HOST="https://identity.test.dataservice.zalf.de/"
SOCIALACCOUNT_CLIENT_ID="repository.test.dataservice.zalf.de"
SOCIALACCOUNT_ORCID_BASE_URL="https://sandbox.orcid.org"
SOCIALACCOUNT_LOGOUT_REDIRECT_URL="https://sandbox.orcid.org/signout"
KEYCLOAK_SSO_ENABLED=true
SOCIALACCOUNT_ONLY="True"
SOCIALACCOUNT_SIGNUP_POLICY="email_conflict"
SOCIALACCOUNT_CLAIM_CONTACT_EMAIL="admin@localhost"
SOCIALACCOUNT_AUTO_SIGNUP="True"
ACCOUNT_OPEN_SOCIALSIGNUP="True"
```

The client secret is not committed; take it from
`zalf-project/environments/fizz/geonode.enc.yaml`. The registered redirect URI
`http://geonode.docker/account/oidc/ORCID/login/callback/` matches the default
`SITEURL=http://geonode.docker/` in the root `.env`.

## Tests

```bash
python manage.py test geonode.zalf.tests.test_claims --keepdb
```

9 tests cover policy routing, the claim page, duplicate reuse, link/rename,
name overwrite, old-value snapshots and the metadata-refresh hook.

## Follow-ups

- Audit and mark legacy attribution-only profiles with
  `ProfileAccountState.kind = artificial` and `set_unusable_password()`.
- Optional username aliases/redirects if old `FirstnameLastname` profile URLs
  must keep resolving.
- Optional self-service claim invitation flow, reusing `link_claim`.
- Optional "reopen" action for rejected/duplicate requests; currently a rejected
  request cannot be approved through the UI without changing it in the database.
