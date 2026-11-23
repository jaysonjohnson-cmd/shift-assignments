"""Unit tests for the Bloom feed + shift-snapshot + completion routes.

The Storage API and Internal Tool API are mocked so tests don't hit the live
internal-tool-api. Patterns mirror tests/test_roles.py.
"""

import datetime
import os

import jwt
import pytest
import requests

os.environ["LOCAL_DEV"] = "1"

import bloom  # noqa: E402
import internal_api  # noqa: E402
import main  # noqa: E402
import roles  # noqa: E402
from main import app  # noqa: E402


# ---------- bloom.fetch_prioritized_jobs — /api/prioritized-jobs feed ----------



def _today_published_at():
    """ISO timestamp for a shift published today, in the app's local shift zone.

    Fixtures used to hardcode a date. The read paths now hide shifts from an
    earlier local day, so a hardcoded date silently turned every "active shift"
    fixture into a finished one the day after it was written.
    """
    import datetime
    from zoneinfo import ZoneInfo
    noon = datetime.datetime.now(ZoneInfo("America/Chicago")).replace(
        hour=12, minute=0, second=0, microsecond=0)
    return noon.astimezone(datetime.timezone.utc).isoformat()

def _prioritized_jobs(records):
    """Fake internal_api.get backing /api/prioritized-jobs with the given jobs."""
    def _get(path, params=None):
        if path == "/api/prioritized-jobs":
            return {"data": records}
        return {"data": []}
    return _get


def test_fetch_prioritized_jobs_maps_api_rows(monkeypatch):
    bloom.clear_cache()
    jobs = [
        {"id": 10, "project_id": 110, "priority": 1, "name": "Chair", "new": 3},
        {"id": 20, "project_id": 120, "priority": 2, "name": "Desk", "new": 1},
    ]
    monkeypatch.setattr(internal_api, "get", _prioritized_jobs(jobs))

    rows = bloom.fetch_prioritized_jobs(use_cache=False)
    # Order is preserved from the already-prioritized API.
    assert [r["id"] for r in rows] == ["10", "20"]
    assert [r["priority"] for r in rows] == [1, 2]
    assert rows[0]["unreviewedCount"] == 3  # no massReview → falls back to "new"
    assert rows[0]["name"] == "Chair"  # name comes straight from the API
    assert rows[0]["projectId"] == "110"
    assert rows[0]["jobId"] == "10"


def _feed_with_responsegroups(jobs, aged_rows):
    """Fake internal_api.get serving both the job feed and /api/responsegroups."""
    def _get(path, params=None):
        if path == "/api/prioritized-jobs":
            return {"data": jobs}
        if path == "/api/responsegroups":
            params = params or {}
            # The aged query is date-bounded and pending-only; anything else
            # (e.g. the CF-denied lookup) gets nothing.
            if params.get("status") == "N" and params.get("submission_date_to"):
                page = int(params.get("page") or 1)
                return {"data": aged_rows if page == 1 else []}
            return {"data": []}
        return {"data": []}
    return _get


def _rg(job_id, date, tp_status=""):
    return {"job_id": job_id, "submission_date": date, "status": "N",
            "tp_review_status": tp_status}


def test_aged_submissions_group_by_job_with_oldest_first(monkeypatch):
    """One date-bounded query yields per-job aged counts and the oldest date."""
    bloom.clear_cache()
    monkeypatch.setattr(internal_api, "get", _feed_with_responsegroups([], [
        _rg(10, "Fri, 18 Sep 2026 20:00:00 GMT"),
        _rg(10, "Thu, 17 Sep 2026 08:00:00 GMT"),   # older — should win
        _rg(20, "Fri, 18 Sep 2026 12:00:00 GMT"),
    ]))

    aged = bloom.fetch_aged_submissions()
    assert aged["10"]["count"] == 2
    assert aged["10"]["oldest"].startswith("2026-09-17T08:00:00")
    assert aged["20"]["count"] == 1


def test_aged_submissions_skip_work_checked_out_to_a_third_party(monkeypatch):
    """tp_review_status "N" is out at a third party — not ours to review yet.

    "X" is the third party handing it back flagged (e.g. "CF: [Q4] invalid
    product"); it is still status="N" precisely because a human must look.
    """
    bloom.clear_cache()
    monkeypatch.setattr(internal_api, "get", _feed_with_responsegroups([], [
        _rg(10, "Fri, 18 Sep 2026 20:00:00 GMT", tp_status="N"),   # excluded
        _rg(20, "Fri, 18 Sep 2026 20:00:00 GMT", tp_status="X"),   # kept
        _rg(30, "Fri, 18 Sep 2026 20:00:00 GMT"),                  # kept
    ]))

    aged = bloom.fetch_aged_submissions()
    assert "10" not in aged, "work still at a third party must not be assignable"
    assert aged["20"]["count"] == 1
    assert aged["30"]["count"] == 1


def test_aged_submissions_survive_an_unparseable_date(monkeypatch):
    """A bad timestamp must not drop the row or sink the batch."""
    bloom.clear_cache()
    monkeypatch.setattr(internal_api, "get", _feed_with_responsegroups([], [
        _rg(10, "not a date"),
        _rg(10, "Thu, 17 Sep 2026 08:00:00 GMT"),
    ]))

    aged = bloom.fetch_aged_submissions()
    assert aged["10"]["count"] == 2, "both rows still count as aged work"
    assert aged["10"]["oldest"].startswith("2026-09-17")


def test_rows_carry_measured_aged_counts(monkeypatch):
    """extras.agedCount / oldestAged come from responsegroups, not the feed."""
    bloom.clear_cache()
    jobs = [
        {"id": 10, "project_id": 110, "priority": 1, "name": "A", "new": 3},
        {"id": 20, "project_id": 120, "priority": 2, "name": "B", "new": 2},
    ]
    monkeypatch.setattr(internal_api, "get", _feed_with_responsegroups(jobs, [
        _rg(10, "Thu, 17 Sep 2026 08:00:00 GMT"),
    ]))

    rows = {r["id"]: r for r in bloom.fetch_prioritized_jobs(use_cache=False)}
    assert rows["10"]["extras"]["agedCount"] == 1
    assert rows["10"]["extras"]["oldestAged"].startswith("2026-09-17")
    assert rows["20"]["extras"]["agedCount"] == 0
    assert rows["20"]["extras"]["oldestAged"] == ""


def test_aged_count_is_not_taken_from_the_feeds_old_sub_score(monkeypatch):
    """`priority_details.old_sub` is points, not a count — it must not leak in.

    It reads 0 on every row upstream returns even for jobs with real aged
    work, so anything keying off it silently finds nothing.
    """
    bloom.clear_cache()
    jobs = [{"id": 10, "project_id": 110, "priority": 1, "name": "A", "new": 3,
             "priority_details": {"old_sub": 250}}]
    monkeypatch.setattr(internal_api, "get", _feed_with_responsegroups(jobs, []))

    row = bloom.fetch_prioritized_jobs(use_cache=False)[0]
    assert row["extras"]["old_sub"] == 250, "raw value still passed through"
    assert row["extras"]["agedCount"] == 0, "but it must not become an aged count"


def test_jobs_with_no_new_responses_stay_excluded(monkeypatch):
    """`new == 0` is filtered out, whatever old_sub says, top-level or nested.

    A reviewer handed one of these finds nothing in Review. The feed filter
    briefly read a top-level `old_sub` that does not exist on the raw row
    (it lives under `priority_details`), so the clause was always false;
    this pins the behaviour that clause was silently not changing.
    """
    bloom.clear_cache()
    jobs = [
        {"id": 10, "project_id": 110, "priority": 1, "name": "keep", "new": 2},
        {"id": 20, "project_id": 120, "priority": 2, "name": "drop", "new": 0,
         "old_sub": 7},
        {"id": 30, "project_id": 130, "priority": 3, "name": "drop2", "new": 0,
         "priority_details": {"old_sub": 7}},
        # Parked at Cloud Factory: massReview is nonzero but nothing is here.
        {"id": 40, "project_id": 140, "priority": 4, "name": "drop3", "new": 0,
         "massReview": 9},
    ]
    monkeypatch.setattr(internal_api, "get", _feed_with_responsegroups(jobs, [
        _rg(20, "Thu, 17 Sep 2026 08:00:00 GMT"),   # aged, but still not actionable
    ]))

    assert [r["id"] for r in bloom.fetch_prioritized_jobs(use_cache=False)] == ["10"]


def test_unreviewed_count_always_uses_new_ignoring_mass_review(monkeypatch):
    """unreviewedCount tracks raw "New" regardless of "massReview".

    Used to cap at min(massReview, new) on the theory that massReview was the
    trustworthy reviewable subset. Disproved 2026-09-23 against live data:
    massReview reads 0 on jobs where FA-web's own admin page confirms every
    "new" response is individually approvable — that cap was silently zeroing
    real, priority work out of the whole tool. A job with responses waiting
    must never disappear, so "new" is always the count now.
    """
    bloom.clear_cache()
    jobs = [
        # massReview lower than new no longer suppresses the count.
        {"id": 10, "project_id": 110, "priority": 1, "name": "A", "new": 5, "massReview": 2},
        {"id": 20, "project_id": 120, "priority": 2, "name": "B", "new": 4, "massReview": 4},
        # massReview=0 must not zero this out — verified live to still mean
        # "fully reviewable", not "nothing actionable".
        {"id": 30, "project_id": 130, "priority": 3, "name": "C", "new": 3, "massReview": 0},
        # massReview larger than new no longer matters either — "new" is the
        # ceiling on what a reviewer can act on regardless.
        {"id": 40, "project_id": 140, "priority": 4, "name": "D", "new": 1, "massReview": 100},
    ]
    monkeypatch.setattr(internal_api, "get", _prioritized_jobs(jobs))
    rows = {r["id"]: r for r in bloom.fetch_prioritized_jobs(use_cache=False)}
    assert rows["10"]["unreviewedCount"] == 5
    assert rows["10"]["extras"]["newCount"] == 5
    assert rows["20"]["unreviewedCount"] == 4
    assert rows["30"]["unreviewedCount"] == 3
    assert rows["40"]["unreviewedCount"] == 1


def test_fetch_prioritized_jobs_uses_cache(monkeypatch):
    bloom.clear_cache()
    call_count = {"n": 0}

    base = _prioritized_jobs([
        {"id": 10, "project_id": 110, "priority": 1, "name": "Chair", "new": 1},
    ])

    def counting_get(path, params=None):
        call_count["n"] += 1
        return base(path, params)

    monkeypatch.setattr(internal_api, "get", counting_get)
    bloom.fetch_prioritized_jobs()
    first = call_count["n"]
    bloom.fetch_prioritized_jobs()  # second call, should hit cache
    assert call_count["n"] == first


def test_fetch_project_names_bulk_and_caches(monkeypatch):
    bloom.clear_cache()
    calls = []

    def fake_get(path, params=None):
        calls.append((path, dict(params or {})))
        if path == "/api/projects":
            page = (params or {}).get("page", 1)
            if page == 1:
                return {"data": [
                    {"id": 110, "name": "Nestlé Q1"},
                    {"id": 111, "name": "Pepsi FY26"},
                ]}
            return {"data": []}
        return {"data": []}

    monkeypatch.setattr(internal_api, "get", fake_get)

    names = bloom.fetch_project_names({"110", "111", "999"})
    assert names["110"] == "Nestlé Q1"
    assert names["111"] == "Pepsi FY26"
    assert names["999"] == ""  # unknown → empty
    first_calls = len(calls)
    # Second invocation hits the cache — no extra upstream fetches.
    bloom.fetch_project_names({"110", "111"})
    assert len(calls) == first_calls


def test_project_summaries_one_entry_per_project(monkeypatch):
    bloom.clear_cache()
    monkeypatch.setattr(internal_api, "get", _prioritized_jobs([
        {"id": 10, "project_id": 110, "priority": 1, "name": "A", "new": 1},
        {"id": 11, "project_id": 110, "priority": 2, "name": "B", "new": 1},
        {"id": 20, "project_id": 120, "priority": 3, "name": "C", "new": 1},
    ]))

    rows = bloom.fetch_prioritized_jobs(use_cache=False)
    summaries = bloom.project_summaries(rows)
    by_pid = {s["projectId"]: s for s in summaries}
    assert set(by_pid.keys()) == {"110", "120"}
    assert by_pid["110"]["jidCount"] == 2
    assert by_pid["120"]["jidCount"] == 1


def test_bloom_projects_route_returns_summaries(client, monkeypatch):
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])

    monkeypatch.setattr(
        bloom,
        "fetch_prioritized_jobs",
        lambda *a, **k: [
            {"id": "10", "projectId": "110", "projectName": "Nestlé", "unreviewedCount": 3, "oldestSubmission": "2026-04-18"},
            {"id": "11", "projectId": "110", "projectName": "Nestlé", "unreviewedCount": 1, "oldestSubmission": "2026-04-20"},
            {"id": "20", "projectId": "120", "projectName": "", "unreviewedCount": 1, "oldestSubmission": "2026-04-22"},
        ],
    )
    resp = c.get("/api/bloom/projects")
    assert resp.status_code == 200
    data = resp.get_json()["data"]
    by_pid = {d["projectId"]: d for d in data}
    assert by_pid["110"]["jidCount"] == 2
    assert by_pid["110"]["projectName"] == "Nestlé"
    assert by_pid["120"]["jidCount"] == 1


