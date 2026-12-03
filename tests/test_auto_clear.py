"""The scheduled end-of-day clear.

Exists as its own endpoint rather than pointing Cloud Scheduler at
/api/shifts/clear, which takes a `mode` — a scheduled caller must not be able to
reach mode="reset" (deletes every shift across all time) or scope a clear to a
single reviewer.
"""

import datetime
import os
from zoneinfo import ZoneInfo

import jwt
import pytest

os.environ["LOCAL_DEV"] = "1"

import main  # noqa: E402
import roles  # noqa: E402
from main import app  # noqa: E402


@pytest.fixture
def client(tmp_path, monkeypatch):
    """Signed in as the root admin via the LOCAL_DEV dev-token path."""
    token_dir = tmp_path / ".storesight"
    token_dir.mkdir()
    token_file = token_dir / "dev-token"
    now = datetime.datetime.now(datetime.timezone.utc)
    token_file.write_text(jwt.encode(
        {"email": roles.ROOT_ADMIN_EMAIL, "name": "Admin",
         "iat": now, "exp": now + datetime.timedelta(hours=8)},
        "irrelevant", algorithm="HS256"))
    monkeypatch.setattr("main._dev_token_path", lambda: token_file)
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


def _today_iso():
    now = datetime.datetime.now(ZoneInfo("America/Chicago")).replace(hour=12, minute=0)
    return now.astimezone(datetime.timezone.utc).isoformat()


@pytest.fixture
def shift(monkeypatch):
    """A live shift: 2 reviewers, 3 rows total, 1 completion."""
    deleted = []
    snap = {"id": "snap-1", "data": {"kind": "shift_snapshot",
                                     "published_at": _today_iso()}}
    shifts = [
        {"id": "rs-sam", "data": {"kind": "reviewer_shift", "shift_snapshot_id": "snap-1",
                                  "reviewer_email": "sam@x.com",
                                  "rows": [{"jobId": "a"}, {"jobId": "b"}]}},
        {"id": "rs-alex", "data": {"kind": "reviewer_shift", "shift_snapshot_id": "snap-1",
                                   "reviewer_email": "alex@x.com",
                                   "rows": [{"jobId": "c"}]}},
        {"id": "rs-other", "data": {"kind": "reviewer_shift", "shift_snapshot_id": "snap-OTHER",
                                    "reviewer_email": "zoe@x.com",
                                    "rows": [{"jobId": "z"}]}},
    ]
    comps = [
        {"id": "c-1", "data": {"kind": "completion", "shift_snapshot_id": "snap-1"}},
        {"id": "c-other", "data": {"kind": "completion", "shift_snapshot_id": "snap-OTHER"}},
    ]
    monkeypatch.setattr(roles, "list_docs_by_kind", lambda kind, force=False: {
        "shift_snapshot": [snap], "reviewer_shift": shifts, "completion": comps,
    }.get(kind, []))
    monkeypatch.setattr(main, "_try_delete", lambda did: deleted.append(did))
    monkeypatch.setattr(main, "_delete_doc", lambda did: deleted.append(did) or True)
    monkeypatch.setattr(roles, "invalidate_doc_cache", lambda *a, **k: None)
    return deleted


def test_does_nothing_while_the_switch_is_off(client, monkeypatch, shift):
    """The scheduler job can exist before anyone turns it on."""
    monkeypatch.setattr(main, "_get_auto_clear_enabled", lambda force=False: False)
    resp = client.post("/api/shifts/auto-clear")
    assert resp.status_code == 200
    assert resp.get_json()["skipped"] is True
    assert shift == [], "nothing may be deleted while disabled"


def test_clears_the_current_shift_when_enabled(client, monkeypatch, shift):
    monkeypatch.setattr(main, "_get_auto_clear_enabled", lambda force=False: True)
    resp = client.post("/api/shifts/auto-clear")
    assert resp.status_code == 200
    body = resp.get_json()["data"]
    assert body["cleared_rows"] == 3
    assert body["cleared_completions"] == 1
    assert set(shift) == {"rs-sam", "rs-alex", "c-1", "snap-1"}


def test_leaves_other_snapshots_alone(client, monkeypatch, shift):
    """Only the current snapshot's docs go — not every shift ever."""
    monkeypatch.setattr(main, "_get_auto_clear_enabled", lambda force=False: True)
    client.post("/api/shifts/auto-clear")
    assert "rs-other" not in shift
    assert "c-other" not in shift


