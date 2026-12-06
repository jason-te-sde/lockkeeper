# Jira Cloud REST v3 notes

Shapes the client reads and writes, and that the mock Jira (Task 3) must answer in exactly.

Source: Atlassian's official OpenAPI spec for Jira Cloud platform,
`https://dac-static.atlassian.com/cloud/jira/platform/swagger-v3.v3.json`, fetched and checked on
**2026-12-05**. The rendered reference pages under
`https://developer.atlassian.com/cloud/jira/platform/rest/v3/` are truncated for automated fetchers,
so every endpoint below is **verified against the OpenAPI spec, not against the rendered page**.
Operation ids are the spec's own.

Common rules:

- Every URL is `base_url` plus the fixed path. Path parameters are quoted with
  `urllib.parse.quote(value, safe="")`. Redirects are never followed.
- Request bodies are JSON (`Content-Type: application/json`); requests send `Accept: application/json`.
- Auth is HTTP Basic `email:api_token`. A missing or bad credential is `401`.
- Error bodies (`ErrorCollection`): `{"errorMessages": [str], "errors": {field: str}, "status": int}`.
  The client joins `errorMessages` and `errors` values into the exception message.
- A "key" is the issue key such as `HR-12`; it must match `^[A-Z][A-Z0-9_]+-\d+$` before any request.

## Search: `GET /rest/api/3/search/jql`

- Doc: `https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issue-search/#api-rest-api-3-search-jql-get`
  (operation `searchAndReconsileIssuesUsingJql`). Checked 2026-12-05. The classic
  `GET /rest/api/3/search` is retired and is not used.
- Query parameters the client sends:
  - `jql`: string. Must be a bounded query (has a search restriction).
  - `fields`: **one** parameter, comma-separated, for example `fields=summary,status,updated`.
    Default if omitted is `id` only, so the client always sends it.
  - `maxResults`: integer, default 50. The client sends `min(limit - collected, 100)`.
  - `nextPageToken`: string; omitted on the first page, otherwise the token from the previous page.
- Response `200`: `{"issues": [IssueBean], "nextPageToken": str, "isLast": bool}`.
  - `nextPageToken` is **absent on the last page** (the spec also allows `null`).
  - There is no `total` and no `startAt`. Pagination is token based only.
  - The client continues while a non-empty `nextPageToken` is present and `isLast` is not `true`.
- Errors: `400` (bad JQL, `ErrorCollection`), `401`.
- Recent writes may not be visible yet (index lag). `reconcileIssues` is not used in L1.

## Get issue: `GET /rest/api/3/issue/{issueIdOrKey}`

- Doc: `.../rest/v3/api-group-issues/#api-rest-api-3-issue-issueidorkey-get` (operation `getIssue`).
  Checked 2026-12-05.
- Query: `fields` comma-separated (client sends the same field list as search).
- Response `200` (`IssueBean`): `{"id": str, "key": str, "fields": {...}}`. `fields` members read:

  | field | shape | maps to |
  | --- | --- | --- |
  | `project` | `{"key": str}` | `project` |
  | `issuetype` | `{"name": str}` | `issuetype` |
  | `summary` | str | `summary` |
  | `description` | ADF doc or `null` | `description` (plain text via `to_text`, `""` if null) |
  | `status` | `{"name": str, "statusCategory": {"key": "new"\|"indeterminate"\|"done"}}` | `status`, `status_category` |
  | `priority` | `{"name": str}` or `null` | `priority` |
  | `labels` | `[str]` | `labels` |
  | `components` | `[{"name": str}]` | `components` |
  | `duedate` | `"YYYY-MM-DD"` or `null` | `duedate` |
  | `assignee`, `reporter` | `{"accountId": str}` or `null` | `assignee`, `reporter` |
  | `updated` | str, e.g. `"2026-12-05T10:15:30.123+0000"` | `updated`, kept as the raw string |
  | `issuelinks` | `[{"type": {"name": str}, "inwardIssue": {"key": str}}` or `{"type": {"name": str}, "outwardIssue": {"key": str}}]` | `links` |

  An `issuelinks` entry has exactly one of `inwardIssue` (this issue is the outward side, so the
  other issue is the inward one: `direction = "inward"`) or `outwardIssue` (`direction = "outward"`).
