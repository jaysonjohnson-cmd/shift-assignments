# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

**QC Shift Assignments** is a full-stack tool for generating and managing QC shift assignments. It combines:
- **Backend:** Flask (Python) with role-based access control (admin/reviewer/viewer)
- **Frontend:** Next.js 16 (React 19) with client-side rendering; static export deployed alongside Flask
- **Data:** Storage API for persistence (shift snapshots, completions, reviewers, admins)
- **Auth:** Centralized `auth-service.storesight.org` with JWT cookie (`storesight_session`)

**Live:** https://qc-shift-assignments.storesight.org  
**Cloud Run service:** `qc-shift-assignments` (storesight-internal-tools, us-central1)  
**GitHub:** https://github.com/jaysonjohnson-cmd/shift-assignments  
**Owner:** jayson.johnson@storesight.com

---

## Quick Start

### Prerequisites
- Python 3.10+ (`python3 --version`)
- Node 18+ (`npm --version`)
- `@storesight.com` Google account

### Initial Setup (one-time)
```bash
# Create and activate virtual environment
python3 -m venv venv
source venv/bin/activate

# Install Python dependencies
pip install -r requirements.txt

# Authenticate for local dev (opens browser for OAuth)
python3 get-dev-token.py
# Token saved to ~/.storesight/dev-token (expires in 8 hours)

# Install frontend dependencies
cd shift-assignments
npm install
cd ..
```

### Running Locally
```bash
# Terminal 1: Start Flask backend (required)
TOOL_SLUG=qc-shift-assignments LOCAL_DEV=1 FLASK_DEBUG=1 python3 main.py
# Runs on http://localhost:8080

# Terminal 2: Start Next.js dev server (optional, for HMR)
cd shift-assignments
NEXT_PUBLIC_API_ORIGIN=http://localhost:8080 npm run dev
# Runs on http://localhost:3000
```

Or use the convenience script:
```bash
bash run-local.sh  # Handles venv, dependencies, Flask startup
```

**Important:** `TOOL_SLUG=qc-shift-assignments` is required when accessing the Storage API. Without it, API calls get 403 "Missing X-Tool-Slug header".

---

## Architecture

### Backend (`main.py`, 1238 lines)

**Core responsibilities:**
- JWT authentication (`@app.before_request` validates `storesight_session` cookie)
- Role determination (admin, reviewer, viewer) via `roles.py`
- API routing for assignments, jobs, shifts, completions, and management
- Integration with Bloom for live job data
- Storage API access for persistence

**Key routes:**
- `GET /api/me` — Current user (email, name, role)
- `GET /api/bloom/jobs` — Fetch jobs from Bloom (with optional status filter)
- `POST /api/shifts/publish` — Publish shift assignments
- `GET /api/shifts/overview` — Aggregated progress by reviewer
- `GET /api/shifts/jobs` — Detailed job list by reviewer
- `GET/POST /api/reviewers` — Manage reviewer roster
- `GET/POST /api/admins` — Manage admin roster
- `POST /api/shifts/clear` — Wipe active or completed assignments
- `POST /api/shifts/my/complete` — Mark job as done
- `GET /api/shifts/my` — Reviewer's personal task list

**Data flow:**
1. User authenticates → JWT middleware extracts `g.user` (email, name)
2. `roles.get_role(email)` checks Storage API for admin/reviewer records
3. API routes read from Bloom (via `internal_api`), process, and return
4. Storage API (`/api/storage/qc-shift-assignments`) holds shift snapshots, completions, reviewer/admin rosters

### Frontend (`shift-assignments/`, Next.js 16)

**Structure:**
- `app/` — Page components (layout.tsx, page.tsx, assignments, settings, my-tasks, team-assignments)
- `components/` — Reusable UI (AssignMenu, ShiftComposer, AssignmentsOverview, etc.)
- `lib/` — Utilities (API client, state store, types, hooks)
- `public/` — Static assets (logos, favicons)

**Key pages:**
- `/` — Home menu (Bloom task list refresh, assignment workflows, settings)
- `/assignments` — Create and publish shift assignments (admin only)
- `/team-assignments` — View current shift progress by reviewer
- `/my-tasks` — Reviewer's assigned jobs and completion tracking
- `/settings` — Manage reviewers and admins (admin only)

**State management:**
- `lib/useUser.tsx` — User context (email, role, loading state)
- `lib/useTheme.tsx` — Dark/light theme toggling
- `lib/store.ts` — Zustand store for shift data (rows, reviewers, draft slots)

**API integration:**
- `lib/api.ts` — Fetch wrapper (no auth needed; cookies sent automatically)
- All requests to `/api/*` are relative (proxied by Next.js dev server to Flask on port 8080, or same origin in production)

**UI Library:**
- Tailwind CSS for styling
- Custom Storesight design tokens (colors, spacing, typography)
- No component library — pure HTML + Tailwind

---

## Development Workflow

### Making Changes to the Backend

