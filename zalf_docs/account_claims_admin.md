# Account claims — administrator guide

This guide explains how to review and resolve an ORCID account-linking request in
the ZALF GeoNode repository. It is written to be copied into the team wiki.

Technical details for developers are in `account_claims.md`.

## Why a user sees the linking page

The user has authenticated successfully with ORCID, but the verified email
already belongs to an existing GeoNode contributor profile.

That profile is already part of published research data: it may be the owner,
author, point of contact or contributor on one or more datasets, and it may hold
permissions or group memberships. Creating a second account would split those
records and make it unclear which profile owns the data.

The linking page therefore does **not** create a second account. It asks the
user to request a manual link. The administrator verifies that the existing
profile belongs to the person, then connects the active ORCID login to it.

One profile, one login: after linking, the user signs in with ORCID and reaches
the existing profile with all datasets and roles intact.

## What the user sees

The page shows:

- the authenticated name, ORCID iD and email from ORCID;
- an explanation that the email already belongs to a contributor profile with a
  role on published datasets;
- the steps: verify, connect the ORCID login, sign in again;
- a request form and the repository contact address;
- a reference such as `CR-20261219-810D8B`.

If the user does not recognize the displayed profile, they are asked to contact
the repository team instead of requesting a link.

## Where to review requests

Django admin → **Zalf → Claim requests**

Each request shows:

- reference, status and creation time;
- authenticated email, ORCID iD, name and Keycloak subject;
- the optional message from the user;
- the selected local profile (if any);
- the handling fields (who approved it and when);
- the original username, email and names after linking.

A Keycloak/ORCID identity can have only one request. If the user submits again,
the existing reference is shown; no duplicate is created.

## Review workflow

### 1. Triage

Open the request and check:

- status is **Pending**;
- the ORCID iD and authenticated name;
- the email address;
- the user's message;
- whether the Keycloak subject is already linked to another profile.

### 2. Find the existing profile

Use the profile autocomplete. Search by:

- email address;
- username;
- ORCID iD;
- first or last name.

Check the candidate profile's roles on published datasets:

- **Zalf → Profile account states** shows whether it is real, artificial or claimed;
- the resource admin lists owned resources;
- `ContactRole` entries show author, point of contact and other roles;
- group memberships may carry permissions.

If several profiles share the email, do not guess. Disambiguate first.

### 3. Verify the identity

At minimum, confirm:

- the authenticated ORCID iD matches the ORCID iD stored on the profile, when
  one is present;
- the name and affiliation match the profile and the user's explanation;
- the profile's dataset roles make sense for this person;
- the user controls the ORCID identity (they authenticated through ORCID);
- the email is not the only evidence.

Email alone is never proof. The ORCID email is user-controlled and can be
changed. If the match is ambiguous, ask the user for evidence (institutional
page, publication, dataset authorship, existing contact with the data service)
before linking.

### 4. Select the profile and approve

1. Select the correct local profile.
2. Correct the ORCID iD, first name or last name on the request if ORCID sent
   incomplete or wrong data.
3. Tick **I verified that this profile belongs to the authenticated identity**.
4. Click **Approve and link**.

The action:

- keeps the existing profile row;
- attaches `SocialAccount(provider=ORCID, uid=<Keycloak subject>)`;
- renames the username to the ORCID iD;
- sets `orcid_identifier`;
- overwrites the first and last name with the ORCID values;
- marks the account state as **claimed**;
- stores the old username, email, first name and last name on the request;
- regenerates stored ISO/CSW metadata for datasets where the profile is owner or
  contact, so metadata no longer shows the old placeholder identity.

It does **not** change the profile email. It also does not merge two different
profiles; that is a separate decision.

### 5. Tell the user

The user must sign out and start the ORCID login again. The claim page then does
not appear; the existing `SocialAccount` matches and the user reaches the
profile.

## After linking — verification checklist

Check the profile:

- username = ORCID iD;
- `orcid_identifier` is set and the ORCID link opens the sandbox or production
  record, depending on `SOCIALACCOUNT_ORCID_BASE_URL`;
- first and last name are the ORCID values;
- account state = **claimed**;
- `SocialAccount` is ORCID with the expected Keycloak subject.

Check the data:

- `/api/v2/users/<id>/` shows the new username, name and `orcid_url`;
- `/api/v2/datasets/<id>/` shows the new identity under owner, author, point of
  contact and metadata author;