- Errors: `401`, `404` (missing, or no permission to see it).

## Create issue: `POST /rest/api/3/issue`

- Doc: `.../api-group-issues/#api-rest-api-3-issue-post` (operation `createIssue`). Checked 2026-12-05.
- Request: `{"fields": {...}}`, for example
  `{"fields": {"project": {"key": "HR"}, "issuetype": {"name": "Task"}, "summary": "...", "description": <ADF>, "labels": ["lk-abc"]}}`.
  The client sends the caller's `fields` unchanged.
- Response `201` (`CreatedIssue`): `{"id": str, "key": str, "self": str}`. Only `key` is read.
- Errors: `400`, `401`, `403`, `422` (all `ErrorCollection`).

## Edit issue: `PUT /rest/api/3/issue/{issueIdOrKey}`

- Doc: `.../api-group-issues/#api-rest-api-3-issue-issueidorkey-put` (operation `editIssue`).
  Checked 2026-12-05.
- Request: `{"fields": {...}}`: only the fields being changed. No query parameters are sent
  (so `notifyUsers` stays at its default `true`).
- Response `204` with no body (the spec also lists `200`; both are accepted as success).
- Errors: `400`, `401`, `403`, `404`, `409`, `422`.

## List comments: `GET /rest/api/3/issue/{issueIdOrKey}/comment`

- Doc: `.../api-group-issue-comments/#api-rest-api-3-issue-issueidorkey-comment-get`
  (operation `getComments`). Checked 2026-12-05.
- Query: `startAt` (int, default 0), `maxResults` (int, client sends 100), `orderBy=created`.
- Response `200` (`PageOfComments`): `{"startAt": int, "maxResults": int, "total": int, "comments": [Comment]}`.
  The client pages by `startAt += len(comments)` until `startAt >= total` or a page is empty.
- `Comment` fields read: `id` (str), `body` (ADF doc), `author` (`{"accountId": str}`, may be absent or
  `null`), `created` (str, raw).
- Errors: `400`, `401`, `404`.

## Add comment: `POST /rest/api/3/issue/{issueIdOrKey}/comment`

- Doc: `.../api-group-issue-comments/#api-rest-api-3-issue-issueidorkey-comment-post`
  (operation `addComment`). Checked 2026-12-05.
- Request: `{"body": <ADF doc>}`. The ADF doc is `{"type": "doc", "version": 1, "content": [...]}`.
- Response `201` (`Comment`): `{"id": str, ...}`. Only `id` is read.
- Errors: `400`, `401`, `404`, `413`.

## List transitions: `GET /rest/api/3/issue/{issueIdOrKey}/transitions`

- Doc: `.../api-group-issues/#api-rest-api-3-issue-issueidorkey-transitions-get`
  (operation `getTransitions`). Checked 2026-12-05.
- Query: none sent.
- Response `200` (`Transitions`):
  `{"transitions": [{"id": str, "name": str, "to": {"name": str, "statusCategory": {"key": str}}}]}`.
  Mapped to `Transition(id, name, to_status = to.name, to_category = to.statusCategory.key)`.
- Errors: `401`, `404`.

## Do transition: `POST /rest/api/3/issue/{issueIdOrKey}/transitions`

- Doc: `.../api-group-issues/#api-rest-api-3-issue-issueidorkey-transitions-post`
  (operation `doTransition`). Checked 2026-12-05.
- Request: `{"transition": {"id": "31"}}`. The id is a string.
- Response `204` with no body.
- Errors: `400`, `401`, `404`, `409`, `413`, `422`.

## Assign issue: `PUT /rest/api/3/issue/{issueIdOrKey}/assignee`