1. Edit `main.py` or `roles.py`
2. Flask auto-reloads (FLASK_DEBUG=1)
3. Test the endpoint: `curl -H "Authorization: Bearer $(cat ~/.storesight/dev-token)" http://localhost:8080/api/me`
4. Verify in the browser at http://localhost:8080 (or http://localhost:3000 if Next.js is running)

### Making Changes to the Frontend

1. Edit files in `shift-assignments/app/` or `shift-assignments/lib/`
2. If running `npm run dev`, hot reload happens automatically
3. If not running Next.js, refresh `http://localhost:8080` in the browser (Flask serves static exports)

### Important Patterns

**API calls from the frontend:**
```typescript
import { getMe } from "@/lib/api";

const me = await getMe();  // Calls GET /api/me (auto-authenticated via cookies)
```

**Backend API calls:**
```python
from internal_api import get, post

# Fetch data from Internal API
jobs = get("/api/bloom/jobs", params={"force": True, "status": "N"})

# Check the spec first
spec = get("/api/internal-schema-ref")  # See available endpoints and parameters
```

**Role-based access:**
```python
from roles import is_admin

@app.route("/api/assignments/publish", methods=["POST"])
def publish_shift():
    email = g.user["email"]
    if not is_admin(email):
        return {"error": "Admin only"}, 403
    # ... publish logic
```

**Storage API (for persistent data):**
```python
from internal_api import post, get, put

# Create shift snapshot
result = post("/api/storage/qc-shift-assignments", json={
    "data": {
        "kind": "shift_snapshot",
        "published_at": iso_now,
        "assignments": assignments_dict
    }
})
snapshot_id = result["data"]["id"]
```

---

## Testing

```bash
# Run all tests
JWT_SIGNING_SECRET=test-secret pytest tests/

# Run single test file
JWT_SIGNING_SECRET=test-secret pytest tests/test_local_dev_auth.py

# Run with verbose output
JWT_SIGNING_SECRET=test-secret pytest -v tests/
```

`JWT_SIGNING_SECRET` is required (use any value for tests).

---

## Deployment

**Trigger:** the internal tools platform's **Publish** action for this tool.
Pushing to `main` on GitHub does **not** deploy on its own — that was tried
repeatedly on 2026-09-18 and no build ever started. Commit and push as normal,
then Publish.

**`cloudbuild.yaml` must stay at the repo root.** The build reads it and fails
without it: `Build failed: File cloudbuild.yaml not found`.

It looks like dead config from in here, which is the trap. The running service
gets `TOOL_SLUG`, `JWT_SIGNING_SECRET` and the rest whether or not this file
sets them, and `/version` reports a SHA matching no commit in this repo — so
every sign points at the platform owning the build. It was deleted on that
reasoning on 2026-09-18 and again on 2026-09-21, and broke the deploy both
times.

Two different failures are easy to confuse: the error above means the file is
missing, while `Committed, but no build started` means no build fired at all
and is a separate problem.

**Service:** Cloud Run, storesight-internal-tools project

`/version` reports the running build's `GIT_SHA`, but the deployed value has not
matched any commit in this repo, so use it to tell whether the build *changed*,
not which commit is live.

**Environment variables (set by Cloud Run):**
- `JWT_SIGNING_SECRET` — from Secret Manager
- `TOOL_SLUG=qc-shift-assignments` — sent in X-Tool-Slug header for rate limiting
- `INTERNAL_API_BASE=https://internal-tool-api.storesight.org`
- `SCHEDULER_SERVICE_ACCOUNTS` / `SCHEDULER_OIDC_AUDIENCE` — allow Cloud Scheduler
  to call the auto-publish path with an OIDC token. Both must be set or that path
  stays cookie-only (see Automatic shift assignment below).
- `BLOOM_WARMER=0` — opt out of the background Bloom cache warmer (tests set this)
- `FA_API_KEY` — Field Agent client API key for the Prioritized Jobs feed
  (a platform secret on this tool; see "The Prioritized Jobs feed" below).
  Unset = the feed reads fail with an auth error.
- `SLACK_ADMIN_USER_ID` — Slack *user* id (`U...`) DM'd when a reviewer closes
  out their shift. Unset = close-out still works, it just doesn't notify.

---

## Automatic shift assignment

Shifts can publish themselves on a timer instead of being composed by hand.

**The switches.** Both admin-only, in Settings, stored as `tool_config` docs so
they survive restarts. While one is off its endpoint returns `{"skipped": true}`
and writes nothing, so the Cloud Scheduler jobs can safely exist before you turn
them on.

- "Automatic shift assignment" → `POST /api/shifts/auto-publish`
- "Clear shifts at end of day" → ends any shift published before 5:30 PM
  Central, every day. Note this is a *hard* clear at 5:30 PM; the day-boundary
  expiry below is a separate, always-on safety net.

