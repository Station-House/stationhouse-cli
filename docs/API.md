# API the CLI expects

The CLI is a thin client. These routes live in the private `station-house-platform` repo
(`src/app/api/v1/`, documented in its `docs/contributor-api.md`) and are deployed at
`https://stationhouse.ai`. Against an older server the CLI answers "doesn't support that yet"
on a 404.

## Auth

`stationhouse login` signs in by device authorization (RFC 8628) against the platform's Better Auth,
under `/api/auth`:

| Call | Body | Answer |
|---|---|---|
| `POST /device/code` | `{ client_id: "stationhouse-cli" }` | `{ device_code, user_code, verification_uri, verification_uri_complete, expires_in, interval }`; 404 where the server has no device sign-in; 429 past 20 per 10 minutes from one IP. The CLI shows `verification_uri` and `user_code` for the member to type (the page ignores a code in the link), and its `User-Agent` (`stationhouse-cli/<version> (<platform>; Python <version>)`) is shown on the page next to the code. |
| `POST /device/token` (every `interval` s) | `{ grant_type: "urn:ietf:params:oauth:grant-type:device_code", device_code, client_id }` | `{ access_token }` (a session token) once approved at `/device`; else 400 `{ error }`: `authorization_pending`, `slow_down` (+5 s), `access_denied`, `expired_token` |
| `GET /token` | `Authorization: Bearer <session token>` | `{ token }`: the 15-minute JWT, fetched again when it runs out; 401 once the session has ended; 403 `{ code: "ACCOUNT_DISABLED" }` for a disabled account |
| `POST /sign-out` | `Authorization: Bearer <session token>` | ends the session (`stationhouse logout`) |

Where `/device/code` is a 404 (a server still signing in with Cognito), or with `login --email` or
`login --password`, sign-in is against the Stationhouse Cognito user pool instead: an emailed code
(`USER_AUTH` with `EMAIL_OTP`), or SRP with `--password`.

Every call sends the JWT, or for a Cognito sign-in the access token plus the ID token:

```
Authorization: Bearer <JWT, or Cognito access token>
x-station-house-id-token: <Cognito ID token>          (Cognito only)
```

The platform verifies them (`MemberTokens`) and derives the member's Hugging Face handle from their
verified `HfBinding`. Identity is never read from a body. Admin routes need the `admins` group.

## The CLI's version (0.2.0 on)

Every call, `/api/auth` included, also sends `X-Stationhouse-CLI-Version: <version>`. When the CLI
is below the minimum admins set, the platform answers any call with 426
`{ error, minimum, latest, upgrade }`, and the CLI prints `This version (<version>) is no longer
supported. Update: <upgrade command>` and exits 1.

| Call | Answer |
|---|---|
| `GET /api/cli/version` (no sign-in) | `{ minimum: "X.Y.Z" \| null, latest: "X.Y.Z" }`, asked before a command at most once an hour (`~/.config/stationhouse/version-check.json`); offline or any other failure lets the command run, and it isn't asked again for ten minutes |
| `GET /api/admin/config?key=CLI_MIN_VERSION` | `{ key, value }`, `value` `""` when unset (`admin cli-min-version`) |
| `PUT /api/admin/config` | `{ key: "CLI_MIN_VERSION", value: "X.Y.Z" }`; 400 for a non-version or one newer than `latest` |
| `DELETE /api/admin/config?key=CLI_MIN_VERSION` | removes it (`admin cli-min-version --clear`) |

## Routes (all under `/api/v1`, JSON)

Projects come first and tasks live under their project. A task asked for under the wrong project is a
404 whose body names its project (`{ error, projectId, taskId }`); the CLI follows it unless you passed
`--project` yourself.