- Doc: `.../api-group-issues/#api-rest-api-3-issue-issueidorkey-assignee-put`
  (operation `assignIssue`). Checked 2026-12-05.
- Request: `{"accountId": "5b10ac8d82e05b22cc7d4ef5"}`. To unassign: `{"accountId": null}`.
  (`-1` means automatic assignee and is never sent.)
- Response `204` with no body.
- Errors: `400`, `403`, `404`.

## Link issues: `POST /rest/api/3/issueLink`

- Doc: `.../api-group-issue-links/#api-rest-api-3-issuelink-post` (operation `linkIssues`).
  Checked 2026-12-05.
- Request (`type`, `inwardIssue`, `outwardIssue` are required):
  `{"type": {"name": "Blocks"}, "inwardIssue": {"key": "HR-1"}, "outwardIssue": {"key": "HR-2"}}`.
- Response `201` with no body.
- Errors: `400`, `401`, `404`, `413`.
- Effect on each issue's `issuelinks` (the mock must do exactly this). For
  `inwardIssue = A`, `outwardIssue = B`, type `T`, Jira reads the link as "A <T.outward> B"
  (for `Blocks`: A blocks B). Each entry names the *other* issue, under the field for that
  issue's role:
  - On A, `issuelinks` gains `{"type": {"name": T}, "outwardIssue": {"key": "B"}}`. The client
    parses it as `Link(T, "outward", "B")`.
  - On B, `issuelinks` gains `{"type": {"name": T}, "inwardIssue": {"key": "A"}}`. The client
    parses it as `Link(T, "inward", "A")`.
  This role assignment follows the spec's request naming and Jira's usual behaviour; the OpenAPI
  spec does not state it, so it is **not verified against a live site**.
  The inward/outward meaning is the same in the client, these notes and the mock, but it is
  unverified against a real site and is on the real-site spike list.

## Timeouts

`httpx.Timeout(8.0)` applies to the connect, write, read and pool phases separately, so 8 s bounds
each phase of an attempt, not the whole attempt. Retry sleeps are bounded too:

- A read that retries twice on 5xx or a transport error: 3 attempts plus 0.5 s and 1.0 s of backoff.
- A read that retries twice on 429: 3 attempts plus two `Retry-After` sleeps, each capped at 5 s.
- Per-attempt budget of 8 s, the worst case for a read is therefore 3 x 8 + 5 + 5 = **34 s**
  (the 5xx path is 3 x 8 + 0.5 + 1.0 = 25.5 s).

A write is a single attempt with no retry and no sleep. The write path uses its own client,
built by `make_write_client`: `read_retries=0` and
`httpx.Timeout(connect=2.0, read=4.0, write=2.0, pool=1.0)`. It serves the pre-write version or
guard read and the write itself. That budget is sized to fit lockkeeper's kernel setting
`execute_timeout_ms=20_000`: the worst case is 9 s per attempt (2 + 2 + 4 + 1), so a read plus a
write is 18 s, under 20 s. A write that needs a second pre-write read (`transition_issue` lists
transitions, `link_issues` guards the second issue) can exceed that on paper, so the adapters
refuse to send the write once more than 11 s (20 s minus one 9 s attempt) have already passed;
nothing is sent in that case.

## Status mapping used by the client

| status | read | write |
| --- | --- | --- |
| 400, 409, 422 | `JiraBadRequest` | `JiraBadRequest` |
| 401, 403 | `JiraForbidden` | `JiraForbidden` |
| 404 | `JiraNotFound` | `JiraNotFound` |
| other 4xx | `JiraError` | `JiraError` |
| 429 | retried, then `JiraUnavailable` | `JiraAmbiguousRateLimited` (is both `JiraRateLimited` and `JiraAmbiguous`) |
| 5xx, transport error, timeout | retried, then `JiraUnavailable` | `JiraAmbiguous` |
| 3xx (never followed) | `JiraError` | `JiraAmbiguous` |
| 2xx with a body that is not JSON | `JiraError` | `JiraAmbiguous` (the write may have applied) |