**Cloud Scheduler isn't enabled in storesight-internal-tools** (found
2026-12-02: `gcloud scheduler jobs list` says SERVICE_DISABLED), so none of the
jobs `setup-scheduler.sh` describes exist, and the 5:30 clear never ran. The
app now does the clear itself (`_end_of_day_clear_check`, kicked off by the
`_maybe_end_day_shift` before_request hook at most once a minute per
instance, on a background thread): the first signed-in request after 5:30 PM
ends a shift published before 5:30. One published after 5:30 is left until the
next day's cutoff; an unparseable timestamp is never cleared. If nobody opens
the app that evening, the next morning's first request ends it. It's off under
`LOCAL_DEV`, since a local server writes to production Storage. Like the
scheduler's clear, it doesn't DM. `POST /api/shifts/auto-clear` still exists
for when the scheduler is set up; timed auto-publish has no in-app fallback.

**The schedule.** `bash setup-scheduler.sh` creates one Cloud Scheduler job per
shift time, and is idempotent — re-run it after changing a time. Shift times live
in the `JOBS` array and must match the `shift_time` values the UI sends verbatim
(see `AssignMenu.tsx`), en-dash included, since they're compared against Team
Scheduler's labels. Times are US Central (`America/Chicago`) — the QC team is in
Arkansas. `DRY_RUN=1` prints the commands without applying them.

Two shifts starting at the same clock time are staggered a couple of minutes
apart on purpose: each run merge-publishes into the shared shift, so
simultaneous runs would race over that shared state.

**What a run does.** It publishes through `_publish_assignments`, the same
merge as a manual publish — never a new snapshot over a running shift (it used
to, which hid every reviewer outside the batch). Before dealing it skips
projects held by a reviewer who isn't in the batch, deals a job someone is in
review on in FieldAgent only to them, keeps each
project with one reviewer, and caps everyone at 20 live jobs including what
they already hold. Callers: the scheduler's OIDC identity or an admin/lead —
it was open to any signed-in user.

**It never falls back to the whole roster.** `_get_todays_scheduled_reviewers`
raises when Team Scheduler can't be read (the run answers 503) and returns `[]`
when nobody is scheduled (a skip). It used to return None for both and the run
then dealt to every reviewer. Known gap: the lookup forwards the caller's
`storesight_session` cookie, and a Cloud Scheduler call has none — so until
Team Scheduler accepts the scheduler's identity, scheduled runs will refuse
rather than publish. Run it from the Assign menu (with a cookie) meanwhile.

**The auth exception.** Production auth is normally the `storesight_session`
cookie and nothing else. Exactly two paths additionally accept a Google OIDC
token from an allowlisted service account, enforced by `_OIDC_ALLOWED_PATHS` in
`main.py`:

- `/api/shifts/auto-publish` — the shift timer
- `/api/shifts/auto-clear` — the end-of-day clear

Both are purpose-built for Cloud Scheduler: they take no destructive
parameters and each is gated behind its own Settings switch. That shape is the
whole point. `/api/shifts/auto-clear` exists *instead of* pointing the scheduler
at `/api/shifts/clear`, which takes a `mode` — a scheduled caller must never be
able to reach `mode="reset"` (deletes every shift across all time) or scope a
clear to a single reviewer.

Don't add a third path unless it has those same properties, and never widen this
to a prefix match. `tests/test_scheduler_oidc_auth.py` pins the set's exact
contents — an earlier change added `/api/shifts/clear` here and the whole suite
still passed, because nothing asserted what was in it. A valid scheduler token
must never unlock the rest of the API.

**The Prioritized Jobs feed is a direct Field Agent call.** Since 2026-11-18
it's `POST https://my.fieldagent.net/admin/fieldagent/prioritizedJobs/api/`
with `{"api_key": FA_API_KEY}` in the body (`bloom._post_prioritized_jobs`),
not internal-tool-api's `/api/prioritized-jobs` proxy, which Field Agent
retired. It's the one sanctioned exception to "no external APIs directly".
Same response shape (`data` / `count` / `generated_at`). A 401 means the key is
missing/invalid; a 403 means the key lacks `client_api.view_prioritized_jobs`
(granted by Jeremy on the FA side). Both raise `bloom.FieldAgentAuthError` and
are never retried; the warmer backs off 10 minutes. Tests route the POST back
through the old `internal_api.get` fakes (see `tests/conftest.py`).

**The Bloom feed is slow.** The Prioritized Jobs feed is a single unpaginated
request, but the upstream ranks ~500 jobs and takes 10-12 seconds. A background
warmer keeps the 60s cache hot so no user-facing request pays that, concurrent
misses are single-flighted into one call, and auto-refill reads the warm cache
via `max_age` rather than forcing a fetch. If you add a caller, prefer
`fetch_prioritized_jobs()` or a `max_age=` bound; reserve `use_cache=False` for
an explicit user-driven Refresh.

The cache is stamped when a fetch *finishes*: stamped at the start, it was
already 10-12s old on arrival and the TTL lapsed before the warmer's next
refresh, stalling page loads for a few seconds every minute. Refresh uses
`expire_side_caches()` + `use_cache=False`, never `clear_cache()` (which
empties the rows everyone else is reading).