def test_no_shift_is_not_an_error(client, monkeypatch):
    """A run on a day nobody published should be a quiet no-op."""
    monkeypatch.setattr(main, "_get_auto_clear_enabled", lambda force=False: True)
    monkeypatch.setattr(roles, "list_docs_by_kind", lambda kind, force=False: [])
    resp = client.post("/api/shifts/auto-clear")
    assert resp.status_code == 200
    assert resp.get_json()["data"]["cleared_rows"] == 0


def test_takes_no_parameters(client, monkeypatch, shift):
    """A mode in the body must be ignored, not honoured."""
    monkeypatch.setattr(main, "_get_auto_clear_enabled", lambda force=False: True)
    resp = client.post("/api/shifts/auto-clear", json={"mode": "reset"})
    assert resp.status_code == 200
    # "reset" would have deleted snap-OTHER's docs too; it must not.
    assert "rs-other" not in shift


def test_settings_roundtrip_defaults_off(client, monkeypatch):
    monkeypatch.setattr(main, "_get_auto_clear_enabled", lambda force=False: False)
    resp = client.get("/api/shifts/auto-clear/settings")
    assert resp.status_code == 200
    assert resp.get_json()["data"]["enabled"] is False


def test_settings_write_requires_a_boolean(client, monkeypatch):
    monkeypatch.setattr(main, "_require_admin", lambda: None)
    resp = client.post("/api/shifts/auto-clear/settings", json={"enabled": "yes"})
    assert resp.status_code == 400


def _sign_in_as(monkeypatch, tmp_path, email):
    token_file = tmp_path / "other-dev-token"
    now = datetime.datetime.now(datetime.timezone.utc)
    token_file.write_text(jwt.encode(
        {"email": email, "name": "Someone",
         "iat": now, "exp": now + datetime.timedelta(hours=8)},
        "irrelevant", algorithm="HS256"))
    monkeypatch.setattr("main._dev_token_path", lambda: token_file)


def test_a_non_admin_cannot_clear_the_shift(client, monkeypatch, shift, tmp_path):
    """The cookie flow authenticates everyone, so the handler must check role.

    Without it, any reviewer could wipe the whole team's shift — every
    reviewer_shift, completion and close-out doc — while the switch was on.
    """
    _sign_in_as(monkeypatch, tmp_path, "reviewer@storesight.com")
    monkeypatch.setattr(roles, "is_admin", lambda email: False)
    monkeypatch.setattr(main, "_get_auto_clear_enabled", lambda force=False: True)
    resp = client.post("/api/shifts/auto-clear")
    assert resp.status_code == 403
    assert shift == [], "nothing may be deleted for a non-admin"


def test_the_scheduler_identity_can_clear_without_being_an_admin(
        client, monkeypatch, shift, tmp_path):
    """The timer's service account isn't an admin, and must still get through."""
    _sign_in_as(monkeypatch, tmp_path, "scheduler@proj.iam.gserviceaccount.com")
    monkeypatch.setattr(main, "_OIDC_SERVICE_ACCOUNTS",
                        frozenset({"scheduler@proj.iam.gserviceaccount.com"}))
    monkeypatch.setattr(roles, "is_admin", lambda email: False)
    monkeypatch.setattr(main, "_get_auto_clear_enabled", lambda force=False: True)
    resp = client.post("/api/shifts/auto-clear")
    assert resp.status_code == 200
    assert "snap-1" in shift


# --- The in-app end-of-day clear ---------------------------------------------
# Cloud Scheduler was never enabled in the project, so the 5:30 PM job never
# existed. The app ends the shift itself on the first request after 5:30.

_CT = ZoneInfo("America/Chicago")


def _at(hour, minute=0, days_ago=0):
    day = datetime.datetime.now(_CT).date() - datetime.timedelta(days=days_ago)
    return datetime.datetime.combine(day, datetime.time(hour, minute), tzinfo=_CT)


def _publish_at(monkeypatch, when):
    snap = {"id": "snap-1", "data": {"kind": "shift_snapshot",
                                     "published_at": when.astimezone(datetime.timezone.utc).isoformat()}}
    rows = [{"id": "rs-sam", "data": {"kind": "reviewer_shift", "shift_snapshot_id": "snap-1",
                                      "reviewer_email": "sam@x.com", "rows": [{"jobId": "a"}]}}]
    monkeypatch.setattr(roles, "list_docs_by_kind", lambda kind, force=False: {
        "shift_snapshot": [snap], "reviewer_shift": rows}.get(kind, []))