def test_bloom_projects_requires_admin(client, monkeypatch):
    c, token_file = client
    _as_reviewer(token_file, "stranger@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    resp = c.get("/api/bloom/projects")
    assert resp.status_code == 403


def test_fetch_prioritized_jobs_skips_records_without_id(monkeypatch):
    bloom.clear_cache()
    jobs = [
        {"id": None, "project_id": 110, "priority": 1, "name": "Bogus", "new": 1},
        {"id": 10, "project_id": 110, "priority": 2, "name": "Chair", "new": 1},
    ]
    monkeypatch.setattr(internal_api, "get", _prioritized_jobs(jobs))
    rows = bloom.fetch_prioritized_jobs(use_cache=False)
    assert len(rows) == 1
    assert rows[0]["id"] == "10"


def test_fetch_prioritized_jobs_skips_jobs_with_no_responses_anywhere(monkeypatch):
    """new=0 means a job has nothing released back into FieldAgent's queue —
    it's fully parked with a third party (e.g. Cloud Factory) — keep it out of
    the feed so it's never assignable, without disturbing already-published
    my-tasks rows (which only clear on checkmark, not on unreviewedCount).
    massReview no longer affects unreviewedCount at all (see
    test_unreviewed_count_always_uses_new_ignoring_mass_review) — inclusion in
    the feed is gated purely on raw "new" > 0."""
    bloom.clear_cache()
    jobs = [
        # Fully empty — parked, nothing to review anywhere.
        {"id": 10, "project_id": 110, "priority": 1, "name": "Parked", "new": 0, "massReview": 0},
        # Still has raw "new" responses (even if none are reviewable) — keep.
        {"id": 20, "project_id": 120, "priority": 2, "name": "AutoRejected", "new": 3, "massReview": 0},
        # "" is how the feed sends some missing counts — must not raise.
        {"id": 30, "project_id": 130, "priority": 3, "name": "BlankCounts", "new": "", "massReview": ""},
        {"id": 40, "project_id": 140, "priority": 4, "name": "Normal", "new": 2, "massReview": 2},
        # new=0 but massReview=100 — a stale/large mass-review backlog stuck
        # in a third party, nothing actually released back yet. Still empty.
        {"id": 50, "project_id": 150, "priority": 5, "name": "CFBacklog", "new": 0, "massReview": 100},
    ]
    monkeypatch.setattr(internal_api, "get", _prioritized_jobs(jobs))
    rows = bloom.fetch_prioritized_jobs(use_cache=False)
    assert [r["id"] for r in rows] == ["20", "40"]




# ---------- HTTP route tests ----------


def _make_dev_token(email, name="User"):
    now = datetime.datetime.now(datetime.timezone.utc)
    payload = {
        "email": email,
        "name": name,
        "iat": now,
        "exp": now + datetime.timedelta(hours=8),
    }
    return jwt.encode(payload, "irrelevant", algorithm="HS256")


@pytest.fixture
def client(tmp_path, monkeypatch):
    token_dir = tmp_path / ".storesight"
    token_dir.mkdir()
    token_file = token_dir / "dev-token"
    monkeypatch.setattr("main._dev_token_path", lambda: token_file)
    app.config["TESTING"] = True
    bloom.clear_cache()
    with app.test_client() as c:
        yield c, token_file


def _as_admin(token_file):
    token_file.write_text(_make_dev_token(roles.ROOT_ADMIN_EMAIL))


def _as_reviewer(token_file, email):
    token_file.write_text(_make_dev_token(email))


# /api/bloom/jobs


def test_bloom_jobs_requires_admin(client, monkeypatch):
    c, token_file = client
    _as_reviewer(token_file, "stranger@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    resp = c.get("/api/bloom/jobs")
    assert resp.status_code == 403


def test_bloom_jobs_returns_rows(client, monkeypatch):
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])

    monkeypatch.setattr(
        bloom,
        "fetch_prioritized_jobs",
        lambda *a, **k: [
            {"id": "1", "jobId": "1", "projectId": "10", "priority": 1, "name": "Job", "unreviewedCount": 5},
        ],
    )
    resp = c.get("/api/bloom/jobs")
    assert resp.status_code == 200
    data = resp.get_json()["data"]
    assert len(data) == 1
    assert data[0]["projectId"] == "10"


# /api/shifts/publish + /api/shifts/latest round-trip


def test_publish_then_latest_round_trip(client, monkeypatch):
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])

    published_docs = []

    def fake_post(path, json=None):
        doc_id = f"doc-{len(published_docs) + 1}"
        published_docs.append({"id": doc_id, "data": json["data"]})
        return {"data": {"id": doc_id}}

    def fake_list_docs_by_kind(kind, force=False):
        return [d for d in reversed(published_docs) if (d["data"] or {}).get("kind") == kind]

    monkeypatch.setattr(internal_api, "post", fake_post)
    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list_docs_by_kind)

    assignments = {
        "sam@storesight.com": [{"id": "1", "projectId": "10", "name": "Job A", "unreviewedCount": 3}],
        "alex@storesight.com": [{"id": "2", "projectId": "20", "name": "Job B", "unreviewedCount": 2}],
    }
    resp = c.post("/api/shifts/publish", json={"assignments": assignments})
    assert resp.status_code == 201, resp.get_json()
    body = resp.get_json()["data"]
    # doc-1 = shift_snapshot index; doc-2/3 = per-reviewer docs.
    assert body["id"] == "doc-1"
    assert "published_at" in body

    # Index doc has no rows — just metadata + reviewer list.
    latest = c.get("/api/shifts/latest").get_json()["data"]
    assert latest["id"] == "doc-1"
    assert latest["kind"] == "shift_snapshot"
    assert "assignments" not in latest
    assert latest["reviewer_emails"] == ["alex@storesight.com", "sam@storesight.com"]

    # One reviewer_shift doc per reviewer, linked back to the index.
    reviewer_docs = [d for d in published_docs if d["data"].get("kind") == "reviewer_shift"]
    assert len(reviewer_docs) == 2
    for rd in reviewer_docs:
        assert rd["data"]["shift_snapshot_id"] == "doc-1"
    by_email = {d["data"]["reviewer_email"]: d["data"]["rows"] for d in reviewer_docs}
    assert by_email["sam@storesight.com"] == assignments["sam@storesight.com"]
    assert by_email["alex@storesight.com"] == assignments["alex@storesight.com"]


def test_merge_publish_drops_jobs_held_by_retained_reviewers(client, monkeypatch):
    """No overlap: republishing into a live shift must not hand a job to a new
    reviewer when a reviewer who is being kept already holds it."""
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])

    published_docs = []

    def fake_post(path, json=None):
        doc_id = f"doc-{len(published_docs) + 1}"
        published_docs.append({"id": doc_id, "data": json["data"]})
        return {"data": {"id": doc_id}}

    def fake_list_docs_by_kind(kind, force=False):
        return [d for d in reversed(published_docs) if (d["data"] or {}).get("kind") == kind]

    deleted = []
    monkeypatch.setattr(internal_api, "post", fake_post)
    monkeypatch.setattr(internal_api, "put", lambda path, json=None: {"data": {}})
    monkeypatch.setattr(internal_api, "delete", lambda path: deleted.append(path) or {"data": {}})
    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list_docs_by_kind)

    # First publish: Sam gets job J1.
    r1 = c.post("/api/shifts/publish", json={"assignments": {
        "sam@storesight.com": [{"jobId": "J1", "projectId": "10", "name": "Job 1", "unreviewedCount": 2}],
    }})
    assert r1.status_code == 201, r1.get_json()

    # Second publish adds Alex only, but the pool still contains J1 (already Sam's).
    r2 = c.post("/api/shifts/publish", json={"assignments": {
        "alex@storesight.com": [
            {"jobId": "J1", "projectId": "10", "name": "Job 1", "unreviewedCount": 2},
            {"jobId": "J2", "projectId": "20", "name": "Job 2", "unreviewedCount": 4},
        ],
    }})
    assert r2.status_code == 201, r2.get_json()

    # Alex must keep only J2 — J1 stays with Sam, no overlap.
    alex_docs = [
        d for d in published_docs
        if d["data"].get("kind") == "reviewer_shift"
        and d["data"].get("reviewer_email") == "alex@storesight.com"
    ]
    alex_jobs = [r["jobId"] for d in alex_docs for r in d["data"]["rows"]]
    assert alex_jobs == ["J2"]


def test_merge_publish_preserves_completions_for_retained_jobs(client, monkeypatch):
    """Adding more jobs to an already-published reviewer must not resurrect
    jobs they already finished — only completions for jobs that dropped out
    of the reviewer's row set should be cleared."""
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])

    published_docs = [
        {"id": "snap-1", "data": {"kind": "shift_snapshot", "reviewer_emails": ["sam@storesight.com"]}},
        {"id": "rs-1", "data": {"kind": "reviewer_shift", "shift_snapshot_id": "snap-1",
                                 "reviewer_email": "sam@storesight.com",
                                 "rows": [{"jobId": "J1", "projectId": "10", "name": "Job 1", "unreviewedCount": 2}],
                                 "part": 0}},
    ]
    completions = [
        {"id": "c1", "data": {"kind": "completion", "shift_snapshot_id": "snap-1",
                               "reviewer_email": "sam@storesight.com", "job_id": "J1",
                               "completed_at": "2026-04-21T01:00:00+00:00"}},
    ]

    def fake_post(path, json=None):
        doc_id = f"doc-{len(published_docs) + 1}"
        published_docs.append({"id": doc_id, "data": json["data"]})
        return {"data": {"id": doc_id}}

    def fake_list_docs_by_kind(kind, force=False):
        if kind == "shift_snapshot":
            return [d for d in published_docs if d["data"].get("kind") == "shift_snapshot"]
        if kind == "reviewer_shift":
            return [d for d in published_docs if d["data"].get("kind") == "reviewer_shift"]
        if kind == "completion":
            return completions
        return []

    deleted = []
    monkeypatch.setattr(internal_api, "post", fake_post)
    monkeypatch.setattr(internal_api, "put", lambda path, json=None: {"data": {}})
    monkeypatch.setattr(internal_api, "delete", lambda path: deleted.append(path) or {"data": {}})
    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list_docs_by_kind)

    # Admin adds a second job (J2) to Sam's already-live, partially-completed shift.
    resp = c.post("/api/shifts/publish", json={"assignments": {
        "sam@storesight.com": [
            {"jobId": "J2", "projectId": "20", "name": "Job 2", "unreviewedCount": 4},
        ],
    }})
    assert resp.status_code == 201, resp.get_json()

    # Sam's new doc carries the completed J1 (so it still reads as Done) plus
    # the new J2, and replaces the old doc rather than sitting beside it.
    # Previously J1 was dropped from the new doc, the old doc was kept, and J1's
    # completion was deleted as "orphaned" — so J1 came back as pending.
    sam_docs = [
        d for d in published_docs
        if d["data"].get("kind") == "reviewer_shift"
        and d["data"].get("reviewer_email") == "sam@storesight.com"
        and d["id"] != "rs-1"
    ]
    sam_jobs = [r["jobId"] for d in sam_docs for r in d["data"]["rows"]]
    assert sorted(sam_jobs) == ["J1", "J2"]
    assert all(d["data"]["batch_size"] == 1 for d in sam_docs), (
        "the refill allotment counts live work only, not completed jobs"
    )
    assert any(p.endswith("/rs-1") for p in deleted), "the old doc must be replaced"
    assert not any(p.endswith("/c1") for p in deleted), "J1's completion must survive"


def test_merge_publish_leaves_reviewer_untouched_when_pick_is_already_theirs(client, monkeypatch):
    """Re-publishing a reviewer's OWN already-completed job must not wipe
    their completions or write an empty reviewer_shift doc for them.

    The composer deliberately keeps a draft reviewer's own held jobs
    (including completed ones) visible in the project picker so a genuine
    re-cut still works. Picking one of those by mistake for a "give them more
    work" publish used to reach this endpoint as an empty merged batch —
    existing_filtered drops it (completed), new_jobs drops it (already
    theirs) — and the completion-cleanup loop then treated an EMPTY retained
    set as "everything is orphaned," deleting every real completion the
    reviewer had. Confirmed in production 2026-09-23: a reviewer's 20
    genuine completions were wiped this way, with zero new work to show
    for it.
    """
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])

    published_docs = [
        {"id": "snap-1", "data": {"kind": "shift_snapshot", "reviewer_emails": ["sam@storesight.com"]}},
        {"id": "rs-1", "data": {"kind": "reviewer_shift", "shift_snapshot_id": "snap-1",
                                 "reviewer_email": "sam@storesight.com",
                                 "rows": [{"jobId": "J1", "projectId": "10", "name": "Job 1", "unreviewedCount": 2}],
                                 "part": 0}},
    ]
    completions = [
        {"id": "c1", "data": {"kind": "completion", "shift_snapshot_id": "snap-1",
                               "reviewer_email": "sam@storesight.com", "job_id": "J1",
                               "completed_at": "2026-04-21T01:00:00+00:00"}},
    ]

    def fake_post(path, json=None):
        doc_id = f"doc-{len(published_docs) + 1}"
        published_docs.append({"id": doc_id, "data": json["data"]})
        return {"data": {"id": doc_id}}

    def fake_list_docs_by_kind(kind, force=False):
        if kind == "shift_snapshot":
            return [d for d in published_docs if d["data"].get("kind") == "shift_snapshot"]
        if kind == "reviewer_shift":
            return [d for d in published_docs if d["data"].get("kind") == "reviewer_shift"]
        if kind == "completion":
            return completions
        return []

    deleted = []
    monkeypatch.setattr(internal_api, "post", fake_post)
    monkeypatch.setattr(internal_api, "put", lambda path, json=None: {"data": {}})
    monkeypatch.setattr(internal_api, "delete", lambda path: deleted.append(path) or {"data": {}})
    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list_docs_by_kind)

    # Admin (by mistake) re-selects Sam's own already-completed J1 as "new" work.
    resp = c.post("/api/shifts/publish", json={"assignments": {
        "sam@storesight.com": [
            {"jobId": "J1", "projectId": "10", "name": "Job 1", "unreviewedCount": 2},
        ],
    }})
    assert resp.status_code == 400, resp.get_json()

    # No new reviewer_shift doc written for Sam.
    sam_docs = [
        d for d in published_docs
        if d["data"].get("kind") == "reviewer_shift"
        and d["data"].get("reviewer_email") == "sam@storesight.com"
        and d["id"] != "rs-1"
    ]
    assert sam_docs == []
    # Sam's real completion must survive — nothing should have been deleted.
    assert deleted == []