**How big a top-up is.** A refill fills to the reviewer's own allotment —
`batch_size`, the job count they were given at publish. Heaviest first (when
"Balance by responses" is on), then progressively smaller until the count is
met.

It used to fill to a *response* budget instead, sized from the original batch's
total. That reads well in theory and failed in practice: two heavy jobs spent
the whole budget, so reviewers were topped up with 2 jobs while the feed still
held hundreds, and a 2-job queue reads as empty. `batch_responses` is still
stamped on the docs but no longer bounds anything.

**A top-up takes whole projects.** Taking one job brings every other job in
its project that the top-up could hand out, the same as the composer — a
By-PID card opens the whole project. A project that doesn't fit the room left
is skipped whole and waits for a top-up with room; one bigger than the
reviewer's entire batch goes out a batch's worth at a time, biggest jobs
first, or nobody could ever take it. The large-job cap is checked per
project: a project is skipped when the cap is already reached, never broken
up to stay under it. Auto-publish's deal already keeps a project together,
but its 20-job cap can trim the tail of one.

**Keeping the heavy end spread.** A top-up takes at most the heavy jobs on
offer divided by the reviewers on shift, capped at `_REFILL_MAX_LARGE_JOBS`
("large" being 3x the pool median, floored). Ten heavy jobs across five
reviewers is two each; six across three is two each; a lone reviewer gets the
ceiling. At least one always gets through, or a single large job would sit
unassigned forever.

The division is the part that matters. Refills run independently, one reviewer
at a time, so a flat per-reviewer cap hands the early finishers everything heavy
— measured at 3/3/3/1/0 across five reviewers with ten heavy jobs, a 3.4x
workload spread. Dividing by the team brings that to 2/1/1/1/1.

It isn't perfectly even: each refill divides the pool *remaining* at that
moment, so the first finisher sees the fullest pool and takes slightly more, and
some heavy jobs wait for the next round rather than going out immediately. That
is the cost of refills being independent rather than planned as a batch.

The job count always fills regardless — this only decides how much of the batch
is heavy work.

**Options are team-wide, one reviewer excepted.** The Options-panel filters
(Special Job Types, Retail Pipeline only, P&G Store Walk, balancing, …) live
on the shift snapshot's `prioritization_flags`, which any publish that includes
a teammate overwrites, and every top-up reads them. So turning Retail Pipeline
on while adding one reviewer rescopes the whole team's top-ups too.
`_OWN_OPTIONS_REVIEWERS` (just Jayson) are the exception: refill reads their
own `reviewer_shift` docs' stamp instead, and publishing only them leaves the
team's options untouched.

They were per reviewer for a while (2026-10). That left everyone published
earlier topping up with any work after Retail Pipeline was turned on for a
later-added reviewer, which isn't how the team is run.

**In top-ups the filters steer, they don't wall off.** Retail Pipeline only,
Special Job Types and P&G Store Walk only pick the work a top-up hands out
*first*. Whatever matching work can't fill of the batch is filled from the
rest of the feed (`off_scope` in `_auto_refill_reviewer`, picked with its own
heavy-job cap). They used to be hard filters, so a reviewer who cleared the
scoped work sat at an empty queue until an admin republished with the option
off. The publish itself (composer and auto-publish) still scopes strictly.

**Special Job Types matches two names.** A job qualifies when its internal
name *or* its public name (the one agents see) contains a fragment from
`_SPECIAL_JOB_TYPE_FRAGMENTS` (mirrored in `lib/types.ts`). The feed doesn't
carry public names, so `bloom.public_names()` builds them by searching
`/api/jobs` for each `PUBLIC_NAME_SEARCH_TERMS` entry, on a background thread
with a 15-minute cache — ~75s a refresh, so a cold start matches internal
names only until it lands. Adding a fragment means adding a search term that
covers it; a test enforces that.

**Excluded jobs, with per-reviewer exceptions.** Every exclusion (video,
Screener, Talking Rain, …) belongs to a named rule in `EXCLUSION_RULES`, and
`_is_excluded_job(row, allowed)` is the one check. A reviewer's Settings row
can except them from any rule (`exclusion_exceptions` on their reviewer doc,
read via `_reviewer_exceptions`). Publish, merge-publish, top-ups, the
finish-check and My Tasks all pass that reviewer's exceptions; the composer
feed keeps an excluded job only if *someone* is excepted, tagged
`excludedRules`, and `assignShift` gives it only to a reviewer excepted from
every rule it matches. A job in a project whose owner can't take it stays
unassigned rather than splitting the project. An excepted job also skips the
Options filters (Special Job Types, Retail Pipeline only, P&G Store Walk,
aged), in the composer and in top-ups: ticking the box means "give them this",
and on 2026-11-05 Special Job Types silently kept a Bayer CVS job from the one
reviewer allowed it. Auto-publish's `_distribute_evenly` deals an excluded job
straight to the least-loaded reviewer allowed it (and skips it if nobody on the
shift is); dealing it blind landed it on whoever was next, and publish then
dropped it. Rule keys are stored on reviewer
docs, so renaming one silently drops those exceptions. `update_record`
carries the field over, since a PUT replaces the whole doc.