def test_eod_clears_a_shift_published_before_530(monkeypatch, shift):
    monkeypatch.setattr(main, "_get_auto_clear_enabled", lambda force=False: True)
    _publish_at(monkeypatch, _at(16, 2))
    assert main._end_of_day_clear_check(now=_at(17, 31)) == "snap-1"
    assert set(shift) == {"rs-sam", "snap-1"}


def test_eod_waits_until_530(monkeypatch, shift):
    monkeypatch.setattr(main, "_get_auto_clear_enabled", lambda force=False: True)
    _publish_at(monkeypatch, _at(16, 2))
    assert main._end_of_day_clear_check(now=_at(17, 29)) is None
    assert shift == []


def test_eod_does_nothing_while_the_switch_is_off(monkeypatch, shift):
    monkeypatch.setattr(main, "_get_auto_clear_enabled", lambda force=False: False)
    _publish_at(monkeypatch, _at(16, 2))
    assert main._end_of_day_clear_check(now=_at(18)) is None
    assert shift == []


def test_eod_leaves_a_shift_published_after_530(monkeypatch, shift):
    """Publishing in the evening is deliberate; it lasts until the next cutoff."""
    monkeypatch.setattr(main, "_get_auto_clear_enabled", lambda force=False: True)
    _publish_at(monkeypatch, _at(18))
    assert main._end_of_day_clear_check(now=_at(19)) is None
    assert shift == []


def test_eod_ends_yesterdays_shift_the_next_morning(monkeypatch, shift):
    """Nobody opened the app that evening: the next request still ends it."""
    monkeypatch.setattr(main, "_get_auto_clear_enabled", lambda force=False: True)
    _publish_at(monkeypatch, _at(16, 2, days_ago=1))
    assert main._end_of_day_clear_check(now=_at(8, 30)) == "snap-1"


def test_eod_leaves_this_mornings_shift_alone(monkeypatch, shift):
    monkeypatch.setattr(main, "_get_auto_clear_enabled", lambda force=False: True)
    _publish_at(monkeypatch, _at(8))
    assert main._end_of_day_clear_check(now=_at(9)) is None
    assert shift == []


def test_eod_leaves_an_unparseable_timestamp_alone(monkeypatch, shift):
    monkeypatch.setattr(main, "_get_auto_clear_enabled", lambda force=False: True)
    snap = {"id": "snap-1", "data": {"kind": "shift_snapshot", "published_at": "garbage"}}
    rows = [{"id": "rs-sam", "data": {"kind": "reviewer_shift", "shift_snapshot_id": "snap-1",
                                      "rows": [{"jobId": "a"}]}}]
    monkeypatch.setattr(roles, "list_docs_by_kind", lambda kind, force=False: {
        "shift_snapshot": [snap], "reviewer_shift": rows}.get(kind, []))
    assert main._end_of_day_clear_check(now=_at(18)) is None
    assert shift == []


def test_eod_never_raises(monkeypatch, shift):
    monkeypatch.setattr(main, "_get_auto_clear_enabled", lambda force=False: True)
    _publish_at(monkeypatch, _at(16))

    def boom(_):
        raise RuntimeError("storage down")
    monkeypatch.setattr(main, "_end_shift", boom)
    assert main._end_of_day_clear_check(now=_at(18)) is None


def test_eod_hook_is_off_for_local_dev(client, monkeypatch):
    """A local server uses the dev token on production Storage."""
    ran = []
    monkeypatch.setattr(main, "_end_of_day_clear_check", lambda now=None: ran.append(1))
    monkeypatch.setattr(main, "_eod_next_check", [0.0])
    assert main.LOCAL_DEV
    client.get("/api/me")
    assert ran == []


def test_eod_hook_runs_once_a_minute(client, monkeypatch):
    ran = []
    monkeypatch.setattr(main, "LOCAL_DEV", False)
    monkeypatch.setattr(main, "_end_of_day_clear_check", lambda now=None: ran.append(1))
    monkeypatch.setattr(main, "_eod_next_check", [0.0])
    with app.test_request_context("/api/me"):
        main.g.user = {"email": "a@x.com"}
        main._maybe_end_day_shift()
        main._maybe_end_day_shift()
    assert ran == [1]