def test_merge_publish_skips_only_the_reviewer_left_with_nothing(client, monkeypatch):
    """When one reviewer's batch merges down to empty but another's doesn't,
    the publish must still succeed for the one with real new work — only the
    empty reviewer is left untouched."""
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])

    published_docs = [
        {"id": "snap-1", "data": {"kind": "shift_snapshot", "reviewer_emails": ["sam@storesight.com"]}},
        {"id": "rs-1", "data": {"kind": "reviewer_shift", "shift_snapshot_id": "snap-1",
                                 "reviewer_email": "sam@storesight.com",
                                 "rows": [{"jobId": "J1", "projectId": "10", "name": "Job 1", "unreviewedCount": 2}],
                                 "part": 0}},
    ]
    completions = [
        {"id": "c1", "data": {"kind": "completion", "shift_snapshot_id": "snap-1",
                               "reviewer_email": "sam@storesight.com", "job_id": "J1",
                               "completed_at": "2026-04-21T01:00:00+00:00"}},
    ]

    def fake_post(path, json=None):
        doc_id = f"doc-{len(published_docs) + 1}"
        published_docs.append({"id": doc_id, "data": json["data"]})
        return {"data": {"id": doc_id}}

    def fake_list_docs_by_kind(kind, force=False):
        if kind == "shift_snapshot":
            return [d for d in published_docs if d["data"].get("kind") == "shift_snapshot"]
        if kind == "reviewer_shift":
            return [d for d in published_docs if d["data"].get("kind") == "reviewer_shift"]
        if kind == "completion":
            return completions
        return []

    deleted = []
    monkeypatch.setattr(internal_api, "post", fake_post)
    monkeypatch.setattr(internal_api, "put", lambda path, json=None: {"data": {}})
    monkeypatch.setattr(internal_api, "delete", lambda path: deleted.append(path) or {"data": {}})
    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list_docs_by_kind)

    resp = c.post("/api/shifts/publish", json={"assignments": {
        "sam@storesight.com": [
            {"jobId": "J1", "projectId": "10", "name": "Job 1", "unreviewedCount": 2},
        ],
        "alex@storesight.com": [
            {"jobId": "J2", "projectId": "20", "name": "Job 2", "unreviewedCount": 4},
        ],
    }})
    assert resp.status_code == 201, resp.get_json()

    sam_docs = [
        d for d in published_docs
        if d["data"].get("kind") == "reviewer_shift"
        and d["data"].get("reviewer_email") == "sam@storesight.com"
        and d["id"] != "rs-1"
    ]
    assert sam_docs == [], "Sam gained nothing this round, so nothing should be written for him"
    assert deleted == [], "Sam's existing completion must survive"

    alex_docs = [
        d for d in published_docs
        if d["data"].get("kind") == "reviewer_shift"
        and d["data"].get("reviewer_email") == "alex@storesight.com"
    ]
    alex_jobs = [r["jobId"] for d in alex_docs for r in d["data"]["rows"]]
    assert alex_jobs == ["J2"]


def test_publish_never_assigns_an_excluded_client(client, monkeypatch):
    """The composer filters Cloud Factory clients, but that filter is
    bypassable (pins, a stale bundle). The server must refuse them too."""
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    posted = []
    monkeypatch.setattr(internal_api, "post",
                        lambda path, json=None: posted.append(json) or {"data": {"id": "x"}})
    monkeypatch.setattr(roles, "list_docs_by_kind", lambda kind, force=False: [])

    resp = c.post("/api/shifts/publish", json={"assignments": {
        "sam@storesight.com": [{
            "jobId": "M1", "projectId": "1", "name": "Menasha job", "unreviewedCount": 3,
            "extras": {"client": "Joanna.Riney@menasha.com"},
        }],
    }})
    assert resp.status_code == 400, resp.get_json()
    assert not [p for p in posted if p["data"].get("kind") == "reviewer_shift"]


def test_publish_compacts_rows_to_subset_needed_by_my_tasks(client, monkeypatch):
    """Oversized fields (`groupIds`, `extras`) must never reach Storage API."""
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])

    published_docs = []

    def fake_post(path, json=None):
        doc_id = f"doc-{len(published_docs) + 1}"
        published_docs.append({"id": doc_id, "data": json["data"]})
        return {"data": {"id": doc_id}}

    monkeypatch.setattr(internal_api, "post", fake_post)

    fat_row = {
        "id": "10",
        "projectId": "P10",
        "jobId": "J10",
        "priority": 1,
        "name": "Job A",
        "unreviewedCount": 3,
        "oldestSubmission": "2026-04-20T00:00:00Z",
        # Fields that must be stripped before writing to Storage API.
        "groupIds": ["g1", "g2", "g3"],
        "extras": {"junk": "x" * 1000},
        "completedAt": None,
        "internalNote": "should not be persisted",
    }

    resp = c.post(
        "/api/shifts/publish",
        json={"assignments": {"sam@storesight.com": [fat_row]}},
    )
    assert resp.status_code == 201, resp.get_json()

    # One index + one reviewer_shift.
    assert len(published_docs) == 2
    reviewer_doc = next(d for d in published_docs if d["data"].get("kind") == "reviewer_shift")
    persisted_row = reviewer_doc["data"]["rows"][0]

    # Only the whitelisted fields survive.
    assert set(persisted_row.keys()) == {
        "id", "projectId", "jobId", "priority", "name",
        "unreviewedCount", "oldestSubmission",
    }
    # Values that did survive must match the input exactly.
    for key in persisted_row:
        assert persisted_row[key] == fat_row[key]


def test_publish_rolls_back_reviewer_docs_when_a_write_fails(client, monkeypatch):
    """A mid-publish failure must not leave an orphan index or partial fan-out."""
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])

    posts = []
    deletes = []

    def fake_post(path, json=None):
        kind = json["data"].get("kind")
        doc_id = f"doc-{len(posts) + 1}"
        posts.append({"id": doc_id, "kind": kind})
        # First reviewer_shift write succeeds; second fails (simulates 50KB cap).
        if kind == "reviewer_shift" and sum(1 for p in posts if p["kind"] == "reviewer_shift") == 2:
            fake_resp = requests.Response()
            fake_resp.status_code = 400
            fake_resp._content = b'{"error":"document exceeds 50KB limit"}'
            raise requests.exceptions.HTTPError(response=fake_resp)
        return {"data": {"id": doc_id}}

    def fake_delete(path):
        deletes.append(path)

    monkeypatch.setattr(internal_api, "post", fake_post)
    monkeypatch.setattr(internal_api, "delete", fake_delete)

    resp = c.post(
        "/api/shifts/publish",
        json={
            "assignments": {
                "a@storesight.com": [{"id": "1", "projectId": "10", "unreviewedCount": 3}],
                "b@storesight.com": [{"id": "2", "projectId": "20", "unreviewedCount": 5}],
            }
        },
    )
    assert resp.status_code == 400
    assert "document exceeds 50KB limit" in resp.get_json()["error"]

    # doc-1 = index, doc-2 = reviewer-a (written), doc-3 = reviewer-b (raised).
    # Rollback deletes doc-2 then doc-1.
    assert "/api/storage/qc-shift-assignments/doc-2" in deletes
    assert "/api/storage/qc-shift-assignments/doc-1" in deletes


def test_publish_storage_error_surfaces_upstream_message(client, monkeypatch):
    """When Storage API rejects a write, the client sees the real reason."""
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])

    def fake_post(path, json=None):
        fake_resp = requests.Response()
        fake_resp.status_code = 400
        fake_resp._content = b'{"error": "document exceeds 50KB limit"}'
        raise requests.exceptions.HTTPError(response=fake_resp)

    monkeypatch.setattr(internal_api, "post", fake_post)

    resp = c.post(
        "/api/shifts/publish",
        json={"assignments": {"sam@storesight.com": [{"id": "1", "unreviewedCount": 3}]}},
    )
    assert resp.status_code == 400
    body = resp.get_json()
    assert "400" in body["error"]
    assert "document exceeds 50KB limit" in body["error"]


def test_http_error_response_falls_back_to_raw_text(client, monkeypatch):
    """Non-JSON error bodies (e.g. HTML from a proxy) still surface to the client."""
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])

    def fake_list(kind, force=False):
        fake_resp = requests.Response()
        fake_resp.status_code = 502
        fake_resp._content = b"<html>Bad Gateway</html>"
        raise requests.exceptions.HTTPError(response=fake_resp)

    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list)

    resp = c.get("/api/shifts/latest")
    assert resp.status_code == 502
    body = resp.get_json()
    assert "502" in body["error"]
    assert "Bad Gateway" in body["error"]


def test_http_error_response_without_upstream_body(client, monkeypatch):
    """Falls back cleanly to status-only when upstream returns no body."""
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])

    def fake_list(kind, force=False):
        fake_resp = requests.Response()
        fake_resp.status_code = 503
        fake_resp._content = b""
        raise requests.exceptions.HTTPError(response=fake_resp)

    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list)

    resp = c.get("/api/shifts/latest")
    assert resp.status_code == 503
    assert resp.get_json()["error"] == "storage api returned 503"


def test_publish_requires_admin(client, monkeypatch):
    c, token_file = client
    _as_reviewer(token_file, "nobody@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    resp = c.post("/api/shifts/publish", json={"assignments": {}})
    assert resp.status_code == 403


def test_publish_rejects_non_dict_assignments(client, monkeypatch):
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    resp = c.post("/api/shifts/publish", json={"assignments": [1, 2]})
    assert resp.status_code == 400


def test_latest_returns_null_when_no_snapshot(client, monkeypatch):
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    monkeypatch.setattr(roles, "list_docs_by_kind", lambda kind: [])
    resp = c.get("/api/shifts/latest")
    assert resp.status_code == 200
    assert resp.get_json()["data"] is None


# /api/shifts/my — filters to signed-in reviewer + joins completions


def test_shifts_my_filters_and_adds_completed_at(client, monkeypatch):
    c, token_file = client
    _as_reviewer(token_file, "sam@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(
        roles,
        "list_reviewers",
        lambda: [{"id": "r", "name": "Sam", "email": "sam@storesight.com"}],
    )

    snapshot = {
        "id": "snap-1",
        "data": {
            "kind": "shift_snapshot",
            "published_at": _today_published_at(),
            "reviewer_emails": ["alex@storesight.com", "sam@storesight.com"],
        },
    }
    reviewer_shifts = [
        {"id": "rs-1", "data": {"kind": "reviewer_shift", "shift_snapshot_id": "snap-1",
                                "reviewer_email": "sam@storesight.com", "part": 0,
                                "rows": [
                                    {"jobId": "10", "projectId": "10", "name": "A"},
                                    {"jobId": "20", "projectId": "20", "name": "B"},
                                ]}},
        {"id": "rs-2", "data": {"kind": "reviewer_shift", "shift_snapshot_id": "snap-1",
                                "reviewer_email": "alex@storesight.com", "part": 0,
                                "rows": [{"jobId": "30", "projectId": "30", "name": "C"}]}},
    ]
    completion = {
        "id": "comp-1",
        "data": {
            "kind": "completion",
            "reviewer_email": "sam@storesight.com",
            "job_id": "10",
            "project_id": "10",
            "shift_snapshot_id": "snap-1",
            "completed_at": "2026-04-21T01:00:00+00:00",
        },
    }

    def fake_list(kind, force=False):
        if kind == "shift_snapshot":
            return [snapshot]
        if kind == "reviewer_shift":
            return list(reviewer_shifts)
        if kind == "completion":
            return [completion]
        return []

    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list)

    resp = c.get("/api/shifts/my")
    assert resp.status_code == 200
    body = resp.get_json()["data"]
    assert body["snapshot_id"] == "snap-1"
    rows = body["rows"]
    assert [r["projectId"] for r in rows] == ["10", "20"]
    assert rows[0]["completedAt"] == "2026-04-21T01:00:00+00:00"
    assert rows[1]["completedAt"] is None