**Finished work goes back to the team.** Once a job's holder checks it off,
new responses that land on it go to whoever runs out next, the same as any
other job. What a top-up still won't take: a job sitting unfinished in a
teammate's queue (`assigned_keys`), and a project a teammate still has
unfinished work in (`teammate_live_projects`) — a By-PID card opens the
whole project, so sharing it shows each the other's responses. Auto-publish
skips projects with unfinished work held outside its batch, for the same
reason. A job someone is in review on in FieldAgent is skipped either way
(see "FieldAgent review assignments are separate").

This was the other way from 2026-10-02 to 2026-11-10: finished work stayed
with whoever had it first (after JID 1974127 went from Austin to Elijah two
minutes after he finished it), and from 2026-11-09 for the whole day via the
`checkoff_log`. In practice it kept handing reviewers the same jobs a response
or two at a time while untouched work waited, so it was removed. Holding
repeats back (a 10-new-response wait, fresh work first) was tried and
rejected too. The case the rule existed for — two people on the same
responses — is now covered by the in-review check. Don't reintroduce
ownership of finished work without asking.

**Rollback:** Use Cloud Run revision traffic splitting in GCP console.

---

## Shifts expire at the day boundary

A shift published on an earlier *local* day is finished, and the read paths hide
it — so yesterday's assignments never appear in today's My Tasks and nobody has
to remember to clear them.

Day boundaries are US Central, not UTC (`_SHIFT_TZ`), because the QC team is in
Arkansas: a shift published at 4 PM CDT is stored as 21:00Z and must still count
as that day rather than rolling over at 7 PM local. Every shift runs inside one
working day (8:00 AM earliest, 6:00 PM latest), so a previous-day snapshot is
never mid-flight.

`_latest_snapshot()` skips stale snapshots. Callers that need to act on a
finished shift pass `include_stale=True` — `/api/shifts/clear` does, so an admin
can still tidy up after the fact. A snapshot whose timestamp won't parse counts
as current: hiding a live shift is worse than showing a stale one.

**Publishing reads strictly.** `roles.list_docs_by_kind` never raises: when a
Storage scan fails it falls back to the cache, or `[]` when cold (right after
a deploy or a cache wipe), and records it for `roles.read_failed()`. Both
publish paths read through `_latest_snapshot(strict=True)` / `_read_docs(...,
strict=True)` and answer 503 "nothing was published" on a failed read. They
used to take the empty fallback as "no shift running" and start a new
snapshot over the live one, hiding everyone else's work and deleting the
published reviewers' completions.

Hiding alone would let docs accumulate against the 10k-per-namespace Storage
cap, so both publish paths call `_purge_stale_shift_docs()` first to delete the
previous day's snapshot, `reviewer_shift`, `completion` and `shift_closeout`
docs. It's best-effort — a failed delete is logged and skipped rather than
failing the publish.

It also sweeps **orphans**: shift docs whose snapshot no longer exists (a
clear deleted the snapshot but missed some of its docs). Those used to stay
forever, since the purge only reached docs through a snapshot that still
existed; on 2026-12-03 three `reviewer_shift` docs and 257 `split_open` docs
had piled up that way. An orphan is only swept when its top-level
`created_at` is on an earlier local day, so a read that misses today's live
snapshot can never make today's work look orphaned; no `created_at`, no sweep.

The deletes run on a background thread, paced at ~30/min. That's one Storage
call per doc, and done inline it held the first publish of each day for minutes
behind the 60 req/min limit. The stale docs are dropped from the warm cache up
front instead of invalidating it, so the publish doesn't pay a cold rescan
either. The snapshot is deleted last, so an interrupted run leaves it behind for
the next publish to finish. Tests run the purge inline (see `tests/conftest.py`).

**Don't hardcode `published_at` in a shift fixture.** A fixed date silently turns
an "active shift" fixture into a finished one the day after it's written; three
tests broke this way. Use a helper that returns today (see `_today_published_at`
in `tests/test_bloom_routes.py`).

---

## Ending the whole shift

End shift (clear all), the Clear menu's "all" and the end-of-day auto-clear go
through `_end_shift`. It reads the shift's `reviewer_shift` docs straight from
Storage (not the warm cache), deletes them, and deletes the snapshot **only**
once every one is confirmed gone. Otherwise it answers 503 and keeps the
shift, so a retry finishes the job.

On 2026-11-19 two clears read a cache missing the newest assignments (or had
their deletes fail quietly), deleted the snapshot anyway and orphaned those
assignments. The next publish saw no shift running and started a new one, so
Zach and Saylor vanished when Jayson published only himself. Nothing recorded
who clicked, so every whole-shift end (and reset, and any failed attempt) now
DMs `_ADMIN_SLACK_USER_ID` with who did it. The scheduler's 5:30 clear doesn't
DM. Per-reviewer clears don't either, since they never end the shift.