- the dataset title, abstract, keywords, ownership and contacts are unchanged;
- the DataCite and ISO/CSW metadata show the ORCID iD and new name, with no
  placeholder username left;
- the user can open the dataset and its profile in the browser.

If uploaded metadata was preserved on a resource, its curated contact fields are
intentionally not overwritten by the claim.

## Reject or mark duplicate

- **Reject** — the person does not own the profile, the evidence does not match,
  or the request is suspicious.
- **Mark duplicate** — another request already covers the same identity or the
  user already has a linked account.

Add a short note explaining the decision. The user sees the status when the
request already exists; the reference remains for support.

## Edge cases

| Situation | What to do |
|---|---|
| No local profile matches | Do not invent a link. Create the correct profile in the People admin first, or reject and ask the user. |
| Several profiles share the email | Identify the profile with the real dataset roles. Do not link until the duplicates are resolved. |
| ORCID iD already stored on another profile | Investigate the duplicate; do not force the link. Merge or deactivate the duplicate first. |
| ORCID username is already used by another profile | Resolve the collision (rename/merge) before approving; the action refuses conflicting usernames. |
| Keycloak subject is already linked to another profile | Do not create a second link. Resolve the existing account first. |
| Claim has no ORCID iD | Correct it on the request, or reject with a note asking the user to authenticate again. |
| User already created a new account | Decide which profile is canonical. The old contributor profile usually owns the data; merge or deactivate the duplicate separately. |
| Profile is attribution-only (`artificial`) | Linking is exactly how it becomes usable; no password is needed. |
| Account has a different email than the request | Email is not proof. Verify by name, ORCID iD, affiliation and dataset roles. |
| User says the profile is not theirs | Reject; do not link. |
| Request was rejected earlier | The UI does not currently reopen rejected requests; contact a developer or handle it as a documented exception. |
| User still sees the linking page | Confirm the `SocialAccount` exists; ask the user to sign out and in again or clear the session. |
| Claim page does not appear for a new user | The policy may be `open`/`email_conflict` and the email is new, so normal signup happens. Use `closed` if every new account must be manual. |

## Security principles

- Verify the person, not just the email address.
- The authenticated ORCID iD is the strongest identity signal; the email is
  user-controlled.
- Never bulk-link profiles from an email list.
- Never enable automatic email linking as a shortcut.
- Use the claim reference and the saved old values for audit.
- Reject ambiguous matches rather than guessing.
- The claim action refuses username collisions and already-linked subjects;
  treat those errors as a signal to investigate, not to bypass.

## Deployment settings

Each GeoNode environment sets:

```yaml
SOCIALACCOUNT_SIGNUP_POLICY: "email_conflict"
SOCIALACCOUNT_CLAIM_CONTACT_EMAIL: "repository@zalf.de"
SOCIALACCOUNT_AUTO_SIGNUP: "True"
ACCOUNT_OPEN_SOCIALSIGNUP: "True"
```

- `email_conflict` — only existing emails go to the linking page; new emails may
  sign up normally.
- `closed` — every new ORCID identity goes to the linking/request page.
- `SOCIALACCOUNT_EMAIL_AUTHENTICATION` must remain `False`.

The contact address is shown on the user page and receives the request
notification.

## Troubleshooting

| Symptom | Check |
|---|---|
| User lands on the allauth signup form | Policy is `open`; set `email_conflict` or `closed` and restart the app. |
| User lands on "Account creation is currently disabled" | Policy is `closed`; that is expected. Review the request or create the account. |
| Claim page says the session expired | The social-login session was lost; start the ORCID login again. |
| Approval reports "username already used" | Another profile owns the ORCID iD; resolve the duplicate. |
| Approval reports "subject already linked" | Another profile already has this ORCID login; investigate. |
| Approval reports "no ORCID iD" | Fill the ORCID iD on the request first. |
| Metadata still shows the old name | Check whether the profile is owner/contact; the action refreshes those resources. Uploaded/preserved metadata may intentionally keep curated contacts. |
| User still sees the linking page after approval | Confirm the `SocialAccount` and ask for a fresh login / cleared session. |

## Quick reference

- User page: `/account/claim/`
- Admin: **Zalf → Claim requests**, **Zalf → Profile account states**
- Action: **Approve and link**, **Reject**, **Mark duplicate**
- Link implementation: `geonode.zalf.claims.link_claim`
- Technical details: `account_claims.md`