def test_shifts_my_reads_from_per_reviewer_doc(client, monkeypatch):
    """New split shape — rows live in `reviewer_shift` docs keyed off the snapshot."""
    c, token_file = client
    _as_reviewer(token_file, "sam@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(
        roles,
        "list_reviewers",
        lambda: [{"id": "r", "name": "Sam", "email": "sam@storesight.com"}],
    )

    snapshot = {
        "id": "snap-1",
        "data": {
            "kind": "shift_snapshot",
            "published_at": _today_published_at(),
            "reviewer_emails": ["alex@storesight.com", "sam@storesight.com"],
        },
    }
    reviewer_shifts = [
        {
            "id": "rs-1",
            "data": {
                "kind": "reviewer_shift",
                "shift_snapshot_id": "snap-1",
                "reviewer_email": "sam@storesight.com",
                "rows": [
                    {"projectId": "10", "name": "A"},
                    {"projectId": "20", "name": "B"},
                ],
            },
        },
        {
            "id": "rs-2",
            "data": {
                "kind": "reviewer_shift",
                "shift_snapshot_id": "snap-1",
                "reviewer_email": "alex@storesight.com",
                "rows": [{"projectId": "30", "name": "C"}],
            },
        },
    ]

    def fake_list(kind, force=False):
        if kind == "shift_snapshot":
            return [snapshot]
        if kind == "reviewer_shift":
            return list(reviewer_shifts)
        return []

    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list)

    resp = c.get("/api/shifts/my")
    assert resp.status_code == 200
    body = resp.get_json()["data"]
    assert body["snapshot_id"] == "snap-1"
    # Only Sam's rows, ignoring Alex's doc.
    assert [r["projectId"] for r in body["rows"]] == ["10", "20"]


def test_shifts_my_overlays_live_unreviewed_counts(client, monkeypatch):
    """The stored (publish-time) unreviewedCount is replaced with the LIVE feed
    value so already-reviewed jobs show 0 and drop out of To-Do, while jobs that
    have left the feed entirely are treated as fully reviewed (0)."""
    c, token_file = client
    _as_reviewer(token_file, "sam@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(
        roles, "list_reviewers",
        lambda: [{"id": "r", "name": "Sam", "email": "sam@storesight.com"}],
    )

    snapshot = {"id": "snap-1", "data": {"kind": "shift_snapshot",
                "reviewer_emails": ["sam@storesight.com"]}}
    reviewer_shift = {"id": "rs-1", "data": {"kind": "reviewer_shift",
                      "shift_snapshot_id": "snap-1", "reviewer_email": "sam@storesight.com",
                      "rows": [
                          {"jobId": "A", "projectId": "10", "unreviewedCount": 18},  # live: 5
                          {"jobId": "B", "projectId": "20", "unreviewedCount": 9},   # not in feed but not completed
                          {"jobId": "C", "projectId": "30", "unreviewedCount": 7},   # not in feed AND completed
                      ]}}
    completion_b = {"id": "c-3", "data": {"kind": "completion",
                    "shift_snapshot_id": "snap-1", "reviewer_email": "sam@storesight.com",
                    "job_id": "C", "completed_at": "2026-07-30T12:00:00Z"}}

    def fake_list(kind, force=False):
        if kind == "shift_snapshot":
            return [snapshot]
        if kind == "reviewer_shift":
            return [reviewer_shift]
        if kind == "completion":
            return [completion_b]
        return []

    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list)
    # Live feed: job A still has 5 unreviewed; jobs B and C are absent from feed.
    # B is not completed (shows stored count), C is completed (shows 0).
    monkeypatch.setattr(
        main.bloom, "fetch_prioritized_jobs",
        lambda *a, **k: [{"jobId": "A", "unreviewedCount": 5}],
    )

    resp = c.get("/api/shifts/my")
    assert resp.status_code == 200
    rows = {r["jobId"]: r for r in resp.get_json()["data"]["rows"]}
    assert rows["A"]["unreviewedCount"] == 5   # overlaid from live feed
    assert rows["B"]["unreviewedCount"] == 9   # not in feed, not completed → keep stored
    assert rows["C"]["unreviewedCount"] == 0   # not in feed, completed → show 0


def test_shifts_my_reports_auto_rejected_count(client, monkeypatch):
    """autoRejected surfaces bloom's informational "possibleRejectCount" hint
    (a "may need clearing in Response Search, not reviewing" nudge) without
    ever affecting unreviewedCount or hiding the job."""
    c, token_file = client
    _as_reviewer(token_file, "sam@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(
        roles, "list_reviewers",
        lambda: [{"id": "r", "name": "Sam", "email": "sam@storesight.com"}],
    )
    snapshot = {"id": "snap-1", "data": {"kind": "shift_snapshot",
                "reviewer_emails": ["sam@storesight.com"]}}
    reviewer_shift = {"id": "rs-1", "data": {"kind": "reviewer_shift",
                      "shift_snapshot_id": "snap-1", "reviewer_email": "sam@storesight.com",
                      "rows": [
                          {"jobId": "A", "projectId": "10", "unreviewedCount": 9},
                          {"jobId": "B", "projectId": "20", "unreviewedCount": 9},
                      ]}}

    def fake_list(kind, force=False):
        if kind == "shift_snapshot":
            return [snapshot]
        if kind == "reviewer_shift":
            return [reviewer_shift]
        return []

    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list)
    monkeypatch.setattr(
        main.bloom, "fetch_prioritized_jobs",
        lambda *a, **k: [
            {"jobId": "A", "unreviewedCount": 2, "extras": {"newCount": 5, "possibleRejectCount": 3}},
            {"jobId": "B", "unreviewedCount": 0, "extras": {"newCount": 1, "possibleRejectCount": 1}},
        ],
    )

    resp = c.get("/api/shifts/my")
    assert resp.status_code == 200
    rows = {r["jobId"]: r for r in resp.get_json()["data"]["rows"]}
    assert rows["A"]["unreviewedCount"] == 2 and rows["A"]["autoRejected"] == 3
    # B has 0 reviewable but still shows — a job is never hidden just because
    # unreviewedCount reads 0 (see the 2026-09-23 massReview incident).
    assert "B" in rows
    assert rows["B"]["unreviewedCount"] == 0 and rows["B"]["autoRejected"] == 1


def test_shifts_my_never_hides_zero_reviewable_jobs(client, monkeypatch):
    """A job with 0 reviewable responses (fresh or aged) must still show.

    Prior to 2026-09-23 this was the reverse: "fresh" zero-reviewable jobs
    were hidden entirely, on the theory that massReview reliably meant
    "nothing here is actually reviewable". That was disproved live — hiding
    a job with genuine work waiting in it is exactly the failure mode this
    pins against, regardless of whether the backlog happens to be aged.
    """
    c, token_file = client
    _as_reviewer(token_file, "sam@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(
        roles, "list_reviewers",
        lambda: [{"id": "r", "name": "Sam", "email": "sam@storesight.com"}],
    )
    snapshot = {"id": "snap-1", "data": {"kind": "shift_snapshot",
                "reviewer_emails": ["sam@storesight.com"]}}
    reviewer_shift = {"id": "rs-1", "data": {"kind": "reviewer_shift",
                      "shift_snapshot_id": "snap-1", "reviewer_email": "sam@storesight.com",
                      "rows": [
                          {"jobId": "FRESH_AR", "projectId": "10", "unreviewedCount": 4},
                          {"jobId": "AGED_AR", "projectId": "20", "unreviewedCount": 9},
                      ]}}

    def fake_list(kind, force=False):
        if kind == "shift_snapshot":
            return [snapshot]
        if kind == "reviewer_shift":
            return [reviewer_shift]
        return []

    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list)
    monkeypatch.setattr(
        main.bloom, "fetch_prioritized_jobs",
        lambda *a, **k: [
            {"jobId": "FRESH_AR", "unreviewedCount": 0,
             "extras": {"newCount": 4, "agedCount": 0, "possibleRejectCount": 4}},
            {"jobId": "AGED_AR", "unreviewedCount": 0,
             "extras": {"newCount": 9, "agedCount": 9, "possibleRejectCount": 9}},
        ],
    )

    resp = c.get("/api/shifts/my")
    assert resp.status_code == 200
    rows = {r["jobId"]: r for r in resp.get_json()["data"]["rows"]}
    assert "FRESH_AR" in rows, "a job is never hidden for reading 0 reviewable"
    assert "AGED_AR" in rows
    assert rows["FRESH_AR"]["unreviewedCount"] == 0 and rows["FRESH_AR"]["autoRejected"] == 4
    assert rows["AGED_AR"]["unreviewedCount"] == 0 and rows["AGED_AR"]["autoRejected"] == 9


def test_shifts_my_keeps_stored_count_when_feed_unavailable(client, monkeypatch):
    """If the live feed errors, fall back to the stored count rather than
    blanking every job to 0 (which would wrongly mark all work done)."""
    c, token_file = client
    _as_reviewer(token_file, "sam@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(
        roles, "list_reviewers",
        lambda: [{"id": "r", "name": "Sam", "email": "sam@storesight.com"}],
    )
    snapshot = {"id": "snap-1", "data": {"kind": "shift_snapshot",
                "reviewer_emails": ["sam@storesight.com"]}}
    reviewer_shift = {"id": "rs-1", "data": {"kind": "reviewer_shift",
                      "shift_snapshot_id": "snap-1", "reviewer_email": "sam@storesight.com",
                      "rows": [{"jobId": "A", "projectId": "10", "unreviewedCount": 18}]}}

    def fake_list(kind, force=False):
        if kind == "shift_snapshot":
            return [snapshot]
        if kind == "reviewer_shift":
            return [reviewer_shift]
        return []

    def boom(status=None, use_cache=True):
        raise RuntimeError("feed down")

    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list)
    monkeypatch.setattr(main.bloom, "fetch_prioritized_jobs", boom)

    resp = c.get("/api/shifts/my")
    assert resp.status_code == 200
    rows = resp.get_json()["data"]["rows"]
    assert rows[0]["unreviewedCount"] == 18  # stored count preserved


def test_shifts_my_self_heals_a_finished_queue_on_load(client, monkeypatch):
    """A reviewer whose queue is fully checked off gets topped up on load.

    The completion POST is the primary refill trigger, but it only fires on the
    incomplete->complete edge; when that edge is missed the reviewer has nothing
    left to click and nothing can re-trigger it, so they idle for the rest of the
    shift. This GET-time self-heal is the re-entry point.

    An earlier version of this read did refill and was removed, because running
    it alongside the POST trigger handed a finished reviewer two batches at once
    (each missing the other's write). The storage-level refill_lock inside
    _auto_refill_reviewer now holds that race off, and a per-reviewer cooldown
    stops a polling page from re-attempting on every load."""
    c, token_file = client
    _as_reviewer(token_file, "sam@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(
        roles, "list_reviewers",
        lambda: [{"id": "r", "name": "Sam", "email": "sam@storesight.com"}],
    )
    snapshot = {"id": "snap-1", "data": {"kind": "shift_snapshot",
                "reviewer_emails": ["sam@storesight.com"]}}
    # Whole queue checked off — the old self-heal would have refilled here.
    reviewer_shift = {"id": "rs-1", "data": {"kind": "reviewer_shift",
                      "shift_snapshot_id": "snap-1", "reviewer_email": "sam@storesight.com",
                      "rows": [{"jobId": "A", "projectId": "10"}], "part": 0, "batch_size": 1}}
    completion = {"id": "c1", "data": {"kind": "completion", "reviewer_email": "sam@storesight.com",
                  "job_id": "A", "shift_snapshot_id": "snap-1", "completed_at": "x"}}

    def fake_list(kind, force=False):
        if kind == "shift_snapshot":
            return [snapshot]
        if kind == "reviewer_shift":
            return [reviewer_shift]
        if kind == "completion":
            return [completion]
        return []

    monkeypatch.setattr(
        main.bloom, "fetch_prioritized_jobs",
        lambda *a, **k: [
            {"jobId": "B", "projectId": "20", "unreviewedCount": 5, "priority": 1, "name": "B"},
        ],
    )
    stored = []
    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list)
    monkeypatch.setattr(internal_api, "post",
                        lambda path, json=None: stored.append(json) or {"data": {"id": "x"}})

    resp = c.get("/api/shifts/my")
    assert resp.status_code == 200
    jobs = {r["jobId"] for r in resp.get_json()["data"]["rows"]}
    # Completed A plus freshly refilled B, handed out without another round trip.
    assert jobs == {"A", "B"}
    # The refill persisted B as a new reviewer_shift part (alongside its lock doc).
    shift_writes = [d for d in stored if (d or {}).get("data", {}).get("kind") == "reviewer_shift"]
    assert len(shift_writes) == 1
    assert [r["jobId"] for r in shift_writes[0]["data"]["rows"]] == ["B"]
    assert shift_writes[0]["data"]["reviewer_email"] == "sam@storesight.com"

    # A second load inside the cooldown must not hand out anything further.
    resp2 = c.get("/api/shifts/my")
    assert resp2.status_code == 200
    assert len([d for d in stored if (d or {}).get("data", {}).get("kind") == "reviewer_shift"]) == 1