The same day's fix made `_latest_snapshot(strict=True)` (both publish paths)
force a Storage read: a stale "no shift running" starts a new shift over the
live one. The End shift button was also taken out of the shift composer, where
it sat between Cancel and Publish; it's still on Team Assignments and the
overview.

## Closing out a shift

A reviewer ends their own shift from My Tasks ("Done for the shift" →
`POST /api/shifts/my/close`). It takes no parameters and only ever touches the
caller's own data.

**Deleting their `reviewer_shift` docs is the whole mechanism.** It's not just
cleanup — `_auto_refill_reviewer` builds its exclusion set from the rows held in
*every* `reviewer_shift` doc (`assigned_keys = touched_keys - completed_keys`),
so a job no doc is holding becomes assignable to the rest of the team again.
That same deletion also stops both refill triggers for the person leaving: the
completion finish-check has no job left to fire on, and the self-heal path in
`/api/shifts/my` guards on the reviewer having rows.

**Completion docs are deliberately kept.** The Progress Tracker and the weekly
leaderboard both read them; deleting them would erase credit for work that was
actually done. Only the unfinished rows go back.

A `shift_closeout` marker doc records the state, surfaces as `closed_out` on
`/api/shifts/my`, and makes the endpoint idempotent. The marker is keyed to the
snapshot, so the next published shift reopens the reviewer automatically — and
a clear (`mode="all"`) drops it so an admin can reopen someone mid-shift.

There is intentionally **no confirmation prompt** and no block on unfinished
work: ending the shift is always allowed, and whatever isn't checked off is
released rather than lost.

**FieldAgent review assignments are separate.** Releasing a job here doesn't
touch FieldAgent, and the Internal API can't close assignments
(`/api/responsegroups` is read-only), so a reviewer who leaves stays "in
review" there until they hit FieldAgent's own Close My Assignments — linked
from My Tasks (`CLOSE_MY_ASSIGNMENTS_URL` in `lib/reviewLink.ts`) and from the
closed-out panel. On 2026-11-09 Laurel was still in review on 1975675 after it
went to Liam. Opening that page automatically on close-out (a new tab, then a
self-closing window) was tried and dropped as too intrusive; a hidden iframe
or fetch can't work, since browsers don't send FieldAgent's session cookie on
cross-site background requests.

Instead the tool reads who's in review: the feed's `activeReviewerNames`
(usernames like `laurelm`, or emails) lands on `extras.activeReviewerNames`,
and `_fa_name_is` matches a name to a reviewer (exact email, `first.last`, or
first name + last initial; anything unmatched counts as someone else). A
top-up skips a job anyone else is in review on (`in_review_elsewhere`), and My
Tasks marks such a job with `inReviewBy` (split sharers excluded) so the card
can say who.

Each close-out sends **one DM per reviewer** to `SLACK_ADMIN_USER_ID` — a
deliberate choice over batching them into an end-of-day digest, so the admin
sees people finish in real time. Nothing is posted to a shared channel, and the
reviewer closing out isn't messaged. Note the Slack proxy (`/api/slack/post`)
is channel-only by spec; passing a *user* id works because Slack routes it to
the bot's IM with that person, which is the only DM a bot can send.

## Split JIDs

An admin can share one large job between two or more reviewers ("Split a JID"
in the shift composer). It's the one sanctioned exception to one-job-one-reviewer:
Collection Review keeps sharers off each other's responses, so the tool only has
to let the job sit on several shifts.

- Auto-publish splits by size (`_pick_auto_splits`): 50+ reviewable responses
  goes to two reviewers (`_AUTO_SPLIT_PAIR_AT`), over 100 to everyone in the
  run's batch who can take it (`_AUTO_SPLIT_ALL_OVER`). Every qualifying job is
  split, heaviest first; pairs go to the least-loaded (splits taken this run
  count), so they rotate. Each split row counts toward the 20-job cap, and a
  reviewer at the cap takes no more splits so the cap never trims a sharer
  out. Reviewers on the shift but not in this run's batch aren't added. It
  never splits a job already on the shift, one in a project anyone
  holds or with other jobs in the feed (By-PID cards open the whole project),
  or one someone is in review on in FieldAgent.
  Top-ups never split.