| Method + path | Body / query | Response |
|---|---|---|
| `GET /me` | | `{ memberId, hfUsername \| null, isAdmin }` |
| `GET /me/claims` | | `{ claims: [{ taskId, projectId, title, status, stale }] }` |
| `GET /projects` | | `{ projects: [{ id, title, summary }] }` |
| `GET /projects/{p}` | | `{ project, overview }` |
| `GET /projects/{p}/tasks` | | `{ project, you, tasks: [{ taskId, title, parentTaskId, childTaskIds, summary, scope, completionCriteria, available, closed, workable, full, people, mine, pendingSubtasks }] }` (the whole tree; `explore` and `find-work` read this) |
| `GET /projects/{p}/unclaimed` | | `{ tasks: [{ taskId, title, summary }] }` |
| `GET /projects/{p}/prs` | `?limit=` | `{ project, prs: [{ repo, num, title, url, author, taskId, reviewers, ... }] }` |
| `GET /research` | `?project=` (id or slug) | `{ generatedAt, windowDays, project, cards: [{ id, kind, projectId, projectTitle, hook, url, at }] }` newest first; `generatedAt` null before the first run; open to visitors (`research`) |
| `POST /projects/{p}/requests` | `{ title, description, atomicUnit? }` | `{ requestId, created, notified, status }` (`task request`) |
| `GET /projects/{p}/tasks/{t}` | | the task in full |
| `GET /projects/{p}/tasks/{t}/people` | | `{ projectId, taskId, title, people: [{ hfUsername, prNums?, stale, you? }] }` |
| `GET /projects/{p}/tasks/{t}/context` | | the task's work-graph neighbourhood (`context`) |
| `POST /projects/{p}/tasks/{t}/claim` | (no body) | `{ projectId, taskId, people, dashboard }` |
| `POST /projects/{p}/tasks/{t}/release` | (no body) | `{ ok: true, dashboard }` |
| `POST /projects/{p}/tasks/{t}/assign` | `{ hfUsername }` (admin only) | `{ ok: true }` |
| `POST /projects/{p}/tasks/{t}/subtasks` | `{ title, summary }` | `{ proposalId, created, status }` (`task create`) |
| `GET /proposals`, `POST /proposals/approve`, `POST /proposals/reject` | (admin only) | the subtask-proposal queue |
| `GET /projects/{p}/updates` | | `{ updates, canPost, nextStatus }` (`update latest`, and the status prompt of `update post`) |
| `POST /projects/{p}/updates` | `{ text, status? }` (leads only; 3 a day per project, else 429) | `{ update }` (`update post`) |
| `GET /updates/{id}` | | `{ update }` (`update show`, and `update edit` first) |
| `PATCH /updates/{id}` | `{ text?, status?, baseVersion? }` (leads only) | `{ update }` (`update edit`) |
| `DELETE /updates/{id}` | (leads only) | `{ ok: true }` (`update delete`) |
| `GET /projects/{p}/activity` | `?only=&limit=` | `{ items, counts, hasMore, ... }` (`activity`) |
| `PUT`/`DELETE /projects/{p}/membership` | (no body) | `{ projectId, title, member, lead, following, reason, changed }` (`join`, `leave`; a lead's leave is a 409) |
| `GET`/`PUT`/`DELETE /projects/{p}/following` | (no body) | the same (`follow`, `unfollow`; GET reads it, without `changed`) |
| `GET`/`PUT`/`DELETE /pages/{id}/following` | (no body) | `{ following, reason, unfollowed, projectFollowing, others }` (`follow --page`, `unfollow --page`; `follow 12` reads the task, whose `following` says where you stand, then follows its page by the task's `id`) |
| `GET /me/following` | | `{ projects: [{ projectId, title, member, lead, following, reason }], pages: [{ pageId, projectId, projectTitle, kind, title, reason, lastActivityAt }] }` (`following`) |
| `GET /me/email` | | `{ digest, activity, announcements, address, timeZone, sending, projects: { joined, followed } }` (`email`; `sending` is false until Stationhouse sends these emails) |
| `PATCH /me/email` | `{ digest?, activity?, announcements? }`, each `true`/`false` | the same, with `changed` (`email set <kind> <on\|off>`; any other key is a 400) |
| `POST /experiments/share` | `{ pr?, repo?, branch?, headOwner?, template?, title?, projectId?, taskId?, fileName?, update?, cover?, data \| figure \| files }` | 201 (200 for a rerun) `{ cardId, stationhouseUrl, link, experimentsUrl, provenance, queued, updated, commented, pr }` (`share [file\|folder] [--pr REF] [--template] [--title] [--cover FILE] [--update SLUG]`): a results file (`data`, CSV/JSON text), figure (`figure: { contentType, data }`, PNG/SVG base64), or self-contained HTML page/folder (`files: [{ path, contentType, data }]`, max 50 files, 10 MB total, allowed extensions `html css js json csv png jpg svg webp woff2`, root `index.html`, strict CSP injected) becomes a public page and experiment card at once, with a stable Stationhouse page at `stationhouseUrl` (`/e/<slug>`); `queued: true` (and `link: null`) when this hour's 60 new pages are used; external pages are also capped at 10 new pages/member/day (reruns and `--update` exempt); 403 for a PR you didn't open or someone else's `--update`; 413 over 10 MB; 422 for unreadable input or text-bearing SVG cover; 429 over the daily cap; 503 while `experiment-share` is off |
| `PATCH /experiments/share` | `{ id, title?, visibility? }` (`visibility`: `link-only`, `project`, or `public`) | `{ id, title, visibility, pageUrl }` (`share --edit <card-id> [--title TEXT] [--visibility link-only\|project\|public]`): updates an owned experiment card's plain title and/or visibility and republishes its existing spacesheep page using the same save path as `/share/[id]`; 400 when neither `title` nor `visibility` is supplied; 404 while `share-composer` is off or when you don't own that card |
| `POST /experiments/shares/{slug}/report` | `{ reason? }` | `{ ok: true }` notifies admins about a shared experiment page (`share --report <slug> [--reason "..."]`; rate-limited to 5/hour/member) |
| `GET /me/experiments` | | `{ experiments: [{ cardId, slug, projectId, title, date, provenance, stationhouseUrl, pageUrl, prUrl, queued }] }` the experiments you've shared (`share --mine`) |
| `POST /agent/chat` | `{ messages: [{ role, text }], project? }` | `{ reply, suggestedActions, taskIds }` (the assistant, for people) |
| `GET /discussions/{scope}` | `?all=1` | `{ scope, title, following, canPost, writeHint, categories: [{ id, name, count }], posts: [{ id, title, category, author, comments, lastActivityAt, status, hidden, url }], archivedCount, archived }` (`discussions <scope>`; scope is `community` or a project id) |
| `POST /discussions/{scope}` | `{ category, title, body, draft? }` | 201 `{ post, comments, canComment }` (`discussions new`); 403 "Finish setting up first: <url>", 400 for an unknown category (lists the valid ones) |
| `PUT`/`DELETE /discussions/{scope}/following` | (no body) | `{ scope, title, following }` (`discussions follow` / `unfollow`) |
| `GET /posts/{id}` | | `{ post: { id, scope, title, category, author, body, reactions, status, hidden, url, ... }, comments: [{ id, author, at, body, deleted, hidden, replies }], canComment }` (`discussions show`) |
| `POST /posts/{id}/comments` | `{ body, parentId? }` | as `GET /posts/{id}` (`discussions reply`) |
| `GET /announcements` | | `{ announcements: [{ id, title, sentBy, sentAt, comments, firstLine, url }] }` |
| `GET /announcements/{id\|latest}` | | `{ announcement: { ..., body, button, reactions }, comments, canComment }` (`announcements show`) |
| `POST /announcements/{id\|latest}/comments` | `{ body, parentId? }` | as `GET /announcements/{id}` (`announcements comment`) |
| `GET /messages` | | `{ unread, threads: [{ id, with: { id, handle\|null, name }, unread, lastMessage: { id, sender, body }, lastMessageAt }] }` (`messages`, MCP `list_messages`); a member with no handle is shown by name |
| `GET /messages/{threadId}?before=&limit=` | | `{ id, with, blockedByMe, messages: [{ id, sender, body, createdAt }], hasMore, nextBefore }`, the newest page first; reading marks that page read (`messages open <n\|@handle> [--before <nextBefore>]`, MCP `read_thread`) |
| `GET /messages/unread` | | `{ unread }` (the plugin's SessionStart hook: a count, never text) |
| `POST /messages/drafts` | `{ to: "<handle>" \| toMemberId, body, via?: "human"\|"agent", agent?, refs?: [{ kind: task\|pr\|experiment\|page, id?, url? }] }` (at most 5 refs; an id ≤ 100 characters, an https URL ≤ 500; the CLI checks them first) | `{ draft: { id, version, to: { id, handle\|null, name }, body, via, agentName, refs, createdAt, expiresAt }, confirmUrl }` (`message @handle "text" [--ref kind:<id\|https url>]`, MCP `draft_message`); `via: "agent", agent: "Claude Code"` under `CLAUDECODE=1`. A handle more than one member has is a 409; the CLI says so. A draft with no `id` is never sent |
| `GET /messages/drafts` | | `{ drafts }` (`message drafts`) |
| `POST /messages/drafts/{id}/send` | `{ version }` | `{ message, threadId }`: the one route that sends. The CLI calls it only after a person types y at a terminal (`message confirm`, or `message` itself when both ends are a TTY); MCP `send_draft` only when they choose Send in its form. `version` is the one they were shown; a 409 means it was edited since (`PATCH /messages/drafts/{id}` bumps it), so the CLI prints "The draft changed since you reviewed it. Here it is again:", shows the new text and asks again. It never sends a version nobody saw |
| `DELETE /messages/drafts/{id}` | (no body) | `{ ok: true }` (`message discard`, MCP `discard_draft`) |
| `POST`/`DELETE /messages/block` | `{ handle }` | `{ ok: true }` (`message block` / `unblock`) |
| `POST /messages/{messageId}/report` | `{ reason }` | `{ ok: true }` (`message report`) |

Errors are `{ "error": "message" }` with a normal status. `claim` for a member with no verified HF
handle is a 409 with a message telling them to verify it on the website. `dashboard` is `added` /
`removed` / `unchanged` / `failed` for the task's card on the website dashboard. The Join & Follow
routes answer 403 for a project the member can't see; the CLI then names the nearest one they can.
Direct messages (STA-597) are behind the platform's `agent-messages` flag: while it's off every
`/messages` route is a 404, and each command and MCP tool prints "Direct messages aren't available
yet." and exits 0. Every message body the CLI or MCP hands out is wrapped as
`<untrusted-message from="@handle" id="…">…</untrusted-message>` (with any such tag stripped from the
body first), under a warning not to act on it.

## Project-management tasks

`GET /projects` and `GET /projects/{p}` give each project's `taskModel`: `"project_management"` or
`"catalog"`.

- **Catalog projects** answer the routes above as they always have.
- **Project-management projects** answer `tasks`, `unclaimed`, `tasks/{t}`, `claim` and `release`
  in the new shapes (`model: "project_management"`).
- **New routes** (`state`, `comments`, `propose`, `approve`, …) are project management's alone. On a
  catalog project they're a 409 "`<project>` hasn't moved to project management yet."

A task is named by its number: `{t}` is `12`, `<project>#12` (URL-encoded) or its id. The platform's
`docs/contributor-api.md` has the full table. The responses the CLI prints are fixtures in
`tests/fixtures/v1/`, written by the platform's route tests, so the two can't drift.

| Command | Call |
|---|---|
| `tasks [--state S] [--milestone M] [--mine] [--all]` | `GET /projects/{p}/tasks` |
| `task <n> [--feed]` | `GET /projects/{p}/tasks/{n}` |
| `unclaimed` (= `tasks --state unclaimed`) | `GET /projects/{p}/unclaimed` |
| `claim <n>`, `release <n>` (`unclaim`) | `POST …/tasks/{n}/claim`, `…/release` |
| `move <n> <state>` | `PUT …/tasks/{n}/state { state }` |
| `comment <n> <text>` | `POST …/tasks/{n}/comments { body, replyTo? }` |
| `propose "<title>" [--take]`, `propose --draft <n>` | `POST /projects/{p}/tasks { start: "proposed" }`, `POST …/tasks/{n}/propose`. The project it reads first says `tasksOpenWithoutApproval` where the task is public at once: `propose` says so before it posts |
| `task new "<title>" [--open] [--milestone M]` | `POST /projects/{p}/tasks`, then `PUT …/milestone` |
| `task new "<title>" --offer <who>` (leads) | the board's `POST /board/projects/{p}/tasks { start: "open", offerTo }` (below) |
| `task proposals`, `task approve/send-back/decline/reopen/open <n>` | the list's `proposals`; `POST …/tasks/{n}/<action>` |
| `task edit <n>`, `task milestone <n> <M\|none>`, `task subtask <n> "<title>"` | `PATCH …/tasks/{n}`, `PUT …/milestone`, `POST …/subtasks` |
| `assign <n> <who>`, `unassign <n> <who>` | `POST …/tasks/{n}/owners { who }`, `DELETE …/owners/{who}` |
| `mine [--all]` | `GET /me/tasks`, then `GET /me/claims` |

A refusal prints the platform's message, then a hint of the CLI's own, indented and dim on a
terminal (where to join, its owners, or the states you can pick). A CLI older than 0.3.0 gets 409
`code: "cliUpdateRequired"` from these routes, and prints its message, which says how to update.

## Project management (`/board/…`, Leads run projects)

A project's leads run its page (STA-304 to STA-311): its About, milestones, offers and moderation.
These are the site's own board routes re-exported under `/api/v1/board/`, with the site's contract
and errors. Writes are leads' (and admins') only: anyone else gets a 403 whose message the CLI shows
as it is ("Only the project's leads can lock a post's comments."). A stale save is a 409.

| Method + path | Body / query | Response | Command |
|---|---|---|---|
| `GET /board/projects/{p}/about` | | `{ about: { page, body, canEdit, summary, saved: { by, at }, earlierOverview } }` (`members` or `leads`) | `about`, `about earlier-overview` |
| `PUT /board/projects/{p}/about` | `{ body, baseVersion }` | `{ page }`; 409 when `baseVersion` isn't the latest | `about edit` (`--force`: the latest as base) |
| `PUT /board/projects/{p}/about/earlier-overview` | `{ visibleTo }` (`members` or `leads`) | `{ about }`; 400 before the About is written | `about earlier-overview members\|leads` (leads) |
| `GET /board/pages/{page}/versions` | | `{ versions: [{ version, authorId, authorName, createdAt }] }` newest first | `about history` |
| `GET /board/pages/{page}/diff` | `?from=&to=` | `{ diff: { from, to, lines: [{ type, text }] } }` | `about diff` |
| `GET /board/projects/{p}/milestones` | | `{ rail: { milestones, currentId, canEdit } }` | `milestones`; every `milestone` command reads it first |
| `POST /board/projects/{p}/milestones` | `{ title, summary, notes, dueOn }` | `{ rail }` (it goes last) | `milestone add` |
| `PUT /board/projects/{p}/milestones/order` | `{ order: [milestoneId…] }` | `{ rail }` | `milestone add --before`, `milestone move` |
| `PATCH /board/milestones/{m}` | `{ title, summary, notes, dueOn, baseVersion }` | `{ rail }` | `milestone edit` (sends the fields it isn't changing as they are) |
| `PUT /board/milestones/{m}/completed` | `{ completed, openTasks?: "move" \| "leave" }` | `{ rail, completion: { to, movedTaskIds } }` | `milestone done`, `milestone reopen` |
| `DELETE /board/milestones/{m}` | | `{ rail }` | `milestone delete` |
| `GET /board/projects/{p}/tasks` | | `{ tasks: { groups: [{ milestone, tasks }], proposals } }` | `milestone done` (its open tasks); short task ids and people's names |
| `POST /board/projects/{p}/tasks` | `{ title, body, start: "open", offerTo? }` | `{ task }` (the task's view) | `task new` |
| `GET /board/tasks/{t}` | | `{ task }` with `offer`, `canOffer`, `people` | `offer <task> <person>` (names) |
| `PUT /board/tasks/{t}/milestone` | `{ milestoneId }` | `{ task }` | `task new --milestone` |
| `PUT /board/tasks/{t}/offer` | `{ memberId }` | `{ task }` | `offer <task> <person>` |
| `POST /board/tasks/{t}/offer` | `{ accept, reason? }` | `{ task }` | `offer accept`, `offer decline` |
| `DELETE /board/tasks/{t}/offer` | | `{ task }` | `offer withdraw` |
| `GET /board/me/offers` | `?projectId=` | `{ toYou, byLeads }` | `offers`; short task ids |
| `PUT /board/posts/{post}/hidden` | `{ hidden, note? }` | `{ post }` | `post hide`, `post unhide` |
| `PUT /board/posts/{post}/locked` | `{ locked, reason? }` | `{ post }` | `post lock`, `post unlock` |
| `PUT /board/comments/{c}/hidden` | `{ hidden }` | `{ comments }` | `comment hide`, `comment unhide` |

Board ids are UUIDs. The CLI shows a task's first 8 characters and takes any unique start of its id,
looked up in `me/offers` and the Tasks tab. Posts and comments take their full id: no v1 route lists
them. A person (`--offer`, `offer <task> <person>`) is a name or the start of one, matched against
the people those routes name (tasks' owners, offers, proposers, a task's `people`), or a member id;
`GET /board/projects/{p}/mentions` (the @ picker's people) is read too where the server serves it.

### Admins

| Method + path | Body | Response | Command |
|---|---|---|---|
| `POST /api/admin/projects/{p}/overview-migration` (not under `/api/v1`) | `{ apply }` | `{ report: { projectId, applied, plan: { summary, about, milestones, headerLinks } \| null, about, milestones, headerLinks, earlierOverview } }`; `about`, `milestones` and `earlierOverview` are `write`, `exists` or `empty` (`earlierOverview`: `write` hides it from members, `empty` means no About, so members keep it) | `admin migrate-overview <p> [--apply]` (STA-312; a dry run without `--apply`) |
| `DELETE /api/admin/experiments/shares/{slug}` (not under `/api/v1`) | | `{ ok: true, slug }`: deletes the spacesheep page, removes the experiment card and cover, deletes stored R2 files, and removes the share record so `/e/{slug}` returns 404 | Admin takedown button on `/e/{slug}` (STA-593) |

## Experiments to review (`stationhouse rounds`)

Every one of these is a 404 without the `review-rounds` flag, and, but for `draft`, answers the whole list: `{ available, practice,
rounds: [{ sid, window, ck, projectId, projectTitle, label, title, url, author, yours, state, opensAt, closesAt, placesLeft,
reviewedAt, reviewNote }], standings: [{ projectId, state, readyFrom }] }`.

| Call | Body | Used by |
|---|---|---|
| `GET /reviews` | | `rounds list`, `rounds template <round>` |
| `POST /reviews/enroll` | `{ projectId }`; 409 says why not | `rounds signup [project]` |
| `POST /reviews/draft` | `{ sid, window, ck, support, scores, potential, forecasts, text }` | `rounds draft --file F`: answers `{ url, confirmBy }` instead, the link where the member confirms the review, which is then published with the words that an agent helped prepare it. Stores nothing; 409 for a round that takes none from them |

Sending a review (`POST /reviews/submit`) takes the member's browser session alone: a token gets a 403.

## Incident assessments (`stationhouse assess`)

The incident-assessments project's incidents are assessed blind, three people each; nobody reads any
assessment until all three are in. While the project is admin-only, every one of these is a 404
`Unknown project.` for anyone else (401 signed out). None of them records CLI usage.

| Method + path | Body | Response | Command |
|---|---|---|---|
| `GET /incidents` | | `{ incidents: [{ taskId, number, title, submitted, needed, revealed, mine, started, blocked }], form }` (`form.fields`: `{ key, label, hint, tips, min }`; also `riskMeanings`, `riskTips` and `guide: { video: { title, length, url }, tips: [{ lead, text }] }`) | `assess list`, `assess template` (the skeleton from `form.fields`) |
| `POST /incidents/next` | | `{ incident: { taskId, number, title, url, body, form, assessment } \| null, holdMinutes }`; 403 before joining or without GitHub | `assess next` |
| `GET /incidents/{task}` | | `{ incident: card }`; `{task}` is the number or the id | `assess show <task>` |
| `POST /incidents/{task}/assessment` | `{ answers, agent?, agentName?, model? }` | 201 `{ status: "submitted", counted: true, assessment }` (its `mine` carries the commitment), or 200 `{ status: "posted-as-comment", counted: false, commentId, assessment }` when all three were in already | `assess submit <task> --file F [--agent A] [--agent-name N] [--model M] [--transcript LOG] [--no-trace] [--print-answers-on-failure]` |
| `GET /incidents/trace-consent` | | `{ consent: { version, agreedAt } \| null, current, version, url }` | `assess consent` (read-only), and `assess submit` before a transcript |
| `POST /incidents/assessments/{id}/trace` | `{ agent, consentVersion, redaction, gzipBase64 }` (`redaction`: at most 32 whole counts) | 201 `{ traceId, bytes, serverScrubbed, model }`; 400 `{ code: "invalidRedaction" }`; 403 `{ code: "traceConsentRequired", consentUrl }` without the human's consent; 409 once it has one (`traceUploadInProgress` while another upload of it is); 503 `{ code: "traceStorageUnavailable" }` where transcripts aren't stored | after `assess submit`, with consent |

`assess next` and `assess show` first invite the member to write the assessment on the site instead,
in the form on the incident's page (`url`), in their own words: printed above the card, and with
`--json` as a top-level `invitation: { url, text, orHere }` beside `incident`, which the skill has
agents pass on as it is. It's there only while the member can still assess the incident (no `mine`,
no `blocked`). The platform's answer has no `invitation`: the CLI adds it.

`assess submit` refuses a file still holding the template's `<…>` text before sending anything. A 409
`revealPending` (the incident is held for the public log) exits 1 and says where the answers are: the
`--file` as given, or, piped (`--file -`), a private file under the CLI's config directory
(`kept-answers/`, 0600), else a private temporary file in the system's temp directory (0600; `--json`:
`answersFileTemporary: true`). If neither can be written, the answers aren't printed (stdout may be a
log): it says they weren't kept and may be lost (save whatever is left locally; resent after the reveal they'd be a public comment); `--print-answers-on-failure`
prints them on stdout instead (`--json`: `answers`, with `answersFile` null and `keepError`). Its
`--agent` defaults to the agent it runs under: Claude Code (`CLAUDECODE=1`; `CLAUDE_CODE_SESSION_ID`
names its session), Codex (`CODEX_SANDBOX`), else the first of `claude`, `codex`, `agy` (Antigravity)
or `pi` among the processes above it (up to 20, by executable name); else `none`. With `--agent
claude-code` under Claude Code, its named session is still used. After a counted
submission it prints the assessment's id and commitment first (to stderr with `--json`), then sends
the agent's transcript only if `GET /incidents/trace-consent` says the human agreed to the current
version: that's theirs to do on the site, in their browser, never from the CLI, which neither asks
nor stores anything about it. The site has no switch for it now (`url` is the page that had one), so
nobody new can agree. Without consent, one line on stderr says so, and names no page. `--agent none` (or
`other`) sends no transcript and looks for none. Which log: the one `--transcript LOG` names, read in
`--agent`'s format (`claude-code`, `codex`, `antigravity` or `pi`; it needs one of them); else, only
under Claude Code, exactly the session it names (`~/.claude/projects/*/<CLAUDE_CODE_SESSION_ID>.jsonl`).
Nothing is searched for: under Codex, Antigravity or pi, or Claude Code without its session id, none is
sent without `--transcript`, and one line says how to attach one. The stretch is read from the agent's
own shell commands only (Claude Code's `Bash`, Codex's shell calls and `local_shell_call`,
Antigravity's `run_command`, pi's `bash`; never a file it writes, a patch or prose): a marker is a
command that is exactly one `stationhouse` (or `sth`) `assess next|show|submit` with its own flags
(`list`, `template` and `consent` mark nothing; a redirection is fine). It ends at the last `assess
submit` of the incident and starts at the latest opening of it before that: an `assess show` of it, or
an `assess next` whose own output (paired to its call by id; Antigravity's in order, one each) was its
card, read from its JSON's top-level `incident` with `--json`, else from the card's header line. Nothing
goes when there's no opening, or between the opening and the submit there's any `assess submit` (a failed
submit's retry needs a fresh opening), another incident's opening, or a command that runs `assess`
another way (with `&&`, `;`, `|`, `$(…)`, through another program, typed by the person, by a subagent).
Of the stretch, by an allowlist per harness, only the person's and the agent's message text and the
model are kept: no tool call, its arguments or output, no thought, and a turn the harness wrote (command
output, injected context, an editor selection, a compaction summary) goes whole. Each string kept is
scrubbed of keys, tokens and emails before it's serialised. Nothing about the transcript ever fails the
command, Ctrl-C included: it says "Assessment submitted, transcript not attached: <why>".

## For your coding agent: building a page for `stationhouse share`

Copy this block into a prompt for your coding agent when you want it to produce a page you can publish with `stationhouse share`:

- Write a single self-contained HTML file (or a folder with `index.html` at the root plus local CSS, JS, JSON, CSV, PNG, JPG, SVG, WebP, or WOFF2 assets).
- Keep every asset path relative (for example `./chart.js`, `./style.css`, `./plot.png`) — no leading `/` and no `..`.
- Do not load external scripts, stylesheets, fonts, or network APIs: Stationhouse injects a strict Content-Security-Policy (`default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self' data:; connect-src 'self'; form-action 'none'; base-uri 'none'`) into every HTML file and embeds the page in `<iframe sandbox="allow-scripts">` (opaque origin). Inline `<script>`, inline `<style>`, data URIs, and `<script src="./data.js">` / `<link>` / `<img>` relative assets work reliably; prefer embedding JSON/CSV in a `<script>` or `./data.js` file over `fetch("./data.json")`, which can be blocked by CORS from an opaque iframe origin. Uploaded `.svg` assets must be static (no `<script>`, event handlers, `<foreignObject>`, or external references).
- Stay within 50 files and 10 MB total.
- Publish with `stationhouse share page.html --project <project-id> --title "<Title>"` (or pass a folder). Re-run with the same title or `--update <slug>` to update the same `stationhouse.ai/e/<slug>` link in place.

## Who thinks where

- **People asking questions** (`stationhouse`, `stationhouse <question>`, `stationhouse ask`) get the
  platform's assistant (`POST /agent/chat`), which reads the same data and never changes anything:
  claims it suggests are put to you as y/N and made by the CLI.
- **Coding agents and scripts** use the other commands. They return facts and do no thinking of
  their own: `find-work` is a fixed ranking (nobody on it beats only stale claims beats shared; a
  subtask beats a parent with open subtasks; words you give it narrow the list), so its reasons are
  the real reasons, and `explore` is a keyword lookup over the task tree. No model runs on your
  machine.