def test_shifts_my_returns_empty_when_no_snapshot(client, monkeypatch):
    c, token_file = client
    _as_reviewer(token_file, "sam@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    monkeypatch.setattr(roles, "list_docs_by_kind", lambda kind: [])
    resp = c.get("/api/shifts/my")
    assert resp.status_code == 200
    body = resp.get_json()["data"]
    assert body["snapshot_id"] is None
    assert body["rows"] == []


# /api/shifts/my/complete — idempotency


def test_complete_is_idempotent(client, monkeypatch):
    c, token_file = client
    _as_reviewer(token_file, "sam@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(
        roles,
        "list_reviewers",
        lambda: [{"id": "r", "name": "Sam", "email": "sam@storesight.com"}],
    )

    created_docs = []

    snapshot_doc = {"id": "snap-1", "data": {"kind": "shift_snapshot"}}
    reviewer_doc = {"id": "rs-1", "data": {"kind": "reviewer_shift",
                    "shift_snapshot_id": "snap-1", "reviewer_email": "sam@storesight.com",
                    "rows": [{"jobId": "10", "id": "10"}], "part": 0}}

    def fake_list(kind, force=False):
        if kind == "shift_snapshot":
            return [snapshot_doc]
        if kind == "reviewer_shift":
            return [reviewer_doc]
        if kind == "completion":
            return list(created_docs)
        return []

    def fake_post(path, json=None):
        # Ignore the best-effort weekly-tally write; only count completions.
        if (json or {}).get("data", {}).get("kind") != "completion":
            return {"data": {"id": "tally"}}
        doc_id = f"comp-{len(created_docs) + 1}"
        created_docs.append({"id": doc_id, "data": json["data"]})
        return {"data": {"id": doc_id}}

    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list)
    monkeypatch.setattr(internal_api, "post", fake_post)
    monkeypatch.setattr(internal_api, "put", lambda path, json=None: {"data": {}})
    # Job 10 is fully reviewed (absent from the feed) → completion is allowed.
    monkeypatch.setattr(
        main.bloom, "fetch_prioritized_jobs",
        lambda *a, **k: [],
    )

    first = c.post("/api/shifts/my/complete", json={"job_id": "10"})
    assert first.status_code == 201, first.get_json()
    assert len(created_docs) == 1

    second = c.post("/api/shifts/my/complete", json={"job_id": "10"})
    assert second.status_code == 200  # existing doc returned, no create
    assert len(created_docs) == 1


def test_a_racing_duplicate_completion_is_dropped(client, monkeypatch):
    """Two requests for the same job can both pass the read-then-write
    idempotency check. The later writer must see the earlier doc, delete its
    own, and skip the leaderboard tally so the job only counts once."""
    c, token_file = client
    _as_reviewer(token_file, "sam@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers",
                        lambda: [{"id": "r", "name": "Sam", "email": "sam@storesight.com"}])
    snapshot_doc = {"id": "snap-1", "data": {"kind": "shift_snapshot"}}
    reviewer_doc = {"id": "rs-1", "data": {"kind": "reviewer_shift",
                    "shift_snapshot_id": "snap-1", "reviewer_email": "sam@storesight.com",
                    "rows": [{"jobId": "10", "id": "10"}], "part": 0}}
    # The other request's doc: written first, but not yet visible to our
    # idempotency read.
    racer = {"id": "comp-0", "data": {"kind": "completion", "shift_snapshot_id": "snap-1",
             "reviewer_email": "sam@storesight.com", "job_id": "10",
             "completed_at": "2000-01-01T00:00:00+00:00"}}
    created = []
    reads = {"completion": 0}

    def fake_list(kind, force=False):
        if kind == "shift_snapshot":
            return [snapshot_doc]
        if kind == "reviewer_shift":
            return [reviewer_doc]
        if kind == "completion":
            reads["completion"] += 1
            return list(created) if reads["completion"] == 1 else [racer, *created]
        return []

    posted_kinds = []

    def fake_post(path, json=None):
        posted_kinds.append((json or {}).get("data", {}).get("kind"))
        if (json or {}).get("data", {}).get("kind") == "completion":
            created.append({"id": "comp-1", "data": json["data"]})
            return {"data": {"id": "comp-1"}}
        return {"data": {"id": "other"}}

    deleted = []
    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list)
    monkeypatch.setattr(internal_api, "post", fake_post)
    monkeypatch.setattr(internal_api, "put", lambda path, json=None: {"data": {}})
    monkeypatch.setattr(main, "_try_delete", lambda did: deleted.append(did))
    monkeypatch.setattr(main.bloom, "fetch_prioritized_jobs", lambda *a, **k: [])

    resp = c.post("/api/shifts/my/complete", json={"job_id": "10"})
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["data"]["id"] == "comp-0", "the earlier doc is the keeper"
    assert deleted == ["comp-1"], "our duplicate must be removed"
    assert "review_tally" not in posted_kinds, "the job must only count once"


def test_the_first_doc_written_wins_even_with_a_later_timestamp(client, monkeypatch):
    """A request that stamped completed_at, stalled, and wrote second used to
    win on the earlier timestamp — after the other request had re-read, seen
    only itself and gone on — so both survived. Creation order decides now."""
    c, token_file = client
    _as_reviewer(token_file, "sam@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers",
                        lambda: [{"id": "r", "name": "Sam", "email": "sam@storesight.com"}])
    snapshot_doc = {"id": "snap-1", "data": {"kind": "shift_snapshot"}}
    reviewer_doc = {"id": "rs-1", "data": {"kind": "reviewer_shift",
                    "shift_snapshot_id": "snap-1", "reviewer_email": "sam@storesight.com",
                    "rows": [{"jobId": "10", "id": "10"}], "part": 0}}
    # Written first (created_at 1) but stamped later than ours will be.
    racer = {"id": "comp-0", "created_at": 1, "data": {
        "kind": "completion", "shift_snapshot_id": "snap-1",
        "reviewer_email": "sam@storesight.com", "job_id": "10",
        "completed_at": "2999-01-01T00:00:00+00:00"}}
    created = []
    reads = {"completion": 0}

    def fake_list(kind, force=False):
        if kind == "shift_snapshot":
            return [snapshot_doc]
        if kind == "reviewer_shift":
            return [reviewer_doc]
        if kind == "completion":
            reads["completion"] += 1
            return list(created) if reads["completion"] == 1 else [racer, *created]
        return []

    def fake_post(path, json=None):
        if (json or {}).get("data", {}).get("kind") == "completion":
            created.append({"id": "comp-1", "created_at": 2, "data": json["data"]})
            return {"data": {"id": "comp-1"}}
        return {"data": {"id": "other"}}

    deleted = []
    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list)
    monkeypatch.setattr(internal_api, "post", fake_post)
    monkeypatch.setattr(internal_api, "put", lambda path, json=None: {"data": {}})
    monkeypatch.setattr(main, "_try_delete", lambda did: deleted.append(did))
    monkeypatch.setattr(main.bloom, "fetch_prioritized_jobs", lambda *a, **k: [])

    resp = c.post("/api/shifts/my/complete", json={"job_id": "10"})
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["data"]["id"] == "comp-0"
    assert deleted == ["comp-1"]


def test_complete_rechecks_a_stale_count_with_the_per_job_lookup(client, monkeypatch):
    """When the warm feed still shows responses, confirm with the ~0.3s per-job
    count instead of refetching the whole 10-12s feed on the reviewer's click."""
    c, token_file = client
    _as_reviewer(token_file, "sam@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers",
                        lambda: [{"id": "r", "name": "Sam", "email": "sam@storesight.com"}])
    snapshot_doc = {"id": "snap-1", "data": {"kind": "shift_snapshot"}}
    reviewer_doc = {"id": "rs-1", "data": {"kind": "reviewer_shift",
                    "shift_snapshot_id": "snap-1", "reviewer_email": "sam@storesight.com",
                    "rows": [{"jobId": "55", "id": "55"}], "part": 0}}
    created = []
    monkeypatch.setattr(roles, "list_docs_by_kind", lambda kind, force=False: {
        "shift_snapshot": [snapshot_doc], "reviewer_shift": [reviewer_doc],
        "completion": list(created)}.get(kind, []))
    monkeypatch.setattr(internal_api, "post", lambda path, json=None: (
        created.append({"id": "c1", "data": json["data"]})
        if (json or {}).get("data", {}).get("kind") == "completion" else None
    ) or {"data": {"id": "c1"}})
    monkeypatch.setattr(internal_api, "put", lambda path, json=None: {"data": {}})

    uncached_fetches = []

    def feed(*a, use_cache=True, **k):
        if not use_cache:
            uncached_fetches.append(1)
        return [{"jobId": "55", "id": "55", "unreviewedCount": 7}]  # stale

    monkeypatch.setattr(main.bloom, "fetch_prioritized_jobs", feed)
    monkeypatch.setattr(main.bloom, "fetch_job_pending_count", lambda job_id: 0)

    resp = c.post("/api/shifts/my/complete", json={"job_id": "55"})
    assert resp.status_code == 201, resp.get_json()
    assert uncached_fetches == [], "must not refetch the whole feed on a click"


def test_complete_blocked_when_job_still_unreviewed(client, monkeypatch):
    c, token_file = client
    _as_reviewer(token_file, "sam@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(
        roles, "list_reviewers",
        lambda: [{"id": "r", "name": "Sam", "email": "sam@storesight.com"}],
    )
    snapshot_doc = {"id": "snap-1", "data": {"kind": "shift_snapshot"}}
    reviewer_doc = {"id": "rs-1", "data": {"kind": "reviewer_shift",
                    "shift_snapshot_id": "snap-1", "reviewer_email": "sam@storesight.com",
                    "rows": [{"jobId": "55", "id": "55"}], "part": 0}}
    created = []

    def fake_list(kind, force=False):
        if kind == "shift_snapshot":
            return [snapshot_doc]
        if kind == "reviewer_shift":
            return [reviewer_doc]
        if kind == "completion":
            return list(created)
        return []

    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list)
    monkeypatch.setattr(
        internal_api, "post",
        lambda path, json=None: (created.append({"id": "c1", "data": json["data"]}) if (json or {}).get("data", {}).get("kind") == "completion" else None) or {"data": {"id": "c1"}},
    )
    # Bloom still shows 7 unreviewed responses for job 55 → must not complete.
    monkeypatch.setattr(
        main.bloom, "fetch_prioritized_jobs",
        lambda *a, **k: [{"jobId": "55", "id": "55", "unreviewedCount": 7}],
    )

    resp = c.post("/api/shifts/my/complete", json={"job_id": "55"})
    assert resp.status_code == 409, resp.get_json()
    assert resp.get_json()["unreviewed"] == 7
    assert created == []  # nothing recorded


def test_complete_override_bypasses_unreviewed_guard(client, monkeypatch):
    c, token_file = client
    _as_reviewer(token_file, "sam@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(
        roles, "list_reviewers",
        lambda: [{"id": "r", "name": "Sam", "email": "sam@storesight.com"}],
    )
    snapshot_doc = {"id": "snap-1", "data": {"kind": "shift_snapshot"}}
    reviewer_doc = {"id": "rs-1", "data": {"kind": "reviewer_shift",
                    "shift_snapshot_id": "snap-1", "reviewer_email": "sam@storesight.com",
                    "rows": [{"jobId": "55", "id": "55"}], "part": 0}}
    created = []

    def fake_list(kind, force=False):
        if kind == "shift_snapshot":
            return [snapshot_doc]
        if kind == "reviewer_shift":
            return [reviewer_doc]
        if kind == "completion":
            return list(created)
        return []

    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list)
    monkeypatch.setattr(
        internal_api, "post",
        lambda path, json=None: (created.append({"id": "c1", "data": json["data"]}) if (json or {}).get("data", {}).get("kind") == "completion" else None) or {"data": {"id": "c1"}},
    )
    # Job still shows 7 unreviewed, but override=true should record it anyway.
    monkeypatch.setattr(
        main.bloom, "fetch_prioritized_jobs",
        lambda *a, **k: [{"jobId": "55", "id": "55", "unreviewedCount": 7}],
    )

    resp = c.post("/api/shifts/my/complete", json={"job_id": "55", "override": True})
    assert resp.status_code == 201, resp.get_json()
    assert len(created) == 1
    assert created[0]["data"]["overridden"] is True


def test_complete_allowed_when_job_reviewed(client, monkeypatch):
    c, token_file = client
    _as_reviewer(token_file, "sam@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(
        roles, "list_reviewers",
        lambda: [{"id": "r", "name": "Sam", "email": "sam@storesight.com"}],
    )
    snapshot_doc = {"id": "snap-1", "data": {"kind": "shift_snapshot"}}
    reviewer_doc = {"id": "rs-1", "data": {"kind": "reviewer_shift",
                    "shift_snapshot_id": "snap-1", "reviewer_email": "sam@storesight.com",
                    "rows": [{"jobId": "55", "id": "55"}], "part": 0}}
    created = []

    def fake_list(kind, force=False):
        if kind == "shift_snapshot":
            return [snapshot_doc]
        if kind == "reviewer_shift":
            return [reviewer_doc]
        if kind == "completion":
            return list(created)
        return []

    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list)
    monkeypatch.setattr(
        internal_api, "post",
        lambda path, json=None: (created.append({"id": "c1", "data": json["data"]}) if (json or {}).get("data", {}).get("kind") == "completion" else None) or {"data": {"id": "c1"}},
    )
    # Job 55 is gone from the feed (fully reviewed) → completion goes through.
    monkeypatch.setattr(
        main.bloom, "fetch_prioritized_jobs",
        lambda *a, **k: [],
    )

    resp = c.post("/api/shifts/my/complete", json={"job_id": "55"})
    assert resp.status_code == 201, resp.get_json()
    assert len(created) == 1