- Every copy of the row carries `splitWith` (all sharers' emails). Publish's
  cross-reviewer dedupe lets a job repeat only when every copy agrees on that
  list and names its own reviewer; anything else is deduped as before. A
  merge-publish never splits a job without everyone already holding it.
- Collection Review divides the work by *loads*: each Search / Load more
  checks out one Load size (25/50/100/200) to whoever clicked, and with
  "Include in-review" unticked nobody sees a teammate's loads. So My Tasks
  gives each sharer a fixed share (`splitShare`, cut from the count at
  hand-out).
- That alone didn't hold: on 2026-10-14 one sharer's mass-approve export pulled
  the whole job, teammate's in-review share included. FieldAgent then added a
  `work_max` param to Collection Review links, so a sharer's Open in Review
  link carries `&work_max=<splitShare>` while a teammate is still on the job
  (`lib/reviewLink.ts`, the one place reviewer-facing CR links are built).
  Confirmed working live 2026-10-19; the card's old load-size steps were
  dropped once it was.
- Collection Review's in-review hold only protects whoever loads *second*: two
  sharers loading at the same moment both get the same responses (2026-10-20,
  job 1974866). Until FieldAgent makes that claim atomic, Open in Review on a
  live split asks `POST /api/shifts/my/split-open` first, which records the
  open as a `split_open` doc and makes a teammate who clicks within 30s wait
  (`_SPLIT_OPEN_STAGGER_SECONDS`). Same-instant clicks both write, re-read, and
  the later one — by time, then email — withdraws and waits. The tab opens on
  the click and is pointed at CR when the wait ends, since browsers block tabs
  opened from a timer. The card's Job link is plain text on a live split so
  nothing skips the stagger. It fails open; purged with the day's shift docs.
- Checking off while teammates are still on the job goes straight through
  when what's left fits inside their shares (`_teammates_share_left`) — none
  of it can be this reviewer's. Only when more is left does it ask "finished
  your share?" (a 409 with `split: true`; confirming is the normal override).
  It once skipped the guard outright and a sharer checked off a job with
  nothing reviewed; then it asked every time and sharers sat stuck on their
  last job. Whoever is last gets the plain unreviewed-responses block.
- "What's left" on a split job only counts responses that were in when it was
  split (`splitAt` on the row, else the shift's publish time;
  `bloom.fetch_job_pending_count_before`). Big jobs keep taking submissions,
  and counting those meant the last sharer could never clear it — 160 pending,
  157 of them new, on 2026-10-19. New arrivals go back out through refill as
  a normal job.
- `work_max` caps how *many* responses an export takes, not *whose*. CR's
  mass-approve export (`mass_approve_candidates_*.xlsx`) lists teammates'
  in-review responses too, with a Reviewer column; on 2026-11-03 (job
  1975442) one sharer approved the other's whole load, leaving her export 2
  rows. The app can't stop it, so a live split card tells sharers to filter
  that column to their own name before mass-approving.
- Auto-rejects (the AR badge, cleared on Response Search) go to **one**
  sharer: the first, alphabetically, still on the job. The others read 0
  plus `rejectsClearedBy`. Response Search has no `work_max`, so every
  sharer used to see the whole count and work the same rejects. When the
  clearer checks off, the next sharer picks them up.
- Leaderboard credit on a split job is each sharer's own reviews: Bloom's
  `reviewed_by_id`, less what their earlier check-offs on the job already took
  (`credited_responses` on the completion doc). No API maps an email to that
  id. `_learn_fa_reviewer_id` learns it from solo check-offs (5+ reviews, 90%+
  by one id) into `fa_reviewer_id` docs; the latest clear evidence wins, so a
  wrong guess corrects itself. Credit used to be divided evenly, which on
  2026-11-13 gave the first sharer half their work (46 of 92) and the last one
  the rest. It also held a share for a sharer who never checked off. A sharer
  whose id isn't learned yet still gets the even division, but only over the
  reviews the learned sharers didn't do.
- After every sharer finishes, new responses on the job can come back to any of
  them through refill, as a normal unsplit row. That row is written to a later
  part, and `_dedup_rows` keeps the *newest* copy of a job (callers pass rows
  oldest part first, via `_by_part`): keeping the first left the old
  `splitWith`/`splitAt` in charge, so the check-off guard only counted
  responses from before the old split and credit was paid twice.

## Check-off log and Storage scan cost

The Check-offs tab reads a 14-day log kept as **one `checkoff_day` doc per
reviewer per local day** (entries list; a second doc starts near 40 KB). It
used to be one `checkoff_log` doc per checkmark: 6,000+ docs, 85% of the
namespace. Every `force=True` read scans the *whole* namespace, a check-off
does several, and at 8 pages a scan they ate the 60 req/min budget. With one
gunicorn worker and 8 threads, everything queued behind them: on 2026-11-18
`/health` took 43s, My Tasks crawled and checked-off cards hung.

So keep per-event docs out of Storage — anything written per click, per job
or per response should be folded into a per-day or per-reviewer doc. The
namespace size is the cost of every forced read. Legacy `checkoff_log` docs
are still read and aged out; `scripts/migrate_checkoff_log.py` converts them
(run only after the new code is live).

## Leaderboard counts

**Jobs** come from check-offs (`review_tally` docs, written by
`_record_review_event`). **Responses** come from Bloom for any reviewer whose
FieldAgent id is learned (`fa_reviewer_id` docs, see Split JIDs). That's
everything Bloom says they reviewed that day, across every job, by `reviewed_by_id`.
Check-off credit missed reviews on jobs nobody checked off: work released at
close-out, jobs open at the 5:30 clear, and unassigned jobs. A 2026-11-13
reconcile also found check-off credit counting other people's reviews on a
reviewer's jobs. Unlearned reviewers, and days outside the 14-day scan window,
keep the check-off count. `approved` / `approved_days` are the `A` reviews
alone, and `None` where a day came from check-offs.

`bloom.reviews_by_day` scans `/api/responsegroups` for all jobs with
`sort=-review_ts`. The `submission_date_from` bound (60 days back) is what makes
it fast: without it the sort puts millions of never-reviewed legacy rows first
and took 40s, and reviews of older submissions are missed. One
`review_day_counts` doc per Central day holds `{fa id: {A, X, P}}`. Opening the
leaderboard starts a background scan when today's doc is over 10 minutes old,
or a past day in view isn't `final`. A past day is rescanned once after it ends,
then left alone. A full day is ~40 calls. The page shows the stored counts, so
the first view after a gap can be a scan behind.

## Key Files and Their Roles

| File | Purpose |
|------|---------|
| `main.py` | Flask app, routes, auth middleware |
| `roles.py` | Role resolution (admin/reviewer/viewer) via Storage API |
| `bloom.py` | Bloom API client for job fetching |
| `internal_api.py` | Internal API client with automatic auth and retry logic |
| `shift-assignments/app/assignments/page.tsx` | Shift creation and publishing UI |
| `shift-assignments/app/team-assignments/page.tsx` | Shift progress overview |
| `shift-assignments/lib/store.ts` | Zustand store for assignment state |
| `shift-assignments/lib/api.ts` | Frontend HTTP client |
| `requirements.txt` | Python dependencies |
| `shift-assignments/package.json` | Frontend dependencies and scripts |
| `setup-scheduler.sh` | Creates/updates the auto-publish Cloud Scheduler jobs |

---

## Common Tasks

### Add a New Admin/Reviewer Endpoint
1. Edit `main.py` (add route)
2. Use `roles.list_admins()` / `roles.list_reviewers()` to read from Storage API
3. Use `roles.create_record()` or `roles.update_record()` to write
4. Test with dev token: `curl -H "Authorization: Bearer $(cat ~/.storesight/dev-token)" http://localhost:8080/api/admins`

### Modify Shift Assignment Logic
1. Edit `lib/assign.ts` (assignment algorithm)
2. Test in the browser via `/assignments` → compose a shift → click "Publish"
3. Check the API response in DevTools Network tab

### Change UI for a Role
1. Check `lib/useUser.tsx` for current user's role
2. Conditionally render in components: `{isAdmin && <AdminFeature />}`
3. Test by logging in as different roles (Settings page)

### Debug Storage API 403 Errors
- **Symptom:** "Missing X-Tool-Slug header" or 403 on Storage API calls
- **Cause:** `TOOL_SLUG` environment variable not set
- **Fix:** `TOOL_SLUG=qc-shift-assignments python3 main.py`

### Check Bloom Job Data
```bash
curl -H "Authorization: Bearer $(cat ~/.storesight/dev-token)" \
  "http://localhost:8080/api/bloom/jobs?force=1" | jq .
```

---

## Rate Limits and Quotas

**Internal API:**
- 60 requests/minute per tool (keyed on X-Tool-Slug header)
- 429 response triggers automatic retry with exponential backoff (1s, 2s, 4s)
- Don't fire many requests in parallel; fetch sequentially or use pagination

**Storage API:**
- 10,000 documents per tool namespace
- 50 KB per document
- No rate limit, but accessed through Internal API (so respects 60 req/min global limit)

---

## What NOT to Do

- ❌ Hardcode credentials, tokens, API keys, or secrets
- ❌ Modify `@app.before_request` auth middleware or remove `/health` / `/logout` routes
  — the one sanctioned exception is the Cloud Scheduler OIDC check for
  `/api/shifts/auto-publish`; don't extend it to other paths
- ❌ Call databases (Postgres, etc.) directly — use Internal API + Storage API only
- ❌ Build a custom login page — centralized auth handles it
- ❌ Use raw `requests` library for Internal API — use `internal_api` helper
- ❌ Store sensitive data (passwords, PII, tokens) in Storage API without CTO approval
- ❌ Deploy to GCP projects other than `storesight-internal-tools`
- ❌ Call Slack, Google AI, or external APIs directly — use Internal API proxies
  (sole exception: the Field Agent Prioritized Jobs feed, see above)

---

## Troubleshooting

| Problem | Solution |
|---------|----------|
| "Dev token not found" on startup | Run `python3 get-dev-token.py` in terminal |
| Dev token expired (8 hours) | Run `python3 get-dev-token.py` again |
| Storage API returns 403 | Check that `TOOL_SLUG=qc-shift-assignments` is set |
| Next.js dev server shows 404 on `/api/*` | Make sure Flask is running on port 8080 |
| Python import errors | Run `pip install -r requirements.txt` in activated venv |
| `python3: command not found` | Install Python: `brew install python` (Mac) or `sudo apt install python3` (Linux) |