def test_complete_requires_project_id(client, monkeypatch):
    c, token_file = client
    _as_reviewer(token_file, "sam@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    monkeypatch.setattr(roles, "list_docs_by_kind", lambda kind: [])
    resp = c.post("/api/shifts/my/complete", json={})
    assert resp.status_code == 400


def test_complete_requires_published_snapshot(client, monkeypatch):
    c, token_file = client
    _as_reviewer(token_file, "sam@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    monkeypatch.setattr(roles, "list_docs_by_kind", lambda kind, force=False: [])
    resp = c.post("/api/shifts/my/complete", json={"job_id": "10"})
    assert resp.status_code == 409


def test_complete_refuses_a_job_not_on_the_reviewers_shift(client, monkeypatch):
    """A By-PID group card used to send its PID as the job_id. Nothing is
    recorded for an id that isn't one of the caller's rows — otherwise it's an
    orphan completion credited to the leaderboard."""
    c, token_file = client
    _as_reviewer(token_file, "sam@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers",
                        lambda: [{"id": "r", "name": "Sam", "email": "sam@storesight.com"}])
    snapshot_doc = {"id": "snap-1", "data": {"kind": "shift_snapshot"}}
    reviewer_doc = {"id": "rs-1", "data": {"kind": "reviewer_shift",
                    "shift_snapshot_id": "snap-1", "reviewer_email": "sam@storesight.com",
                    "rows": [{"jobId": "55", "id": "55", "projectId": "900"}], "part": 0}}
    forced_reads = []

    def fake_list(kind, force=False):
        if kind == "reviewer_shift" and force:
            forced_reads.append(1)
        return {"shift_snapshot": [snapshot_doc],
                "reviewer_shift": [reviewer_doc]}.get(kind, [])

    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list)
    posted = []
    monkeypatch.setattr(internal_api, "post",
                        lambda path, json=None: posted.append(json) or {"data": {"id": "x"}})

    resp = c.post("/api/shifts/my/complete", json={"job_id": "900", "override": True})
    assert resp.status_code == 404, resp.get_json()
    assert posted == [], "no completion or leaderboard tally may be written"
    assert forced_reads, "a miss must be confirmed against storage, not the warm cache"


# /api/shifts/my/complete/<pid> — delete


def test_uncomplete_deletes_matching_doc(client, monkeypatch):
    c, token_file = client
    _as_reviewer(token_file, "sam@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])

    existing = [{
        "id": "comp-1",
        "data": {
            "kind": "completion",
            "reviewer_email": "sam@storesight.com",
            "project_id": "10",
            "shift_snapshot_id": "snap-1",
        },
    }]
    snapshot = [{"id": "snap-1", "data": {"kind": "shift_snapshot", "assignments": {}}}]
    reviewer_shift = [{"id": "rs-1", "data": {"kind": "reviewer_shift",
                       "shift_snapshot_id": "snap-1", "reviewer_email": "sam@storesight.com",
                       "rows": [{"jobId": "10", "id": "10"}], "part": 0}}]

    def fake_list(kind, force=False):
        if kind == "shift_snapshot":
            return snapshot
        if kind == "reviewer_shift":
            return reviewer_shift
        return existing

    deleted_paths = []

    def fake_delete(path):
        deleted_paths.append(path)

    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list)
    monkeypatch.setattr(internal_api, "delete", fake_delete)

    resp = c.delete("/api/shifts/my/complete/10")
    assert resp.status_code == 200
    assert deleted_paths == ["/api/storage/qc-shift-assignments/comp-1"]


# /api/shifts/completions — admin reset


def test_list_completions_requires_admin(client, monkeypatch):
    c, token_file = client
    _as_reviewer(token_file, "sam@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    resp = c.get("/api/shifts/completions")
    assert resp.status_code == 403


def test_list_completions_returns_all_for_current_snapshot(client, monkeypatch):
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])

    completions = [
        {
            "id": "c1",
            "data": {
                "kind": "completion",
                "shift_snapshot_id": "snap-1",
                "project_id": "10",
                "reviewer_email": "sam@storesight.com",
                "completed_at": "2026-04-21T01:00:00+00:00",
            },
        },
        {
            "id": "c2",
            "data": {
                "kind": "completion",
                "shift_snapshot_id": "snap-OLD",
                "project_id": "99",
                "reviewer_email": "sam@storesight.com",
            },
        },
    ]
    snapshot = [{"id": "snap-1", "data": {"kind": "shift_snapshot", "assignments": {}}}]
    reviewer_shift = [{"id": "rs-1", "data": {"kind": "reviewer_shift",
                       "shift_snapshot_id": "snap-1", "reviewer_email": "sam@storesight.com",
                       "rows": [{"jobId": "10", "id": "10"}], "part": 0}}]

    def fake_list(kind, force=False):
        if kind == "shift_snapshot":
            return snapshot
        if kind == "reviewer_shift":
            return reviewer_shift
        return completions

    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list)

    resp = c.get("/api/shifts/completions")
    assert resp.status_code == 200
    body = resp.get_json()["data"]
    assert body["snapshot_id"] == "snap-1"
    assert [c["project_id"] for c in body["completions"]] == ["10"]


def test_overview_returns_per_reviewer_progress(client, monkeypatch):
    """Live check-in view: one card per reviewer with total/completed/pending."""
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(
        roles,
        "list_reviewers",
        lambda: [
            {"id": "r1", "name": "Sam", "email": "sam@storesight.com"},
            {"id": "r2", "name": "Alex", "email": "alex@storesight.com"},
        ],
    )

    snapshot = {
        "id": "snap-1",
        "data": {
            "kind": "shift_snapshot",
            "published_at": _today_published_at(),
            "reviewer_emails": ["alex@storesight.com", "sam@storesight.com"],
        },
    }
    reviewer_docs = [
        {
            "id": "rs-sam",
            "data": {
                "kind": "reviewer_shift",
                "shift_snapshot_id": "snap-1",
                "reviewer_email": "sam@storesight.com",
                "rows": [
                    {"id": "1", "projectId": "10", "priority": 1},
                    {"id": "2", "projectId": "20", "priority": 5},
                    {"id": "3", "projectId": "30", "priority": 9},
                ],
            },
        },
        {
            "id": "rs-alex",
            "data": {
                "kind": "reviewer_shift",
                "shift_snapshot_id": "snap-1",
                "reviewer_email": "alex@storesight.com",
                "rows": [
                    {"id": "4", "projectId": "40", "priority": 2},
                    {"id": "5", "projectId": "50", "priority": 7},
                ],
            },
        },
    ]
    completions = [
        {
            "id": "comp-1",
            "data": {
                "kind": "completion",
                "shift_snapshot_id": "snap-1",
                "reviewer_email": "sam@storesight.com",
                "job_id": "1",
                "project_id": "10",
                "completed_at": "2026-04-22T01:00:00+00:00",
            },
        },
        {
            "id": "comp-2",
            "data": {
                "kind": "completion",
                "shift_snapshot_id": "snap-1",
                "reviewer_email": "sam@storesight.com",
                "job_id": "2",
                "project_id": "20",
                "completed_at": "2026-04-22T01:30:00+00:00",
            },
        },
    ]

    def fake_list(kind, force=False):
        if kind == "shift_snapshot":
            return [snapshot]
        if kind == "reviewer_shift":
            return reviewer_docs
        if kind == "completion":
            return completions
        return []

    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list)

    resp = c.get("/api/shifts/overview")
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()["data"]
    assert body["snapshot_id"] == "snap-1"
    assert body["published_at"] == _today_published_at()

    # Reviewers sorted by total desc — Sam has 3, Alex has 2.
    reviewers = body["reviewers"]
    assert [r["email"] for r in reviewers] == ["sam@storesight.com", "alex@storesight.com"]

    sam = reviewers[0]
    assert sam == {
        "email": "sam@storesight.com",
        "name": "Sam",
        "color": None,
        "total": 3,
        "completed": 2,
        "pending": 1,
        "first_priority": 1,
        "last_priority": 9,
    }

    alex = reviewers[1]
    assert alex["total"] == 2
    assert alex["completed"] == 0
    assert alex["pending"] == 2
    assert alex["name"] == "Alex"


def test_overview_returns_empty_when_no_snapshot(client, monkeypatch):
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    monkeypatch.setattr(roles, "list_docs_by_kind", lambda kind: [])
    resp = c.get("/api/shifts/overview")
    assert resp.status_code == 200
    body = resp.get_json()["data"]
    assert body == {"snapshot_id": None, "reviewers": []}


def test_overview_requires_admin(client, monkeypatch):
    c, token_file = client
    _as_reviewer(token_file, "nobody@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    resp = c.get("/api/shifts/overview")
    assert resp.status_code == 403


def test_overview_dedupes_duplicate_rows(client, monkeypatch):
    """Belt-and-suspenders: if a refill race ever writes the same job twice,
    the overview still counts it once (read-side dedupe), so totals never
    inflate the way they did before."""
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(
        roles, "list_reviewers",
        lambda: [{"id": "r1", "name": "Sam", "email": "sam@storesight.com"}],
    )
    snapshot = {"id": "snap-1", "data": {"kind": "shift_snapshot",
                "reviewer_emails": ["sam@storesight.com"]}}
    # Two docs (a duplicate "part 1") carrying the SAME two jobs.
    dup = lambda part: {"id": f"rs-{part}", "data": {"kind": "reviewer_shift",
        "shift_snapshot_id": "snap-1", "reviewer_email": "sam@storesight.com",
        "part": part, "rows": [{"jobId": "A", "projectId": "10"},
                               {"jobId": "B", "projectId": "20"}]}}

    def fake_list(kind, force=False):
        if kind == "shift_snapshot":
            return [snapshot]
        if kind == "reviewer_shift":
            return [dup(0), dup(1)]  # 4 rows total, but only 2 unique jobs
        return []

    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list)
    resp = c.get("/api/shifts/overview")
    assert resp.status_code == 200, resp.get_json()
    sam = resp.get_json()["data"]["reviewers"][0]
    assert sam["total"] == 2  # deduped — not 4


def test_overview_counts_only_checkmarked_as_done(client, monkeypatch):
    """The checkmark is the single source of truth: a job reviewed but NOT
    checked off (0 live unreviewed) still counts as pending in the overview —
    it does not auto-complete. Only explicit completions count."""
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(
        roles, "list_reviewers",
        lambda: [{"id": "r1", "name": "Sam", "email": "sam@storesight.com"}],
    )
    snapshot = {"id": "snap-1", "data": {"kind": "shift_snapshot",
                "reviewer_emails": ["sam@storesight.com"]}}
    reviewer_doc = {"id": "rs-1", "data": {"kind": "reviewer_shift",
                    "shift_snapshot_id": "snap-1", "reviewer_email": "sam@storesight.com",
                    "rows": [
                        {"jobId": "A", "projectId": "10", "priority": 1},  # checked off
                        {"jobId": "B", "projectId": "20", "priority": 2},  # reviewed, NOT checked
                        {"jobId": "C", "projectId": "30", "priority": 3},  # still has work
                    ]}}
    completion = {"id": "c1", "data": {"kind": "completion", "reviewer_email": "sam@storesight.com",
                  "job_id": "A", "shift_snapshot_id": "snap-1", "completed_at": "x"}}

    def fake_list(kind, force=False):
        if kind == "shift_snapshot":
            return [snapshot]
        if kind == "reviewer_shift":
            return [reviewer_doc]
        if kind == "completion":
            return [completion]
        return []

    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list)
    monkeypatch.setattr(
        main.bloom, "fetch_prioritized_jobs",
        lambda *a, **k: [{"jobId": "C", "unreviewedCount": 5}],
    )

    resp = c.get("/api/shifts/overview")
    assert resp.status_code == 200, resp.get_json()
    sam = resp.get_json()["data"]["reviewers"][0]
    # Only A is checked off. B (reviewed, no checkmark) and C are both pending.
    assert sam["total"] == 3
    assert sam["completed"] == 1
    assert sam["pending"] == 2


# /api/shifts/leaderboard — weekly standings


def test_leaderboard_merges_duplicate_tally_docs(client, monkeypatch):
    """A reviewer with two tally docs for the same week (race) appears ONCE,
    with jobs and responses summed."""
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(
        roles, "list_reviewers",
        lambda: [{"id": "r1", "name": "Eli", "email": "eli@storesight.com"}],
    )
    import datetime as _dt
    wk = main._iso_week_key(_dt.datetime.now(_dt.timezone.utc))
    day = _dt.datetime.now(_dt.timezone.utc).date().isoformat()
    tallies = [
        {"id": "t1", "data": {"kind": "review_tally", "reviewer_email": "eli@storesight.com",
                              "week": wk, "total": 142, "days": {day: 142},
                              "resp_total": 0, "resp_days": {}}},
        {"id": "t2", "data": {"kind": "review_tally", "reviewer_email": "eli@storesight.com",
                              "week": wk, "total": 46, "days": {day: 46},
                              "resp_total": 42, "resp_days": {day: 42}}},
    ]
    monkeypatch.setattr(roles, "list_docs_by_kind",
                        lambda kind, force=False: tallies if kind == "review_tally" else [])
    resp = c.get("/api/shifts/leaderboard")
    assert resp.status_code == 200, resp.get_json()
    revs = resp.get_json()["data"]["reviewers"]
    assert len(revs) == 1  # merged, not two Elijah rows
    assert revs[0]["total"] == 188 and revs[0]["responses"] == 42


def test_leaderboard_aggregates_current_week(client, monkeypatch):
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(
        roles, "list_reviewers",
        lambda: [
            {"id": "r1", "name": "Sam", "email": "sam@storesight.com", "color": "#7554c2"},
            {"id": "r2", "name": "Alex", "email": "alex@storesight.com", "color": "#00b8a3"},
        ],
    )
    import datetime as _dt
    now = _dt.datetime.now(_dt.timezone.utc)
    this_week = main._iso_week_key(now)
    last_week = main._iso_week_key(now - _dt.timedelta(days=7))
    day_today = now.date().isoformat()
    tallies = [
        {"id": "t1", "data": {"kind": "review_tally", "reviewer_email": "sam@storesight.com",
                              "week": this_week, "total": 9, "days": {day_today: 9}}},
        {"id": "t2", "data": {"kind": "review_tally", "reviewer_email": "alex@storesight.com",
                              "week": this_week, "total": 4, "days": {day_today: 4}}},
        # Last week's tally must be ignored.
        {"id": "t3", "data": {"kind": "review_tally", "reviewer_email": "alex@storesight.com",
                              "week": last_week, "total": 99, "days": {}}},
    ]
    monkeypatch.setattr(
        roles, "list_docs_by_kind",
        lambda kind, force=False: tallies if kind == "review_tally" else [],
    )

    resp = c.get("/api/shifts/leaderboard")
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()["data"]
    assert body["week"] == this_week
    assert body["team_total"] == 13  # 9 + 4, last week excluded
    # Sorted by total desc — Sam first.
    assert [r["email"] for r in body["reviewers"]] == ["sam@storesight.com", "alex@storesight.com"]
    sam = body["reviewers"][0]
    assert sam["total"] == 9 and sam["color"] == "#7554c2" and sam["name"] == "Sam"
    assert len(sam["days"]) == 7  # Mon–Sun breakdown


def test_leaderboard_month_sums_days_across_weeks(client, monkeypatch):
    """The monthly tab sums per-day counts inside the month: a week tally that
    straddles the month boundary only contributes its in-month days, and
    weeks from other months drop out entirely."""
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(
        roles, "list_reviewers",
        lambda: [{"id": "r1", "name": "Sam", "email": "sam@storesight.com"}],
    )
    tallies = [
        # 2026-W40 runs Mon Sep 28 – Sun Oct 4: only Oct 1–2 count for October.
        {"id": "t1", "data": {"kind": "review_tally", "reviewer_email": "sam@storesight.com",
                              "week": "2026-W40", "total": 10,
                              "days": {"2026-09-29": 6, "2026-10-01": 3, "2026-10-02": 1},
                              "resp_total": 100,
                              "resp_days": {"2026-09-29": 60, "2026-10-01": 30, "2026-10-02": 10}}},
        {"id": "t2", "data": {"kind": "review_tally", "reviewer_email": "sam@storesight.com",
                              "week": "2026-W41", "total": 5, "days": {"2026-10-06": 5},
                              "resp_total": 50, "resp_days": {"2026-10-06": 50}}},
        # Another reviewer active only in September must not appear in October.
        {"id": "t3", "data": {"kind": "review_tally", "reviewer_email": "alex@storesight.com",
                              "week": "2026-W39", "total": 7, "days": {"2026-09-22": 7}}},
    ]
    monkeypatch.setattr(roles, "list_docs_by_kind",
                        lambda kind, force=False: tallies if kind == "review_tally" else [])

    resp = c.get("/api/shifts/leaderboard?period=month&month=2026-10")
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()["data"]
    assert body["period"] == "month" and body["month"] == "2026-10"
    assert len(body["day_labels"]) == 31 and len(body["totals_by_day"]) == 31
    assert [r["email"] for r in body["reviewers"]] == ["sam@storesight.com"]
    sam = body["reviewers"][0]
    assert sam["total"] == 9 and sam["responses"] == 90  # 3+1+5, 30+10+50
    assert sam["days"][0] == 3 and sam["days"][5] == 5
    assert body["best_day"] == 5  # Oct 6

    sept = c.get("/api/shifts/leaderboard?period=month&month=2026-09").get_json()["data"]
    assert len(sept["day_labels"]) == 30
    assert {r["email"]: r["total"] for r in sept["reviewers"]} == {
        "sam@storesight.com": 6, "alex@storesight.com": 7,
    }


def test_leaderboard_rejects_bad_period_and_month(client, monkeypatch):
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    monkeypatch.setattr(roles, "list_docs_by_kind", lambda kind, force=False: [])
    assert c.get("/api/shifts/leaderboard?period=year").status_code == 400
    assert c.get("/api/shifts/leaderboard?period=month&month=2026-13").status_code == 400
    assert c.get("/api/shifts/leaderboard?period=month&month=oct").status_code == 400


def test_leaderboard_requires_admin(client, monkeypatch):
    c, token_file = client
    _as_reviewer(token_file, "nobody@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    resp = c.get("/api/shifts/leaderboard")
    assert resp.status_code == 403


def test_record_review_event_creates_then_increments(monkeypatch):
    """First review of the week creates the tally doc; the next increments it."""
    store = []

    def fake_list(kind, force=False):
        return list(store) if kind == "review_tally" else []

    def fake_post(path, json=None):
        doc = {"id": f"t{len(store)+1}", "data": json["data"]}
        store.append(doc)
        return {"data": {"id": doc["id"]}}

    puts = []

    def fake_put(path, json=None):
        puts.append(json["data"])
        # reflect into store so a later read sees the new total
        did = path.rsplit("/", 1)[-1]
        for d in store:
            if d["id"] == did:
                d["data"] = json["data"]
        return {"data": {}}

    monkeypatch.setattr(main.roles, "list_docs_by_kind", fake_list)
    monkeypatch.setattr(main.internal_api, "post", fake_post)
    monkeypatch.setattr(main.internal_api, "put", fake_put)

    iso = "2026-06-25T12:00:00+00:00"
    main._record_review_event("sam@storesight.com", iso, responses=7)
    assert len(store) == 1 and store[0]["data"]["total"] == 1
    assert store[0]["data"]["resp_total"] == 7  # responses tracked too

    main._record_review_event("sam@storesight.com", iso, responses=3)
    assert puts and puts[-1]["total"] == 2
    assert puts[-1]["days"]["2026-06-25"] == 2
    assert puts[-1]["resp_total"] == 10  # 7 + 3 responses
    assert puts[-1]["resp_days"]["2026-06-25"] == 10


def _setup_clear_scenario(monkeypatch):
    """Current shift has 2 reviewers, each with 2 rows, 1 completion on sam."""
    snapshot = {
        "id": "snap-1",
        "data": {
            "kind": "shift_snapshot",
            "published_at": "2026-04-22T00:00:00+00:00",
            "reviewer_emails": ["alex@storesight.com", "sam@storesight.com"],
        },
    }
    reviewer_docs = [
        {
            "id": "rs-sam",
            "data": {
                "kind": "reviewer_shift",
                "shift_snapshot_id": "snap-1",
                "reviewer_email": "sam@storesight.com",
                "rows": [
                    {"id": "1", "projectId": "10"},
                    {"id": "2", "projectId": "20"},
                ],
            },
        },
        {
            "id": "rs-alex",
            "data": {
                "kind": "reviewer_shift",
                "shift_snapshot_id": "snap-1",
                "reviewer_email": "alex@storesight.com",
                "rows": [
                    {"id": "3", "projectId": "30"},
                    {"id": "4", "projectId": "40"},
                ],
            },
        },
    ]
    completions = [
        {
            "id": "comp-1",
            "data": {
                "kind": "completion",
                "shift_snapshot_id": "snap-1",
                "reviewer_email": "sam@storesight.com",
                # Completions key off the row's job id (id "1" → projectId "10").
                "job_id": "1",
                "project_id": "10",
                "completed_at": "2026-04-22T01:00:00+00:00",
            },
        },
    ]

    def fake_list(kind, force=False):
        if kind == "shift_snapshot":
            return [snapshot]
        if kind == "reviewer_shift":
            return list(reviewer_docs)
        if kind == "completion":
            return list(completions)
        return []

    deletes = []
    puts = []

    def fake_delete(path):
        deletes.append(path)

    def fake_put(path, json=None):
        puts.append({"path": path, "data": json["data"]})
        return {"data": {"id": path.rsplit("/", 1)[-1]}}

    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list)
    monkeypatch.setattr(internal_api, "delete", fake_delete)
    monkeypatch.setattr(internal_api, "put", fake_put)
    return deletes, puts


def test_clear_all_deletes_reviewer_shifts_and_completions(client, monkeypatch):
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    deletes, puts = _setup_clear_scenario(monkeypatch)

    resp = c.post("/api/shifts/clear", json={"mode": "all"})
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()["data"]
    assert body["mode"] == "all"
    assert body["cleared_rows"] == 4  # 2 + 2 rows across both reviewers
    assert body["cleared_completions"] == 1

    # Both reviewer_shift docs + the completion doc deleted; no PUTs.
    assert puts == []
    assert "/api/storage/qc-shift-assignments/rs-sam" in deletes
    assert "/api/storage/qc-shift-assignments/rs-alex" in deletes
    assert "/api/storage/qc-shift-assignments/comp-1" in deletes


def test_clear_scoped_to_one_reviewer_keeps_shift_live(client, monkeypatch):
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    deletes, puts = _setup_clear_scenario(monkeypatch)

    resp = c.post(
        "/api/shifts/clear",
        json={"mode": "all", "reviewer_email": "sam@storesight.com"},
    )
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()["data"]
    assert body["cleared_rows"] == 2  # only sam's two rows
    assert body["cleared_completions"] == 1  # only sam's completion

    # Sam's docs gone; Alex untouched; snapshot NOT deleted (shift stays live).
    assert "/api/storage/qc-shift-assignments/rs-sam" in deletes
    assert "/api/storage/qc-shift-assignments/comp-1" in deletes
    assert "/api/storage/qc-shift-assignments/rs-alex" not in deletes
    assert "/api/storage/qc-shift-assignments/snap-1" not in deletes


def test_clear_active_emptying_all_rows_ends_the_shift(client, monkeypatch):
    """Regression: a global surgical clear that empties every reviewer's rows
    must delete the snapshot too, not leave a zombie that _latest_snapshot
    rejects (which surfaced to users as 'no active shift' with no recovery)."""
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])

    # No completions, so a 'clear active' (drop pending, keep done) drops EVERY
    # row from both reviewers, leaving the snapshot with nothing assigned.
    snapshot = {"id": "snap-1", "data": {"kind": "shift_snapshot",
                "reviewer_emails": ["alex@storesight.com", "sam@storesight.com"]}}
    reviewer_docs = [
        {"id": "rs-sam", "data": {"kind": "reviewer_shift", "shift_snapshot_id": "snap-1",
                                  "reviewer_email": "sam@storesight.com",
                                  "rows": [{"id": "1", "projectId": "10"}]}},
        {"id": "rs-alex", "data": {"kind": "reviewer_shift", "shift_snapshot_id": "snap-1",
                                   "reviewer_email": "alex@storesight.com",
                                   "rows": [{"id": "2", "projectId": "20"}]}},
    ]
    # Stateful store so the post-clear force=True re-read reflects the deletions.
    store = {"shift_snapshot": [snapshot], "reviewer_shift": list(reviewer_docs)}
    deletes = []

    def fake_list(kind, force=False):
        return list(store.get(kind, []))

    def fake_delete(path):
        doc_id = path.rsplit("/", 1)[-1]
        deletes.append(path)
        for kind in store:
            store[kind] = [d for d in store[kind] if d["id"] != doc_id]

    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list)
    monkeypatch.setattr(internal_api, "delete", fake_delete)
    monkeypatch.setattr(internal_api, "put", lambda path, json=None: {"data": {}})

    resp = c.post("/api/shifts/clear", json={"mode": "active"})
    assert resp.status_code == 200, resp.get_json()

    # Both empty reviewer docs deleted AND the now-empty snapshot ended.
    assert "/api/storage/qc-shift-assignments/rs-sam" in deletes
    assert "/api/storage/qc-shift-assignments/rs-alex" in deletes
    assert "/api/storage/qc-shift-assignments/snap-1" in deletes


def test_clear_active_keeps_only_completed_rows(client, monkeypatch):
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    deletes, puts = _setup_clear_scenario(monkeypatch)

    resp = c.post("/api/shifts/clear", json={"mode": "active"})
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()["data"]
    # Sam: 1 active removed (projectId 20); Alex: 2 active removed.
    assert body["cleared_rows"] == 3
    # Completion marks are preserved.
    assert body["cleared_completions"] == 0

    # Sam's doc is rewritten with only the completed row (project 10).
    sam_put = next(p for p in puts if p["path"].endswith("/rs-sam"))
    assert [r["projectId"] for r in sam_put["data"]["rows"]] == ["10"]
    # Alex had no completions, so their doc is deleted outright.
    assert "/api/storage/qc-shift-assignments/rs-alex" in deletes
    # Completion doc stays.
    assert "/api/storage/qc-shift-assignments/comp-1" not in deletes


def test_clear_completed_drops_completed_rows_and_completion_docs(client, monkeypatch):
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    deletes, puts = _setup_clear_scenario(monkeypatch)

    resp = c.post("/api/shifts/clear", json={"mode": "completed"})
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()["data"]
    # Only Sam had a completed row (project 10).
    assert body["cleared_rows"] == 1
    assert body["cleared_completions"] == 1

    # Sam's doc is rewritten without the completed row.
    sam_put = next(p for p in puts if p["path"].endswith("/rs-sam"))
    assert [r["projectId"] for r in sam_put["data"]["rows"]] == ["20"]
    # Completion doc is deleted.
    assert "/api/storage/qc-shift-assignments/comp-1" in deletes


def test_clear_requires_admin(client, monkeypatch):
    c, token_file = client
    _as_reviewer(token_file, "nobody@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    resp = c.post("/api/shifts/clear", json={"mode": "all"})
    assert resp.status_code == 403


def test_clear_rejects_bad_mode(client, monkeypatch):
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    resp = c.post("/api/shifts/clear", json={"mode": "bogus"})
    assert resp.status_code == 400


def test_clear_noop_when_no_snapshot(client, monkeypatch):
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    monkeypatch.setattr(roles, "list_docs_by_kind", lambda kind: [])
    resp = c.post("/api/shifts/clear", json={"mode": "all"})
    assert resp.status_code == 200
    body = resp.get_json()["data"]
    assert body == {"mode": "all", "cleared_rows": 0, "cleared_completions": 0}


def test_reset_completions_requires_admin(client, monkeypatch):
    c, token_file = client
    _as_reviewer(token_file, "sam@storesight.com")
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    resp = c.delete("/api/shifts/completions")
    assert resp.status_code == 403


def test_reset_completions_wipes_current_snapshot(client, monkeypatch):
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])

    completions = [
        {"id": "c1", "data": {"kind": "completion", "shift_snapshot_id": "snap-1", "project_id": "10"}},
        {"id": "c2", "data": {"kind": "completion", "shift_snapshot_id": "snap-1", "project_id": "20"}},
        {"id": "c3", "data": {"kind": "completion", "shift_snapshot_id": "snap-OLD", "project_id": "99"}},
    ]
    snapshot = [{"id": "snap-1", "data": {"kind": "shift_snapshot", "assignments": {}}}]
    reviewer_shift = [{"id": "rs-1", "data": {"kind": "reviewer_shift",
                       "shift_snapshot_id": "snap-1", "reviewer_email": "sam@storesight.com",
                       "rows": [{"jobId": "10", "id": "10"}], "part": 0}}]

    def fake_list(kind, force=False):
        if kind == "shift_snapshot":
            return snapshot
        if kind == "reviewer_shift":
            return reviewer_shift
        return completions

    deleted = []
    monkeypatch.setattr(roles, "list_docs_by_kind", fake_list)
    monkeypatch.setattr(internal_api, "delete", lambda path: deleted.append(path))

    resp = c.delete("/api/shifts/completions")
    assert resp.status_code == 200
    assert resp.get_json()["data"]["deleted"] == 2
    assert all("snap-OLD" not in p for p in deleted)


# ---------------------------------------------------------------------------
# No job may sit in two reviewers' queues at once.
#
# The backend dedup is a safety net behind the composer's own filtering, so it
# only ever fires when something upstream is already wrong — which is exactly
# why it needs a test. It was added as a bug fix (32ef0cc) and nothing asserted
# it afterwards, so a later change could have quietly removed it with the whole
# suite still green.
# ---------------------------------------------------------------------------


def _publish_capture(monkeypatch):
    """Publish with storage stubbed; returns the list of written docs."""
    published_docs = []

    def fake_post(path, json=None):
        doc_id = f"doc-{len(published_docs) + 1}"
        published_docs.append({"id": doc_id, "data": json["data"]})
        return {"data": {"id": doc_id}}

    monkeypatch.setattr(internal_api, "post", fake_post)
    monkeypatch.setattr(
        roles, "list_docs_by_kind",
        lambda kind, force=False: [
            d for d in reversed(published_docs)
            if (d["data"] or {}).get("kind") == kind
        ],
    )
    return published_docs


def _rows_by_reviewer(published_docs):
    out = {}
    for d in published_docs:
        data = d["data"]
        if data.get("kind") != "reviewer_shift":
            continue
        out.setdefault(data["reviewer_email"], []).extend(
            str(r.get("jobId") or r.get("id") or "") for r in data.get("rows") or []
        )
    return out


def test_publish_never_gives_one_job_to_two_reviewers(client, monkeypatch):
    """The same job sent for two reviewers must land in exactly one queue."""
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    published_docs = _publish_capture(monkeypatch)

    shared = {"id": "99", "jobId": "99", "projectId": "10", "name": "Shared",
              "unreviewedCount": 5}
    resp = c.post("/api/shifts/publish", json={"assignments": {
        "sam@storesight.com": [shared, {"id": "1", "jobId": "1", "name": "A",
                                        "unreviewedCount": 1}],
        "alex@storesight.com": [shared, {"id": "2", "jobId": "2", "name": "B",
                                         "unreviewedCount": 1}],
    }})
    assert resp.status_code == 201, resp.get_json()

    by_reviewer = _rows_by_reviewer(published_docs)
    holders = [who for who, jobs in by_reviewer.items() if "99" in jobs]
    assert len(holders) == 1, f"job 99 landed in {len(holders)} queues: {holders}"
    # Alphabetically first wins, so the outcome is deterministic rather than
    # depending on dict ordering.
    assert holders == ["alex@storesight.com"]
    # Neither reviewer loses the work that was only theirs.
    assert "1" in by_reviewer["sam@storesight.com"]
    assert "2" in by_reviewer["alex@storesight.com"]


def test_publish_has_no_duplicate_jobs_anywhere(client, monkeypatch):
    """Across every reviewer, each job key appears exactly once."""
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    published_docs = _publish_capture(monkeypatch)

    def job(n):
        return {"id": str(n), "jobId": str(n), "name": f"Job {n}", "unreviewedCount": 2}

    resp = c.post("/api/shifts/publish", json={"assignments": {
        "sam@storesight.com": [job(1), job(2), job(3)],
        "alex@storesight.com": [job(3), job(4)],          # 3 overlaps
        "kim@storesight.com": [job(1), job(4), job(5)],   # 1 and 4 overlap
    }})
    assert resp.status_code == 201, resp.get_json()

    all_jobs = [j for jobs in _rows_by_reviewer(published_docs).values() for j in jobs]
    assert len(all_jobs) == len(set(all_jobs)), (
        f"duplicate assignments: {sorted(all_jobs)}"
    )
    # Nothing is dropped either — all five distinct jobs are still assigned.
    assert set(all_jobs) == {"1", "2", "3", "4", "5"}



def test_aged_submissions_split_into_age_buckets(monkeypatch):
    """Aged work is bucketed 2-3 / 4-5 / 6+ Central calendar days, and anything
    younger that the loose server-side date bound lets through is dropped."""
    bloom.clear_cache()
    today = datetime.datetime.now(bloom._AGE_TZ).date()

    def days_ago(n):
        # Noon Central n calendar days back — its age is exactly n.
        d = today - datetime.timedelta(days=n)
        noon = datetime.datetime(d.year, d.month, d.day, 12, tzinfo=bloom._AGE_TZ)
        return noon.astimezone(datetime.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")

    monkeypatch.setattr(internal_api, "get", _feed_with_responsegroups([], [
        _rg(10, days_ago(1)),   # not aged yet
        _rg(10, days_ago(2)),
        _rg(10, days_ago(3)),
        _rg(10, days_ago(4)),
        _rg(10, days_ago(9)),
        _rg(20, days_ago(1)),   # only too-young work — job not aged at all
    ]))

    aged = bloom.fetch_aged_submissions()
    assert aged["10"]["count"] == 4
    assert aged["10"]["buckets"] == {"2-3": 2, "4-5": 1, "6+": 1}
    assert "20" not in aged


def test_submission_age_counts_central_calendar_days():
    """FA-web counts days by Central calendar date, not 24-hour periods: 11 PM
    Central yesterday is one day old at 1 AM today, only two hours later."""
    tz = bloom._AGE_TZ
    now = datetime.datetime(2026, 9, 23, 1, 0, tzinfo=tz)
    assert bloom.submission_age_days(datetime.datetime(2026, 9, 22, 23, 0, tzinfo=tz), now) == 1
    assert bloom.submission_age_days(datetime.datetime(2026, 9, 21, 1, 30, tzinfo=tz), now) == 2
    # A UTC timestamp past midnight UTC but still the evening before in Central.
    utc = datetime.datetime(2026, 9, 21, 3, 0, tzinfo=datetime.timezone.utc)   # 10 PM CDT Sep 20
    assert bloom.submission_age_days(utc, now) == 3


def test_an_admin_top_up_keeps_the_reviewers_allotment(client, monkeypatch):
    """Adding 3 jobs to a reviewer down to their last few used to stamp 3 as
    their batch_size, so every later refill for the shift was 3 jobs."""
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers", lambda: [])
    docs = [
        {"id": "snap-1", "data": {"kind": "shift_snapshot", "published_at": _today_published_at(),
                                  "reviewer_emails": ["sam@storesight.com"]}},
        {"id": "rs-1", "data": {"kind": "reviewer_shift", "shift_snapshot_id": "snap-1",
                                "reviewer_email": "sam@storesight.com", "batch_size": 20, "part": 0,
                                "rows": [{"jobId": "J1", "id": "J1", "projectId": "P1", "unreviewedCount": 2}]}},
    ]

    def fake_post(path, json=None):
        docs.append({"id": f"doc-{len(docs) + 1}", "data": json["data"]})
        return {"data": {"id": docs[-1]["id"]}}
    monkeypatch.setattr(internal_api, "post", fake_post)
    monkeypatch.setattr(internal_api, "put", lambda path, json=None: {"data": {}})
    monkeypatch.setattr(internal_api, "delete", lambda path: {"data": {}})
    monkeypatch.setattr(roles, "list_docs_by_kind", lambda kind, force=False: [
        d for d in docs if d["data"].get("kind") == kind])

    picks = [{"jobId": j, "id": j, "projectId": f"P{j}", "name": j, "unreviewedCount": 3}
             for j in ("J2", "J3", "J4")]
    resp = c.post("/api/shifts/publish", json={"assignments": {"sam@storesight.com": picks}})
    assert resp.status_code in (200, 201), resp.get_json()
    written = [d["data"] for d in docs[2:] if d["data"].get("kind") == "reviewer_shift"]
    assert written and all(d["batch_size"] == 20 for d in written)


def test_team_jobs_list_matches_my_tasks_and_the_overview(client, monkeypatch):
    """The detail list hid a job at 0 live (or missing from the feed) unless
    checked off, while My Tasks and the overview still counted it pending."""
    c, token_file = client
    _as_admin(token_file)
    monkeypatch.setattr(roles, "list_admins", lambda: [])
    monkeypatch.setattr(roles, "list_reviewers",
                        lambda: [{"id": "r1", "name": "Sam", "email": "sam@storesight.com"}])
    snapshot = {"id": "snap-1", "data": {"kind": "shift_snapshot", "published_at": _today_published_at(),
                "reviewer_emails": ["sam@storesight.com"]}}
    reviewer_doc = {"id": "rs-1", "data": {"kind": "reviewer_shift",
                    "shift_snapshot_id": "snap-1", "reviewer_email": "sam@storesight.com",
                    "rows": [
                        {"jobId": "B", "projectId": "20", "unreviewedCount": 4},  # 0 live, not checked
                        {"jobId": "D", "projectId": "40", "unreviewedCount": 6},  # gone from the feed
                        {"jobId": "C", "projectId": "30", "unreviewedCount": 1},
                    ]}}
    monkeypatch.setattr(roles, "list_docs_by_kind", lambda kind, force=False: {
        "shift_snapshot": [snapshot], "reviewer_shift": [reviewer_doc]}.get(kind, []))
    monkeypatch.setattr(main.bloom, "fetch_prioritized_jobs", lambda *a, **k: [
        {"jobId": "B", "unreviewedCount": 0}, {"jobId": "C", "unreviewedCount": 5}])

    jobs = c.get("/api/shifts/jobs").get_json()["data"]["jobs_by_reviewer"][0]["jobs"]
    by_id = {j["jobId"]: j for j in jobs}
    assert set(by_id) == {"B", "C", "D"}
    assert by_id["D"]["unreviewedCount"] == 6, "missing from the feed keeps its stored count"
    assert by_id["C"]["unreviewedCount"] == 5
    overview = c.get("/api/shifts/overview").get_json()["data"]["reviewers"][0]
    assert overview["pending"] == len(jobs)
