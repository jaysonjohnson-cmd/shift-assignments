import collections
import datetime
import json
import logging
import os
import pathlib
import re
import threading
import time
from typing import Optional
from zoneinfo import ZoneInfo

import jwt
import requests
from flask import Flask, jsonify, redirect, request, g, send_from_directory
from werkzeug.middleware.proxy_fix import ProxyFix

import bloom
import internal_api
import roles

logging.basicConfig(level=logging.INFO)

JWT_SECRET = os.environ.get("JWT_SIGNING_SECRET", "")
AUTH_SERVICE_URL = "https://auth-service.storesight.org"
LOCAL_DEV = os.environ.get("LOCAL_DEV") == "1"

TEAM_SCHEDULER_URL = (
    "http://localhost:8081" if LOCAL_DEV
    else "https://team-scheduler.storesight.org"
)


# Slack user id DM'd when a reviewer closes out their shift. Defaulted here for
# the same reason the channel below is: this service's env vars are set by the
# deploy platform, not by anything in this repo, so a new one can't be added
# from here — and both Slack helpers fail silently when their target is empty.
# SLACK_ADMIN_USER_ID still overrides it if the platform ever supplies one.
_ADMIN_SLACK_USER_ID = "UKTE679RB"  # Jayson Johnson

# Channel for shift-wide notices (publishes, reviewer finish pings).
_SLACK_CHANNEL = "GKVDB7HNG"  # #todayistheday


def _send_slack_notification(text):
    """Send a message to #todayistheday Slack channel."""
    channel = _SLACK_CHANNEL

    try:
        internal_api.post("/api/slack/post", json={"channel": channel, "text": text})
        logging.info("Slack notification sent to #todayistheday")
    except Exception as e:
        logging.warning("Failed to send Slack notification: %s", e)


app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

# Every exclusion belongs to a named rule, so Settings can let a reviewer be
# given that kind of job anyway (see _reviewer_exceptions). Keys are stored on
# reviewer docs: rename one and those exceptions silently stop applying.
EXCLUSION_RULES = {
    "video": "Video jobs",
    "screener": "Screener",
    "talking_rain": "Talking Rain",
    "bayer_cvs": "Bayer CVS Audit – Cadillac Program",
    "photos_of_house": "Photos of House from Street",
    "third_party_client": "Third-party clients (Menasha)",
    "pg_cso_personal_care": "P&G CSO – Personal Care Shelf Audit (PID 1636305)",
    "mytarget_shopper_insights": "myTarget Shopper Insights",
    "shell_pricing_intelligence": "Shell Oil Products – Pricing Intelligence & Product Tracking Audits",
}

# Project IDs to exclude: every job in the project, whatever its name.
EXCLUDED_PROJECT_IDS = {
    "1636305": "pg_cso_personal_care",  # P&G CSO - Personal Care Shelf Audit NOV26 - WRID: HGJ46
}

# Job IDs to exclude from assignment (do not assign to reviewers)
EXCLUDED_JOB_IDS = {
    "1966569": "bayer_cvs",  # Bayer CVS Audit - Cadillac Program (July 2026 - keep for backwards compat)
}

EXCLUDED_JOB_NAMES = {
    "Photos of House from Street": "photos_of_house",  # OSI
    "Bayer CVS Audit - Cadillac Program": "bayer_cvs",  # Monthly recurring; excludes all month versions
    "Screener": "screener",  # Generic screener jobs - exclude all variants containing "Screener"
    "Talking Rain": "talking_rain",  # WHITE GLOVE - Sparkling Water; JID/PID changes weekly
    "myTarget Shopper Insights": "mytarget_shopper_insights",  # JID/PID changes weekly
    # "Shell Oil Products - Pricing Intelligence & Product Tracking Audits";
    # matched on the stem so a month/wave suffix or "and" for "&" still hits.
    "Shell Oil Products - Pricing Intelligence": "shell_pricing_intelligence",
}


def _excluded_name_rules(job_name: str) -> set:
    """The rules whose name pattern this job name matches (substring, case-insensitive)."""
    job_name_lower = str(job_name or "").lower()
    # Normalize dashes/hyphens/en-dashes to hyphen for matching
    job_name_normalized = job_name_lower.replace("–", "-").replace("—", "-")
    rules = set()
    for excluded_name, rule in EXCLUDED_JOB_NAMES.items():
        excluded_normalized = excluded_name.lower().replace("–", "-").replace("—", "-")
        if excluded_normalized in job_name_normalized:
            rules.add(rule)
    return rules


def _exclusion_rules(row) -> set:
    """Every EXCLUSION_RULES key this job falls under; empty when it's assignable.

    The client check only applies to feed rows; stored rows are compacted and
    carry no `extras`.
    """
    rules = set()
    id_rule = EXCLUDED_JOB_IDS.get(str(row.get("jobId") or ""))
    if id_rule:
        rules.add(id_rule)
    pid_rule = EXCLUDED_PROJECT_IDS.get(str(row.get("projectId") or ""))
    if pid_rule:
        rules.add(pid_rule)
    if bloom.is_excluded_client((row.get("extras") or {}).get("client")):
        rules.add("third_party_client")
    job_name = str(row.get("name") or "")
    rules |= _excluded_name_rules(job_name)
    # Exclude video jobs, but allow non-video jobs through
    job_name_lower = job_name.lower()
    if "video" in job_name_lower and "non-video" not in job_name_lower:
        rules.add("video")
    return rules


def _is_excluded_job(row, allowed=()):
    """True if this job should never be assignable or visible in the composer.

    The single source of truth for exclusion — publish, refill, the feed
    endpoints and My Tasks all call this rather than re-deriving the checks.
    `allowed` is the rules a reviewer is excepted from (_reviewer_exceptions);
    a job matching several rules needs every one of them allowed.
    """
    return bool(_exclusion_rules(row) - set(allowed or ()))


def _reviewer_exceptions(email):
    """The exclusion rules this reviewer may still be given, from their Settings row.

    Read from the warm roster cache. A roster read failure means no exceptions:
    the cost is a reviewer briefly missing work they're allowed, against handing
    excluded work to someone who isn't.
    """
    norm = (email or "").strip().lower()
    if not norm:
        return frozenset()
    try:
        for r in roles.list_reviewers():
            if r.get("email") == norm:
                return frozenset(r.get("exclusionExceptions") or ())
    except Exception as exc:  # noqa: BLE001 — see docstring
        logging.warning("exclusion exceptions lookup failed for %s: %s", norm, exc)
    return frozenset()


def _dev_token_path():
    """Return the path to the dev token file."""
    return pathlib.Path.home() / ".storesight" / "dev-token"


# Paths that a Google service account may call with an OIDC token instead of a
# storesight_session cookie. Deliberately a fixed allowlist of one: this is for
# Cloud Scheduler triggering the shift auto-publish on a timer, and nothing here
# should widen to the rest of the API. Everything else still requires the cookie.
# The ONLY paths that accept a Cloud Scheduler OIDC token instead of a browser
# cookie. Both are purpose-built for the timer, take no destructive parameters,
# and are gated behind their own Settings switch. Adding a path here widens what
# a leaked scheduler token can reach, so don't — and never make this a prefix
# match. tests/test_scheduler_oidc_auth.py pins the exact contents.
_OIDC_ALLOWED_PATHS = frozenset({
    "/api/shifts/auto-publish",
    "/api/shifts/auto-clear",
})

# Service accounts permitted on those paths, comma-separated, and the audience
# their token must be minted for (this service's public URL). BOTH must be set
# or OIDC auth stays off entirely — that way a deployment that hasn't opted in
# can't grow an accidental open door, and an operator can't half-configure it
# into skipping audience verification.
_OIDC_SERVICE_ACCOUNTS = frozenset(
    e.strip().lower()
    for e in (os.environ.get("SCHEDULER_SERVICE_ACCOUNTS") or "").split(",")
    if e.strip()
)
_OIDC_AUDIENCE = (os.environ.get("SCHEDULER_OIDC_AUDIENCE") or "").strip()


def _oidc_service_account_identity():
    """Identity for a valid Cloud Scheduler OIDC bearer token, else None.

    Returns None for anything unverified — a missing/!Bearer header, a token that
    fails Google's signature/expiry/audience checks, or a verified token whose
    service account isn't on the allowlist. Callers must treat None as
    unauthenticated and fall through to the normal cookie flow.
    """
    if not _OIDC_SERVICE_ACCOUNTS or not _OIDC_AUDIENCE:
        return None
    header = request.headers.get("Authorization") or ""
    if not header.startswith("Bearer "):
        return None
    token = header[len("Bearer "):].strip()
    if not token:
        return None
    try:
        from google.auth.transport import requests as ga_requests
        from google.oauth2 import id_token as ga_id_token

        # Verifies signature, expiry and issuer. The audience is the URL the
        # scheduler was configured with, which must match this service's own.
        claims = ga_id_token.verify_oauth2_token(
            token, ga_requests.Request(), audience=_OIDC_AUDIENCE
        )
    except Exception as exc:  # noqa: BLE001 — any failure is just "not authed"
        logging.warning("OIDC token rejected: %s", exc)
        return None
    if claims.get("iss") not in ("https://accounts.google.com", "accounts.google.com"):
        return None
    email = (claims.get("email") or "").strip().lower()
    if not email or email not in _OIDC_SERVICE_ACCOUNTS:
        logging.warning("OIDC token for non-allowlisted account: %s", email or "<none>")
        return None
    if not claims.get("email_verified"):
        return None
    return {"email": email, "name": "auto-scheduler"}



@app.before_request
def require_auth():
    if request.path in ("/health", "/version"):
        return

    if LOCAL_DEV:
        # Local development: read identity from dev token file
        token_file = _dev_token_path()
        try:
            token_str = token_file.read_text().strip()
        except FileNotFoundError:
            return (
                "<h1>Dev token not found</h1>"
                "<p>No dev token at ~/.storesight/dev-token. "
                "Run the dev token setup flow to authenticate.</p>"
            ), 401

        if not token_str:
            return (
                "<h1>Dev token not found</h1>"
                "<p>Dev token file is empty. Re-run the setup flow.</p>"
            ), 401

        # Decode without verifying signature (no JWT_SIGNING_SECRET locally).
        # Check expiry manually.
        try:
            payload = jwt.decode(
                token_str, options={"verify_signature": False, "verify_aud": False, "verify_exp": False}
            )
        except jwt.InvalidTokenError:
            return "<h1>Invalid dev token</h1><p>Re-run the setup flow.</p>", 401

        if payload.get("exp", 0) < time.time():
            return (
                "<h1>Dev token expired</h1>"
                "<p>Your dev token has expired. Re-authenticate by running the setup flow.</p>"
            ), 401

        g.user = {"email": payload.get("email", ""), "name": payload.get("name", "")}
        return

    # Cloud Scheduler calls the auto-publish path with an OIDC token rather than
    # a browser cookie. Checked only for _OIDC_ALLOWED_PATHS, and only when
    # SCHEDULER_SERVICE_ACCOUNTS is configured; every other request falls
    # straight through to the cookie flow below, unchanged.
    if request.path in _OIDC_ALLOWED_PATHS:
        machine = _oidc_service_account_identity()
        if machine is not None:
            g.user = machine
            return

    # Production: validate storesight_session cookie
    token = request.cookies.get("storesight_session")
    if not token:
        return redirect(f"{AUTH_SERVICE_URL}/login?return_url={request.url}")
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
        g.user = {"email": payload["email"], "name": payload.get("name", "")}
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError):
        return redirect(f"{AUTH_SERVICE_URL}/login?return_url={request.url}")


@app.route("/health")
def health():
    return jsonify({"status": "ok"})


@app.route("/version")
def version():
    """Public — returns the git SHA the running instance was built from, so a
    deploy can be confirmed in one check (curl /version) instead of inferring it
    from behavior. Baked in at build time via GIT_SHA; falls back to 'dev'
    locally. Note the deployed value has not matched a commit in this repo, so
    treat it as 'did the running build change', not 'which commit is live'."""
    sha = os.environ.get("GIT_SHA", "") or "dev"
    return jsonify({"sha": sha, "short": sha[:7] if sha != "dev" else "dev"})


@app.route("/logout")
def logout():
    return redirect(f"{AUTH_SERVICE_URL}/logout?return_url={request.url_root}")


# ---------- Serve the Next.js static export ----------
#
# The Dockerfile builds `shift-assignments/` to `frontend/` inside the image.
# Flask owns the whole origin — `/api/*` and `/health` are served by specific
# route handlers below; everything else falls through to the static export.
_FRONTEND_DIR = pathlib.Path(__file__).parent / "frontend"


def _serve_static(path: str):
    """Resolve a request path against the Next.js export tree.

    Next.js `output: "export"` writes one of two shapes depending on
    `trailingSlash`. Handle both:
      /          -> index.html
      /foo       -> foo.html        (default)
      /foo       -> foo/index.html  (trailingSlash: true)
      /_next/... -> _next/... (hashed assets — exact match)
    """
    if not _FRONTEND_DIR.is_dir():
        # Image built without the frontend stage — surface clearly instead of 404.
        return (
            "<h1>Frontend not built</h1>"
            "<p>The Next.js static export is missing from this image. "
            "Rebuild with the two-stage Dockerfile.</p>",
            500,
        )
    # Normalize: strip leading/trailing slashes, reject path traversal.
    cleaned = path.strip("/")
    if not cleaned:
        cleaned = "index.html"
    candidate = (_FRONTEND_DIR / cleaned).resolve()
    try:
        candidate.relative_to(_FRONTEND_DIR.resolve())
    except ValueError:
        return "Not found", 404

    if candidate.is_file():
        return send_from_directory(_FRONTEND_DIR, cleaned)
    html_variant = _FRONTEND_DIR / f"{cleaned}.html"
    if html_variant.is_file():
        return send_from_directory(_FRONTEND_DIR, f"{cleaned}.html")
    index_variant = _FRONTEND_DIR / cleaned / "index.html"
    if index_variant.is_file():
        return send_from_directory(_FRONTEND_DIR, f"{cleaned}/index.html")
    # Fall back to Next's 404 page so the user sees the app shell, not a raw error.
    notfound = _FRONTEND_DIR / "404.html"
    if notfound.is_file():
        return send_from_directory(_FRONTEND_DIR, "404.html"), 404
    return "Not found", 404


@app.route("/")
def index():
    return _serve_static("index.html")


@app.route("/<path:path>")
def frontend_catchall(path):
    return _serve_static(path)


# ---------- API: identity + role ----------


@app.route("/api/me")
def api_me():
    email = g.user.get("email", "")
    name = g.user.get("name", "")
    return jsonify({"email": email, "name": name, "role": roles.get_role(email)})


# ---------- API: reviewers / admins ----------


def _require_admin():
    """Return a Flask response if the caller isn't an admin, else None."""
    if not roles.is_admin(g.user.get("email", "")):
        return jsonify({"error": "admin only"}), 403
    return None


def _require_admin_or_lead():
    """Return a Flask response if the caller is neither admin nor lead, else None."""
    if not roles.is_admin_or_lead(g.user.get("email", "")):
        return jsonify({"error": "admin or lead only"}), 403
    return None


def _validate_person_body(body):
    """Validate an add/update payload. Returns (name, email, error_response)."""
    if not isinstance(body, dict):
        return None, None, (jsonify({"error": "body must be a JSON object"}), 400)
    name = (body.get("name") or "").strip()
    email = (body.get("email") or "").strip().lower()
    if not name:
        return None, None, (jsonify({"error": "name is required"}), 400)
    if not email or "@" not in email:
        return None, None, (jsonify({"error": "a valid email is required"}), 400)
    return name, email, None


def _validate_color(body):
    """Extract an optional hex color (#rgb / #rrggbb) from a payload. Returns None if absent."""
    if not isinstance(body, dict):
        return None
    raw = (body.get("color") or "").strip()
    if not raw:
        return None
    if re.fullmatch(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})", raw):
        return raw.lower()
    return None


@app.route("/api/reviewers", methods=["GET"])
def api_reviewers_list():
    try:
        return jsonify({"data": roles.list_reviewers()})
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        return jsonify({"error": f"storage api returned {status}", "data": []}), status


@app.route("/api/reviewers", methods=["POST"])
def api_reviewers_create():
    denied = _require_admin()
    if denied is not None:
        return denied
    body = request.get_json(silent=True)
    name, email, err = _validate_person_body(body)
    if err:
        return err
    color = _validate_color(body)
    existing = {r["email"] for r in roles.list_reviewers()}
    if email in existing:
        return jsonify({"error": "reviewer with that email already exists"}), 409
    doc_id = roles.create_record("reviewer", name, email, color)
    logging.info(
        "POST /api/reviewers by=%s created reviewer=%s", g.user.get("email"), email
    )
    return jsonify({"data": {"id": doc_id, "name": name, "email": email, "color": color}}), 201


@app.route("/api/reviewers/<doc_id>", methods=["PUT"])
def api_reviewers_update(doc_id):
    denied = _require_admin()
    if denied is not None:
        return denied
    body = request.get_json(silent=True)
    name, email, err = _validate_person_body(body)
    if err:
        return err
    color = _validate_color(body)
    try:
        roles.update_record(doc_id, "reviewer", name, email, color)
    except KeyError:
        return jsonify({"error": "reviewer not found"}), 404
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        return jsonify({"error": f"storage api returned {status}"}), status
    logging.info(
        "PUT /api/reviewers/%s by=%s email=%s", doc_id, g.user.get("email"), email
    )
    return jsonify({"data": {"id": doc_id, "name": name, "email": email, "color": color}})


@app.route("/api/exclusion-rules", methods=["GET"])
def api_exclusion_rules():
    """The exclusion rules a reviewer can be excepted from, in display order."""
    return jsonify({"data": [{"key": k, "label": v} for k, v in EXCLUSION_RULES.items()]})


@app.route("/api/reviewers/<doc_id>/exceptions", methods=["PUT"])
def api_reviewers_exceptions(doc_id):
    """Set which excluded job types this reviewer may still be given.

    Applies everywhere the reviewer gets work — the composer, publish and
    top-ups — and to what My Tasks shows them.
    """
    denied = _require_admin()
    if denied is not None:
        return denied
    body = request.get_json(silent=True) or {}
    raw = body.get("exclusionExceptions")
    if not isinstance(raw, list):
        return jsonify({"error": "exclusionExceptions must be a list"}), 400
    unknown = [k for k in raw if k not in EXCLUSION_RULES]
    if unknown:
        return jsonify({"error": f"unknown exclusion rules: {unknown}"}), 400
    # Display order, deduped.
    keys = [k for k in EXCLUSION_RULES if k in raw]
    try:
        reviewer = roles.set_exclusion_exceptions(doc_id, keys)
    except KeyError:
        return jsonify({"error": "reviewer not found"}), 404
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        return jsonify({"error": f"storage api returned {status}"}), status
    logging.info(
        "PUT /api/reviewers/%s/exceptions by=%s exceptions=%s",
        doc_id, g.user.get("email"), keys,
    )
    return jsonify({"data": reviewer})


@app.route("/api/reviewers/<doc_id>", methods=["DELETE"])
def api_reviewers_delete(doc_id):
    denied = _require_admin()
    if denied is not None:
        return denied
    try:
        roles.delete_record(doc_id, "reviewer")
    except KeyError:
        return jsonify({"error": "reviewer not found"}), 404
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        return jsonify({"error": f"storage api returned {status}"}), status
    logging.info("DELETE /api/reviewers/%s by=%s", doc_id, g.user.get("email"))
    return jsonify({"data": {"id": doc_id}})


@app.route("/api/admins", methods=["GET"])
def api_admins_list():
    root_email = roles.ROOT_ADMIN_EMAIL.lower()
    root_entry = {"id": "__root__", "name": "Jayson Johnson", "email": root_email}
    try:
        stored = roles.list_admins()
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        # Fall back to just the root admin so the UI can still function.
        return (
            jsonify({"error": f"storage api returned {status}", "data": [root_entry]}),
            status,
        )
    # Surface the root admin in the listing even if they haven't been stored.
    if not any(a["email"] == root_email for a in stored):
        stored = [root_entry, *stored]
    return jsonify({"data": stored})


@app.route("/api/admins", methods=["POST"])
def api_admins_create():
    denied = _require_admin()
    if denied is not None:
        return denied
    name, email, err = _validate_person_body(request.get_json(silent=True))
    if err:
        return err
    if email == roles.ROOT_ADMIN_EMAIL.lower():
        return jsonify({"error": "that email is already the root admin"}), 409
    existing = {a["email"] for a in roles.list_admins()}
    if email in existing:
        return jsonify({"error": "admin with that email already exists"}), 409
    doc_id = roles.create_record("admin", name, email)
    logging.info(
        "POST /api/admins by=%s created admin=%s", g.user.get("email"), email
    )
    return jsonify({"data": {"id": doc_id, "name": name, "email": email}}), 201


@app.route("/api/admins/<doc_id>", methods=["DELETE"])
def api_admins_delete(doc_id):
    denied = _require_admin()
    if denied is not None:
        return denied
    if doc_id == "__root__":
        return jsonify({"error": "the root admin cannot be removed"}), 400
    try:
        roles.delete_record(doc_id, "admin")
    except KeyError:
        return jsonify({"error": "admin not found"}), 404
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        return jsonify({"error": f"storage api returned {status}"}), status
    logging.info("DELETE /api/admins/%s by=%s", doc_id, g.user.get("email"))
    return jsonify({"data": {"id": doc_id}})


# ---------- API: leads ----------

@app.route("/api/leads", methods=["GET"])
def api_leads_list():
    return jsonify({"data": roles.list_leads()})


@app.route("/api/leads", methods=["POST"])
def api_leads_create():
    denied = _require_admin()
    if denied is not None:
        return denied
    body = request.get_json(silent=True) or {}
    name, email, err = _validate_person_body(body)
    if err:
        return err
    existing = {l["email"] for l in roles.list_leads()}
    if email in existing:
        return jsonify({"error": "lead with that email already exists"}), 409
    doc_id = roles.create_record("lead", name, email)
    logging.info("POST /api/leads by=%s created lead=%s", g.user.get("email"), email)
    return jsonify({"data": {"id": doc_id, "name": name, "email": email}}), 201


@app.route("/api/leads/<doc_id>", methods=["PUT"])
def api_leads_update(doc_id):
    denied = _require_admin()
    if denied is not None:
        return denied
    body = request.get_json(silent=True) or {}
    name, email, err = _validate_person_body(body)
    if err:
        return err
    try:
        roles.update_record(doc_id, "lead", name, email)
    except KeyError:
        return jsonify({"error": "lead not found"}), 404
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        return jsonify({"error": f"storage api returned {status}"}), status
    logging.info("PUT /api/leads/%s by=%s email=%s", doc_id, g.user.get("email"), email)
    return jsonify({"data": {"id": doc_id, "name": name, "email": email}})


@app.route("/api/leads/<doc_id>", methods=["DELETE"])
def api_leads_delete(doc_id):
    denied = _require_admin()
    if denied is not None:
        return denied
    try:
        roles.delete_record(doc_id, "lead")
    except KeyError:
        return jsonify({"error": "lead not found"}), 404
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        return jsonify({"error": f"storage api returned {status}"}), status
    logging.info("DELETE /api/leads/%s by=%s", doc_id, g.user.get("email"))
    return jsonify({"data": {"id": doc_id}})


# ---------- API: Auto-publish shifts ----------

def _get_todays_scheduled_reviewers(shift_time=None):
    """Fetch reviewers scheduled to work today from Team Scheduler.

    Args:
        shift_time: Optional shift time filter (e.g., "8:30 AM", "1:00 PM").
                   If provided, only returns reviewers with shifts matching that time.

    Returns the emails of reviewers with a shift today (optionally only at
    that time) — [] when nobody is. Raises when Team Scheduler can't be read:
    callers must not treat a failed lookup as an answer. It used to return
    None for both, and auto-publish then dealt to the whole roster.

    "Today" is US Central, like shifts; the server's clock is UTC.
    """
    if True:
        import datetime as dt

        # Get today's date in YYYY-MM-DD format (Monday of the week)
        today = dt.datetime.now(_SHIFT_TZ).date()
        monday = today - dt.timedelta(days=today.weekday())
        week_key = monday.isoformat()

        # Fetch this week's schedule from Team Scheduler
        url = f"{TEAM_SCHEDULER_URL}/api/week/{week_key}?team=default"
        headers = {}

        # In LOCAL_DEV, read dev token from file and pass as Bearer token
        if LOCAL_DEV:
            try:
                import pathlib
                token_file = pathlib.Path.home() / ".storesight" / "dev-token"
                dev_token = token_file.read_text().strip()
                headers = {"Authorization": f"Bearer {dev_token}"}
            except Exception:
                pass  # Continue without auth if token unavailable
        else:
            # Production: pass session cookie
            token = request.cookies.get("storesight_session")
            if token:
                headers = {"Cookie": f"storesight_session={token}"}

        resp = requests.get(url, headers=headers, timeout=10)
        resp.raise_for_status()

        week_data = resp.json()
        members = week_data.get("members", [])
        schedule = week_data.get("schedule", {})
        shift_types = week_data.get("shiftTypes", [])

        # Find which members have shifts today (optionally filtered by shift time)
        day_of_week = today.weekday()  # 0=Mon, 6=Sun
        day_key = f"day{day_of_week}"

        scheduled_emails = []
        for member in members:
            member_id = member.get("id")
            if member_id in schedule:
                shifts = schedule[member_id].get(day_key, [])
                if shifts:  # Has a shift today
                    # If shift_time filter provided, check if any shift matches
                    if shift_time:
                        matched = False
                        for shift in shifts:
                            shift_id = shift.get("shift")
                            if shift_id:
                                # Find shift type and check its label
                                shift_type = next(
                                    (st for st in shift_types if st.get("id") == shift_id),
                                    None
                                )
                                if shift_type and shift_type.get("label") == shift_time:
                                    matched = True
                                    break
                        if not matched:
                            continue

                    email = member.get("email", "").strip().lower()
                    if email:
                        scheduled_emails.append(email)

        return scheduled_emails


def _distribute_evenly(rows, reviewers, exceptions=None, owners=None):
    """Distribute rows evenly across reviewers.

    Returns {reviewer_email: [rows]} with jobs split as evenly as possible.
    Jobs are distributed round-robin to spread load fairly.

    `exceptions` is {reviewer: rules they're excepted from} (see
    _reviewer_exceptions). An excluded job goes straight to the least-loaded
    reviewer allowed it, and is left out when nobody on the shift is. Dealing
    it blind used to land it on whoever was next, where publish then dropped
    it, so jobs a reviewer was allowed rarely reached them.

    `owners` is (jobs, projects) -> {emails}: work that must go to one of
    those reviewers (auto-publish uses it for a job someone is in review on in
    FieldAgent). Such a job goes only to one of its owners in this batch, and
    is held back when none is — dealing first and filtering after used to
    drop it from everyone and leave short (or empty) batches.
    """
    if not reviewers or not rows:
        return {r: [] for r in reviewers}

    exceptions = exceptions or {}
    owner_jobs, owner_projects = owners or ({}, {})
    assignments = {r: [] for r in reviewers}
    project_taker = {}
    for row in rows:
        takers = reviewers
        if _exclusion_rules(row):
            takers = [r for r in reviewers
                      if not _is_excluded_job(row, exceptions.get(r, ()))]
            if not takers:
                continue
        pid = str(row.get("projectId") or "")
        owned_by = owner_jobs.get(_job_key(row), set()) | owner_projects.get(pid, set())
        if owned_by:
            takers = [r for r in takers if (r or "").strip().lower() in owned_by]
            if not takers:
                continue
        # Keep a project with whoever got its first job — a By-PID card opens
        # the whole project, so splitting it shows each the other's responses.
        if pid and project_taker.get(pid) is not None:
            if project_taker[pid] not in takers:
                continue
            takers = [project_taker[pid]]
        # Least-loaded, ties to the earliest in the list: plain round-robin
        # when nothing is excluded, and still even when an excepted job has
        # gone to one reviewer out of turn.
        reviewer = min(takers, key=lambda r: len(assignments[r]))
        assignments[reviewer].append(row)
        if pid:
            project_taker.setdefault(pid, reviewer)

    return assignments


# Auto-publish splits a job by size: 50+ reviewable responses goes to two
# reviewers, over 100 to everyone in the batch who can take it. Manual splits
# (the composer) are unaffected.
_AUTO_SPLIT_PAIR_AT = 50
_AUTO_SPLIT_ALL_OVER = 100


def _pick_auto_splits(rows, reviewers, exceptions=None, owner_jobs=None,
                      owner_projects=None, taken_keys=(), taken_projects=(),
                      load=None, cap=None):
    """Split the big jobs in `rows` across `reviewers` for auto-publish.

    Returns ({email: [split rows]}, the rows left to deal normally). Each split
    row is a copy carrying `splitWith`; _publish_assignments does the rest
    (splitAt, the dedupe exception) exactly as for a composer split.

    A job is only split when nothing ties it to one person: not held on the
    shift (`taken_keys`), its project not held (`taken_projects`) and the only
    job of its project in `rows` — a By-PID card opens the whole project, so
    sharing one job of a bigger project would show each sharer the other's
    responses — and not owned (someone in review on it in FieldAgent). A two-way split goes to the least-loaded reviewers
    allowed the job, by `load` (live jobs held, plus splits taken this run)
    then email, so pairs rotate through the batch. A reviewer at `cap` takes
    no more splits, so the job cap never trims one sharer out of a split.
    """
    exceptions = exceptions or {}
    owner_jobs = owner_jobs or {}
    owner_projects = owner_projects or {}
    load = dict(load or {})
    taken_keys, taken_projects = set(taken_keys), set(taken_projects)
    pid_count: dict = {}
    for r in rows:
        pid = str(r.get("projectId") or "")
        if pid:
            pid_count[pid] = pid_count.get(pid, 0) + 1

    splits = {}
    rest = []
    # Biggest first: they're the ones that matter most if the 20-job cap trims.
    for row in sorted(rows, key=_row_responses, reverse=True):
        key, pid = _job_key(row), str(row.get("projectId") or "")
        free = sorted(
            (r for r in reviewers
             if not _is_excluded_job(row, exceptions.get(r, ()))
             and (cap is None or load.get(r, 0) < cap)),
            key=lambda r: (load.get(r, 0), r))
        n = _row_responses(row)
        ways = len(free) if n > _AUTO_SPLIT_ALL_OVER else 2 if n >= _AUTO_SPLIT_PAIR_AT else 0
        ways = min(ways, len(free))
        if (ways < 2 or not key or key in taken_keys or owner_jobs.get(key)
                or (pid and (pid in taken_projects or owner_projects.get(pid)
                             or pid_count.get(pid, 0) > 1))):
            rest.append(row)
            continue
        sharers = free[:ways]
        for email in sharers:
            splits.setdefault(email, []).append({**row, "splitWith": list(sharers)})
            load[email] = load.get(email, 0) + 1
    # The deal keeps the feed's priority order.
    order = {id(r): i for i, r in enumerate(rows)}
    rest.sort(key=lambda r: order[id(r)])
    return splits, rest


# Filters a scheduled publish runs with. Auto-published shifts used to carry no
# flags at all, so every refill on them fell back to defaults; response
# balancing is what the team wants on a scheduled run.
_AUTO_PUBLISH_FLAGS = {"balanceByResponses": True}

# Options (the Options-panel filters) are team-wide: the snapshot carries the
# team's, set by the latest publish that included anyone on the team, and
# every top-up follows them. These reviewers are the exception — they keep the
# options they were themselves published with, and publishing them alone
# leaves the team's untouched.
_OWN_OPTIONS_REVIEWERS = frozenset({"jayson.johnson@storesight.com"})


def _sets_team_options(emails) -> bool:
    """Whether a publish to these reviewers sets the team's options."""
    return any((e or "").strip().lower() not in _OWN_OPTIONS_REVIEWERS for e in emails)


@app.route("/api/shifts/auto-publish", methods=["POST"])
def api_shifts_auto_publish():
    """Hand today's scheduled reviewers a batch from the live feed, merged into
    the running shift (or starting one). Called by Cloud Scheduler per shift
    time, or by an admin/lead from the Assign menu.

    Query parameters:
        shift_time: only reviewers whose Team Scheduler shift has this label
                    (e.g. "8:30 AM – 12:00 PM"; see setup-scheduler.sh).

    It publishes through _publish_assignments, the same merge as a manual
    publish. It used to always write a brand-new snapshot, which hid every
    reviewer outside the batch (their docs stayed on the old one) and dropped
    their jobs; the 8:30 run wiped the 8:00 team.

    Nothing is ever dealt to the whole roster as a fallback: if Team
    Scheduler can't be read the run refuses, and if nobody is scheduled it
    skips. A failed lookup used to mean "everyone".
    """
    # The scheduler's OIDC identity, or a signed-in admin/lead. Any signed-in
    # user could run it before, rewriting the team's shift.
    if (g.user.get("email") or "").strip().lower() not in _OIDC_SERVICE_ACCOUNTS:
        denied = _require_admin_or_lead()
        if denied is not None:
            return denied
    try:
        if not _get_auto_publish_enabled():
            logging.info("Auto-publish skipped: disabled in settings")
            return jsonify({"skipped": True, "reason": "auto-publish is disabled"}), 200

        shift_time = request.args.get("shift_time") or None
        label = f" at {shift_time}" if shift_time else " today"
        try:
            assigned_reviewers = _get_todays_scheduled_reviewers(shift_time=shift_time)
        except Exception as exc:  # noqa: BLE001 — refuse rather than guess
            logging.warning("Auto-publish refused: Team Scheduler lookup failed: %s", exc)
            return jsonify({"error": "Couldn't read today's schedule from Team Scheduler, "
                                     "so nothing was published."}), 503
        batch = {(e or "").strip().lower() for e in assigned_reviewers if e}
        if not batch:
            return jsonify({"skipped": True, "reason": f"nobody is scheduled{label}"}), 200

        try:
            rows = bloom.fetch_prioritized_jobs(status=bloom.DEFAULT_STATUS)
        except bloom.FieldAgentAuthError as exc:
            logging.error("Auto-publish refused: %s", exc)
            return jsonify({"error": f"{exc} Nothing was published.", "auth": True}), 503
        if not rows:
            return jsonify({"error": "no jobs available to publish"}), 400

        # The running shift, read strictly — the merge below depends on it.
        try:
            current_id, _ = _latest_snapshot(strict=True)
            current_docs = ([d for d in _read_docs("reviewer_shift", strict=True)
                             if (d.get("data") or {}).get("shift_snapshot_id") == current_id]
                            if current_id else [])
            completions = _list_completions_for_snapshot(current_id) if current_id else []
        except (requests.exceptions.HTTPError, roles.StorageReadError) as exc:
            logging.warning("Auto-publish refused: couldn't read the current shift: %s", exc)
            return jsonify({"error": "couldn't read the current shift; nothing published"}), 503

        done = {((c.get("reviewer_email") or "").lower(), _completion_job_key(c))
                for c in completions}
        project_holders: dict = {}  # projects with unfinished work -> who has it
        pending_held: dict = {}
        for d in current_docs:
            data = d.get("data") or {}
            email = (data.get("reviewer_email") or "").strip().lower()
            for r in data.get("rows") or []:
                pid = str(r.get("projectId") or "")
                if (email, _job_key(r)) not in done:
                    pending_held[email] = pending_held.get(email, 0) + 1
                    if pid:
                        project_holders.setdefault(pid, set()).add(email)

        # Who a job must go to (or not go to at all). A job FieldAgent shows
        # someone in review on goes to them; a project someone outside this
        # batch still has unfinished work in stays with them. Work finished
        # earlier today is dealt like any other — it used to stay with whoever
        # finished it, which kept handing reviewers the same jobs.
        owner_jobs = {}
        try:
            roster = roles.list_reviewers()
        except Exception:  # noqa: BLE001 — unmatched names just skip their jobs
            roster = []
        candidates = []
        for r in rows:
            pid = str(r.get("projectId") or "")
            if project_holders.get(pid, set()) - batch:
                continue
            names = (r.get("extras") or {}).get("activeReviewerNames") or []
            if names:
                matched = {(x.get("email") or "").lower() for x in roster
                           for n in names if _fa_name_is(n, x.get("email"))}
                unmatched = [n for n in names
                             if not any(_fa_name_is(n, x.get("email")) for x in roster)]
                if unmatched or matched - batch:
                    continue
                owner_jobs.setdefault(_job_key(r), set()).update(matched)
            candidates.append(r)

        # Up to 20 live jobs each, counting what they already hold.
        MAX_JOBS_PER_REVIEWER = 20
        exceptions = {e: _reviewer_exceptions(e) for e in batch}
        held_keys = {_job_key(r) for d in current_docs
                     for r in (d.get("data") or {}).get("rows") or [] if _job_key(r)}
        # Big jobs are split first, among reviewers with room to take one.
        splits, candidates = _pick_auto_splits(
            candidates,
            sorted(batch), exceptions, owner_jobs,
            taken_keys=held_keys, taken_projects=set(project_holders),
            load=pending_held, cap=MAX_JOBS_PER_REVIEWER)

        dealt = _distribute_evenly(
            candidates, sorted(batch), exceptions,
            owners=(owner_jobs, {}))

        assignments = {}
        for email, job_rows in dealt.items():
            room = max(0, MAX_JOBS_PER_REVIEWER - pending_held.get(email, 0))
            # A split job counts toward the cap like any other, and goes first
            # so the cap never trims a sharer out of a split.
            job_rows = splits.get(email, []) + job_rows
            if room and job_rows:
                assignments[email] = job_rows[:room]
        if not assignments:
            return jsonify({"skipped": True,
                            "reason": f"nothing new to hand out{label}"}), 200

        resp = _publish_assignments(
            {"assignments": assignments, "flags": dict(_AUTO_PUBLISH_FLAGS)},
            "auto-scheduler")
        response, status = resp if isinstance(resp, tuple) else (resp, resp.status_code)
        if status >= 300:
            return resp
        data = (response.get_json() or {}).get("data") or {}
        assigned_jobs = sum(len(v) for v in assignments.values())
        logging.info("POST /api/shifts/auto-publish%s snapshot=%s assigned=%d",
                     label, data.get("id"), assigned_jobs)
        return jsonify({
            "snapshot_id": data.get("id"),
            "published_at": data.get("published_at"),
            "assigned_jobs": assigned_jobs,
            "reviewer_count": len(assignments),
        })

    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    except Exception as e:
        logging.error("Auto-publish failed: %s", e)
        return jsonify({"error": str(e)}), 500


@app.route("/api/shifts/auto-clear", methods=["POST"])
def api_shifts_auto_clear():
    """Clear the whole current shift. Intended for the end-of-day timer.

    Deliberately narrow. This exists instead of pointing Cloud Scheduler at
    /api/shifts/clear, which takes a `mode` — a scheduled caller must not be
    able to reach mode="reset" (which deletes every shift across all time) or
    scope a clear to one reviewer. This endpoint takes no parameters and can do
    exactly one thing: wipe the current shift's rows and completions.

    Gated on the "Clear shifts at end of day" switch in Settings, so the
    scheduler job can exist before anyone turns it on.

    Authenticated either by a signed-in admin's cookie or, for the timer, by an
    allowlisted service account's OIDC token — one of only two paths that accept
    the latter (see _OIDC_ALLOWED_PATHS).
    """
    # The cookie flow authenticates everyone, so a human caller must still be an
    # admin. Without this, any reviewer could wipe the whole team's shift while
    # the switch was on. An OIDC identity is only ever issued for an email on
    # _OIDC_SERVICE_ACCOUNTS, which no human session can carry.
    if (g.user.get("email") or "").strip().lower() not in _OIDC_SERVICE_ACCOUNTS:
        denied = _require_admin()
        if denied is not None:
            return denied
    if not _get_auto_clear_enabled():
        logging.info("Auto-clear skipped: disabled in settings")
        return jsonify({"skipped": True, "reason": "auto-clear is disabled"}), 200

    try:
        # include_stale: at 5:30 PM the shift is today's, but a retry after
        # midnight (or a run on a day nobody published) must still find it.
        snap_id, _ = _latest_snapshot(include_stale=True)
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    if not snap_id:
        logging.info("Auto-clear: no shift to clear")
        return jsonify({"data": {"cleared_rows": 0, "cleared_completions": 0}})

    by_scheduler = (g.user.get("email") or "").strip().lower() in _OIDC_SERVICE_ACCOUNTS
    try:
        cleared_rows, cleared_completions = _end_shift(snap_id)
    except (ShiftEndIncomplete, roles.StorageReadError) as e:
        roles.invalidate_doc_cache(
            "shift_snapshot", "reviewer_shift", "completion", "shift_closeout")
        logging.warning("Auto-clear incomplete, shift kept: %s", e)
        if not by_scheduler:
            _notify_admin_shift_ended(g.user.get("email"), 0, "end-of-day clear", error=str(e))
        # 503 so Cloud Scheduler retries it.
        return jsonify({"error": f"The shift wasn't fully cleared ({e}), so it was kept. "
                                 "Try again in a moment."}), 503

    roles.invalidate_doc_cache(
        "shift_snapshot", "reviewer_shift", "completion", "shift_closeout"
    )
    if not by_scheduler:
        _notify_admin_shift_ended(g.user.get("email"), cleared_rows, "end-of-day clear")
    logging.info(
        "POST /api/shifts/auto-clear by=%s snapshot=%s rows=%d completions=%d",
        g.user.get("email"), snap_id, cleared_rows, cleared_completions,
    )
    return jsonify({"data": {"snapshot_id": snap_id,
                             "cleared_rows": cleared_rows,
                             "cleared_completions": cleared_completions}})


@app.route("/api/shifts/auto-clear/settings", methods=["GET"])
def api_auto_clear_settings_get():
    return jsonify({"data": {"enabled": _get_auto_clear_enabled()}})


@app.route("/api/shifts/auto-clear/settings", methods=["POST"])
def api_auto_clear_settings_set():
    denied = _require_admin()
    if denied is not None:
        return denied
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
        return jsonify({"error": "enabled (boolean) is required"}), 400
    enabled = body["enabled"]
    try:
        _set_auto_clear_enabled(enabled)
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    logging.info(
        "POST /api/shifts/auto-clear/settings by=%s enabled=%s",
        g.user.get("email"), enabled,
    )
    return jsonify({"data": {"enabled": enabled}})


@app.route("/api/shifts/auto-publish/settings", methods=["GET"])
def api_auto_publish_settings_get():
    return jsonify({"data": {"enabled": _get_auto_publish_enabled()}})


@app.route("/api/shifts/auto-publish/settings", methods=["POST"])
def api_auto_publish_settings_set():
    denied = _require_admin()
    if denied is not None:
        return denied
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
        return jsonify({"error": "enabled (boolean) is required"}), 400
    enabled = body["enabled"]
    try:
        _set_auto_publish_enabled(enabled)
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    logging.info(
        "POST /api/shifts/auto-publish/settings by=%s enabled=%s",
        g.user.get("email"), enabled,
    )
    return jsonify({"data": {"enabled": enabled}})


# ---------- API: Sync Team Scheduler ----------

@app.route("/api/sync/team-scheduler", methods=["POST"])
def api_sync_team_scheduler():
    denied = _require_admin()
    if denied is not None:
        return denied
    try:
        url = f"{TEAM_SCHEDULER_URL}/api/members/export?team=default"
        token = request.cookies.get("storesight_session")
        headers = {"Cookie": f"storesight_session={token}"} if token else {}
        resp = requests.get(url, headers=headers, timeout=10)
        resp.raise_for_status()

        members = resp.json().get("members", [])
        existing = {r["email"] for r in roles.list_reviewers()}
        synced = 0
        for member in members:
            email = (member.get("email") or "").strip().lower()
            name = member.get("name", "").strip()
            if email and email not in existing:
                roles.create_record("reviewer", name, email)
                synced += 1
        logging.info("POST /api/sync/team-scheduler by=%s synced=%d", g.user.get("email"), synced)
        return jsonify({"synced": synced, "total": len(members)})
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else 500
        return jsonify({"error": f"team scheduler api returned {status}"}), status
    except Exception as e:
        logging.error("Sync failed: %s", e)
        return jsonify({"error": str(e)}), 500


# ---------- API: Bloom feed + published shift snapshots ----------


_STORAGE_PATH = "/api/storage/qc-shift-assignments"


_AUTO_PUBLISH_KEY = "auto_publish_enabled"
_AUTO_CLEAR_KEY = "auto_clear_enabled"


def _find_tool_config_doc(key, force=False):
    """Return the tool_config doc for `key`, or None."""
    for doc in roles.list_docs_by_kind("tool_config", force=force):
        if (doc.get("data") or {}).get("key") == key:
            return doc
    return None


def _get_tool_flag(key, force=False):
    """True if the named tool_config flag is on. Defaults to False.

    Scheduled behaviour is opt-in, so an absent doc must read as off — that's
    what lets the Cloud Scheduler jobs exist before anyone turns them on.
    """
    doc = _find_tool_config_doc(key, force=force)
    if doc is None:
        return False
    return bool((doc.get("data") or {}).get("value"))


def _set_tool_flag(key, enabled):
    """Persist a boolean tool_config flag to Storage API."""
    data = {"kind": "tool_config", "key": key, "value": bool(enabled)}
    existing = _find_tool_config_doc(key, force=True)
    if existing:
        internal_api.put(f"{_STORAGE_PATH}/{existing['id']}", json={"data": data})
    else:
        internal_api.post(_STORAGE_PATH, json={"data": data})
    roles.invalidate_doc_cache("tool_config")


def _get_auto_publish_enabled(force=False):
    """True if scheduled auto-publish is enabled. Defaults to False."""
    return _get_tool_flag(_AUTO_PUBLISH_KEY, force=force)


def _set_auto_publish_enabled(enabled):
    """Persist the auto-publish toggle to Storage API."""
    _set_tool_flag(_AUTO_PUBLISH_KEY, enabled)


def _get_auto_clear_enabled(force=False):
    """True if the scheduled end-of-day clear is enabled. Defaults to False."""
    return _get_tool_flag(_AUTO_CLEAR_KEY, force=force)


def _set_auto_clear_enabled(enabled):
    """Persist the auto-clear toggle to Storage API."""
    _set_tool_flag(_AUTO_CLEAR_KEY, enabled)


# Fields kept in the published shift_snapshot per row. Storage API limits
# documents to ~50 KB, so everything My Tasks doesn't use is dropped before
# write. Anything here must stay in sync with the Row fields read by
# shift-assignments/app/my-tasks/page.tsx.
_PUBLISHED_ROW_FIELDS = (
    "id",
    "projectId",
    "jobId",
    "priority",
    "name",
    "unreviewedCount",
    "oldestSubmission",
    # Emails sharing a split job (see _split_sharers). Absent on normal rows.
    "splitWith",
    # When it was split — check-off only counts responses that were in by then.
    "splitAt",
)


def _compact_row(row):
    """Project a Bloom Row down to the fields My Tasks actually needs."""
    if not isinstance(row, dict):
        return row
    return {k: row[k] for k in _PUBLISHED_ROW_FIELDS if k in row}


# Storage API caps each doc at ~50 KB. We target a smaller budget so the
# doc envelope (kind, shift_snapshot_id, reviewer_email, part metadata) has
# comfortable headroom once serialized.
_REVIEWER_CHUNK_BUDGET_BYTES = 40000


def _chunk_rows_for_storage(rows):
    """Split a reviewer's row list into chunks that fit in Storage's 50KB cap.

    Returns a list of lists. Always returns at least one chunk (possibly
    empty) so callers can index deterministically.
    """
    if not rows:
        return [[]]
    chunks = []
    current = []
    current_size = 2  # `[]`
    for row in rows:
        encoded = len(json.dumps(row, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        # +1 for the comma between items
        projected = current_size + encoded + (1 if current else 0)
        if current and projected > _REVIEWER_CHUNK_BUDGET_BYTES:
            chunks.append(current)
            current = [row]
            current_size = 2 + encoded
        else:
            current.append(row)
            current_size = projected
    chunks.append(current)
    return chunks


def _compact_assignments(assignments):
    """Apply `_compact_row` to every row in an {email: Row[]} mapping."""
    out = {}
    for email, rows in assignments.items():
        if not isinstance(rows, list):
            out[email] = rows
            continue
        out[email] = [_compact_row(r) for r in rows]
    return out


def _http_error_response(exc, source="storage api"):
    """Surface the real upstream response body (if any) instead of just the status.

    Storage API returns JSON error bodies like `{"error": "document too large"}`.
    Older callers only saw `"storage api returned 400"`, which made large-snapshot
    failures impossible to diagnose. Now we unwrap the JSON `error` field, then
    fall back to the raw body, then to the status-only message.
    """
    resp = exc.response
    status = resp.status_code if resp is not None else 500
    upstream = None
    if resp is not None:
        try:
            payload = resp.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            upstream = payload.get("error") or payload.get("message")
        if not upstream:
            text = (resp.text or "").strip()
            if text:
                upstream = text[:500]
    message = (
        f"{source} returned {status}: {upstream}"
        if upstream
        else f"{source} returned {status}"
    )
    return jsonify({"error": message}), status


@app.route("/api/bloom/jobs", methods=["GET"])
def api_bloom_jobs():
    """Return prioritized Rows pulled live from /api/jobs. Admin-only."""
    denied = _require_admin_or_lead()
    if denied is not None:
        return denied
    status = request.args.get("status") or bloom.DEFAULT_STATUS
    force = request.args.get("force") == "1"
    include_aged = request.args.get("aged") == "1"
    if force:
        bloom.expire_side_caches()
    try:
        rows = bloom.fetch_prioritized_jobs(status=status, include_aged=include_aged,
                                            use_cache=not force)
    except bloom.FieldAgentAuthError as e:
        return jsonify({"error": str(e), "auth": True}), 502
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e, source="bloom api")

    # Filter out: (1) excluded jobs, (2) jobs with zero reviewable responses.
    # An excluded job some reviewer is excepted from stays in, tagged with its
    # rules, so the composer can offer it to them and nobody else.
    excepted = set()
    try:
        for rev in roles.list_reviewers():
            excepted |= set(rev.get("exclusionExceptions") or ())
    except Exception as exc:  # noqa: BLE001 — fall back to excluding everything
        logging.warning("exclusion exceptions lookup failed: %s", exc)
    filtered = []
    for r in rows:
        if _is_excluded_job(r, excepted):
            continue
        unreviewable = int(r.get("unreviewedCount") or 0)
        if unreviewable <= 0:
            continue
        rules = _exclusion_rules(r)
        if rules:
            r = {**r, "excludedRules": sorted(rules)}
        filtered.append(r)

    logging.info(
        "GET /api/bloom/jobs by=%s status=%s count=%d (filtered from %d)",
        g.user.get("email"), status, len(filtered), len(rows),
    )
    return jsonify({"data": filtered})


@app.route("/api/bloom/projects", methods=["GET"])
def api_bloom_projects():
    """Return project-level summaries derived from the cached Bloom rows.

    One entry per unique projectId: {projectId, projectName, jidCount,
    oldestSubmission}. Shares the 60s cache with /api/bloom/jobs — calling
    force=1 on the jobs endpoint is enough to refresh both.
    """
    denied = _require_admin_or_lead()
    if denied is not None:
        return denied
    status = request.args.get("status") or bloom.DEFAULT_STATUS
    try:
        rows = bloom.fetch_prioritized_jobs(status=status)
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e, source="bloom api")
    rows = [r for r in rows if not _is_excluded_job(r)]
    summaries = bloom.project_summaries(rows)
    logging.info(
        "GET /api/bloom/projects by=%s status=%s count=%d",
        g.user.get("email"), status, len(summaries),
    )
    return jsonify({"data": summaries})


@app.route("/api/bloom/submission-ages", methods=["GET"])
def api_bloom_submission_ages():
    """Return oldest aged pending submission date per job_id.

    Returns: {data: {"<job_id>": "<iso8601>", ...}, loading: bool}

    Served straight off the job feed, which now carries `extras.oldestAged`
    from one date-bounded `/api/responsegroups` query (see
    `bloom.fetch_aged_submissions`). `loading` is always False and is kept
    only so the frontend's existing poll keeps working — there is nothing
    left to wait for.

    This replaced a background thread that walked every job with
    `old_sub > 0` and issued one `/api/responsegroups` call per job, paced at
    1.1s to stay under the rate limit. That scan could not work: `old_sub` is
    zero on every row upstream returns, so it always iterated an empty list
    and the cache it filled stayed empty — which is why Old Submissions and
    the "older than N days" filter showed nothing while aged work sat in the
    queue. Even with a working seed it cost ~300 sequential calls per refresh.
    """
    denied = _require_admin_or_lead()
    if denied is not None:
        return denied

    try:
        rows = bloom.fetch_prioritized_jobs()
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e, source="bloom api")

    data = {}
    for r in rows:
        oldest = str((r.get("extras") or {}).get("oldestAged") or "")
        if not oldest:
            continue
        jid = str(r.get("jobId") or r.get("id") or "")
        if jid:
            data[jid] = oldest

    return jsonify({"data": data, "loading": False})


@app.route("/api/shifts/latest", methods=["GET"])
def api_shifts_latest():
    """Return the most recent shift_snapshot doc, or {data: null}."""
    try:
        snaps = roles.list_docs_by_kind("shift_snapshot")
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    if not snaps:
        return jsonify({"data": None})
    # list_docs_by_kind paginates newest-first (Storage API default).
    latest = snaps[0]
    return jsonify({"data": {"id": latest.get("id"), **(latest.get("data") or {})}})


def _try_delete(doc_id):
    """Best-effort delete used for rollback — never raises."""
    if not doc_id:
        return
    try:
        internal_api.delete(f"{_STORAGE_PATH}/{doc_id}")
    except Exception:  # noqa: BLE001 — rollback is best-effort
        logging.warning("rollback delete failed for doc_id=%s", doc_id)


def _delete_doc(doc_id):
    """Delete one Storage doc. True if it's gone (a 404 counts: someone got
    there first), False if the delete failed. Never raises."""
    if not doc_id:
        return True
    try:
        internal_api.delete(f"{_STORAGE_PATH}/{doc_id}")
        return True
    except requests.exceptions.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 404:
            return True
        logging.warning("delete failed for doc_id=%s: %s", doc_id, exc)
    except Exception as exc:  # noqa: BLE001
        logging.warning("delete failed for doc_id=%s: %s", doc_id, exc)
    return False


class ShiftEndIncomplete(Exception):
    """Some of a shift's assignments couldn't be deleted, so it was kept."""

    def __init__(self, failed, cleared_rows, cleared_completions):
        super().__init__(f"{failed} assignment doc(s) couldn't be deleted")
        self.failed = failed
        self.cleared_rows = cleared_rows
        self.cleared_completions = cleared_completions


def _end_shift(snap_id):
    """Delete a whole shift: every reviewer's rows, its completions and
    close-out marks, then the snapshot. Returns (cleared_rows,
    cleared_completions).

    All or nothing for the part that matters. The rows are read straight from
    Storage, not the warm cache, and the snapshot goes only once every
    reviewer_shift doc is confirmed gone. On 2026-11-19 two clears read a
    cache that was missing the newest assignments (or had their deletes
    fail quietly), deleted the snapshot anyway, and left those assignments
    pointing at a shift that no longer existed. The next publish saw no
    shift running and started a fresh one, so the reviewers it left out
    vanished. Raises ShiftEndIncomplete (snapshot kept, safe to retry) or
    roles.StorageReadError (nothing deleted).
    """
    reviewer_docs = [
        d for d in _read_docs("reviewer_shift", force=True, strict=True)
        if (d.get("data") or {}).get("shift_snapshot_id") == snap_id
    ]
    cleared_rows = 0
    failed = 0
    for d in reviewer_docs:
        if _delete_doc(d.get("id")):
            cleared_rows += len((d.get("data") or {}).get("rows") or [])
            roles.cache_remove_doc("reviewer_shift", d.get("id"))
        else:
            failed += 1

    # Completions and close-out marks don't decide whether the shift is gone;
    # a leftover one is purged with the day's shift docs.
    cleared_completions = 0
    for c in _list_completions_for_snapshot(snap_id, include_superseded=True):
        if _delete_doc(c.get("id")):
            cleared_completions += 1
    for doc in roles.list_docs_by_kind("shift_closeout"):
        if (doc.get("data") or {}).get("shift_snapshot_id") == snap_id:
            _delete_doc(doc.get("id"))

    if failed or not _delete_doc(snap_id):
        raise ShiftEndIncomplete(failed or 1, cleared_rows, cleared_completions)
    return cleared_rows, cleared_completions


def _notify_admin_shift_ended(by_email, cleared_rows, how, error=None):
    """DM the admin whenever someone ends the whole shift, so a clear never
    goes unexplained again: on 2026-11-19 two shifts were ended mid-morning
    and nothing recorded who. Never raises."""
    target = (os.environ.get("SLACK_ADMIN_USER_ID") or "").strip() or _ADMIN_SLACK_USER_ID
    name = _person_display_name(by_email)
    now = datetime.datetime.now(_SHIFT_TZ).strftime("%-I:%M %p")
    if error:
        text = (f":warning: *{name}* tried to end the shift ({how}) at {now}, "
                f"but it didn't finish: {error}. The shift was kept.")
    else:
        text = (f":stop_sign: *{name}* ended the shift ({how}) at {now} — "
                f"{cleared_rows} assigned job{'' if cleared_rows == 1 else 's'} cleared "
                f"for every reviewer.")
    try:
        internal_api.post("/api/slack/post", json={"channel": target, "text": text})
    except Exception as exc:  # noqa: BLE001 — DM is best-effort
        logging.warning("failed to send shift-ended DM: %s", exc)


def _person_display_name(email):
    """Roster name for an admin, lead or reviewer, else the email."""
    norm = (email or "").strip().lower()
    for lister in (roles.list_admins, roles.list_leads, roles.list_reviewers):
        try:
            for r in lister():
                if (r.get("email") or "").strip().lower() == norm and r.get("name"):
                    return r["name"]
        except Exception:  # noqa: BLE001 — name lookup is best-effort
            continue
    return email


# Spacing between background deletes. ~30/min leaves half the 60 req/min
# Internal API budget for the publish and refills running alongside it.
_BG_DELETE_INTERVAL = 2.0


def _delete_docs_bg(doc_ids):
    """Delete a batch of Storage docs off the request path.

    Used for cleanup that's already reflected in the warm cache (so reads are
    correct immediately) and only needs to happen in Storage eventually —
    e.g. yesterday's shift docs reclaimed on publish. Runs sequentially and
    paced so it shares the 60 req/min Storage limit instead of bursting it.
    """
    for i, doc_id in enumerate(doc_ids):
        if i and _BG_DELETE_INTERVAL:
            time.sleep(_BG_DELETE_INTERVAL)
        _try_delete(doc_id)


def _run_in_background(fn, *args):
    """Start `fn(*args)` on a daemon thread. Tests patch this to run inline."""
    threading.Thread(target=fn, args=args, daemon=True).start()


# --- End-of-day clear, run from inside the app --------------------------------
# "Clear shifts at end of day" was built for a Cloud Scheduler job hitting
# /api/shifts/auto-clear at 5:30 PM, but the Cloud Scheduler API has never been
# enabled in storesight-internal-tools, so that job doesn't exist and the clear
# never ran (found 2026-12-02: the switch was on, a 4 PM shift was still up at
# 11:30 PM). So the app does it itself: the first signed-in request after
# 5:30 PM Central ends any shift published before then, on a background thread.
# If nobody opens the app that evening it waits for the next request; the
# day-boundary expiry already hides it from reads meanwhile.
_EOD_CLEAR_AT = datetime.time(17, 30)
_EOD_CHECK_INTERVAL = 60.0  # seconds between checks on one instance
_eod_clear_lock = threading.Lock()
_eod_next_check = [0.0]  # time.monotonic() before which requests skip the check


def _eod_cutoff(now):
    """The most recent 5:30 PM Central at or before `now` (an aware datetime)."""
    now = now.astimezone(_SHIFT_TZ)
    today = datetime.datetime.combine(now.date(), _EOD_CLEAR_AT, tzinfo=_SHIFT_TZ)
    if now >= today:
        return today
    yesterday = now.date() - datetime.timedelta(days=1)
    return datetime.datetime.combine(yesterday, _EOD_CLEAR_AT, tzinfo=_SHIFT_TZ)


def _end_of_day_clear_check(now=None):
    """End the current shift if it was published before the latest 5:30 PM
    cutoff and the switch is on. Returns the cleared snapshot id, else None.

    A shift published after 5:30 is left alone until the next day's cutoff:
    someone publishing in the evening means it. A timestamp that won't parse
    is left alone too — clearing a live shift is the worse mistake. Never
    raises; a failed run is retried by the next check.
    """
    if not _eod_clear_lock.acquire(blocking=False):
        return None  # another request on this instance is already on it
    try:
        if not _get_auto_clear_enabled():
            return None
        cutoff = _eod_cutoff(now or datetime.datetime.now(_SHIFT_TZ))
        snap_id, data = _latest_snapshot(include_stale=True)
        published = _parse_iso_utc((data or {}).get("published_at")) if snap_id else None
        if published is None or published >= cutoff:
            return None
        # The warm cache can be behind (or another instance may have cleared
        # and someone republished). Confirm against Storage before deleting.
        snap_id2, _ = _latest_snapshot(include_stale=True, strict=True)
        if snap_id2 != snap_id:
            return None
        cleared_rows, cleared_completions = _end_shift(snap_id)
        roles.invalidate_doc_cache(
            "shift_snapshot", "reviewer_shift", "completion", "shift_closeout")
        logging.info(
            "end-of-day clear: snapshot=%s published=%s rows=%d completions=%d",
            snap_id, published.isoformat(), cleared_rows, cleared_completions)
        return snap_id
    except Exception as exc:  # noqa: BLE001 — retried on the next check
        roles.invalidate_doc_cache(
            "shift_snapshot", "reviewer_shift", "completion", "shift_closeout")
        logging.warning("end-of-day clear failed, shift kept: %s", exc)
        return None
    finally:
        _eod_clear_lock.release()


@app.before_request
def _maybe_end_day_shift():
    """Kick off the end-of-day check at most once a minute per instance.

    Registered after require_auth, so it only runs for requests that passed
    auth. Skipped under LOCAL_DEV: a local server uses the dev token against
    production Storage and must not end the team's shift.
    """
    if LOCAL_DEV or request.path in ("/health", "/version") or not getattr(g, "user", None):
        return None
    now = time.monotonic()
    if now < _eod_next_check[0]:
        return None
    _eod_next_check[0] = now + _EOD_CHECK_INTERVAL
    # Runs before 5:30 too: the cutoff is then yesterday's, so a shift left
    # up overnight (nobody opened the app that evening) still gets ended.
    _run_in_background(_end_of_day_clear_check)
    return None


@app.route("/api/shifts/publish", methods=["POST"])
def api_shifts_publish():
    """Admin publishes a shift.

    Storage API caps documents at ~50 KB, so we never store the full
    {email: rows} map in one doc. Instead we write:
      • one slim `shift_snapshot` index doc (metadata + reviewer emails)
      • one `reviewer_shift` doc per reviewer with their rows

    `/api/shifts/my` joins back by `shift_snapshot_id + reviewer_email`.
    If any per-reviewer write fails, everything written so far is rolled
    back so we never leave an orphan index pointing at missing rows.
    """
    denied = _require_admin_or_lead()
    if denied is not None:
        return denied
    body = request.get_json(silent=True) or {}
    return _publish_assignments(body, g.user.get("email", ""))


def _publish_assignments(body, published_by):
    """The publish itself, for the route above and for auto-publish: merge
    into the running shift when there is one, else start a new snapshot.
    `body` is {"assignments": {email: rows}, "flags": {...}}. Returns a Flask
    response."""
    assignments = body.get("assignments")
    if not isinstance(assignments, dict):
        return jsonify({"error": "assignments must be an object"}), 400
    flags = body.get("flags") or {}
    split_at = datetime.datetime.now(datetime.timezone.utc).isoformat()

    normalized = {}
    for email, rows in assignments.items():
        key = (email or "").strip().lower()
        if not key:
            continue
        if not isinstance(rows, list):
            continue
        # Filter out excluded jobs and empty jobs (no responses to review).
        # Re-checked here rather than trusting the composer: the client-side
        # pool filter is bypassable (pins, a stale bundle), and an excluded
        # client like Menasha must never reach a reviewer.
        valid_rows = []
        filtered_jobs = []
        allowed = _reviewer_exceptions(key)
        for r in rows:
            job_id = _job_key(r)
            if _is_excluded_job(r, allowed):
                filtered_jobs.append((job_id, "excluded"))
                continue
            unreviewable = int(r.get("unreviewedCount") or 0)
            # Only assign jobs with actual reviewable responses. Jobs with only
            # auto-rejected responses (from CF) have nothing for the reviewer to do.
            if unreviewable > 0:
                row = _compact_row(r)
                # Keep a split only if it's real and names this reviewer.
                sharers = _split_sharers(row)
                if sharers and key in sharers:
                    row["splitWith"] = sharers
                    row["splitAt"] = split_at
                else:
                    row.pop("splitWith", None)
                    row.pop("splitAt", None)
                valid_rows.append(row)
            else:
                filtered_jobs.append((job_id, f"zero_reviewable(count={unreviewable})"))
        if filtered_jobs:
            logging.warning(
                "publish: filtered out %d jobs for %s (reasons: %s)",
                len(filtered_jobs), key, filtered_jobs[:5],
            )
        if valid_rows:
            logging.warning(
                "publish: assigned %d jobs to %s (after filtering %d)",
                len(valid_rows), key, len(filtered_jobs),
            )
            normalized[key] = valid_rows
        else:
            logging.warning(
                "publish: NO jobs assigned to %s after filtering (filtered %d with 0 work)",
                key, len(filtered_jobs),
            )

    if not normalized:
        return jsonify({"error": "assignments cannot be empty — assign at least one reviewer before publishing"}), 400
    # Decided on everyone published, before any are dropped as unchanged: a
    # re-publish of the team with new options still sets them.
    team_options = _sets_team_options(normalized)

    # Cross-reviewer dedup: if the same job somehow appears in multiple reviewers'
    # lists, keep it only for the first reviewer (alphabetical). This is a safety
    # net — the frontend already deduplicates, but belt-and-suspenders here.
    #
    # A split job is the one sanctioned repeat: it may appear for each reviewer
    # its splitWith names, provided every copy agrees on who that is. A copy
    # that disagrees is treated as an accidental duplicate and dropped.
    split_of: dict = {}  # job key -> sharers, when every copy agrees
    unshareable: set = set()
    for email in sorted(normalized.keys()):
        for r in normalized[email]:
            jk, sharers = _job_key(r), _split_sharers(r)
            if not jk:
                continue
            if jk in split_of or jk in unshareable:
                if split_of.get(jk) != sharers:
                    split_of.pop(jk, None)
                    unshareable.add(jk)
            elif sharers:
                split_of[jk] = sharers
            else:
                unshareable.add(jk)  # an unsplit copy: no repeats allowed
    seen_job_keys: set = set()
    reviewer_emails = sorted(normalized.keys())
    for email in reviewer_emails:
        deduped = []
        for r in normalized[email]:
            jk = str(r.get("jobId") or r.get("id") or "")
            shared = bool(jk) and _split_sharers(r) == split_of.get(jk) and email in split_of.get(jk, [])
            if not jk or jk not in seen_job_keys or shared:
                deduped.append(r)
                if jk:
                    seen_job_keys.add(jk)
        normalized[email] = deduped

    published_at = datetime.datetime.now(datetime.timezone.utc).isoformat()

    # Reclaim yesterday's shift before publishing today's (see auto-publish).
    try:
        _purge_stale_shift_docs()
    except requests.exceptions.HTTPError as e:
        logging.warning("stale-shift purge failed, continuing: %s", e)

    # Merge-into-existing-snapshot: if an active shift is already live, add or
    # replace only the reviewers being published — everyone else keeps their rows.
    # Only create a brand-new snapshot when there is no active shift at all.
    # Strict: a failed read must refuse, never read as "no shift running" —
    # that started a new shift over the live one and deleted the published
    # reviewers' completions.
    try:
        existing_snap_id, existing_snap_data = _latest_snapshot(strict=True)
    except (requests.exceptions.HTTPError, roles.StorageReadError) as e:
        logging.warning("publish refused: couldn't read the current shift: %s", e)
        return jsonify({
            "error": "Couldn't read the current shift, so nothing was published. Try again in a moment.",
        }), 503

    if existing_snap_id:
        # Adding to a live shift. For each reviewer being published, their new
        # row set is everything they already hold (completed jobs included, so
        # those still read as Done and keep their completion) plus the newly
        # picked jobs nobody holds yet. Their old reviewer_shift docs are then
        # REPLACED by the new ones — My Tasks unions every doc for a reviewer,
        # so leaving the old ones behind kept jobs the merge had dropped.
        #
        # This used to drop completed jobs from the merged set, keep the old
        # docs anyway, and delete every completion not in the merged set. Any
        # top-up of a reviewer who had finished work therefore deleted the
        # completions for everything they'd finished while the old doc kept
        # those jobs on their list — so it all came back as pending. Confirmed
        # in production 2026-09-23 (a reviewer's 20 completions wiped by one
        # top-up).
        try:
            # Forced: another instance may have just written a refill chunk,
            # and missing it here hands that job to a second reviewer.
            all_shift_docs = _read_docs("reviewer_shift", force=True, strict=True)
        except requests.exceptions.HTTPError as e:
            return _http_error_response(e)
        except roles.StorageReadError as e:
            logging.warning("publish refused: couldn't read current assignments: %s", e)
            return jsonify({
                "error": "Couldn't read the current assignments, so nothing was published. Try again in a moment.",
            }), 503
        existing_jobs_by_email: dict = {}
        old_doc_ids_by_email: dict = {}
        prior_starts: dict = {}  # email -> earliest assigned_at, see _reviewer_shift_start
        prior_batch_size: dict = {}  # email -> allotment from their current docs
        all_existing_keys: set = set()
        existing_holders: dict = {}  # job key -> emails holding it now
        # Oldest part first: _dedup_rows keeps the newest copy of a job.
        for doc in _by_part(all_shift_docs):
            doc_data = doc.get("data") or {}
            if doc_data.get("shift_snapshot_id") != existing_snap_id:
                continue
            reviewer_email = (doc_data.get("reviewer_email") or "").strip().lower()
            rows = doc_data.get("rows") or []
            existing_jobs_by_email.setdefault(reviewer_email, []).extend(rows)
            old_doc_ids_by_email.setdefault(reviewer_email, []).append(doc.get("id"))
            prior_starts[reviewer_email] = _earliest_assigned_at(
                [doc_data], prior_starts.get(reviewer_email))
            if doc_data.get("batch_size"):
                prior_batch_size[reviewer_email] = max(
                    prior_batch_size.get(reviewer_email, 0), int(doc_data["batch_size"]))
            for r in rows:
                if _job_key(r):
                    all_existing_keys.add(_job_key(r))
                    existing_holders.setdefault(_job_key(r), set()).add(reviewer_email)

        try:
            all_completions = _list_completions_for_snapshot(existing_snap_id)
        except requests.exceptions.HTTPError as e:
            # Without completions we can't tell finished work from pending, and
            # guessing wrong either resurrects or loses it. Refuse instead.
            return _http_error_response(e)
        completed_by_email: dict = {}
        for c in all_completions:
            if _completion_job_key(c):
                completed_by_email.setdefault(
                    (c.get("reviewer_email") or "").strip().lower(), set()
                ).add(_completion_job_key(c))

        added_by_email: dict = {}
        live_count_by_email: dict = {}
        stamped_by_email: dict = {}
        for email in reviewer_emails:
            done = completed_by_email.get(email, set())
            # Jobs this publish splits with this reviewer.
            split_here = {_job_key(r): r for r in normalized[email] if _split_sharers(r)}
            kept = []
            stamped = 0
            allowed = _reviewer_exceptions(email)
            for r in _dedup_rows(existing_jobs_by_email.get(email, [])):
                if _is_excluded_job(r, allowed):
                    continue
                if _job_key(r) in done or int(r.get("unreviewedCount") or 0) > 0:
                    # A job they already hold that is now being split: same
                    # row, newly marked as shared.
                    split_row = split_here.get(_job_key(r))
                    sharers = _split_sharers(split_row)
                    if sharers and _job_key(r) not in done and _split_sharers(r) != sharers:
                        # Take the split's count too, so every sharer's share
                        # is cut from the same total.
                        r = {**r, "splitWith": sharers, "splitAt": split_row.get("splitAt"),
                             "unreviewedCount": split_row.get("unreviewedCount", r.get("unreviewedCount"))}
                        stamped += 1
                    kept.append(r)
            stamped_by_email[email] = stamped

            def _is_new(r):
                k = _job_key(r)
                if k not in all_existing_keys:
                    return True
                # Already on the shift: only a split adds it here, and only when
                # this reviewer doesn't hold it yet and everyone who does is
                # part of the split — never take a job out from under someone.
                sharers = _split_sharers(r)
                holders = existing_holders.get(k, set())
                return bool(sharers) and email not in holders and holders <= set(sharers)

            new_jobs = [r for r in normalized[email] if _is_new(r)]
            added_by_email[email] = new_jobs
            live_count_by_email[email] = (
                sum(1 for r in kept if _job_key(r) not in done) + len(new_jobs)
            )
            normalized[email] = kept + new_jobs

        # A reviewer whose picks were all already assigned (often their own
        # held or completed jobs, which the composer keeps visible for re-cuts)
        # gains nothing. Leave them untouched instead of rewriting their docs.
        unchanged = [e for e in reviewer_emails
                     if not added_by_email[e] and not stamped_by_email[e]]
        for email in unchanged:
            logging.warning(
                "publish: every job picked for %s is already assigned — "
                "leaving their shift untouched", email,
            )
            del normalized[email]
        reviewer_emails = [e for e in reviewer_emails if e not in unchanged]
        if not reviewer_emails:
            return jsonify({
                "error": "every selected job is already assigned or completed — nothing to publish",
            }), 400

        snapshot_id = existing_snap_id
        written = []
        for email in reviewer_emails:
            chunks = _chunk_rows_for_storage(normalized[email])
            live_rows = [r for r in normalized[email]
                         if _job_key(r) not in completed_by_email.get(email, set())]
            for idx, chunk in enumerate(chunks):
                doc = {
                    "kind": "reviewer_shift",
                    "shift_snapshot_id": snapshot_id,
                    "reviewer_email": email,
                    "rows": chunk,
                    "part": idx,
                    "part_count": len(chunks),
                    # The allotment auto-refill tops up to: live work only, or
                    # every re-publish would grow it by the completed jobs.
                    # Never below what they had: a top-up of a few jobs onto a
                    # nearly-done reviewer stamped those few as their allotment,
                    # and every later refill was that small.
                    "batch_size": max(live_count_by_email[email],
                                      prior_batch_size.get(email, 0)),
                    # Response total, not just job count — auto-refill tops up to
                    # a comparable amount of work rather than a job count.
                    "batch_responses": sum(_row_responses(r) for r in live_rows),
                    # Read back only for _OWN_OPTIONS_REVIEWERS; everyone
                    # else follows the snapshot's team options.
                    "prioritization_flags": flags,
                    # Kept from their earlier docs: a top-up isn't a new start.
                    "assigned_at": prior_starts.get(email) or published_at,
                }
                try:
                    r = internal_api.post(_STORAGE_PATH, json={"data": doc})
                except requests.exceptions.HTTPError as e:
                    for did in written:
                        _try_delete(did)
                    return _http_error_response(e)
                written.append((r.get("data") or {}).get("id"))

        # Only now that the replacements exist, retire the old docs.
        for email in reviewer_emails:
            for did in old_doc_ids_by_email.get(email, []):
                _try_delete(did)
                roles.cache_remove_doc("reviewer_shift", did)

        # Update the snapshot's reviewer_emails to include the new reviewers.
        existing_emails = set(existing_snap_data.get("reviewer_emails") or [])
        merged_emails = sorted(existing_emails | set(reviewer_emails))
        updated_snap = {
            **existing_snap_data,
            "reviewer_emails": merged_emails,
            "last_updated_at": published_at,
            "last_updated_by": published_by,
            # The team's options. A publish of only _OWN_OPTIONS_REVIEWERS
            # leaves them alone.
            "prioritization_flags": (
                flags if team_options else existing_snap_data.get("prioritization_flags") or {}),
        }
        try:
            internal_api.put(f"{_STORAGE_PATH}/{snapshot_id}", json={"data": updated_snap})
        except requests.exceptions.HTTPError as e:
            # Non-fatal, but the team's options didn't change with it.
            logging.warning("publish: failed to update snapshot %s: %s", snapshot_id, e)

        roles.invalidate_doc_cache("shift_snapshot", "reviewer_shift")
        logging.info(
            "POST /api/shifts/publish (merge) by=%s snapshot_id=%s reviewers=%d",
            published_by, snapshot_id, len(reviewer_emails),
        )
        # Send Slack notification
        job_count = sum(len(added_by_email[e]) for e in reviewer_emails)
        reviewer_count = len(reviewer_emails)
        slack_msg = f"📋 *Shift assignments published* — {job_count} job{'' if job_count == 1 else 's'} assigned to {reviewer_count} reviewer{'' if reviewer_count == 1 else 's'}"
        _send_slack_notification(slack_msg)

        return jsonify({"data": {"id": snapshot_id, "published_at": published_at}}), 201

    # No active snapshot — create a fresh one.
    # Clear any old completions for all reviewers so they start with a clean slate.
    # (This prevents completions from the previous shift from applying to new job IDs.)
    for email in reviewer_emails:
        try:
            # Get completions from ANY snapshot (not limited to existing_snap_id).
            all_completions = roles.list_docs_by_kind("completion")
            for c in all_completions:
                c_data = c.get("data") or {}
                if (c_data.get("reviewer_email") or "").strip().lower() == email.strip().lower():
                    try:
                        internal_api.delete(f"{_STORAGE_PATH}/{c.get('id')}")
                    except requests.exceptions.HTTPError:
                        pass
                    roles.cache_remove_doc("completion", c.get("id"))
        except Exception:
            pass  # Best-effort cleanup — don't block publish on completion deletion

    index_doc = {
        "kind": "shift_snapshot",
        "published_at": published_at,
        "published_by": published_by,
        "reviewer_emails": reviewer_emails,
        # The team's options; none yet if only _OWN_OPTIONS_REVIEWERS are on it.
        "prioritization_flags": flags if team_options else {},
    }
    try:
        resp = internal_api.post(_STORAGE_PATH, json={"data": index_doc})
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    snapshot_id = (resp.get("data") or {}).get("id")

    written = []
    for email in reviewer_emails:
        chunks = _chunk_rows_for_storage(normalized[email])
        for idx, chunk in enumerate(chunks):
            doc = {
                "kind": "reviewer_shift",
                "shift_snapshot_id": snapshot_id,
                "reviewer_email": email,
                "rows": chunk,
                "part": idx,
                "part_count": len(chunks),
                "batch_size": len(normalized[email]),
                # Response total, not just job count — auto-refill tops up to a
                # comparable amount of work rather than a job count.
                "batch_responses": sum(_row_responses(r) for r in normalized[email]),
                "prioritization_flags": flags,
                "assigned_at": published_at,
            }
            try:
                r = internal_api.post(_STORAGE_PATH, json={"data": doc})
            except requests.exceptions.HTTPError as e:
                for did in written:
                    _try_delete(did)
                _try_delete(snapshot_id)
                return _http_error_response(e)
            written.append((r.get("data") or {}).get("id"))

    roles.invalidate_doc_cache("shift_snapshot", "reviewer_shift")
    logging.info(
        "POST /api/shifts/publish by=%s snapshot_id=%s reviewers=%d",
        published_by, snapshot_id, len(reviewer_emails),
    )
    # Send Slack notification (the merge-publish branch above sends its own).
    job_count = sum(len(rows) for rows in normalized.values())
    reviewer_count = len(normalized)
    slack_msg = f"📋 *Shift assignments published* — {job_count} job{'' if job_count == 1 else 's'} assigned to {reviewer_count} reviewer{'' if reviewer_count == 1 else 's'}"
    _send_slack_notification(slack_msg)

    return jsonify({"data": {"id": snapshot_id, "published_at": published_at}}), 201


# Shifts run inside a single working day (earliest 8:00 AM, latest 6:00 PM), so a
# snapshot published on an earlier local day is finished, never mid-flight.
_SHIFT_TZ = ZoneInfo("America/Chicago")


def _local_shift_date(iso_timestamp):
    """Local (US Central) calendar date for an ISO timestamp, or None.

    The QC team is in Arkansas, so day boundaries are Central, not UTC —
    a shift published at 4 PM CDT is stored as 21:00Z and must still count as
    that day rather than rolling over at 7 PM local.
    """
    if not iso_timestamp:
        return None
    try:
        ts = datetime.datetime.fromisoformat(str(iso_timestamp).replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=datetime.timezone.utc)
    return ts.astimezone(_SHIFT_TZ).date()


def _is_stale_snapshot(snapshot_data):
    """True if this snapshot was published on an earlier local day.

    A snapshot with no readable timestamp is treated as current: hiding a shift
    because its date failed to parse would be a worse failure than showing a
    stale one.
    """
    published = (snapshot_data or {}).get("published_at")
    day = _local_shift_date(published)
    if day is None:
        return False
    return day < datetime.datetime.now(_SHIFT_TZ).date()


# One purge at a time per instance. Back-to-back publishes (staggered
# auto-publish runs, an admin top-up) would otherwise each queue the same
# deletes and double the load on the rate limit.
_purge_lock = threading.Lock()
_purge_running = False


def _purge_stale_shift_docs():
    """Reclaim shift docs from earlier local days. Returns (snaps, rows, completions).

    The read paths hide a stale shift, but hiding alone would let docs pile up
    against the 10k-per-namespace Storage cap, so a publish also reclaims them.

    The deletes run in the background. There's one Storage call per doc —
    every completion from yesterday — and on the first publish of the day that
    used to hold the publish for minutes behind the rate limit. Nothing has to
    wait for them: the stale docs are dropped from the warm cache here, and the
    read paths hide a stale shift anyway if a rescan brings some back before
    they're gone. Children go first and the snapshot last, so an interrupted
    run leaves the snapshot behind for the next publish to find and finish.

    Best-effort: a failed delete is logged and skipped. The counts returned are
    what was queued, not what was confirmed deleted.
    """
    global _purge_running
    stale_ids = set()
    snap_ids = set()
    rows = 0
    for doc in roles.list_docs_by_kind("shift_snapshot"):
        snap_ids.add(doc.get("id"))
        if _is_stale_snapshot(doc.get("data") or {}):
            stale_ids.add(doc.get("id"))
    # The check-off log outlives shifts by design, so it ages out on its own
    # clock rather than with a stale snapshot.
    expired_logs = _expired_checkoff_log_docs()
    today = datetime.datetime.now(_SHIFT_TZ).date()

    def doomed(doc):
        """Belongs to a stale shift, or is an orphan: its snapshot is gone
        (a clear that deleted the snapshot but missed some of its docs) and
        it was created on an earlier day. Orphans used to stay forever, since
        only a snapshot that still existed led the purge to its docs — on
        2026-12-03 three reviewer_shift docs from the day before sat with no
        snapshot. The earlier-day rule is what makes this safe: a read that
        misses today's live snapshot can't make today's docs look orphaned."""
        sid = (doc.get("data") or {}).get("shift_snapshot_id")
        if not sid:
            return False
        if sid in stale_ids:
            return True
        if sid in snap_ids:
            return False
        created = _doc_created_local_date(doc)
        return created is not None and created < today

    queued = list(expired_logs)  # (kind, doc_id), deletion order
    orphans = 0
    for doc in roles.list_docs_by_kind("reviewer_shift"):
        data = doc.get("data") or {}
        if doomed(doc):
            rows += len(data.get("rows") or [])
            queued.append(("reviewer_shift", doc.get("id")))
            orphans += data.get("shift_snapshot_id") not in stale_ids
    comps = 0
    for doc in roles.list_docs_by_kind("completion"):
        if doomed(doc):
            queued.append(("completion", doc.get("id")))
            comps += 1
    for kind in ("shift_closeout", "split_open"):
        for doc in roles.list_docs_by_kind(kind):
            if doomed(doc):
                queued.append((kind, doc.get("id")))
    if not stale_ids and len(queued) == 0:
        return 0, 0, 0
    for sid in stale_ids:
        queued.append(("shift_snapshot", sid))

    with _purge_lock:
        if _purge_running:
            logging.info("stale-shift purge already running, skipping")
            return 0, 0, 0
        _purge_running = True

    # Drop them from the warm cache rather than invalidating it: invalidating
    # left these kinds cold, so the publish's next read paid a full
    # synchronous namespace scan.
    for kind, doc_id in queued:
        roles.cache_remove_doc(kind, doc_id)

    def run():
        global _purge_running
        try:
            _delete_docs_bg([doc_id for _, doc_id in queued])
            logging.info("purged stale shift docs: snapshots=%d rows=%d completions=%d "
                         "checkoff_logs=%d orphaned_reviewer_shifts=%d total=%d",
                         len(stale_ids), rows, comps, len(expired_logs), orphans,
                         len(queued))
        finally:
            with _purge_lock:
                _purge_running = False

    try:
        _run_in_background(run)
    except Exception:
        with _purge_lock:
            _purge_running = False
        raise
    return len(stale_ids), rows, comps


def _doc_created_local_date(doc):
    """Local (Central) date a Storage doc was created, from its top-level
    `created_at` (epoch seconds or ISO), else None."""
    raw = (doc or {}).get("created_at")
    if raw in (None, ""):
        return None
    try:
        ts = datetime.datetime.fromtimestamp(float(raw), datetime.timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        ts = _parse_iso_utc(raw)
        if ts is None:
            return None
    return ts.astimezone(_SHIFT_TZ).date()


def _read_docs(kind, force=False, strict=False):
    """roles.list_docs_by_kind, raising roles.StorageReadError under `strict`
    when Storage couldn't be read rather than returning a cached or empty
    fallback."""
    docs = roles.list_docs_by_kind(kind, force=True) if force else roles.list_docs_by_kind(kind)
    if strict and roles.read_failed():
        raise roles.StorageReadError(f"couldn't read {kind} docs from Storage")
    return docs


def _latest_snapshot(reviewer_shift_docs=None, include_stale=False, strict=False):
    """Helper — return (snapshot_id, snapshot_data) or (None, None).

    Skips snapshots where all reviewer_shift docs have zero rows (empty publish),
    and — unless include_stale — snapshots published on an earlier local day, so
    yesterday's assignments don't linger in My Tasks. Callers that need to act on
    a finished shift (clearing it, for instance) pass include_stale=True.
    Pass pre-fetched reviewer_shift_docs to avoid a duplicate storage scan when
    the caller already has them.

    `strict=True` reads straight from Storage and raises
    roles.StorageReadError when it can't, rather than answering "no shift".
    Publish paths must use it: they start a brand-new shift on (None, None),
    which hides everyone else's work and clears the published reviewers'
    completions.
    """
    # Strict callers also read authoritatively. The warm cache can be minutes
    # behind (or behind another instance's writes), and to a publish a missing
    # shift means "start a new one", which hides everyone else's work. One
    # forced scan refreshes every kind, so the reviewer_shift read below
    # comes from the same scan.
    snaps = _read_docs("shift_snapshot", force=strict, strict=strict)
    if not snaps:
        return None, None

    if reviewer_shift_docs is None:
        reviewer_shift_docs = _read_docs("reviewer_shift", strict=strict)

    snap_row_counts: dict = {}
    for d in reviewer_shift_docs:
        data = d.get("data") or {}
        sid = data.get("shift_snapshot_id")
        if sid:
            snap_row_counts[sid] = snap_row_counts.get(sid, 0) + len(data.get("rows") or [])

    for snap in snaps:
        data = snap.get("data") or {}
        row_count = snap_row_counts.get(snap.get("id"), 0)
        # Accept snapshots that have rows — whether or not reviewer_emails is set
        # (older snapshots published before merge-publish don't have that field).
        if row_count > 0:
            if not include_stale and _is_stale_snapshot(data):
                continue
            return snap.get("id"), data

    return None, None


def _rows_for_reviewer(snapshot_id, email, force=False):
    """Return the per-reviewer rows stored under the given snapshot.

    Assembles all chunk docs (see `_chunk_rows_for_storage`) for this
    reviewer in `part` order. Docs written before chunking (no `part`
    field) are treated as a single chunk at position 0. Pass force=True on
    the refill finish-check so a just-written refill part is seen — otherwise
    a stale warm-cache read can let a second completion refill again.
    """
    norm = (email or "").strip().lower()
    matches = []
    for doc in roles.list_docs_by_kind("reviewer_shift", force=force):
        data = doc.get("data") or {}
        if data.get("shift_snapshot_id") != snapshot_id:
            continue
        if (data.get("reviewer_email") or "").strip().lower() != norm:
            continue
        matches.append(data)
    if not matches:
        return None
    matches.sort(key=lambda d: int(d.get("part") or 0))
    out = []
    for data in matches:
        out.extend(data.get("rows") or [])
    return _dedup_rows(out)


def _earliest_assigned_at(docs_data, current=None):
    """Earliest `assigned_at` across reviewer_shift doc data and `current`, as
    an ISO string, or None if none parse."""
    best = _parse_iso_utc(current) if current else None
    for data in docs_data:
        ts = _parse_iso_utc(data.get("assigned_at")) if data.get("assigned_at") else None
        if ts and (best is None or ts < best):
            best = ts
    return best.isoformat() if best else None


def _reviewer_shift_start(snapshot_id, snapshot_data, email):
    """When this reviewer's shift started: the earliest `assigned_at` on their
    reviewer_shift docs. Docs written before that stamp fall back to the
    snapshot's publish time."""
    norm = (email or "").strip().lower()
    mine = [
        d.get("data") or {}
        for d in roles.list_docs_by_kind("reviewer_shift")
        if (d.get("data") or {}).get("shift_snapshot_id") == snapshot_id
        and ((d.get("data") or {}).get("reviewer_email") or "").strip().lower() == norm
    ]
    return _earliest_assigned_at(mine) or (snapshot_data or {}).get("published_at")


def _reviewer_row_for_job(snapshot_id, email, job_id):
    """The reviewer's row for `job_id` under this snapshot, or None.
    Checks the warm cache first and confirms a miss with a forced read."""
    target = str(job_id)
    for force in (False, True):
        for r in _rows_for_reviewer(snapshot_id, email, force=force) or []:
            if _row_job_key(r) == target:
                return r
    return None


def _job_on_reviewer_shift(snapshot_id, email, job_id):
    """True when `job_id` is one of the reviewer's rows under this snapshot."""
    return _reviewer_row_for_job(snapshot_id, email, job_id) is not None


# ── Split JIDs ──────────────────────────────────────────────────────────────
#
# An admin can hand one big job to several reviewers at once. Collection Review
# keeps them from opening the same response, so all this tool has to do is let
# the job sit on more than one reviewer's shift. Every copy of the row carries
# `splitWith`: the emails of everyone sharing it, the holder included.
#
# Anywhere that guarantees one-job-one-reviewer (publish dedupe, the refill
# exclusion) only lets a job repeat for reviewers its splitWith names, so an
# accidental duplicate is still caught.

def _split_sharers(row):
    """Lowercased emails sharing this row's job, or an empty list when it
    isn't split. A split of fewer than two people isn't a split."""
    raw = (row or {}).get("splitWith")
    if not isinstance(raw, list):
        return []
    out = sorted({str(e).strip().lower() for e in raw if str(e or "").strip()})
    return out if len(out) >= 2 else []


def _job_holders(snapshot_id, force=False):
    """{job_key: {email, ...}} — who holds each job on this snapshot's shift."""
    holders = {}
    for doc in roles.list_docs_by_kind("reviewer_shift", force=force):
        data = doc.get("data") or {}
        if data.get("shift_snapshot_id") != snapshot_id:
            continue
        email = (data.get("reviewer_email") or "").strip().lower()
        for r in data.get("rows") or []:
            k = _job_key(r)
            if k:
                holders.setdefault(k, set()).add(email)
    return holders


def _split_pending_from_handout(snap_data, row, job_id):
    """Unreviewed responses on a split job that were already in when it was
    split — the only ones that are anybody's share. Submissions since then
    are new work: they go back out through refill as a normal job, and
    counting them left the last sharer unable to ever clear it.

    Rows split before `splitAt` was recorded fall back to the shift's publish
    time. If Bloom can't be read, falls back to the plain live count."""
    cutoff = _parse_iso_utc(row.get("splitAt")) or _parse_iso_utc(
        (snap_data or {}).get("published_at"))
    if cutoff is not None:
        n = bloom.fetch_job_pending_count_before(job_id, cutoff)
        if n is not None:
            return n
    return _live_unreviewed_count(job_id, force=True)


def _teammates_share_left(snapshot_id, email, row, open_partners):
    """Responses the teammates still on a split job are down to do: the sum of
    their shares, cut the same way My Tasks shows them (see
    _attach_split_partners) — the hand-out count across everyone who still
    holds the job."""
    holders = _job_holders(snapshot_id).get(_job_key(row), set())
    norm = (email or "").strip().lower()
    on_job = [e for e in _split_sharers(row) if e == norm or e in holders]
    shares = _split_shares(int(row.get("unreviewedCount") or 0), on_job or [norm])
    return sum(shares.get(e, 0) for e in open_partners)


def _open_split_partners(snapshot_id, email, row, completions, force=False):
    """Sharers of a split row, other than `email`, still working the job:
    they hold it on this shift and haven't checked it off. Someone who was
    removed from the job or closed out no longer holds it, so they drop out."""
    sharers = _split_sharers(row)
    if not sharers:
        return []
    holders = _job_holders(snapshot_id, force=force).get(_job_key(row), set())
    k = _job_key(row)
    done = {
        (c.get("reviewer_email") or "").strip().lower()
        for c in completions or []
        if _completion_job_key(c) == k
    }
    norm = (email or "").strip().lower()
    return [e for e in sharers if e != norm and e in holders and e not in done]


def _by_part(docs):
    """reviewer_shift docs oldest part first, the order _dedup_rows expects."""
    return sorted(docs or [], key=lambda d: int((d.get("data") or {}).get("part") or 0))


def _dedup_rows(rows):
    """Drop rows that repeat a job key: one row per job, in the position it
    first appeared, carrying the LAST copy's contents.

    Belt-and-suspenders against a refill race writing the same batch twice: even
    if a duplicate part lands in storage, no reviewer or count ever sees a dupe
    because every read path runs the rows through here. The dedupe script still
    cleans the stored bloat, but correctness never depends on it.

    Last copy, because callers pass rows oldest part first and a later copy is
    a later hand-out. Keeping the first one meant a split job a top-up gave
    back as a plain job kept its old splitWith/splitAt: the check-off guard
    then only counted responses from before the old split, and credit was paid
    again from the shift start."""
    index, out = {}, []
    for r in rows or []:
        k = _job_key(r)
        if k and k in index:
            out[index[k]] = r
            continue
        if k:
            index[k] = len(out)
        out.append(r)
    return out


def _list_completions_for_snapshot(snapshot_id, reviewer_email=None, force=False,
                                   include_superseded=False):
    """Return completion docs for a snapshot, optionally filtered by reviewer.

    Pass ``force=True`` on correctness-critical paths (the finish check) to read
    authoritatively from Storage rather than the warm cache.

    Superseded completions are excluded by default. A completion is superseded
    when the same job is handed back to the same reviewer because it picked up
    new responses — the checkmark described the earlier pass, and the row is
    live work again, so every "is this done?" caller must stop seeing it.
    The doc is kept rather than deleted so the history survives; the weekly
    leaderboard is unaffected either way because it counts "review_tally" docs,
    not completions. Pass include_superseded=True only to dump or purge the
    raw set.
    """
    docs = roles.list_docs_by_kind("completion", force=force)
    out = []
    norm_email = (reviewer_email or "").strip().lower()
    for doc in docs:
        data = doc.get("data") or {}
        if data.get("shift_snapshot_id") != snapshot_id:
            continue
        if norm_email and (data.get("reviewer_email") or "").lower() != norm_email:
            continue
        if not include_superseded and data.get("superseded_at"):
            continue
        out.append({"id": doc.get("id"), **data})
    return out


def _supersede_completions_for_rows(snapshot_id, reviewer_email, rows, completions=None):
    """Stamp this reviewer's completions for `rows` as superseded.

    Called when a refill hands someone a job they had already checked off, so
    the returning row reads as pending work instead of Done. Best-effort: a
    failure here leaves a stale checkmark, which is the pre-existing behaviour,
    and must never fail the refill. Pass `completions` (this snapshot's, any
    reviewer) to reuse a list the caller already read.
    """
    keys = {_job_key(r) for r in rows if _job_key(r)}
    if not keys:
        return 0
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    superseded = 0
    norm = (reviewer_email or "").strip().lower()
    if completions is not None:
        existing = [c for c in completions
                    if (c.get("reviewer_email") or "").strip().lower() == norm]
    else:
        try:
            existing = _list_completions_for_snapshot(
                snapshot_id, reviewer_email=reviewer_email, force=True)
        except Exception as exc:  # noqa: BLE001 — never fail a refill over this
            logging.warning("supersede: completion lookup failed for %s: %s",
                            reviewer_email, exc)
            return 0
    for c in existing:
        if _completion_job_key(c) not in keys or not c.get("id"):
            continue
        doc = {k: v for k, v in c.items() if k != "id"}
        doc["superseded_at"] = now
        try:
            internal_api.put(f"{_STORAGE_PATH}/{c['id']}", json={"data": doc})
            roles.cache_upsert_doc("completion", {"id": c["id"], "data": doc})
            superseded += 1
        except Exception as exc:  # noqa: BLE001 — best-effort
            logging.warning("supersede: failed for completion %s: %s", c["id"], exc)
    if superseded:
        logging.warning("auto-refill: superseded %d completion(s) for %s "
                        "(job reassigned with new responses)", superseded, reviewer_email)
    return superseded


def _live_counts_by_job():
    """{jobId: {"reviewable", "new", "aged", "possibleReject"}} from the live
    feed, or None.

    None is meaningful and must be propagated: it means "no live data", and a
    caller has to fall back to the stored snapshot counts. Treating an empty
    feed as real data would mark every assigned job as fully reviewed.

    `reviewable` and `new` are the same value as of 2026-09-23 — bloom.py no
    longer lets anything shrink unreviewedCount below "new" (a prior cap on
    "massReview" was silently zeroing real work out of the whole tool).
    `possibleReject` is a separate, purely informational "may need clearing in
    Response Search rather than reviewing" hint — see bloom.py's `_row_from_api`
    for the caveats on trusting it.
    """
    try:
        feed = bloom.fetch_prioritized_jobs()
    except Exception:  # noqa: BLE001 — the live overlay is best-effort
        return None
    live = {
        str(j.get("jobId")): {
            "reviewable": int(j.get("unreviewedCount") or 0),
            "new": int((j.get("extras") or {}).get("newCount") or 0),
            "aged": int((j.get("extras") or {}).get("agedCount") or 0),
            "possibleReject": int((j.get("extras") or {}).get("possibleRejectCount") or 0),
            "activeReviewerNames": list((j.get("extras") or {}).get("activeReviewerNames") or []),
        }
        for j in feed
        if j.get("jobId")
    }
    # Empty feed → treat as no data (don't auto-mark every job reviewed).
    return live or None


def _projects_with_excluded_jobs(project_ids):
    """The subset of `project_ids` that also hold a job we exclude (video,
    screeners, excluded titles, …).

    A My Tasks "By PID" card opens the whole project in Collection Review,
    which pulls in every job under it — including the excluded ones the tool
    never assigned. Rows in these projects stay single-job cards instead.

    A project whose jobs can't be read counts as mixed: the cost is a few
    extra cards, against handing a reviewer video work.
    """
    mixed = set()
    for pid in sorted(project_ids):
        try:
            jobs = bloom.fetch_project_jobs(pid)
        except Exception as exc:  # noqa: BLE001 — grouping is a display nicety
            logging.warning("project jobs lookup failed for %s: %s", pid, exc)
            mixed.add(pid)
            continue
        if any(_is_excluded_job(j) for j in jobs):
            mixed.add(pid)
    return mixed


@app.route("/api/shifts/my", methods=["GET"])
def api_shifts_my():
    """Return this reviewer's rows from the latest snapshot + completion state."""
    email = (g.user.get("email") or "").strip().lower()
    try:
        snap_id, snap_data = _latest_snapshot()
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    if not snap_id:
        return jsonify({"data": {"snapshot_id": None, "rows": []}})
    try:
        rows = _rows_for_reviewer(snap_id, email)
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    if rows is None:
        # Legacy snapshot shape — fall back to in-snapshot assignments map.
        rows = (snap_data.get("assignments") or {}).get(email, []) or []
    try:
        completions = _list_completions_for_snapshot(snap_id, reviewer_email=email)
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    done_by_jid = {_completion_job_key(c): c for c in completions if _completion_job_key(c)}

    # Overlay LIVE unreviewed counts from the prioritized feed so the list shows
    # reality, not the publish-time snapshot. A job that has dropped out of the
    # feed has no unreviewed responses left (fully reviewed) → count 0, which the
    # UI treats as already-done. Best-effort: if the feed is unavailable we keep
    # the stored counts rather than blanking the page.
    # Per job: reviewable count and a separate informational "may need
    # clearing, not reviewing" hint (see _live_counts_by_job).
    live_by_job = _live_counts_by_job()
    # Only a project holding two or more of this reviewer's jobs becomes a
    # By-PID card, so only those need their siblings looked up.
    allowed = _reviewer_exceptions(email)
    pid_counts = collections.Counter(
        str(r.get("projectId") or "") for r in rows if not _is_excluded_job(r, allowed))
    mixed_projects = _projects_with_excluded_jobs(
        {pid for pid, n in pid_counts.items() if pid and n > 1})

    enriched = []
    for row in rows:
        # Filter out excluded jobs (including video jobs) that shouldn't appear
        # in My Tasks, bar any this reviewer is excepted from in Settings
        if _is_excluded_job(row, allowed):
            continue
        completion = done_by_jid.get(_row_job_key(row))
        item = {
            **row,
            "completedAt": completion.get("completed_at") if completion else None,
        }
        if str(row.get("projectId") or "") in mixed_projects:
            item["projectHasExcluded"] = True
        if _split_sharers(row):
            # Shares are cut from the count at hand-out, before the live overlay
            # below replaces it — so a share doesn't shrink as the job is worked.
            item["splitTotal"] = int(row.get("unreviewedCount") or 0)
        # Only override jobs we can identify in the live feed by jobId; rows
        # without a jobId (legacy) keep their stored count untouched.
        jid = str(row.get("jobId") or "")
        if live_by_job is not None and jid:
            live = live_by_job.get(jid)
            if live is not None:
                # Job is in the live feed — use current data.
                reviewable = live["reviewable"]
                item["unreviewedCount"] = reviewable
                # Informational "may need clearing in Response Search, not
                # reviewing" nudge — never reduces unreviewedCount or hides
                # the job. See bloom.py's _row_from_api for caveats.
                item["autoRejected"] = live["possibleReject"]
            elif completion:
                # Job is not in the live feed AND has been marked completed.
                # Treat as fully reviewed (0). Don't modify item — let it show as done.
                item["unreviewedCount"] = 0
                item["autoRejected"] = 0
            # else: Job is not in feed and not completed. Keep stored counts to
            # preserve newly assigned jobs or jobs temporarily absent from the feed.
        enriched.append(item)

    # Self-heal refill. The completion POST finish-check is the primary trigger,
    # but it only fires on the incomplete→complete *edge* — and when that edge is
    # missed the reviewer has nothing left to click, so nothing can ever re-trigger
    # it and they sit idle for the rest of the shift. Known ways to miss it: a job
    # that's hidden from this list (all responses auto-rejected) still counts as
    # assigned-and-not-done in the finish-check, so is_complete never goes true;
    # an excluded-title straggler leaves was_complete already true on the last
    # click; or the refill itself failed best-effort and returned nothing.
    #
    # An earlier GET-time refill was removed because running two triggers handed a
    # finished reviewer two batches at once (each missing the other's write). That
    # race is now held off by the storage-level refill_lock inside
    # _auto_refill_reviewer, which didn't exist then — the second caller sees the
    # lock and backs off. The cooldown covers the other direction: a polling page
    # re-attempting on every load when the pool is genuinely empty.
    pending = [it for it in enriched if not it.get("completedAt")]
    if rows and not pending and _self_heal_cooldown_ok(snap_id, email):
        logging.warning(
            "self-heal: %s has 0 pending of %d visible jobs; attempting refill",
            email, len(enriched),
        )
        try:
            added = _auto_refill_reviewer(snap_id, email, len(enriched) or len(rows))
        except Exception as exc:  # noqa: BLE001 — a read must never fail on refill
            logging.warning("self-heal refill failed for %s: %s", email, exc)
            _clear_refill_attempt(snap_id, email)  # let the next poll retry
            added = []
        if added:
            logging.warning("self-heal: refilled %d jobs for %s", len(added), email)
            for r in added:
                item = {**r, "completedAt": None}
                jid = str(r.get("jobId") or "")
                live = live_by_job.get(jid) if (live_by_job is not None and jid) else None
                if live is not None:
                    item["unreviewedCount"] = live["reviewable"]
                    item["autoRejected"] = live["possibleReject"]
                enriched.append(item)
        else:
            logging.warning("self-heal: no eligible jobs to refill for %s", email)
    try:
        roster = roles.list_reviewers()
    except Exception:  # noqa: BLE001 — color/name lookup is best-effort
        roster = []
    color = next((r.get("color") for r in roster if r["email"] == email), None)
    _attach_split_partners(snap_id, email, enriched, roster)
    # Flag a job someone else is still in review on in FieldAgent — usually a
    # teammate who left without closing their assignments (2026-11-09: Laurel
    # on 1975675 after it went to Liam). A live split's sharers are expected
    # to be in there, so they're not flagged.
    if live_by_job is not None:
        for it in enriched:
            live = live_by_job.get(str(it.get("jobId") or ""))
            if not live or it.get("completedAt"):
                continue
            sharers = [p["email"] for p in it.get("splitPartners") or []]
            others = _in_review_by_others(
                {"extras": {"activeReviewerNames": live.get("activeReviewerNames")}},
                email, also=sharers)
            if others:
                it["inReviewBy"] = [_fa_display_name(n, roster) for n in others]
            # The reviewer's own FieldAgent review, however they opened it —
            # My Tasks' eye otherwise only knows about Open in Review clicks
            # made in this browser.
            if any(_fa_name_is(n, email) for n in live.get("activeReviewerNames") or []):
                it["inReviewByMe"] = True
    # Close-out deletes every row the reviewer had, so rows existing again means
    # someone put them back to work (an admin reassigned, or a new batch landed
    # on this snapshot). Having work outranks the mark: drop it so they get a
    # normal task list instead of a "you're done" banner sitting above live jobs.
    closed_out = _is_closed_out(snap_id, email)
    # Rows only count as "back to work" if Storage agrees: another instance's
    # warm cache can still hold the rows close-out just deleted, and clearing
    # the mark on that stale read lost the banner and let a second click DM
    # the admin again.
    if closed_out and rows and _rows_for_reviewer(snap_id, email, force=True):
        try:
            _clear_closeout(snap_id, email)
        except Exception as exc:  # noqa: BLE001 — a read must not fail on cleanup
            logging.warning("failed clearing stale close-out for %s: %s", email, exc)
        closed_out = False
    return jsonify({
        "data": {
            "snapshot_id": snap_id,
            "published_at": snap_data.get("published_at"),
            "color": color,
            "rows": enriched,
            "closed_out": closed_out,
        }
    })


def _split_shares(total, sharers):
    """{email: responses} — `total` cut evenly across `sharers` in email order,
    the first few taking one extra when it doesn't divide."""
    base, extra = divmod(max(0, int(total)), len(sharers))
    return {e: base + (1 if i < extra else 0) for i, e in enumerate(sorted(sharers))}


def _attach_split_partners(snap_id, email, items, roster):
    """Give each split row in `items` a `splitPartners` list — the teammates
    still sharing it, with whether they've checked it off — and `splitShare`,
    this reviewer's cut of the job's responses at hand-out. Auto-rejects stay
    on only one sharer's row; the rest get `rejectsClearedBy`.

    Collection Review hands out responses in loads (Search / Load more), so
    the share is what tells each sharer how much to pull in. It's cut across
    whoever still holds the job: a teammate who was removed or closed out
    drops off, and their share goes back to the rest. A split down to one
    person reads as a normal job. Best-effort: a failed read leaves the rows
    as they are."""
    if not any(_split_sharers(it) for it in items):
        return
    try:
        holders = _job_holders(snap_id)
        completions = _list_completions_for_snapshot(snap_id)
    except Exception as exc:  # noqa: BLE001 — a read must not fail on labels
        logging.warning("split partners lookup failed for %s: %s", email, exc)
        return
    names = {(r.get("email") or "").lower(): r.get("name") or "" for r in roster}
    done = {((c.get("reviewer_email") or "").strip().lower(), _completion_job_key(c))
            for c in completions}
    for it in items:
        k = _job_key(it)
        partners = [
            {"email": e, "name": names.get(e, ""), "done": (e, k) in done}
            for e in _split_sharers(it)
            if e != email and e in holders.get(k, set())
        ]
        if partners:
            it["splitPartners"] = partners
            sharers = [email] + [p["email"] for p in partners]
            it["splitShare"] = _split_shares(it.get("splitTotal", 0), sharers)[email]
            # Auto-rejects are cleared on Response Search, which has nothing
            # like Collection Review's work_max to keep sharers apart — every
            # sharer saw the whole count and worked the same rejects. So one
            # clears them: the first sharer still on the job. When they check
            # off it passes to the next, so the rejects are never stranded.
            on_job = [e for e in sorted(sharers) if (e, k) not in done]
            clearer = on_job[0] if on_job else email
            if clearer != email:
                it["autoRejected"] = 0
                it["rejectsClearedBy"] = names.get(clearer) or clearer
        else:
            it.pop("splitWith", None)
            it.pop("splitTotal", None)


def _fa_name_is(name, email):
    """Does a FieldAgent in-review name belong to this reviewer?

    The feed's activeReviewerNames mixes emails with FieldAgent usernames,
    which are first name + last initial ("laurelm" for laurel.mountain@,
    "saylorw" for saylor.wilson@). A miss only ever errs toward caution: an
    unrecognised name counts as someone else."""
    n = (name or "").strip().lower()
    e = (email or "").strip().lower()
    if not n or not e:
        return False
    if "@" in n:
        return n == e
    local = e.split("@")[0]
    parts = [p for p in local.split(".") if p]
    candidates = {local, local.replace(".", "")}
    if len(parts) >= 2:
        candidates.add(parts[0] + parts[-1][:1])
    return n in candidates


def _in_review_by_others(row, email, also=()):
    """FieldAgent in-review names on this feed row that aren't `email` (nor
    anyone in `also`, e.g. the other sharers of a split job)."""
    names = (row.get("extras") or {}).get("activeReviewerNames") or []
    mine = [email, *also]
    return [n for n in names if not any(_fa_name_is(n, e) for e in mine)]


def _fa_display_name(name, roster):
    """A roster name for a FieldAgent in-review name, else the name as given."""
    for r in roster or []:
        if _fa_name_is(name, r.get("email")):
            return r.get("name") or name
    return name


def _job_key(row):
    """Stable per-job identity used to keep a job from being assigned twice."""
    return str((row or {}).get("jobId") or (row or {}).get("id") or "")


_REFILL_LOCK_MAX_AGE_SECONDS = 120

# How long to wait out a contended refill_lock before giving up. A refill is
# seconds of work against a warm feed cache, so a held lock almost always
# clears within that window — see _auto_refill_reviewer for why giving up on
# the first contended check isn't good enough.
_REFILL_LOCK_WAIT_ATTEMPTS = 4
_REFILL_LOCK_WAIT_SECONDS = 1


def _release_refill_lock(doc_id):
    """Delete a refill_lock from Storage AND the warm cache.

    Deleting it from Storage alone left the cached copy behind, and a lock
    that's still in the cache blocks every later refill on this instance.
    """
    if not doc_id:
        return
    _try_delete(doc_id)
    roles.cache_remove_doc("refill_lock", doc_id)


def _cleanup_orphaned_refill_locks(max_age_seconds=_REFILL_LOCK_MAX_AGE_SECONDS,
                                   lock_docs=None):
    """Clean up refill_lock documents older than max_age_seconds.

    Defensive measure against orphaned locks accumulating if exceptions occur
    that somehow bypass lock cleanup. Runs best-effort and never blocks refill.
    Pass `lock_docs` to reuse a list the caller already read (saves a full
    namespace scan). Returns the locks that are still live.

    The window is deliberately short. Release happens in a finally block, so a
    lock only survives if the process itself dies mid-refill — and since the
    lock is per snapshot, a survivor blocks every reviewer's top-up, not just
    the one who orphaned it. A refill is seconds of work against a warm feed
    cache, so two minutes is already generous; the old ten-minute window would
    have stalled the whole team for a shift-noticeable stretch.
    """
    live = []
    try:
        now = datetime.datetime.now(datetime.timezone.utc)
        cutoff = now - datetime.timedelta(seconds=max_age_seconds)

        if lock_docs is None:
            lock_docs = roles.list_docs_by_kind("refill_lock", force=True)
        for doc in lock_docs:
            data = doc.get("data") or {}
            locked_at_str = data.get("locked_at")
            if not locked_at_str:
                live.append(doc)
                continue
            try:
                locked_at = datetime.datetime.fromisoformat(
                    locked_at_str.replace("Z", "+00:00")
                )
                if locked_at < cutoff:
                    _release_refill_lock(doc.get("id"))
                    logging.warning(
                        "Cleaned up orphaned refill_lock for %s (locked at %s)",
                        data.get("reviewer_email"),
                        locked_at_str,
                    )
                else:
                    live.append(doc)
            except (ValueError, TypeError):
                _release_refill_lock(doc.get("id"))
                logging.warning("Cleaned up malformed refill_lock (id=%s)", doc.get("id"))
    except Exception as exc:  # noqa: BLE001 — cleanup is best-effort
        logging.warning("Failed to clean up orphaned refill locks: %s", exc)
    return live


def _clear_refill_attempt(snap_id, email):
    """Drop a self-heal cooldown stamp so the next My Tasks poll can retry.

    Both refill triggers stamp the cooldown before they attempt a refill. When
    the attempt fails for a transient reason (lock still busy, Storage or
    Bloom hiccup), keeping the stamp left a finished reviewer idle for the
    full cooldown even though the cause had already cleared.
    """
    key = (snap_id, (email or "").strip().lower())
    with _self_heal_lock:
        _self_heal_attempts.pop(key, None)


# Oldest Bloom feed a refill will build a batch from. Comfortably above the
# warmer's 45s interval so a warm cache always satisfies it, low enough that a
# stalled warmer forces a real fetch rather than assigning from a stale ranking.
_REFILL_MAX_FEED_AGE = 120

# Most large jobs one top-up may take. The queue is heavily skewed — typically a
# few hundred jobs of 1-2 responses and only a handful above 45 — so "biggest
# first" against a budget alone would let whoever finishes first take every
# large job at once. This caps that, leaving the rest for the next reviewer to
# finish, and the batch is filled out with smaller jobs instead.
# Ceiling on the large jobs one top-up may take. The actual cap is usually
# lower: the heavy jobs on offer divided by the reviewers on shift, so the heavy
# end is split across the team rather than going to whoever finishes first.
#
# Refills run independently, one reviewer at a time, so without the division the
# early finishers take every heavy job and the last reviewer gets an all-small
# batch — measured at 3/3/3/1/0 across five reviewers with ten heavy jobs.
#
# Always lets at least one through, or a lone large job sits unassigned forever.
_REFILL_MAX_LARGE_JOBS = 3

# Client behind the composer's "Storesight / Retail Pipeline only" filter.
_RETAIL_PIPELINE_CLIENT = "retailpipeline@fieldagent.net"

# Name fragments behind the composer's "Special Job Types" filter — a
# case-insensitive substring match on the job's internal name or its public
# name (the one agents see), either one being enough. Kept in sync with
# SPECIAL_JOB_TYPE_FRAGMENTS in shift-assignments/lib/types.ts; the two lists
# must stay identical or the composer and auto-refill scope a shift
# differently. tests/test_refill_response_balance.py pins the contents.
#
# Phrases, never bare words: "buy" alone would drag in every Best Buy job in
# the feed, and "part" alone would catch "Napa Auto Parts". Both rating
# spellings are listed because "ratings" is not a substring of "rating &
# review" — the plural doesn't cover the singular.
#
# "online" is deliberately broad: the ask was every online job, and it also
# rescues rows whose name is truncated mid-phrase ("… Walmart Online Ratings
# &"), which the rating fragments miss.
#
# The split-job fragments carry their slash. "part 1"/"part 2" match nothing in
# the current feed — the convention is "(Job 1/2)" — but are kept for older
# names. The slash is load-bearing: a bare "job 1" would match "Advance Auto
# Parts - Job 1", which is an unrelated job type.
_SPECIAL_JOB_TYPE_FRAGMENTS = (
    "online",
    "ratings & review",
    "ratings and review",
    "rating & review",
    "rating and review",
    "buy & try",
    "buy and try",
    "part 1",
    "part 2",
    "job 1/2",
    "job 2/2",
    "competitive program",
    "guest experience",
    "softsoap",
    "delivery mystery shop",
    "product eval",
    "dine-in",
    "drive-thru",
    "truranch",
)


def _is_special_job_type(*job_names) -> bool:
    """True if any of these names (internal, public) matches the composer's
    Special Job Types filter."""
    return any(
        frag in str(name or "").lower()
        for name in job_names
        for frag in _SPECIAL_JOB_TYPE_FRAGMENTS
    )

# A job counts as large at 3x the eligible pool's median, floored so that a
# queue of 1-2 response jobs doesn't make a 6-response job "large".
_REFILL_LARGE_MULTIPLE = 3
_REFILL_LARGE_FLOOR = 10


def _large_job_threshold(response_counts):
    """Response count at or above which a job is "large" for this pool."""
    if not response_counts:
        return _REFILL_LARGE_FLOOR
    ordered = sorted(response_counts)
    median = ordered[len(ordered) // 2]
    return max(median * _REFILL_LARGE_MULTIPLE, _REFILL_LARGE_FLOOR)


def _row_responses(row):
    """Reviewable responses on a row — the reviewer's actual workload.

    Deliberately excludes auto-rejected responses: those are cleared on the
    Responses page, not in My Tasks, so they aren't work this batch represents.
    It's also the only count that survives _compact_row (stored rows carry no
    `extras`), so budget and spend stay in the same currency.
    """
    return int((row or {}).get("unreviewedCount") or 0)


# Urgency score at or above which assign.ts treats a job as high-urgency.
_URGENCY_TIER_THRESHOLD = 55

# assign.ts calls a job "new" when its oldest submission landed within the hour.
_NEW_ROW_WINDOW_SECONDS = 3600


def _urgency_score(row):
    """Combined deadline + response-age urgency, mirroring assign.ts.

    Kept deliberately close to the frontend's urgencyScore so a refill tiers
    jobs the same way the initial distribution did.
    """
    extras = row.get("extras") or {}
    now = datetime.datetime.now(datetime.timezone.utc).timestamp()

    close_score = 15
    end_date_str = str(extras.get("endDate") or "")
    if end_date_str:
        try:
            end = datetime.datetime.fromisoformat(end_date_str.replace("Z", "+00:00"))
            days_left = (end.timestamp() - now) / 86400
            for limit, score in ((0, 100), (1.5, 100), (3, 90), (7, 70), (14, 50), (30, 30)):
                if days_left <= limit:
                    close_score = score
                    break
            else:
                close_score = 10
        except (ValueError, AttributeError):
            pass

    wait_score = 0
    oldest = str(row.get("oldestSubmission") or "")
    if oldest:
        try:
            old = datetime.datetime.fromisoformat(oldest.replace("Z", "+00:00"))
            days_old = (now - old.timestamp()) / 86400
            for limit, score in ((30, 100), (14, 80), (7, 60), (3, 40), (1, 20)):
                if days_old >= limit:
                    wait_score = score
                    break
        except (ValueError, AttributeError):
            pass

    return int(0.6 * close_score + 0.4 * wait_score)


def _is_new_row(row):
    """True if this job's oldest submission arrived within the last hour."""
    if (row.get("extras") or {}).get("isNew") is True:
        return True
    oldest = str(row.get("oldestSubmission") or "")
    if not oldest:
        return False
    try:
        ts = datetime.datetime.fromisoformat(oldest.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return False
    return (datetime.datetime.now(datetime.timezone.utc).timestamp() - ts) <= _NEW_ROW_WINDOW_SECONDS


def _refill_tier(row, prioritize_new, prioritize_urgency, prioritize_aged):
    """Distribution tier for a refill candidate.

    Mirrors assign.ts's publish-time order — new, then urgent, then aged, then
    everything else — so a top-up hands out work in the same priority the shift
    was originally composed with. Each flag only activates its own tier; with
    none set every job lands in the last tier and the feed's own ranking (or
    response size) decides. Response size orders jobs *within* a tier, never
    across one, so a big fresh job can't jump ahead of urgent work.
    """
    if prioritize_new and _is_new_row(row):
        return 0
    if prioritize_urgency and _urgency_score(row) >= _URGENCY_TIER_THRESHOLD:
        return 1
    if prioritize_aged and int((row.get("extras") or {}).get("agedCount") or 0) > 0:
        return 2
    return 3

_SELF_HEAL_COOLDOWN_SECONDS = 120
_SELF_HEAL_MAX_TRACKED = 500
_self_heal_attempts = {}  # (snap_id, email) -> time.monotonic() of last attempt
_self_heal_lock = threading.Lock()


def _mark_refill_attempted(snap_id, email):
    """Stamp a refill attempt against the GET-time self-heal cooldown.

    Called from both refill triggers. The POST finish-check stamps too, so the
    page load that immediately follows a finish doesn't redo the same uncached
    Bloom fetch the POST just did.
    """
    key = (snap_id, (email or "").strip().lower())
    now = time.monotonic()
    with _self_heal_lock:
        # Keep the dict from growing without bound across a long-lived instance.
        if len(_self_heal_attempts) >= _SELF_HEAL_MAX_TRACKED:
            cutoff = now - _SELF_HEAL_COOLDOWN_SECONDS
            for k in [k for k, v in _self_heal_attempts.items() if v < cutoff]:
                del _self_heal_attempts[k]
        _self_heal_attempts[key] = now


def _self_heal_cooldown_ok(snap_id, email):
    """True if it's been long enough to retry a self-heal refill for this reviewer.

    Records the attempt as a side effect, so a caller that gets True should go
    ahead and try. In-memory and per-instance on purpose: the cross-instance
    guard against two refills running at once is the storage-level refill_lock
    inside _auto_refill_reviewer. All this does is stop a polling My Tasks page
    from re-fetching the uncached Bloom feed on every load when the pool is
    legitimately empty.
    """
    key = (snap_id, (email or "").strip().lower())
    now = time.monotonic()
    with _self_heal_lock:
        last = _self_heal_attempts.get(key)
        if last is not None and now - last < _SELF_HEAL_COOLDOWN_SECONDS:
            return False
    _mark_refill_attempted(snap_id, email)
    return True


def _auto_refill_reviewer(snap_id, email, fallback_count):
    """Top up a finished reviewer's queue with a fresh fixed-size batch.

    The batch is the reviewer's original allotment (`batch_size`, stamped on
    their reviewer_shift docs at publish) — NOT their accumulated queue size, so
    finishing a queue of 20 yields 20 new jobs every cycle instead of doubling.
    `fallback_count` is used only for legacy snapshots published before
    batch_size was recorded.

    Pulls from the live prioritized feed, skipping any job already assigned to
    anyone in the current shift (preserving the no-overlap guarantee), and
    appends the new rows as an additional reviewer_shift chunk. Returns the
    rows added (compacted). Best-effort: returns [] on any failure or when the
    feed has nothing new left.

    Reapplies the prioritization flags from the snapshot (prioritizeAged,
    prioritizeUrgency, etc.) so refills maintain consistent prioritization.

    Concurrent refill safety: uses a "refill_lock" marker in storage to prevent
    duplicate jobs when multiple refill requests run in parallel. One refill per
    snapshot at a time — the lock protects the shared job pool, so it cannot be
    scoped to a single reviewer.
    """
    norm = (email or "").strip().lower()
    lock_id = None
    logging.warning("auto-refill: starting for %s (snap=%s, fallback_count=%d)", email, snap_id, fallback_count)
    try:
        # Guard against concurrent refills: one at a time per SNAPSHOT, not per
        # reviewer. The contended resource is the shared pool — a refill reads
        # which jobs are held, picks from what's left, then writes. Two refills
        # for different reviewers overlapping that read-modify-write both see
        # the same free jobs and both take them. Scoping the lock to the
        # reviewer only stopped someone double-refilling themselves, which is
        # not the race that hands two people the same job.
        #
        # Wait out a held lock rather than bailing on the first check. This is
        # this function's ONLY caller with no retry of its own: the finish-check
        # fires once, synchronously, exactly when a reviewer completes their
        # last job. A skip there used to rely entirely on the reviewer's own
        # browser polling /api/shifts/my again afterward — fine if their tab is
        # still open, but if they stepped away or closed it, nothing ever
        # retried for them. Confirmed in production 2026-09-23: four reviewers
        # sat at 0 pending with no refill doc ever written, each needing a
        # manual republish. A refill is seconds of work against a warm feed
        # cache, so a held lock almost always clears within a few seconds —
        # worth a short wait here rather than leaving a finished reviewer idle
        # indefinitely on a coin-flip of contention timing.
        #
        # A lock lookup that FAILS is treated as busy, not free: reading an
        # error as "unlocked" reopened the duplicate-assignment race at exactly
        # the moment Storage was flaky. The caller's cooldown is cleared so the
        # next My Tasks poll retries.
        for attempt in range(_REFILL_LOCK_WAIT_ATTEMPTS):
            try:
                # One forced scan refreshes every kind's cache at once.
                lock_docs = _cleanup_orphaned_refill_locks(
                    lock_docs=roles.list_docs_by_kind("refill_lock", force=True))
            except Exception as exc:  # noqa: BLE001 — treated as busy below
                logging.warning("auto-refill: lock lookup failed for %s: %s", email, exc)
                lock_docs = [{"data": {"shift_snapshot_id": snap_id,
                                       "reviewer_email": "<lookup failed>"}}]
            holder = next(
                (
                    (doc.get("data") or {}).get("reviewer_email")
                    for doc in lock_docs
                    if (doc.get("data") or {}).get("shift_snapshot_id") == snap_id
                ),
                None,
            )
            if holder is None:
                break
            if attempt == _REFILL_LOCK_WAIT_ATTEMPTS - 1:
                logging.warning(
                    "auto-refill skipped for %s (refill still running for %s after %d retries)",
                    email, holder or "?", attempt)
                _clear_refill_attempt(snap_id, norm)
                return []  # Pool stayed contended; skip to avoid duplicates
            time.sleep(_REFILL_LOCK_WAIT_SECONDS)

        # Write a lock marker to prevent concurrent refills
        lock_doc = {
            "kind": "refill_lock",
            "shift_snapshot_id": snap_id,
            "reviewer_email": norm,
            "locked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        try:
            lock_resp = internal_api.post(_STORAGE_PATH, json={"data": lock_doc})
            lock_id = (lock_resp.get("data") or {}).get("id")
        except Exception as exc:
            logging.warning("auto-refill: failed to create lock for %s: %s", email, exc)
            _clear_refill_attempt(snap_id, norm)
            return []  # Can't proceed safely without lock
        if lock_id:
            roles.cache_upsert_doc("refill_lock", {"id": lock_id, "data": lock_doc})

        held_pairs = set()  # (reviewer_email, job_key) — who is holding what
        # (reviewer, job, project) for every row a teammate holds, so the
        # projects they still have live work in can be found once completions
        # are read. Projects this reviewer holds themselves are exempt.
        teammate_rows = []
        own_projects = set()
        own_rows = []
        shift_reviewers = set()
        max_part = -1
        batch_size = None
        batch_responses = None
        current_queue_responses = 0
        prioritization_flags = {}

        try:
            # Authoritative read, taken AFTER the lock so a concurrent refill's
            # just-written part is seen — otherwise two refills pick the same
            # next_part and the same jobs. One forced scan refreshes every kind,
            # so the snapshot, shift and completion reads below come from it.
            docs = roles.list_docs_by_kind("reviewer_shift", force=True)
        except Exception as exc:  # noqa: BLE001 — refill is best-effort
            logging.warning("auto-refill: failed to list shifts for %s: %s", email, exc)
            _clear_refill_attempt(snap_id, norm)
            return []

        # Options are team-wide (see _OWN_OPTIONS_REVIEWERS): the snapshot holds
        # the team's, so turning Retail Pipeline on for the team scopes every
        # teammate's top-ups, not just whoever was in that publish. The
        # exceptions follow the options stamped on their own docs.
        own_flags = None
        own_flags_part = -1
        own_start = None  # carried forward; a top-up isn't a new shift start

        try:
            for snap in roles.list_docs_by_kind("shift_snapshot"):
                if snap.get("id") == snap_id:
                    snap_data = snap.get("data") or {}
                    prioritization_flags = snap_data.get("prioritization_flags") or {}
                    break
        except Exception as exc:  # noqa: BLE001 — flags are best-effort
            logging.warning("auto-refill: failed to read snapshot flags for %s: %s", email, exc)

        for doc in docs:
            data = doc.get("data") or {}
            if data.get("shift_snapshot_id") != snap_id:
                continue
            doc_reviewer = (data.get("reviewer_email") or "").strip().lower()
            shift_reviewers.add(doc_reviewer)
            for r in data.get("rows") or []:
                k = _job_key(r)
                if k:
                    held_pairs.add((doc_reviewer, k))
                pid = str(r.get("projectId") or "")
                if doc_reviewer == norm:
                    if pid:
                        own_projects.add(pid)
                else:
                    teammate_rows.append((doc_reviewer, k, pid))
            if doc_reviewer == norm:
                own_rows.extend(data.get("rows") or [])
                part = int(data.get("part") or 0)
                max_part = max(max_part, part)
                if isinstance(data.get("prioritization_flags"), dict) and part >= own_flags_part:
                    own_flags, own_flags_part = data["prioritization_flags"], part
                own_start = _earliest_assigned_at([data], own_start)
                bs = data.get("batch_size")
                if bs:
                    batch_size = bs if batch_size is None else min(batch_size, bs)
                br = data.get("batch_responses")
                if br:
                    batch_responses = br if batch_responses is None else min(batch_responses, br)
                for row in data.get("rows") or []:
                    current_queue_responses += _row_responses(row)

        if own_flags is not None and norm in _OWN_OPTIONS_REVIEWERS:
            prioritization_flags = own_flags

        # A job is off-limits while it is actively sitting in someone's queue.
        # Once every holder has completed it, it drops out of the exclusion set
        # so fresh unreviewed responses that land on it later (this feed gets
        # continuous new submissions all day) are reachable again — by whoever
        # runs out next, not just the reviewer who finished it. Without that
        # release, every job touched during the shift stayed excluded forever
        # and the "fresh" pool only ever shrank.
        #
        # "Every holder", not "anyone": completions are per (reviewer, job), so
        # subtracting a flat set of completed keys released a job the moment the
        # FIRST reviewer finished it — while others were still holding it open.
        # It then had no exclusion left and was handed out again on every
        # subsequent refill, which is how one job ended up pending in three
        # queues at once while a fourth reviewer had already completed it.
        try:
            completions = _list_completions_for_snapshot(snap_id)
        except Exception as exc:  # noqa: BLE001 — refill is best-effort
            logging.warning("auto-refill: failed to list completions for %s: %s", email, exc)
            _clear_refill_attempt(snap_id, norm)
            return []
        completed_pairs = {
            ((c.get("reviewer_email") or "").strip().lower(), _completion_job_key(c))
            for c in completions
            if _completion_job_key(c)
        }
        assigned_keys = {k for (rev, k) in held_pairs if (rev, k) not in completed_pairs}
        # Projects a teammate still has unfinished work in.
        teammate_live_projects = {pid for rev, k, pid in teammate_rows
                                  if pid and (rev, k) not in completed_pairs}
        logging.info("auto-refill for %s: held=%d, completed=%d, excluded-from-pool=%d",
                     email, len(held_pairs), len(completed_pairs), len(assigned_keys))

        # Only top up a reviewer who has actually run out. Both triggers check
        # this before calling, but from a read taken before the lock: two
        # completions landing in the same instant (two tabs, a double-click)
        # could each see the "last job done" edge and refill twice, handing out
        # a double batch. Rechecking under the lock makes the second one a no-op.
        allowed = _reviewer_exceptions(norm)
        still_pending = [
            r for r in own_rows
            if not _is_excluded_job(r, allowed) and (norm, _job_key(r)) not in completed_pairs
        ]
        if still_pending:
            logging.warning("auto-refill: %s still has %d pending jobs; skipping",
                            email, len(still_pending))
            return []

        # Refill the original allotment, not the (possibly grown) current queue.
        count = batch_size if batch_size else fallback_count
        if count <= 0:
            return []

        # Recorded on the new chunk for continuity; it no longer bounds the
        # batch. A response budget used to, and a couple of heavy jobs would
        # spend it immediately — reviewers were topped up with 2 jobs while the
        # feed still held hundreds. The job count is the target now.
        base_responses = batch_responses or current_queue_responses or 0

        try:
            # Read the background-warmed cache rather than forcing a fresh fetch.
            # The upstream ranks ~500 jobs and takes 10-12s to answer, and this
            # runs on the reviewer's critical path (the GET self-heal), so a hard
            # bypass meant a 10-12 second page load. _REFILL_MAX_FEED_AGE bounds
            # how stale a pool we'll accept and refetches beyond that, so a dead
            # warmer degrades to the old behaviour instead of assigning from a
            # long-stale feed.
            #
            # The staleness this admits is a job whose last responses were
            # cleared in the last minute. Such a job is hidden from My Tasks by
            # the live overlay in /api/shifts/my and is discounted by the same
            # rule in the finish-check, so it costs the reviewer a slot in the
            # batch, not a stuck queue.
            pool = bloom.fetch_prioritized_jobs(max_age=_REFILL_MAX_FEED_AGE)
        except Exception as exc:  # noqa: BLE001 — refill is best-effort
            logging.warning("auto-refill: failed to fetch jobs for %s: %s", email, exc)
            _clear_refill_attempt(snap_id, norm)
            return []

        # Reapply the flags the shift was composed with, so a top-up hands out
        # work in the same priority order as the original distribution. These
        # were previously applied as ad-hoc in-place sorts of the whole pool;
        # they're now expressed by _refill_tier and the eligible-list sort below,
        # which keeps tiering and response ordering from fighting each other.
        prioritize_new = bool(prioritization_flags.get("prioritizeNew", False))
        prioritize_urgency = bool(prioritization_flags.get("prioritizeUrgency", False))
        prioritize_aged = bool(prioritization_flags.get("prioritizeAged", False))
        balance_by_responses = bool(prioritization_flags.get("balanceByResponses", False))
        retail_pipeline_only = bool(prioritization_flags.get("retailPipelineOnly", False))
        pg_store_walk_only = bool(prioritization_flags.get("pgStoreWalkOnly", False))
        special_job_types = bool(prioritization_flags.get("specialJobTypes", False))
        logging.warning(
            "auto-refill flags for %s: new=%s urgency=%s aged=%s balance=%s "
            "retail_only=%s special=%s pg_store_walk=%s",
            email, prioritize_new, prioritize_urgency, prioritize_aged,
            balance_by_responses, retail_pipeline_only, special_job_types,
            pg_store_walk_only,
        )

        eligible = []
        # Jobs only the Options filters kept out. Matching work always goes
        # first; these fill whatever it can't, so a reviewer on a scoped shift
        # who has exhausted it moves on to other work instead of sitting empty.
        off_scope = []
        skipped_reasons = {"no_key": 0, "already_assigned": 0, "teammates_work": 0,
                           "in_review_elsewhere": 0,
                           "excluded": 0,
                           "not_retail_pipeline": 0, "not_special_job_type": 0,
                           "not_pg_store_walk": 0,
                           "no_unreviewed": 0}
        for r in pool:
            k = _job_key(r)
            if not k or k in assigned_keys:
                if not k:
                    skipped_reasons["no_key"] += 1
                else:
                    skipped_reasons["already_assigned"] += 1
                continue
            # A project a teammate still has unfinished work in stays with them:
            # a My Tasks "By PID" card opens the whole project, so sharing it
            # shows each the other's responses. A job a teammate has checked
            # off is NOT held back — new responses on it go to whoever runs out
            # next. It used to stay with whoever finished it (2026-10-02, then
            # all day from 2026-11-09), which kept reviewers reopening the same
            # jobs; the FieldAgent in-review check below now covers the case
            # that rule was for (1974127, two people on the same responses).
            pid = str(r.get("projectId") or "")
            if pid in teammate_live_projects and pid not in own_projects:
                skipped_reasons["teammates_work"] += 1
                continue
            if _is_excluded_job(r, allowed):
                skipped_reasons["excluded"] += 1
                continue
            # Someone else is still in review on it in FieldAgent — a teammate
            # who left without closing their assignments, or anyone working it
            # outside the tool. Handing it out puts two people on the same
            # responses (2026-11-09: 1975675 went to Liam with Laurel still in
            # review). It comes back once FieldAgent shows them gone.
            if _in_review_by_others(r, norm):
                skipped_reasons["in_review_elsewhere"] += 1
                continue
            # An excluded job that got this far is one this reviewer is excepted
            # from in Settings. That's a deliberate "give them this", so the
            # Options filters below don't scope it out (same as the composer).
            scoped = not _exclusion_rules(r)
            # The Options filters scope a top-up the same way they scoped the
            # publish — matching work first — but they're a preference, not a
            # wall. Off-scope jobs are held back as a fallback (see off_scope).
            # The P&G Store Walk check uses the feed's own png_store_walk flag
            # rather than the job name, so a rename can't silently empty a
            # scoped shift.
            out_of_scope = None
            if scoped and retail_pipeline_only and str((r.get("extras") or {}).get("client") or "").strip().lower() != _RETAIL_PIPELINE_CLIENT:
                out_of_scope = "not_retail_pipeline"
            elif scoped and special_job_types and not _is_special_job_type(r.get("name"), r.get("publicName")):
                out_of_scope = "not_special_job_type"
            elif scoped and pg_store_walk_only and not (r.get("extras") or {}).get("pngStoreWalk"):
                out_of_scope = "not_pg_store_walk"
            # Skip jobs with no reviewable work and no aged backlog — nothing
            # here for a reviewer to act on either way.
            unreviewable = int(r.get("unreviewedCount") or 0)
            aged_count = int((r.get("extras") or {}).get("agedCount") or 0)
            if unreviewable <= 0 and aged_count <= 0:
                skipped_reasons["no_unreviewed"] += 1
                continue
            total_new = int((r.get("extras") or {}).get("newCount") or 0)
            auto_rejected = max(0, total_new - unreviewable)
            total_responses = unreviewable + auto_rejected
            if total_responses <= 0:
                continue
            if out_of_scope:
                skipped_reasons[out_of_scope] += 1
                off_scope.append((r, k, unreviewable))
            else:
                eligible.append((r, k, unreviewable))

        # Pick against a RESPONSE budget, biggest jobs first.
        #
        # This used to stop at `count` jobs, which made 20 two-response jobs and
        # 20 forty-response jobs both "a full batch" — one is twenty minutes of
        # work, the other is a shift. Small jobs vastly outnumber big ones in a
        # ~500-job queue, so walking the priority feed handed out a long tail of
        # tiny jobs while the heavy ones sat unassigned.
        #
        # The budget is also what stops any single reviewer collecting all the
        # big jobs: taking the biggest first fills the budget in one or two jobs
        # and stops, so the next reviewer to finish gets the next-largest ones
        # rather than the leftovers. `count` stays on as a ceiling so a queue of
        # tiny jobs can't produce an enormous batch.
        # "Balance by responses" is what decides ORDER: biggest jobs first, so the
        # heavy end of the queue actually drains. With it off we keep the feed's
        # own priority ranking (the sort is stable, so tier grouping preserves it).
        #
        # The response BUDGET below is deliberately not gated on the flag. That's
        # the workload fix, not a prioritisation preference — stopping at a job
        # count made 20 two-response jobs a "full batch", and no admin would ever
        # want that. Only the ordering is a choice.
        def tier_of(row):
            return _refill_tier(row, prioritize_new, prioritize_urgency, prioritize_aged)

        on_shift = max(1, len(shift_reviewers))
        fresh = []
        responses_added = 0

        # Every candidate job by project, across both lists, so taking one job
        # brings the rest of its project along — the same as the composer. A
        # By-PID card opens the whole project, and a top-up that took one job
        # of a ten-job PID used to leave the other nine for later top-ups.
        project_jobs: dict = {}
        for t in eligible + off_scope:
            pid = str(t[0].get("projectId") or "")
            if pid:
                project_jobs.setdefault(pid, []).append(t)

        def take(candidates, label):
            """Fill `fresh` toward `count` from one candidate list, a whole
            project at a time."""
            nonlocal responses_added
            if balance_by_responses:
                candidates.sort(key=lambda t: (tier_of(t[0]), -t[2]))
            else:
                candidates.sort(key=lambda t: tier_of(t[0]))
            large_threshold = _large_job_threshold([n for _, _, n in candidates])
            available_large = sum(1 for _, _, n in candidates if n >= large_threshold)
            large_cap = min(_REFILL_MAX_LARGE_JOBS, max(1, available_large // on_shift))
            large_taken = 0
            before = len(fresh)
            for t in candidates:
                r, k, reviewable = t
                if len(fresh) >= count:
                    break
                if k in assigned_keys:
                    continue  # already came along with its project
                pid = str(r.get("projectId") or "")
                group = ([g for g in project_jobs.get(pid, [t]) if g[1] not in assigned_keys]
                         if pid else [t])
                room = count - len(fresh)
                if len(group) > room:
                    # A project that fits a whole batch waits for a top-up with
                    # room for all of it. One bigger than any batch could never
                    # fit, so it goes out a batch's worth at a time, biggest
                    # jobs first — otherwise nobody would ever get it.
                    if len(group) <= count:
                        continue
                    group = sorted(group, key=lambda g: -g[2])[:room]
                # Hand out only a couple of large jobs per top-up, so one reviewer
                # can't take the whole heavy end of a skewed queue. Checked per
                # project: one already at the cap waits, but a project isn't
                # broken up to stay under it.
                large_in = sum(1 for g in group if g[2] >= large_threshold)
                if large_in and large_taken >= large_cap:
                    continue
                for gr, gk, gn in group:
                    fresh.append(_compact_row(gr))
                    assigned_keys.add(gk)  # guard against dupes within the same feed
                    responses_added += gn
                large_taken += large_in
            logging.warning(
                "auto-refill for %s (%s): candidates=%d -> %d jobs "
                "(target=%d, large>=%d avail=%d on_shift=%d cap=%d taken=%d)",
                email, label, len(candidates), len(fresh) - before,
                count, large_threshold, available_large, on_shift, large_cap, large_taken,
            )

        take(eligible, "matching")
        if len(fresh) < count and off_scope:
            take(off_scope, "off-scope fallback")
        logging.warning(
            "auto-refill for %s: pool=%d, eligible=%d, off_scope=%d, skipped: %s -> "
            "%d jobs / %d responses",
            email, len(pool), len(eligible), len(off_scope), skipped_reasons,
            len(fresh), responses_added,
        )
        if not fresh:
            logging.warning("auto-refill: no new jobs left for %s (reasons: %s)", email, skipped_reasons)
            return []

        # A job handed back to the reviewer who already completed it is live
        # work again — it only re-entered the pool because new responses landed
        # on it. Retire that checkmark, or the row renders as Done the moment it
        # arrives (My Tasks matches completions by job id alone) and the new
        # responses are unreachable. The doc is stamped rather than deleted so
        # the history survives; weekly standings come from "review_tally" docs
        # and are untouched either way.
        try:
            next_part = max_part + 1
            chunks = _chunk_rows_for_storage(fresh)
            stored = []  # only what actually reached Storage
            for idx, chunk in enumerate(chunks):
                doc = {
                    "kind": "reviewer_shift",
                    "shift_snapshot_id": snap_id,
                    "reviewer_email": norm,
                    "rows": chunk,
                    "part": next_part + idx,
                    "part_count": next_part + len(chunks),
                    "batch_size": count,
                    "batch_responses": base_responses,
                    # Carried forward so the next top-up reads the same filters.
                    "prioritization_flags": prioritization_flags,
                }
                if own_start:
                    doc["assigned_at"] = own_start
                try:
                    r = internal_api.post(_STORAGE_PATH, json={"data": doc})
                    new_id = (r.get("data") or {}).get("id")
                    if new_id:
                        roles.cache_upsert_doc("reviewer_shift", {"id": new_id, "data": doc})
                    stored.extend(chunk)
                except Exception as exc:  # noqa: BLE001 — refill is best-effort
                    logging.warning("auto-refill: failed to store chunk for %s: %s", email, exc)
                    break
            # Retire old checkmarks only for jobs that really came back, and
            # report only those. Doing it up front for the whole batch turned
            # finished jobs back to pending when the write then failed, and the
            # caller announced jobs that were never stored.
            if stored:
                _supersede_completions_for_rows(snap_id, norm, stored, completions=completions)
            logging.info("auto-refilled %d jobs for %s", len(stored), email)
            return stored
        except Exception as exc:  # noqa: BLE001 — refill is best-effort
            logging.warning("auto-refill: failed during storage write for %s: %s", email, exc)
            return []
    finally:
        # Always clean up the refill lock marker to allow future refills,
        # even if an exception occurred or an early return was taken.
        _release_refill_lock(lock_id)


def _notify_reviewer_finished(email, total_jobs, added_jobs, snap_id=None):
    """Best-effort Slack ping when a reviewer finishes their whole queue.

    Posts to #todayistheday. The channel is defaulted in code rather than read
    from SLACK_NOTIFY_CHANNEL: that variable never reached the service, and an
    empty one meant "skip the ping", so these went missing entirely. The env var
    still overrides. Never raises — a failed ping must not break the completion.

    Only called when a refill actually found work (see the caller), so there is
    no "nothing left to assign" case to report here.
    """
    channel = (os.environ.get("SLACK_NOTIFY_CHANNEL") or "").strip() or _SLACK_CHANNEL

    name = _reviewer_display_name(email)
    plural = "s" if total_jobs != 1 else ""
    added_plural = "s" if added_jobs != 1 else ""
    tail = f"auto-assigned {added_jobs} more job{added_plural}."
    text = (
        f":white_check_mark: *{name}* just finished all {total_jobs} "
        f"assignment{plural} — {tail}"
    )
    try:
        internal_api.post("/api/slack/post", json={"channel": channel, "text": text})
        logging.info("sent finish ping for %s to channel %s", email, channel)
    except Exception as exc:  # noqa: BLE001 — ping is best-effort
        logging.warning("failed to send finish ping for %s: %s", email, exc)


def _reviewer_display_name(email):
    """Roster name for an email, falling back to the email itself."""
    try:
        norm = (email or "").strip().lower()
        for r in roles.list_reviewers():
            if (r.get("email") or "").strip().lower() == norm:
                return r.get("name") or email
    except Exception as exc:  # noqa: BLE001 — name lookup is best-effort
        logging.warning("name lookup failed for %s: %s", email, exc)
    return email


def _notify_admin_shift_closed(email, done_count, released_count):
    """DM the admin when a reviewer closes out their shift.

    Slack's chat.postMessage treats a user id in `channel` as a DM, so the
    target is a `U...` id rather than a channel. Defaulted in code, like the
    channel in _send_slack_notification, rather than left to an env var: an
    unset var fails silently, and deploys here don't reliably carry one.
    SLACK_ADMIN_USER_ID still overrides it. Never raises — a failed DM must
    not fail the close-out.
    """
    target = (os.environ.get("SLACK_ADMIN_USER_ID") or "").strip() or _ADMIN_SLACK_USER_ID

    name = _reviewer_display_name(email)
    parts = [f"completed {done_count} job{'' if done_count == 1 else 's'}"]
    if released_count:
        parts.append(
            f"released {released_count} unfinished job"
            f"{'' if released_count == 1 else 's'} back to the queue"
        )
    text = (
        f":lock: *{name}* closed out their shift — {', '.join(parts)}."
    )
    try:
        internal_api.post("/api/slack/post", json={"channel": target, "text": text})
        logging.info("sent shift close-out DM for %s", email)
    except Exception as exc:  # noqa: BLE001 — DM is best-effort
        logging.warning("failed to send shift close-out DM for %s: %s", email, exc)


def _live_unreviewed_count(job_id, force=False):
    """Unreviewed-response count for a job from Bloom's prioritized feed.

    A fully-reviewed job drops out of the feed entirely (or shows 0), so:
      • >0  → still has unreviewed responses
      •  0  → reviewed / not in the feed
      • None → couldn't reach Bloom (caller should fail open, not block)

    `force=True` is the "cache may be stale" re-check. It asks for this one
    job's live count (~0.3s) rather than refetching the whole feed, which is
    the 10-12s call the background warmer exists to keep off user-facing
    requests — a reviewer's "mark done" click was paying it whenever the warm
    cache still showed responses. Falls back to the full fetch only if the
    per-job lookup fails.
    """
    if force:
        live = bloom.fetch_job_pending_count(job_id)
        if live is not None:
            return live
    try:
        feed = bloom.fetch_prioritized_jobs(use_cache=not force)
    except Exception as exc:  # noqa: BLE001 — never block completion on a Bloom hiccup
        logging.warning("unreviewed-count lookup failed for job %s: %s", job_id, exc)
        return None
    target = str(job_id)
    for j in feed:
        if str(j.get("jobId") or j.get("id") or "") == target:
            return int(j.get("unreviewedCount") or 0)
    return 0


def _iso_week_key(dt):
    """Return an ISO year-week key like '2026-W26' for grouping tallies."""
    iso = dt.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _week_start_utc(dt):
    """Monday 00:00:00 UTC of the week containing dt."""
    monday = (dt - datetime.timedelta(days=dt.weekday())).date()
    return datetime.datetime(monday.year, monday.month, monday.day, tzinfo=datetime.timezone.utc)


def _widen_active_span(span, start, end):
    """[start, end] ISO pair covering both `span` (or None) and start..end."""
    lo, hi = _parse_iso_utc(start), _parse_iso_utc(end)
    if span and len(span) == 2:
        old_lo, old_hi = _parse_iso_utc(span[0]), _parse_iso_utc(span[1])
        if old_lo and old_lo < lo:
            lo = old_lo
        if old_hi and old_hi > hi:
            hi = old_hi
    return [lo.isoformat(), hi.isoformat()]


def _record_review_event(email, completed_at_iso, responses=0, shift_start=None,
                         undo=False):
    """Increment the reviewer's per-week leaderboard tally (one doc per
    reviewer+ISO-week). Tracks both jobs completed (`days`/`total`) and the
    number of responses cleared (`resp_days`/`resp_total`) so the leaderboard
    can show response volume, not just job count. Bounded growth (reviewers ×
    weeks) keeps us well under the namespace cap, and it survives shift clears
    because it isn't a completion doc.

    `active_days` holds each day's [shift start, last check-off] — the hours
    the leaderboard divides responses by for its responses/hr.

    `undo=True` takes one check-off and `responses` back off the same day,
    for an un-checked job; the active span is left alone.

    Days and weeks are US Central (_SHIFT_TZ), like shifts: UTC put any
    check-off after 6 PM CST on the next day, and on Sundays the next week."""
    try:
        dt = datetime.datetime.fromisoformat(completed_at_iso)
    except (ValueError, TypeError):
        dt = datetime.datetime.now(datetime.timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    local = dt.astimezone(_SHIFT_TZ)
    week = _iso_week_key(local)
    day = local.date().isoformat()
    norm = (email or "").strip().lower()
    responses = max(0, int(responses or 0))
    start = _parse_iso_utc(shift_start) if shift_start else None
    if start is None or start > dt:
        start = dt

    def _find(force=False):
        for d in roles.list_docs_by_kind("review_tally", force=force):
            data = d.get("data") or {}
            if data.get("week") == week and (data.get("reviewer_email") or "").lower() == norm:
                return d
        return None

    existing = _find()
    # Before creating a fresh doc, confirm one didn't just get written by a
    # concurrent completion (stale warm cache) — avoids duplicate tally docs.
    if not existing:
        existing = _find(force=True)

    if undo and not existing:
        return  # nothing was tallied, so nothing to take back
    if existing:
        sign = -1 if undo else 1
        data = {**(existing.get("data") or {})}
        days = {**(data.get("days") or {})}
        days[day] = max(0, int(days.get(day, 0)) + sign)
        resp_days = {**(data.get("resp_days") or {})}
        resp_days[day] = max(0, int(resp_days.get(day, 0)) + sign * responses)
        data["days"] = days
        data["total"] = max(0, int(data.get("total", 0)) + sign)
        data["resp_days"] = resp_days
        data["resp_total"] = max(0, int(data.get("resp_total", 0)) + sign * responses)
        if not undo:
            active_days = {**(data.get("active_days") or {})}
            active_days[day] = _widen_active_span(
                active_days.get(day), start.isoformat(), dt.isoformat())
            data["active_days"] = active_days
        internal_api.put(f"{_STORAGE_PATH}/{existing['id']}", json={"data": data})
        roles.cache_upsert_doc("review_tally", {"id": existing["id"], "data": data})
    else:
        data = {
            "kind": "review_tally",
            "reviewer_email": norm,
            "week": week,
            "days": {day: 1},
            "total": 1,
            "resp_days": {day: responses},
            "resp_total": responses,
            "active_days": {day: [start.isoformat(), dt.isoformat()]},
        }
        resp = internal_api.post(_STORAGE_PATH, json={"data": data})
        new_id = (resp.get("data") or {}).get("id")
        if new_id:
            roles.cache_upsert_doc("review_tally", {"id": new_id, "data": data})


def _span_hours(spans):
    """Hours covered by [start, end] ISO spans, overlaps counted once — a
    shift running past midnight UTC is logged under two day keys, both
    starting at the same shift start."""
    parsed = sorted(
        (a, b) for a, b in ((_parse_iso_utc(s[0]), _parse_iso_utc(s[1])) for s in spans)
        if a and b and b > a
    )
    total = 0.0
    cur_a = cur_b = None
    for a, b in parsed:
        if cur_b is None or a > cur_b:
            if cur_b is not None:
                total += (cur_b - cur_a).total_seconds()
            cur_a, cur_b = a, b
        elif b > cur_b:
            cur_b = b
    if cur_b is not None:
        total += (cur_b - cur_a).total_seconds()
    return total / 3600


_DAY_LABELS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
_MONTH_KEY_RE = re.compile(r"^(\d{4})-(\d{2})$")


# ── Review counts straight from Bloom ───────────────────────────────────────
#
# The leaderboard's responses used to come only from check-offs, so reviews on
# a job nobody checked off (released by "Done for the shift", open at the 5:30
# clear, never assigned in the tool) never counted. Now each reviewer's
# responses are what Bloom says they reviewed that day, across every job,
# matched through their learned FieldAgent id (_fa_reviewer_ids). Reviewers
# not learned yet, and days outside the scan window, keep the check-off count.
#
# One `review_day_counts` doc per Central day holds {fa id: {A, X, P}}. The
# scan runs in the background when the leaderboard is opened: today is
# refreshed when its doc is older than _REVIEW_SYNC_TTL, and a past day that
# was never finished is scanned once and marked final. A full day is about 40
# calls, so opening the board doesn't strain the 60/min limit.
_REVIEW_DAY_KIND = "review_day_counts"
_REVIEW_SYNC_TTL = 600  # seconds
_REVIEW_BACKFILL_DAYS = 14
_review_sync_lock = threading.Lock()


def _review_day_docs(force=False):
    """{day: doc} for the stored per-day review counts. Concurrent instances
    can each write a day; the most recently computed one wins."""
    out = {}
    for d in roles.list_docs_by_kind(_REVIEW_DAY_KIND, force=force):
        day = (d.get("data") or {}).get("day")
        if not day:
            continue
        cur = out.get(day)
        if cur is None or str((d["data"]).get("computed_at") or "") > str(
                (cur["data"]).get("computed_at") or ""):
            out[day] = d
    return out


def _review_days_needing_sync(day_keys, now=None):
    """Days in `day_keys` the scan should (re)compute: today when stale, and
    any finished day inside the backfill window not yet marked final."""
    now = now or datetime.datetime.now(_SHIFT_TZ)
    today = now.date()
    stored = _review_day_docs()
    need = []
    for k in day_keys:
        try:
            day = datetime.date.fromisoformat(k)
        except ValueError:
            continue
        if day > today or (today - day).days > _REVIEW_BACKFILL_DAYS:
            continue
        data = (stored.get(k) or {}).get("data") or {}
        if day < today:
            if not data.get("final"):
                need.append(k)
            continue
        at = _parse_iso_utc(data.get("computed_at"))
        if at is None or (now - at).total_seconds() > _REVIEW_SYNC_TTL:
            need.append(k)
    return need


def _sync_review_days(days):
    """Scan Bloom back to the earliest of `days` and store each day's counts.
    Single-flight per instance; best-effort."""
    if not days or not _review_sync_lock.acquire(blocking=False):
        return
    try:
        started = datetime.datetime.now(_SHIFT_TZ)
        earliest = min(datetime.date.fromisoformat(d) for d in days)
        since = datetime.datetime.combine(earliest, datetime.time(), tzinfo=_SHIFT_TZ)
        counts = bloom.reviews_by_day(since, _SHIFT_TZ)
        if counts is None:
            return
        stored = _review_day_docs(force=True)
        for day in days:
            doc = {
                "kind": _REVIEW_DAY_KIND,
                "day": day,
                "counts": {str(k): v for k, v in (counts.get(day) or {}).items()},
                "computed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                # Scanned after the day ended, so nothing more will land on it.
                "final": datetime.date.fromisoformat(day) < started.date(),
            }
            existing = stored.get(day)
            if existing:
                internal_api.put(f"{_STORAGE_PATH}/{existing['id']}", json={"data": doc})
                roles.cache_upsert_doc(_REVIEW_DAY_KIND, {"id": existing["id"], "data": doc})
            else:
                resp = internal_api.post(_STORAGE_PATH, json={"data": doc})
                new_id = (resp.get("data") or {}).get("id")
                roles.cache_upsert_doc(_REVIEW_DAY_KIND, {"id": new_id, "data": doc})
    except Exception as exc:  # noqa: BLE001 — the leaderboard falls back to check-offs
        logging.warning("review day sync failed: %s", exc)
    finally:
        _review_sync_lock.release()


def _bloom_review_days(day_keys, fa_ids):
    """{email: {day: {"reviewed": n, "approved": n}}} from the stored day
    counts, for learned reviewers and days that have been scanned."""
    by_id = {str(v): e for e, v in fa_ids.items()}
    stored = _review_day_docs()
    out = {}
    for k in day_keys:
        doc = stored.get(k)
        if not doc:
            continue
        counts = (doc.get("data") or {}).get("counts") or {}
        for email in fa_ids:
            per = counts.get(str(fa_ids[email])) or {}
            out.setdefault(email, {})[k] = {
                "reviewed": sum(int(n) for n in per.values()),
                "approved": int(per.get("A", 0)),
            }
    return out


@app.route("/api/shifts/leaderboard", methods=["GET"])
def api_shifts_leaderboard():
    """Reviewer leaderboard: jobs completed per reviewer, with a daily
    breakdown. Visible to admins and leads.

    `period=week` (default) is the current ISO week, Mon–Sun — the board the
    team competes on, which resets every Monday. `period=month` is a calendar
    month (`month=YYYY-MM`, default the current one) for tracking over a longer
    stretch. It's read from the same weekly tally docs, which are never
    deleted, by summing their per-day counts that fall inside the month — a
    week straddling two months contributes its days to each. The weekly reset
    is unaffected."""
    denied = _require_admin_or_lead()
    if denied is not None:
        return denied

    # Central, matching how check-offs are tallied (see _record_review_event).
    now = datetime.datetime.now(_SHIFT_TZ)
    period = (request.args.get("period") or "week").strip().lower()
    if period == "month":
        month_arg = (request.args.get("month") or "").strip()
        m = _MONTH_KEY_RE.match(month_arg)
        if month_arg and not (m and 1 <= int(m.group(2)) <= 12):
            return jsonify({"error": "month must be YYYY-MM"}), 400
        year, mon = (int(m.group(1)), int(m.group(2))) if m else (now.year, now.month)
        start = datetime.date(year, mon, 1)
        next_start = datetime.date(year + (mon == 12), mon % 12 + 1, 1)
        day_keys = [
            (start + datetime.timedelta(days=i)).isoformat()
            for i in range((next_start - start).days)
        ]
        day_labels = [str(i + 1) for i in range(len(day_keys))]
        # A month spans several ISO weeks, so read every tally and let the
        # per-day keys decide what counts.
        keep = lambda data: True  # noqa: E731
    elif period == "week":
        week = _iso_week_key(now)
        week_start = _week_start_utc(now)
        day_keys = [(week_start + datetime.timedelta(days=i)).date().isoformat() for i in range(7)]
        day_labels = _DAY_LABELS
        keep = lambda data: data.get("week") == week  # noqa: E731
    else:
        return jsonify({"error": "period must be week or month"}), 400

    try:
        tallies = [
            d for d in roles.list_docs_by_kind("review_tally")
            if keep(d.get("data") or {})
        ]
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)

    try:
        roster = {
            r["email"].lower(): {"name": r.get("name") or "", "color": r.get("color")}
            for r in roles.list_reviewers()
        }
    except Exception:  # noqa: BLE001 — name/color lookup is best-effort
        roster = {}

    # Merge by reviewer: a race can leave more than one tally doc for the same
    # reviewer+week. Summing them on read means a reviewer always appears ONCE
    # with combined numbers, regardless of duplicate docs in storage.
    n = len(day_keys)
    merged = {}
    for d in tallies:
        data = d.get("data") or {}
        email = (data.get("reviewer_email") or "").lower()
        if not email:
            continue
        days = data.get("days") or {}
        resp_days = data.get("resp_days") or {}
        row_days = [int(days.get(k, 0)) for k in day_keys]
        row_resp = [int(resp_days.get(k, 0)) for k in day_keys]
        if period == "month" and not any(row_days) and not any(row_resp):
            continue  # a tally from another month
        m = merged.setdefault(email, {"total": 0, "responses": 0,
                                      "days": [0] * n, "resp_days": [0] * n,
                                      "spans": [None] * n})
        active = data.get("active_days") or {}
        for i, k in enumerate(day_keys):
            span = active.get(k)
            if span and len(span) == 2:
                m["spans"][i] = _widen_active_span(m["spans"][i], span[0], span[1])
        if period == "week":
            m["total"] += int(data.get("total", 0))
            m["responses"] += int(data.get("resp_total", 0))
        else:
            # Only part of a week's tally may fall in this month.
            m["total"] += sum(row_days)
            m["responses"] += sum(row_resp)
        for i in range(n):
            m["days"][i] += row_days[i]
            m["resp_days"][i] += row_resp[i]

    # Responses from Bloom for learned reviewers, on days that were scanned;
    # the check-off count stays for everything else. A reviewer who reviewed
    # but never checked anything off shows up too, if they're on the roster.
    fa_ids = _fa_reviewer_ids()
    if fa_ids:
        _run_in_background(_sync_review_days, _review_days_needing_sync(day_keys))
    from_bloom = _bloom_review_days(day_keys, fa_ids) if fa_ids else {}
    for email, per_day in from_bloom.items():
        if email not in merged:
            if email not in roster or not any(v["reviewed"] for v in per_day.values()):
                continue
            merged[email] = {"total": 0, "responses": 0, "days": [0] * n,
                             "resp_days": [0] * n, "spans": [None] * n}
        m = merged[email]
        m["approved_days"] = [None] * n
        for i, k in enumerate(day_keys):
            if k in per_day:
                m["resp_days"][i] = per_day[k]["reviewed"]
                m["approved_days"][i] = per_day[k]["approved"]
        m["responses"] = sum(m["resp_days"])

    reviewers = []
    for email, m in merged.items():
        info = roster.get(email) or {}
        hours_days = [
            round(_span_hours([s]), 2) if s else 0 for s in m["spans"]
        ]
        reviewers.append({
            "email": email,
            "name": info.get("name") or email.split("@")[0],
            "color": info.get("color"),
            "total": m["total"],
            "days": m["days"],
            "responses": m["responses"],
            "resp_days": m["resp_days"],
            # For responses/hr. Days logged before hours were recorded have no
            # span, so their responses are left out of the rate rather than
            # divided by hours that don't include them.
            "hours": round(_span_hours([s for s in m["spans"] if s]), 2),
            "hours_days": hours_days,
            "timed_responses": sum(
                m["resp_days"][i] for i in range(n) if m["spans"][i]),
            # Approvals alone, on days counted from Bloom; None where the day
            # came from check-offs, which don't split reviews by outcome.
            "approved_days": m.get("approved_days") or [None] * n,
            "approved": (sum(v for v in m["approved_days"] if v is not None)
                         if m.get("approved_days") else None),
        })
    reviewers.sort(key=lambda r: (-r["total"], r["name"]))

    totals_by_day = [sum(r["days"][i] for r in reviewers) for i in range(n)]
    body = {
        "period": period,
        "day_labels": day_labels,
        "day_keys": day_keys,
        "reviewers": reviewers,
        "team_total": sum(r["total"] for r in reviewers),
        "team_responses": sum(r["responses"] for r in reviewers),
        # Person-hours, so the team rate is responses per reviewer-hour.
        "team_hours": round(sum(r["hours"] for r in reviewers), 2),
        "team_timed_responses": sum(r["timed_responses"] for r in reviewers),
        "totals_by_day": totals_by_day,
        "best_day": max(range(n), key=lambda i: totals_by_day[i]) if any(totals_by_day) else None,
    }
    if period == "week":
        body["week"] = week
        body["week_start"] = week_start.date().isoformat()
    else:
        body["month"] = f"{year:04d}-{mon:02d}"
        body["month_start"] = day_keys[0]
    return jsonify({"data": body})


def _parse_iso_utc(value):
    """Aware UTC datetime for an ISO timestamp, or None."""
    try:
        ts = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=datetime.timezone.utc)


# Each reviewer's FieldAgent user id, as Bloom's `reviewed_by_id` names them.
# No API maps a reviewer's email to it, so it's learned from their solo
# check-offs (_learn_fa_reviewer_id) and kept as one small doc per reviewer.
# Split jobs need it to credit each sharer their own reviews.
_FA_ID_KIND = "fa_reviewer_id"
# A solo check-off teaches the id only when one reviewer did nearly all of the
# window's reviews and there were enough of them to tell.
_FA_ID_MIN_REVIEWS = 5
_FA_ID_MIN_SHARE = 0.9


def _fa_reviewer_ids():
    """{email: FieldAgent reviewer id} for every reviewer learned so far."""
    out = {}
    for d in roles.list_docs_by_kind(_FA_ID_KIND):
        data = d.get("data") or {}
        email = (data.get("reviewer_email") or "").strip().lower()
        if email and data.get("fa_id") is not None:
            out[email] = data["fa_id"]
    return out


def _learn_fa_reviewer_id(email, by_reviewer):
    """Record `email`'s FieldAgent id from the reviews on a job only they held.

    Most check-offs are solo, so nearly every reviewer is learned within a
    shift. The latest clear evidence wins: an id that changes hands moves to
    the reviewer it now points at, so a bad guess corrects itself. Best-effort.
    """
    norm = (email or "").strip().lower()
    total = sum((by_reviewer or {}).values())
    if not norm or total < _FA_ID_MIN_REVIEWS:
        return
    fa_id, n = max(by_reviewer.items(), key=lambda kv: kv[1])
    if fa_id is None or n < _FA_ID_MIN_SHARE * total:
        return
    try:
        docs = roles.list_docs_by_kind(_FA_ID_KIND)
        mine = None
        for d in docs:
            data = d.get("data") or {}
            owner = (data.get("reviewer_email") or "").strip().lower()
            if owner == norm:
                mine = d
            elif data.get("fa_id") == fa_id:
                # Someone else was credited with this id; it's this reviewer's.
                _try_delete(d["id"])
                roles.cache_remove_doc(_FA_ID_KIND, d["id"])
                logging.warning("fa id %s moved from %s to %s", fa_id, owner, norm)
        doc = {"kind": _FA_ID_KIND, "reviewer_email": norm, "fa_id": fa_id}
        if mine is not None:
            if (mine.get("data") or {}).get("fa_id") == fa_id:
                return
            internal_api.put(f"{_STORAGE_PATH}/{mine['id']}", json={"data": doc})
            roles.cache_upsert_doc(_FA_ID_KIND, {"id": mine["id"], "data": doc})
        else:
            resp = internal_api.post(_STORAGE_PATH, json={"data": doc})
            new_id = (resp.get("data") or {}).get("id")
            roles.cache_upsert_doc(_FA_ID_KIND, {"id": new_id, "data": doc})
    except Exception as exc:  # noqa: BLE001 — learning must not break a check-off
        logging.warning("fa id learn failed for %s: %s", norm, exc)


def _responses_to_credit(snap_id, snap_data, email, job_id, completion_id, row=None):
    """How many responses a completed job is worth on the leaderboard.

    Counts what was actually reviewed in Bloom — approved, denied, or
    paid/hidden, by a human, not FieldAgent's automation — since the job was
    last up for grabs. The count stored on the row is only a snapshot from when
    the job was handed out, so responses that landed mid-shift (which the
    reviewer still had to clear before the checkmark would take) went uncredited.

    The window opens at the shift's publish time, or at the previous checkmark
    on this job in the same shift if there was one — a job handed back after
    new responses arrived is credited only for the new ones, not recounted.
    Falls back to the stored row count if Bloom can't be read.

    A solo check-off also teaches the reviewer's FieldAgent id, which split
    jobs need. A split job (pass its `row`) is credited by
    _split_responses_to_credit.
    """
    if _split_sharers(row):
        return _split_responses_to_credit(snap_id, snap_data, email, job_id, completion_id, row)
    since = _parse_iso_utc((snap_data or {}).get("published_at"))
    try:
        earlier = _list_completions_for_snapshot(snap_id, include_superseded=True)
    except requests.exceptions.HTTPError:
        earlier = []
    for c in earlier:
        if _completion_job_key(c) != job_id or c.get("id") == completion_id:
            continue
        ts = _parse_iso_utc(c.get("completed_at"))
        if ts and (since is None or ts > since):
            since = ts
    if since is not None:
        by_reviewer = bloom.reviewed_since_by_reviewer(job_id, since)
        if by_reviewer is not None:
            _learn_fa_reviewer_id(email, by_reviewer)
            return sum(by_reviewer.values())
    for r in (_rows_for_reviewer(snap_id, email) or []):
        if _row_job_key(r) == job_id:
            return int(r.get("unreviewedCount") or 0)
    return 0


def _split_responses_to_credit(snap_id, snap_data, email, job_id, completion_id, row):
    """Leaderboard credit for one sharer of a split job.

    Each sharer is credited the reviews Bloom says they did themselves
    (`reviewed_by_id`, mapped through _fa_reviewer_ids), less anything an
    earlier check-off of theirs on this job already took. Sharers' work no
    longer moves between them: it was divided evenly, which on 2026-11-13 gave
    the first sharer to finish half of what they'd done (46 of 92) and the
    last one the rest, and held a share for a sharer who never checked off.

    A sharer whose id isn't learned yet falls back to the even division, over
    only what the learned sharers didn't do.
    """
    sharers = _split_sharers(row)
    norm = (email or "").strip().lower()
    try:
        completions = _list_completions_for_snapshot(snap_id, include_superseded=True)
    except requests.exceptions.HTTPError:
        completions = []
    on_this_job = [c for c in completions
                   if _completion_job_key(c) == job_id and c.get("id") != completion_id]
    since = _parse_iso_utc((snap_data or {}).get("published_at"))
    by_reviewer = (bloom.reviewed_since_by_reviewer(job_id, since)
                   if since is not None else None)
    if by_reviewer is None:
        # Bloom unreachable: an even share of the count at hand-out.
        return -(-int(row.get("unreviewedCount") or 0) // len(sharers))

    def credited_to(who):
        return sum(int(c.get("credited_responses") or 0) for c in on_this_job
                   if (c.get("reviewer_email") or "").strip().lower() == who)

    fa_ids = _fa_reviewer_ids()
    if norm in fa_ids:
        return max(0, by_reviewer.get(fa_ids[norm], 0) - credited_to(norm))

    # Not learned yet: the old even division, but the learned sharers' own
    # reviews are theirs whether or not they've checked off.
    learned = {fa_ids[s] for s in sharers if s in fa_ids}
    pool = sum(n for rid, n in by_reviewer.items() if rid not in learned)
    already = sum(credited_to(s) for s in sharers if s not in fa_ids)
    open_partners = _open_split_partners(snap_id, email, row,
                                         [c for c in completions if not c.get("superseded_at")])
    on_job = 1 + sum(1 for p in open_partners if p not in fa_ids)
    return int(round(max(0, pool - already) / on_job))


# ── Staggering split-job opens ──────────────────────────────────────────────
#
# Collection Review's in-review hold only protects whoever loads second. Two
# sharers who load a split job at the same moment both get their responses
# picked before either is marked in review, so both see the same list
# (production 2026-10-20, job 1974866: opened together, "Include in-review"
# unticked). Until FieldAgent makes that claim atomic, Open in Review asks here
# first and holds a sharer back while a teammate's load registers.

_SPLIT_OPEN_STAGGER_SECONDS = 30


def _recent_split_opens(snap_id, job_id, now):
    """[(opened_at, email, doc_id, created_at)] for this split job within the
    stagger window, read authoritatively — the teammate is usually on another
    instance. A few seconds into the future count too: a teammate's request
    on another instance can stamp its open just after ours."""
    out = []
    for doc in roles.list_docs_by_kind("split_open", force=True):
        data = doc.get("data") or {}
        if data.get("shift_snapshot_id") != snap_id or str(data.get("job_id")) != job_id:
            continue
        ts = _parse_iso_utc(data.get("opened_at"))
        if ts is not None and -10 <= (now - ts).total_seconds() < _SPLIT_OPEN_STAGGER_SECONDS:
            out.append((ts, (data.get("reviewer_email") or "").lower(), doc.get("id"),
                        doc.get("created_at")))
    return out


@app.route("/api/shifts/my/split-open", methods=["POST"])
def api_shifts_my_split_open():
    """Before a sharer opens a split job in Collection Review: `{"wait": 0}` to
    go ahead (their open is recorded), or `{"wait": n, "teammate": name}` when a
    teammate opened it within the last _SPLIT_OPEN_STAGGER_SECONDS and should
    get their load in first. Anything that isn't a live split answers 0 and
    writes nothing.

    Two clicks in the same instant both pass the first check, so each writes
    its open and then re-reads: whoever is later — by time, then email — backs
    out and waits. Fails open: an error here must never stop anyone working.
    """
    body = request.get_json(silent=True) or {}
    job_id = str(body.get("job_id") or "").strip()
    if not job_id:
        return jsonify({"error": "job_id is required"}), 400
    email = (g.user.get("email") or "").strip().lower()
    try:
        snap_id, _ = _latest_snapshot()
        row = _reviewer_row_for_job(snap_id, email, job_id) if snap_id else None
        partners = (_open_split_partners(
            snap_id, email, row, _list_completions_for_snapshot(snap_id))
            if row and _split_sharers(row) else [])
        if not partners:
            return jsonify({"data": {"wait": 0}})

        def first_ahead(opens, mine_id=None):
            """The earliest partner open — or, after writing our own, the
            earliest one Storage created before ours. Creation order, because
            opened_at is stamped before a scan that can take seconds: a
            same-moment pair could each think they were first."""
            mine = next((o for o in opens if o[2] == mine_id), None) if mine_id else None
            def before_mine(o):
                if mine is None:
                    return True
                if o[3] is not None and mine[3] is not None:
                    return (o[3], o[1]) < (mine[3], mine[1])
                return (o[0], o[1]) < (mine[0], mine[1])
            ahead = [(ts, e) for ts, e, did, created in opens
                     if e in partners and did != mine_id and before_mine((ts, e, did, created))]
            return min(ahead) if ahead else None

        def wait_for(ahead, now):
            try:
                names = {r["email"].lower(): r.get("name") or "" for r in roles.list_reviewers()}
            except Exception:  # noqa: BLE001 — the name is cosmetic
                names = {}
            left = _SPLIT_OPEN_STAGGER_SECONDS - (now - ahead[0]).total_seconds()
            return jsonify({"data": {
                "wait": max(1, int(left + 0.999)),
                "teammate": names.get(ahead[1]) or ahead[1].split("@")[0],
            }})

        now = datetime.datetime.now(datetime.timezone.utc)
        ahead = first_ahead(_recent_split_opens(snap_id, job_id, now))
        if ahead:
            return wait_for(ahead, now)

        # Stamped now, after the scan above, so the open is timed by when it's
        # actually written.
        now = datetime.datetime.now(datetime.timezone.utc)
        doc = {"kind": "split_open", "shift_snapshot_id": snap_id, "job_id": job_id,
               "reviewer_email": email, "opened_at": now.isoformat()}
        resp = internal_api.post(_STORAGE_PATH, json={"data": doc})
        doc_id = (resp.get("data") or {}).get("id")
        if doc_id:
            roles.cache_upsert_doc("split_open", {"id": doc_id, "data": doc})

        ahead = first_ahead(_recent_split_opens(snap_id, job_id, now), mine_id=doc_id)
        if ahead:
            # Lost a same-instant race: withdraw, or this open would hold the
            # teammate back the next time they open it.
            if doc_id:
                _try_delete(doc_id)
                roles.cache_remove_doc("split_open", doc_id)
            return wait_for(ahead, datetime.datetime.now(datetime.timezone.utc))
        return jsonify({"data": {"wait": 0}})
    except Exception as exc:  # noqa: BLE001 — fail open
        logging.warning("split-open check failed for %s job=%s: %s", email, job_id, exc)
        return jsonify({"data": {"wait": 0}})


@app.route("/api/shifts/my/complete", methods=["POST"])
def api_shifts_my_complete():
    """Mark a row done for the signed-in reviewer. Idempotent."""
    body = request.get_json(silent=True) or {}
    job_id = str(body.get("job_id") or "").strip()
    if not job_id:
        return jsonify({"error": "job_id is required"}), 400
    email = (g.user.get("email") or "").strip().lower()
    try:
        snap_id, snap_data = _latest_snapshot()
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    if not snap_id:
        return jsonify({"error": "no shift has been published yet"}), 409
    # Idempotency: skip create if one already exists.
    try:
        existing = _list_completions_for_snapshot(snap_id, reviewer_email=email)
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    for c in existing:
        if _completion_job_key(c) == job_id:
            return jsonify({"data": c})

    # Only a job actually on the caller's shift can be checked off. Anything else
    # (a PID sent from a By-PID group card was the real case) matches no row, so
    # it would write an orphan completion that credits the leaderboard for work
    # that doesn't exist. Re-read authoritatively before refusing: a refill that
    # just landed may not be in the warm cache yet.
    row = _reviewer_row_for_job(snap_id, email, job_id)
    if row is None:
        return jsonify({"error": "That job isn't on your shift."}), 404

    # A split job still has responses while a teammate works their half, so
    # the guard below can't tell a finished share from an untouched one — and
    # Bloom doesn't record who reviewed what, so nothing else can either. A
    # sharer with teammates still on the job therefore gets a "finished your
    # share?" confirmation instead of the plain block; confirming is the same
    # override, recorded on the completion. (Skipping the guard outright let
    # a sharer check off a job with nothing reviewed — production 2026-10-13.)
    open_partners = []
    if _split_sharers(row):
        try:
            open_partners = _open_split_partners(
                snap_id, email, row, _list_completions_for_snapshot(snap_id, force=True))
        except requests.exceptions.HTTPError:
            open_partners = []  # can't tell — fall back to the normal guard

    # Guard against marking a job done while it still has unreviewed responses —
    # that usually means the reviewer hasn't actually cleared it. The cached feed
    # can lag, so only block after confirming against a fresh pull. The reviewer
    # can override (e.g. when responses are unreviewable due to the FieldAgent
    # alt-picture bug) by re-submitting with override=true.
    if not body.get("override"):
        if _split_sharers(row):
            remaining = _split_pending_from_handout(snap_data, row, job_id)
        else:
            remaining = _live_unreviewed_count(job_id)
            if remaining:
                remaining = _live_unreviewed_count(job_id, force=True)
        if remaining and open_partners and remaining <= _teammates_share_left(
                snap_id, email, row, open_partners):
            # Everything left fits inside what teammates still have to do, so
            # none of it can be this reviewer's share. No question to ask —
            # asking anyway left sharers stuck on their last job (production
            # 2026-10-19: 124 left, teammate's share 178).
            remaining = 0
        if remaining and open_partners:
            return jsonify({
                "error": (
                    f"This shared job still has {remaining} unreviewed "
                    f"response{'s' if remaining != 1 else ''} — confirm you've "
                    "finished your share before marking it done."
                ),
                "unreviewed": remaining,
                "split": True,
            }), 409
        if remaining:
            return jsonify({
                "error": (
                    f"This job still has {remaining} unreviewed "
                    f"response{'s' if remaining != 1 else ''} — finish reviewing it "
                    "before marking it done."
                ),
                "unreviewed": remaining,
            }), 409

    completed_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
    doc = {
        "kind": "completion",
        "reviewer_email": email,
        "job_id": job_id,
        "shift_snapshot_id": snap_id,
        "completed_at": completed_at,
        "note": (body.get("note") or "").strip(),
        # True when the reviewer confirmed past the unreviewed-responses warning.
        "overridden": bool(body.get("override")),
        # For the Team Assignments Check-offs tab: close-out deletes the
        # reviewer's rows, and the job name with them.
        "job_name": str(row.get("name") or ""),
        "project_id": str(row.get("projectId") or ""),
    }
    try:
        resp = internal_api.post(_STORAGE_PATH, json={"data": doc})
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    doc_id = (resp.get("data") or {}).get("id")
    # Reflect this write in the warm cache immediately so the finish check (and
    # any read-after-write) sees it without waiting for the next background scan.
    roles.cache_upsert_doc("completion", {"id": doc_id, "data": doc})

    # Authoritative read, used both to catch a duplicate and by the finish-check
    # below. The idempotency check above is read-then-write, so a double-click
    # or client retry can get two requests past it before either has written —
    # which used to create two completion docs and count the job twice on the
    # weekly leaderboard. Every request that wrote one agrees on the same keeper
    # (earliest completed_at, then lowest id), so exactly one survives and only
    # that request goes on to tally and finish-check.
    try:
        done = _list_completions_for_snapshot(snap_id, reviewer_email=email, force=True)
    except requests.exceptions.HTTPError:
        done = None
    if done is not None:
        mine = [c for c in done if _completion_job_key(c) == job_id and c.get("id")]
        if len(mine) > 1:
            # Whichever doc Storage created first. completed_at is stamped
            # before the write, so a request that stalled between stamping and
            # writing could hold the earlier time yet land second — after the
            # other request had already re-read, seen only itself, and gone
            # on — and both survived. Creation order can't disagree like that.
            created = {d.get("id"): d.get("created_at")
                       for d in roles.list_docs_by_kind("completion")}
            keeper = min(mine, key=lambda c: (
                created.get(c.get("id")) if created.get(c.get("id")) is not None else float("inf"),
                str(c.get("completed_at") or ""), str(c.get("id"))))
            if keeper.get("id") != doc_id:
                _try_delete(doc_id)
                roles.cache_remove_doc("completion", doc_id)
                logging.warning("complete: dropped duplicate completion for %s job=%s", email, job_id)
                return jsonify({"data": keeper})

    _log_checkoff(doc_id, doc)

    # Tally this review into the reviewer's weekly leaderboard total. Stored
    # separately from completions (kind "review_tally") so clearing/republishing
    # a shift never erases the week's standings. Best-effort. See
    # _responses_to_credit for how the response count is arrived at.
    try:
        responses = _responses_to_credit(snap_id, snap_data, email, job_id, doc_id, row=row)
        _record_review_event(email, completed_at, responses,
                             shift_start=_reviewer_shift_start(snap_id, snap_data, email))
        # Recorded so un-checking can take exactly this credit back, and so the
        # next sharer of a split job is credited only for what's left.
        doc["credited_responses"] = responses
        internal_api.put(f"{_STORAGE_PATH}/{doc_id}", json={"data": doc})
        roles.cache_upsert_doc("completion", {"id": doc_id, "data": doc})
    except Exception as exc:  # noqa: BLE001 — leaderboard must not break completion
        logging.warning("review tally failed for %s: %s", email, exc)
    logging.warning(
        "POST /api/shifts/my/complete by=%s job_id=%s override=%s snapshot_id=%s",
        email, job_id, doc.get("overridden"), snap_id,
    )
    # If this completion cleared the reviewer's whole queue, ping the admin so
    # they can hand out more work. Best-effort — never block the response.
    #
    # Always read authoritatively (force=True) here rather than trusting the
    # warm cache. cache_upsert_doc only mutates an already-populated cache —
    # a burst of reviewers finishing around the same time (many concurrent
    # writes to the "completion" kind) is exactly when a stale warm-cache
    # read is most likely, and this is the ONLY place a finished reviewer's
    # queue gets topped up. A false "not finished yet" here means they
    # silently sit idle for the rest of the shift with nothing to
    # re-trigger the check — there's no job left for them to complete.
    try:
        # The forced completion read above refreshed every kind's cache, so the
        # shift docs come from that same scan instead of a second one.
        if done is None:
            done = _list_completions_for_snapshot(snap_id, reviewer_email=email, force=True)
        assigned = _rows_for_reviewer(snap_id, email) or []
        # Count only what the reviewer can actually see and act on in My Tasks —
        # the same filter that endpoint applies (excluded titles/video jobs).
        allowed = _reviewer_exceptions(email)
        assigned = [r for r in assigned if not _is_excluded_job(r, allowed)]
        assigned_keys = {_row_job_key(r) for r in assigned}

        # Include override-completed jobs (forced completions that bypassed unreviewed checks).
        # These count as "done" even though they may have unreviewed responses, because
        # the reviewer explicitly confirmed they should be marked complete.
        done_keys = {_completion_job_key(c) for c in done}
        override_keys = {_completion_job_key(c) for c in done if c.get("overridden")}
        all_done_keys = done_keys | override_keys  # Union of normal and override completions

        # The completion for this job was already written to storage above, so
        # done_keys includes it. To detect the transition from incomplete→complete,
        # we check the state before and after, excluding the current job from "before".
        # Must convert job_id to string since all_done_keys contains strings.
        done_keys_before = all_done_keys - {str(job_id)}
        done_keys_after = all_done_keys

        # was_complete = all assigned jobs were done before this completion
        # is_complete = all assigned jobs are done after this completion
        # Only trigger refill if: not all were done before, but all are done now
        was_complete = len(assigned_keys) > 0 and assigned_keys <= done_keys_before
        is_complete = len(assigned_keys) > 0 and assigned_keys <= done_keys_after

        logging.warning(
            "finish-check for %s: assigned=%d, done=%d, override=%d, was_complete=%s, is_complete=%s",
            email, len(assigned_keys), len(done_keys), len(override_keys), was_complete, is_complete,
        )
        # Debug: show actual keys for comparison
        logging.warning(
            "finish-check DEBUG: assigned_keys=%s, done_keys=%s, override_keys=%s, all_done_keys=%s",
            sorted(list(assigned_keys)), sorted(list(done_keys)), sorted(list(override_keys)), sorted(list(all_done_keys)),
        )
        # Debug: show raw completions to verify overridden flag
        logging.warning(
            "finish-check DEBUG raw completions: %s",
            [(c.get("job_id"), c.get("overridden")) for c in done][:5],
        )
        # Debug: show which jobs are still incomplete (if any)
        incomplete = assigned_keys - all_done_keys
        if incomplete:
            logging.warning(
                "finish-check: %s has %d incomplete jobs: %s",
                email, len(incomplete), list(incomplete)[:3],
            )
        if not was_complete and is_complete:
            # This job pushed us from incomplete→complete. Refill a fresh fixed-size batch.
            batch_size = len(assigned)
            logging.warning("finish-check: triggering auto-refill for %s (batch_size=%d, assigned=%d, done=%d, override=%d)",
                           email, batch_size, len(assigned), len(done_keys), len(override_keys))
            _mark_refill_attempted(snap_id, email)
            added = _auto_refill_reviewer(snap_id, email, batch_size)
            logging.warning("finish-check: auto-refill for %s returned %d new jobs", email, len(added))
            # Only send notification if refill actually found jobs. With high concurrency,
            # multiple requests may all call refill before any writes to storage, potentially
            # sending duplicate notifications. This is acceptable since notifications are
            # best-effort and duplicates won't break the system.
            if added:
                logging.warning("finish-check: notifying reviewer %s of %d new assignments", email, len(added))
                _notify_reviewer_finished(email, batch_size, len(added), snap_id)
            else:
                logging.warning("finish-check: auto-refill found no new jobs for %s (pool exhausted?)", email)
        else:
            logging.warning("finish-check: no refill triggered for %s (was_complete=%s, is_complete=%s, assigned=%d, done=%d)",
                        email, was_complete, is_complete, len(assigned_keys), len(all_done_keys))
    except Exception as exc:  # noqa: BLE001 — refill/ping must not break completion
        logging.error("finish-check failed for %s: %s", email, exc, exc_info=True)
        _clear_refill_attempt(snap_id, email)  # let My Tasks' self-heal retry

    # Include refill debugging info in response so user can see why refill succeeded/failed
    refill_debug = {}
    if 'is_complete' in locals() and is_complete:
        refill_debug = {
            "refill_triggered": True,
            "refill_found_jobs": len(added) if 'added' in locals() else 0,
            "debug_info": f"assigned={len(assigned_keys) if 'assigned_keys' in locals() else 0}, touched_keys tracked"
        }

    response_data = {"id": doc_id, **doc}
    if refill_debug:
        response_data["_refill_debug"] = refill_debug
    return jsonify({"data": response_data}), 201


@app.route("/api/shifts/my/complete/<job_id>", methods=["DELETE"])
def api_shifts_my_uncomplete(job_id):
    """Un-complete a row (reviewer misclicked)."""
    email = (g.user.get("email") or "").strip().lower()
    try:
        snap_id, _ = _latest_snapshot()
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    if not snap_id:
        return jsonify({"data": {"job_id": job_id}})
    try:
        existing = _list_completions_for_snapshot(snap_id, reviewer_email=email)
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    for c in existing:
        if _completion_job_key(c) == str(job_id):
            try:
                internal_api.delete(f"{_STORAGE_PATH}/{c['id']}")
            except requests.exceptions.HTTPError as e:
                return _http_error_response(e)
            roles.cache_remove_doc("completion", c["id"])
            _unlog_checkoff(c["id"])
            # Take its leaderboard credit back, or un-checking and re-checking
            # counts the job (and its responses) twice. Best-effort.
            try:
                _record_review_event(email, c.get("completed_at"),
                                     int(c.get("credited_responses") or 0), undo=True)
            except Exception as exc:  # noqa: BLE001 — never fail the un-check
                logging.warning("tally undo failed for %s job=%s: %s", email, job_id, exc)
            logging.info(
                "DELETE /api/shifts/my/complete/%s by=%s", job_id, email,
            )
            break
    return jsonify({"data": {"job_id": str(job_id)}})


def _is_closed_out(snap_id, email, force=False):
    """True when this reviewer has closed out the given shift."""
    norm = (email or "").strip().lower()
    for doc in roles.list_docs_by_kind("shift_closeout", force=force):
        data = doc.get("data") or {}
        if (data.get("shift_snapshot_id") == snap_id
                and (data.get("reviewer_email") or "").strip().lower() == norm):
            return True
    return False


def _clear_closeout(snap_id, email):
    """Drop this reviewer's close-out mark for a snapshot. Best-effort."""
    norm = (email or "").strip().lower()
    cleared = 0
    for doc in roles.list_docs_by_kind("shift_closeout"):
        data = doc.get("data") or {}
        if (data.get("shift_snapshot_id") == snap_id
                and (data.get("reviewer_email") or "").strip().lower() == norm):
            _try_delete(doc.get("id"))
            roles.cache_remove_doc("shift_closeout", doc.get("id"))
            cleared += 1
    return cleared


@app.route("/api/shifts/my/close", methods=["POST"])
def api_shifts_my_close():
    """Close out the signed-in reviewer's shift. Idempotent.

    Deletes their reviewer_shift docs, which is what actually returns any
    unfinished jobs to the assignable pool: _auto_refill_reviewer builds its
    exclusion set from the rows sitting in every reviewer_shift doc, so a job
    with no doc holding it becomes eligible for the rest of the team again.

    Completion docs are deliberately left in place — the Progress Tracker and
    the weekly leaderboard both read them, and deleting them would erase credit
    for work that was actually done.
    """
    email = (g.user.get("email") or "").strip().lower()
    try:
        snap_id, _ = _latest_snapshot()
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    if not snap_id:
        return jsonify({"error": "no shift has been published yet"}), 409

    if _is_closed_out(snap_id, email, force=True):
        return jsonify({"data": {"snapshot_id": snap_id, "already_closed": True,
                                 "completed": 0, "released": 0}})

    try:
        rows = _rows_for_reviewer(snap_id, email, force=True) or []
        completions = _list_completions_for_snapshot(
            snap_id, reviewer_email=email, force=True
        )
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)

    done_keys = {_completion_job_key(c) for c in completions if _completion_job_key(c)}
    released = [r for r in rows if _row_job_key(r) not in done_keys]

    # Drop the reviewer's rows for this snapshot. This both empties My Tasks and
    # frees the unfinished jobs; it also stops the two refill triggers, since the
    # completion finish-check has nothing left to fire on and the self-heal path
    # in /api/shifts/my guards on the reviewer having rows.
    deleted_docs = 0
    for doc in roles.list_docs_by_kind("reviewer_shift", force=True):
        data = doc.get("data") or {}
        if data.get("shift_snapshot_id") != snap_id:
            continue
        if (data.get("reviewer_email") or "").strip().lower() != email:
            continue
        _try_delete(doc.get("id"))
        deleted_docs += 1

    closeout = {
        "kind": "shift_closeout",
        "reviewer_email": email,
        "shift_snapshot_id": snap_id,
        "closed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "completed": len(done_keys),
        "released": len(released),
    }
    try:
        resp = internal_api.post(_STORAGE_PATH, json={"data": closeout})
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    roles.cache_upsert_doc(
        "shift_closeout", {"id": (resp.get("data") or {}).get("id"), "data": closeout}
    )
    roles.invalidate_doc_cache("reviewer_shift")

    logging.warning(
        "POST /api/shifts/my/close by=%s snapshot_id=%s docs=%d completed=%d released=%d",
        email, snap_id, deleted_docs, len(done_keys), len(released),
    )
    _notify_admin_shift_closed(email, len(done_keys), len(released))

    return jsonify({"data": {
        "snapshot_id": snap_id,
        "already_closed": False,
        "completed": len(done_keys),
        "released": len(released),
    }})


@app.route("/api/shifts/completions", methods=["GET"])
def api_shifts_list_completions():
    """Admin: return all completion docs for the latest snapshot."""
    denied = _require_admin_or_lead()
    if denied is not None:
        return denied
    try:
        snap_id, _ = _latest_snapshot()
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    if not snap_id:
        return jsonify({"data": {"snapshot_id": None, "completions": []}})
    try:
        # Raw dump: show superseded docs too, or this hides state that exists.
        completions = _list_completions_for_snapshot(snap_id, include_superseded=True)
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    return jsonify(
        {"data": {"snapshot_id": snap_id, "completions": completions}}
    )


# The Check-offs tab's history. Completion docs can't hold it: clearing a
# shift (End shift, the 5:30 PM auto-clear) deletes them, and the next day's
# first publish purges what's left. So every checkmark is also logged here,
# and the log only ages out — CHECKOFF_LOG_DAYS days, today included.
#
# One `checkoff_day` doc per reviewer per local day holds that day's entries
# (a second doc starts when one nears the 50 KB Storage cap). It used to be
# one `checkoff_log` doc per checkmark: 400-850 a day, 6,000+ docs over the
# two weeks — 85% of the namespace. Every forced read scans the whole
# namespace, a check-off does several, and at 8 pages a scan they ate the
# 60 req/min budget and queued every request behind them (2026-11-18:
# /health answering in 43s). Legacy `checkoff_log` docs are still read and
# aged out; scripts/migrate_checkoff_log.py converts them.
CHECKOFF_LOG_KIND = "checkoff_log"   # legacy, one doc per checkmark
CHECKOFF_DAY_KIND = "checkoff_day"
CHECKOFF_LOG_DAYS = 14
_CHECKOFF_DAY_MAX_BYTES = 40_000     # under Storage's 50 KB per doc
_CHECKOFF_ENTRY_FIELDS = ("completion_id", "shift_snapshot_id", "job_id", "job_name",
                          "project_id", "completed_at", "overridden", "note")
# Serializes this instance's read-modify-writes of a day doc. Another instance
# can still race one; the cost is a lost history line, never a lost check-off.
_checkoff_log_lock = threading.Lock()


def _checkoff_entry(completion_id, completion):
    """The compact entry a day doc holds for one checkmark."""
    return {
        "completion_id": completion_id,
        "shift_snapshot_id": completion.get("shift_snapshot_id"),
        "job_id": completion.get("job_id"),
        "job_name": completion.get("job_name") or "",
        "project_id": completion.get("project_id") or "",
        "completed_at": completion.get("completed_at"),
        "overridden": bool(completion.get("overridden")),
        "note": completion.get("note") or "",
    }


def _fetch_doc_data(doc_id):
    """A doc's data straight from Storage, or None when it's gone."""
    try:
        resp = internal_api.get(f"{_STORAGE_PATH}/{doc_id}")
    except requests.exceptions.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            return None
        raise
    return ((resp or {}).get("data") or {}).get("data")


def _log_checkoff(completion_id, completion):
    """Record a checkmark in the check-off log. Best-effort: the log must
    never fail the check-off itself.

    Appends to the reviewer's day doc, re-read by id first (one call) so a
    write from another instance isn't overwritten by a stale cached copy.
    A doc the cache doesn't know about just means a second doc for that
    day — readers merge them."""
    day = _local_shift_date(completion.get("completed_at"))
    email = (completion.get("reviewer_email") or "").strip().lower()
    entry = _checkoff_entry(completion_id, completion)
    day_iso = day.isoformat() if day else ""
    try:
        with _checkoff_log_lock:
            for doc in roles.list_docs_by_kind(CHECKOFF_DAY_KIND):
                data = doc.get("data") or {}
                if data.get("reviewer_email") != email or data.get("local_date") != day_iso:
                    continue
                fresh = _fetch_doc_data(doc.get("id"))
                if fresh is None:
                    roles.cache_remove_doc(CHECKOFF_DAY_KIND, doc.get("id"))
                    continue
                entries = list(fresh.get("entries") or [])
                if any(e.get("completion_id") == completion_id for e in entries):
                    return
                if len(json.dumps(entries + [entry])) > _CHECKOFF_DAY_MAX_BYTES:
                    continue
                fresh = {**fresh, "entries": entries + [entry]}
                internal_api.put(f"{_STORAGE_PATH}/{doc.get('id')}", json={"data": fresh})
                roles.cache_upsert_doc(CHECKOFF_DAY_KIND, {"id": doc.get("id"), "data": fresh})
                return
            fresh = {"kind": CHECKOFF_DAY_KIND, "reviewer_email": email,
                     "local_date": day_iso, "entries": [entry]}
            resp = internal_api.post(_STORAGE_PATH, json={"data": fresh})
            roles.cache_upsert_doc(
                CHECKOFF_DAY_KIND, {"id": (resp.get("data") or {}).get("id"), "data": fresh})
    except Exception as exc:  # noqa: BLE001 — best-effort
        logging.warning("check-off log write failed for completion %s: %s", completion_id, exc)


def _unlog_checkoff(completion_id):
    """Drop the log entry for an un-checked completion: a misclick isn't a
    check-off. Best-effort."""
    try:
        # Forced: the entry may have been written on another instance, and a
        # warm-cache miss left it behind — still listed, and still counting as
        # a check-off. One forced scan refreshes both kinds.
        day_docs = roles.list_docs_by_kind(CHECKOFF_DAY_KIND, force=True)
        for doc in roles.list_docs_by_kind(CHECKOFF_LOG_KIND):
            if (doc.get("data") or {}).get("completion_id") == completion_id:
                _try_delete(doc.get("id"))
                roles.cache_remove_doc(CHECKOFF_LOG_KIND, doc.get("id"))
        for doc in day_docs:
            if not any(e.get("completion_id") == completion_id
                       for e in (doc.get("data") or {}).get("entries") or []):
                continue
            with _checkoff_log_lock:
                fresh = _fetch_doc_data(doc.get("id"))
                if fresh is None:
                    roles.cache_remove_doc(CHECKOFF_DAY_KIND, doc.get("id"))
                    continue
                entries = [e for e in fresh.get("entries") or []
                           if e.get("completion_id") != completion_id]
                if entries:
                    fresh = {**fresh, "entries": entries}
                    internal_api.put(f"{_STORAGE_PATH}/{doc.get('id')}", json={"data": fresh})
                    roles.cache_upsert_doc(CHECKOFF_DAY_KIND, {"id": doc.get("id"), "data": fresh})
                else:
                    _try_delete(doc.get("id"))
                    roles.cache_remove_doc(CHECKOFF_DAY_KIND, doc.get("id"))
    except Exception as exc:  # noqa: BLE001 — best-effort
        logging.warning("check-off log delete failed for completion %s: %s", completion_id, exc)


def _checkoff_log_entries(day_iso):
    """Every logged checkmark on one local day, from both doc shapes, each
    once (by completion id) — a migration in progress has some in both."""
    out = {}
    for doc in roles.list_docs_by_kind(CHECKOFF_LOG_KIND):
        data = doc.get("data") or {}
        if data.get("local_date") == day_iso:
            out[data.get("completion_id") or doc.get("id")] = {"id": doc.get("id"), **data}
    for doc in roles.list_docs_by_kind(CHECKOFF_DAY_KIND):
        data = doc.get("data") or {}
        if data.get("local_date") != day_iso:
            continue
        for e in data.get("entries") or []:
            out[e.get("completion_id") or f"{doc.get('id')}:{e.get('job_id')}"] = {
                **e, "reviewer_email": data.get("reviewer_email"), "local_date": day_iso}
    return list(out.values())


def _checkoff_log_window():
    """(oldest, newest) local dates the log keeps."""
    today = datetime.datetime.now(_SHIFT_TZ).date()
    return today - datetime.timedelta(days=CHECKOFF_LOG_DAYS - 1), today


def _expired_checkoff_log_docs():
    """[(kind, doc id)] for log docs older than the window, both shapes."""
    oldest, _ = _checkoff_log_window()
    out = []
    for kind in (CHECKOFF_LOG_KIND, CHECKOFF_DAY_KIND):
        for doc in roles.list_docs_by_kind(kind):
            day = (doc.get("data") or {}).get("local_date") or ""
            # A missing date sorts first, so an undatable entry ages out too.
            if day < oldest.isoformat():
                out.append((kind, doc.get("id")))
    return out


@app.route("/api/shifts/checkoffs", methods=["GET"])
def api_shifts_checkoffs():
    """Admin: every checkmark on one local (Central) day, newest first.

    `?date=YYYY-MM-DD`, default today, within the last CHECKOFF_LOG_DAYS days.
    Read from the check-off log, so clearing a shift or closing out doesn't
    lose them. Today also takes in the current shift's completions with no
    log entry, i.e. ones checked off before the log existed.

    Close-outs aren't listed — only jobs checked off. On today's shift a
    superseded check-off stays in, flagged: the job came back with new
    responses, but the reviewer did check it off. Earlier days don't track
    that.

    Admin only — not leads: it's a manager's view of each reviewer's calls.
    """
    denied = _require_admin()
    if denied is not None:
        return denied
    oldest, today = _checkoff_log_window()
    raw_date = (request.args.get("date") or "").strip()
    try:
        day = datetime.date.fromisoformat(raw_date) if raw_date else today
    except ValueError:
        return jsonify({"error": "date must be YYYY-MM-DD"}), 400
    if not (oldest <= day <= today):
        return jsonify({"error": f"the log keeps {oldest.isoformat()} to {today.isoformat()}"}), 400
    window = {"oldest": oldest.isoformat(), "newest": today.isoformat()}

    try:
        entries = _checkoff_log_entries(day.isoformat())
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)

    # Today: the live shift's completions, for the Reopened flag and for
    # check-offs from before the log existed.
    current = {}
    rows_by_job = {}
    if day == today:
        try:
            snap_id, _ = _latest_snapshot()
            if snap_id:
                current = {c.get("id"): c for c in
                           _list_completions_for_snapshot(snap_id, include_superseded=True)}
                for d in roles.list_docs_by_kind("reviewer_shift"):
                    data = d.get("data") or {}
                    if data.get("shift_snapshot_id") == snap_id:
                        for r in data.get("rows") or []:
                            rows_by_job.setdefault(_row_job_key(r), r)
        except requests.exceptions.HTTPError:
            pass  # the log alone still answers
        logged = {e.get("completion_id") for e in entries}
        entries += [{**c, "completion_id": cid} for cid, c in current.items()
                    if cid not in logged]

    feed_by_job = {}
    if day == today:
        try:
            feed_by_job = {str(j.get("jobId")): j
                           for j in bloom.fetch_prioritized_jobs() if j.get("jobId")}
        except Exception:  # noqa: BLE001 — names and live counts are best-effort
            pass

    try:
        roster = {
            r["email"].lower(): {"name": r.get("name") or "", "color": r.get("color")}
            for r in roles.list_reviewers()
        }
    except Exception:  # noqa: BLE001 — name lookup is best-effort
        roster = {}

    checkoffs = []
    for e in entries:
        email = (e.get("reviewer_email") or "").lower()
        job_id = _completion_job_key(e)
        if not email or not job_id:
            continue
        row = rows_by_job.get(job_id) or feed_by_job.get(job_id) or {}
        live = feed_by_job.get(job_id)
        info = roster.get(email) or {}
        completion = current.get(e.get("completion_id")) or {}
        checkoffs.append({
            "id": e.get("completion_id") or e.get("id"),
            "reviewerEmail": email,
            "reviewerName": info.get("name", ""),
            "reviewerColor": info.get("color"),
            "jobId": job_id,
            "projectId": e.get("project_id") or str(row.get("projectId") or ""),
            "jobName": e.get("job_name") or str(row.get("name") or ""),
            "completedAt": e.get("completed_at"),
            "overridden": bool(e.get("overridden")),
            "note": e.get("note") or "",
            "superseded": bool(completion.get("superseded_at")),
            # Unreviewed now, from the feed; None when the job has left it
            # (nothing new), the feed is down, or the day isn't today.
            "unreviewedNow": int(live.get("unreviewedCount") or 0) if live else None,
        })
    checkoffs.sort(key=lambda x: x["completedAt"] or "", reverse=True)
    return jsonify({"data": {"date": day.isoformat(), "window": window,
                             "checkoffs": checkoffs}})


@app.route("/api/shifts/completions", methods=["DELETE"])
def api_shifts_reset_completions():
    """Admin: clear all completion docs for the current snapshot."""
    denied = _require_admin()
    if denied is not None:
        return denied
    try:
        snap_id, _ = _latest_snapshot()
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    if not snap_id:
        return jsonify({"data": {"deleted": 0}})
    try:
        # Purge means purge — superseded docs must go too, or they linger
        # against the 10k-per-namespace storage cap.
        completions = _list_completions_for_snapshot(snap_id, include_superseded=True)
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    deleted = 0
    for c in completions:
        try:
            internal_api.delete(f"{_STORAGE_PATH}/{c['id']}")
            roles.cache_remove_doc("completion", c["id"])
            deleted += 1
        except requests.exceptions.HTTPError:
            # skip, continue
            pass
    logging.info(
        "DELETE /api/shifts/completions by=%s snapshot_id=%s count=%d",
        g.user.get("email"), snap_id, deleted,
    )
    return jsonify({"data": {"deleted": deleted}})


def _row_project_key(row):
    """Match completion docs to rows (completion.project_id vs row.projectId|id)."""
    return str(row.get("projectId") or row.get("id") or "")


def _row_job_key(row):
    """Per-job identity for completion tracking (jobId preferred over id)."""
    return str(row.get("jobId") or row.get("id") or "")


def _completion_job_key(c):
    """Extract the job key from a completion doc (job_id preferred, falls back to project_id for legacy docs)."""
    return str(c.get("job_id") or c.get("project_id") or "")


@app.route("/api/shifts/overview", methods=["GET"])
def api_shifts_overview():
    """Admin: live check-in view of the current shift.

    Returns per-reviewer totals so admins can see who's keeping up without
    fetching every row into the browser.
    """
    denied = _require_admin_or_lead()
    if denied is not None:
        return denied
    # Fetch reviewer_shift docs once and reuse for both snapshot selection and
    # overview rendering — avoids a duplicate full storage scan.
    try:
        all_reviewer_shift_docs = roles.list_docs_by_kind("reviewer_shift")
        snap_id, snap_data = _latest_snapshot(reviewer_shift_docs=all_reviewer_shift_docs)
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    if not snap_id:
        return jsonify({"data": {"snapshot_id": None, "reviewers": []}})

    reviewer_docs = [
        d for d in all_reviewer_shift_docs
        if (d.get("data") or {}).get("shift_snapshot_id") == snap_id
    ]
    try:
        completions = _list_completions_for_snapshot(snap_id)
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)

    try:
        roster = {
            r["email"].lower(): {"name": r.get("name") or "", "color": r.get("color")}
            for r in roles.list_reviewers()
        }
    except Exception:  # noqa: BLE001 — name lookup is best-effort
        roster = {}

    done_by_reviewer = {}  # email -> {job_key, ...}
    for c in completions:
        email = (c.get("reviewer_email") or "").lower()
        jkey = _completion_job_key(c)
        if not email or not jkey:
            continue
        done_by_reviewer.setdefault(email, set()).add(jkey)

    rows_by_email = {}
    for doc in _by_part(reviewer_docs):  # oldest first; see _dedup_rows
        data = doc.get("data") or {}
        email = (data.get("reviewer_email") or "").lower()
        rows_by_email.setdefault(email, []).extend(data.get("rows") or [])

    reviewers_out = []
    for email, rows in rows_by_email.items():
        rows = _dedup_rows(rows)  # never count a duplicated row (refill-race guard)
        # Same rows My Tasks shows them: an excluded job they can't see (after
        # a rule or exception changed) would otherwise sit "pending" forever.
        allowed = _reviewer_exceptions(email)
        rows = [r for r in rows if not _is_excluded_job(r, allowed)]
        total = len(rows)
        if total == 0:
            continue
        done_set = done_by_reviewer.get(email, set())
        # Done = checked off. The checkmark is the single source of truth shared
        # with My Tasks and the Leaderboard.
        completed = sum(1 for r in rows if _row_job_key(r) in done_set)
        priorities = [r.get("priority") for r in rows if isinstance(r.get("priority"), int)]
        reviewers_out.append({
            "email": email,
            "name": (roster.get(email) or {}).get("name", ""),
            "color": (roster.get(email) or {}).get("color"),
            "total": total,
            "completed": completed,
            "pending": total - completed,
            "first_priority": min(priorities) if priorities else None,
            "last_priority": max(priorities) if priorities else None,
        })

    # Largest workloads first, stable tiebreak by name/email.
    reviewers_out.sort(key=lambda r: (-r["total"], r["name"] or r["email"]))

    return jsonify({
        "data": {
            "snapshot_id": snap_id,
            "published_at": snap_data.get("published_at"),
            "reviewers": reviewers_out,
        }
    })


@app.route("/api/shifts/jobs", methods=["GET"])
def api_shifts_jobs():
    """Admin: detailed view of all jobs assigned in the current shift."""
    denied = _require_admin_or_lead()
    if denied is not None:
        return denied
    try:
        snap_id, snap_data = _latest_snapshot()
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    if not snap_id:
        return jsonify({"data": {"snapshot_id": None, "jobs_by_reviewer": []}})

    try:
        reviewer_docs = [
            d for d in roles.list_docs_by_kind("reviewer_shift")
            if (d.get("data") or {}).get("shift_snapshot_id") == snap_id
        ]
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    try:
        completions = _list_completions_for_snapshot(snap_id)
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)

    try:
        roster = {
            r["email"].lower(): {"name": r.get("name") or "", "color": r.get("color")}
            for r in roles.list_reviewers()
        }
    except Exception:  # noqa: BLE001 — name lookup is best-effort
        roster = {}

    done_by_reviewer = {}
    for c in completions:
        email = (c.get("reviewer_email") or "").lower()
        jkey = _completion_job_key(c)
        if not email or not jkey:
            continue
        done_by_reviewer.setdefault(email, set()).add(jkey)

    # Live overlay (same as overview / My Tasks): a job is done when explicitly
    # completed OR its live unreviewed count is 0. Keeps this detailed view in
    # step with what reviewers actually see.
    try:
        feed = bloom.fetch_prioritized_jobs()
        live_by_job = {
            str(j.get("jobId")): int(j.get("unreviewedCount") or 0)
            for j in feed if j.get("jobId")
        }
        # Who FieldAgent says is in review on each job, so the admin view can
        # show the same eye My Tasks does — what each reviewer is on right now.
        reviewing_by_job = {
            str(j.get("jobId")): (j.get("extras") or {}).get("activeReviewerNames") or []
            for j in feed if j.get("jobId")
        }
    except Exception:  # noqa: BLE001 — overlay is best-effort
        live_by_job = None
        reviewing_by_job = {}
    # An empty feed (transient upstream blip) must NOT mark every job done —
    # treat "no data" as no overlay rather than "everything reviewed".
    if not live_by_job:
        live_by_job = None

    rows_by_email = {}
    for doc in _by_part(reviewer_docs):  # oldest first; see _dedup_rows
        data = doc.get("data") or {}
        email = (data.get("reviewer_email") or "").lower()
        rows_by_email.setdefault(email, []).extend(data.get("rows") or [])

    jobs_by_reviewer = []
    for email, rows in rows_by_email.items():
        rows = _dedup_rows(rows)  # never list a duplicated row (refill-race guard)
        allowed = _reviewer_exceptions(email)
        done_set = done_by_reviewer.get(email, set())
        jobs = []
        for r in rows:
            # Exactly the rows My Tasks shows: everything but excluded jobs.
            # This used to hide a job at 0 live (or missing from the feed,
            # read as 0) unless checked off, while My Tasks keeps it until the
            # checkmark — so the list disagreed with the overview's count.
            if _is_excluded_job(r, allowed):
                continue
            jid = str(r.get("jobId") or "")
            live = live_by_job.get(jid) if (live_by_job is not None and jid) else None
            # Done = checked off only (live count is shown for context).
            completed = _row_job_key(r) in done_set
            jobs.append({
                "id": r.get("id", ""),
                "projectId": r.get("projectId", ""),
                "jobId": r.get("jobId", ""),
                "priority": r.get("priority"),
                "unreviewedCount": live if live is not None else r.get("unreviewedCount", 0),
                "name": r.get("name", ""),
                "completed": completed,
                "oldestSubmission": r.get("oldestSubmission", ""),
                "groupIds": r.get("groupIds", []),
                "splitWith": _split_sharers(r),
                "inReview": (not completed) and any(
                    _fa_name_is(n, email) for n in reviewing_by_job.get(jid) or []),
            })
        info = roster.get(email) or {}
        jobs_by_reviewer.append({
            "email": email,
            "name": info.get("name", ""),
            "color": info.get("color"),
            "jobs": jobs,
        })

    jobs_by_reviewer.sort(key=lambda r: (r["name"] or r["email"]))

    return jsonify({
        "data": {
            "snapshot_id": snap_id,
            "published_at": snap_data.get("published_at"),
            "jobs_by_reviewer": jobs_by_reviewer,
        }
    })


# One removal at a time on this instance: each is a read-modify-write of the
# reviewer's whole shift doc, so two quick X clicks for the same reviewer
# could each read the doc before the other's PUT and put the other job back.
_REMOVE_JOB_LOCK = threading.Lock()


@app.route("/api/shifts/remove-job", methods=["POST"])
def api_remove_job():
    """Remove a specific job from a reviewer's assignment. Admin or lead only."""
    denied = _require_admin_or_lead()
    if denied is not None:
        return denied
    body = request.get_json(silent=True) or {}
    reviewer_email = (body.get("reviewer_email") or "").strip().lower()
    job_id = str(body.get("job_id") or "").strip()

    if not reviewer_email or not job_id:
        return jsonify({"error": "reviewer_email and job_id are required"}), 400

    try:
        with _REMOVE_JOB_LOCK:
            return _remove_job(reviewer_email, job_id)
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    except Exception as e:
        logging.error("Remove job failed: %s", e)
        return jsonify({"error": str(e)}), 500


def _remove_job(reviewer_email, job_id):
    """The removal itself, under _REMOVE_JOB_LOCK."""
    # Only remove from the current snapshot, not old ones
    snap_id, _ = _latest_snapshot()
    if not snap_id:
        return jsonify({"error": "no shift has been published yet"}), 409

    all_shift_docs = roles.list_docs_by_kind("reviewer_shift")
    removed = False

    for doc in all_shift_docs:
        doc_data = doc.get("data") or {}
        # Only process docs for the current snapshot
        if doc_data.get("shift_snapshot_id") != snap_id:
            continue
        if (doc_data.get("reviewer_email") or "").strip().lower() != reviewer_email:
            continue

        rows = doc_data.get("rows") or []
        new_rows = [r for r in rows if str(r.get("jobId") or r.get("id") or "") != job_id]

        if len(new_rows) < len(rows):
            # Job was removed. A copy, not doc_data itself: that's the
            # dict in the shared cache, and changing it before a PUT that
            # then failed left this instance showing the job removed.
            updated = {**doc_data, "rows": new_rows}
            doc_id = doc.get("id")
            try:
                internal_api.put(f"{_STORAGE_PATH}/{doc_id}", json={"data": updated})
                removed = True
            except requests.exceptions.HTTPError as e:
                roles.invalidate_doc_cache("reviewer_shift")
                return _http_error_response(e)
            # Just this doc, in place. This used to clear the WHOLE doc
            # cache (every kind), so the reload right after the X had to
            # rescan all of Storage under the 60 req/min limit — the
            # removal itself was quick, the page took ages to show it.
            roles.cache_upsert_doc("reviewer_shift", {"id": doc_id, "data": updated})

    if removed:
        logging.info(
            "POST /api/shifts/remove-job by=%s job=%s reviewer=%s",
            g.user.get("email"), job_id, reviewer_email,
        )
        return jsonify({"ok": True})
    return jsonify({"error": "job not found for this reviewer"}), 404


@app.route("/api/shifts/clear", methods=["POST"])
def api_shifts_clear():
    """Admin: mass-clear tasks and/or completion marks on the current shift.

    Body: `{mode: "active" | "completed" | "all", reviewer_email?: string}`
      • active    — wipe only rows the reviewer has NOT marked done
      • completed — wipe only rows the reviewer HAS marked done (and their completion docs)
      • all       — wipe everything (rows + completions) for the current snapshot

    When `reviewer_email` is provided, the clear is scoped to just that reviewer
    and the shift stays live for everyone else (the snapshot is never deleted).
    """
    denied = _require_admin_or_lead()
    if denied is not None:
        return denied
    body = request.get_json(silent=True) or {}
    mode = body.get("mode")
    if mode not in ("active", "completed", "all", "reset"):
        return jsonify({"error": "mode must be 'active', 'completed', 'all', or 'reset'"}), 400
    reviewer_email = (body.get("reviewer_email") or "").strip().lower() or None

    # "reset" nukes every snapshot + reviewer_shift + completion across all time.
    # Admin-only: it erases leaderboard and Progress Tracker history for
    # everyone, which is more than a lead's day-to-day clear-up.
    if mode == "reset" and not roles.is_admin(g.user.get("email")):
        return jsonify({"error": "only an admin can delete all shift history"}), 403
    if mode == "reset":
        cleared_rows = 0
        cleared_completions = 0
        cleared_snapshots = 0
        for doc in roles.list_docs_by_kind("reviewer_shift"):
            rows = (doc.get("data") or {}).get("rows") or []
            _try_delete(doc.get("id"))
            cleared_rows += len(rows)
        for doc in roles.list_docs_by_kind("completion"):
            _try_delete(doc.get("id"))
            cleared_completions += 1
        for doc in roles.list_docs_by_kind("shift_snapshot"):
            _try_delete(doc.get("id"))
            cleared_snapshots += 1
        for doc in roles.list_docs_by_kind("shift_closeout"):
            _try_delete(doc.get("id"))
        roles.invalidate_doc_cache(
            "shift_snapshot", "reviewer_shift", "completion", "shift_closeout"
        )
        logging.info(
            "POST /api/shifts/clear mode=reset by=%s snapshots=%d rows=%d completions=%d",
            g.user.get("email"), cleared_snapshots, cleared_rows, cleared_completions,
        )
        _notify_admin_shift_ended(g.user.get("email"), cleared_rows, "full history reset")
        return jsonify({"data": {"mode": "reset", "cleared_rows": cleared_rows, "cleared_completions": cleared_completions, "cleared_snapshots": cleared_snapshots}})

    try:
        # include_stale: an admin clearing up after the fact must still be able to
        # reach yesterday's shift, which the read paths deliberately hide.
        snap_id, _ = _latest_snapshot(include_stale=True)
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    if not snap_id:
        return jsonify({"data": {"mode": mode, "cleared_rows": 0, "cleared_completions": 0}})

    if mode == "all" and reviewer_email is None:
        # Ending the whole shift: all or nothing, and the admin hears who did it.
        try:
            cleared_rows, cleared_completions = _end_shift(snap_id)
        except (ShiftEndIncomplete, roles.StorageReadError) as e:
            roles.invalidate_doc_cache(
                "shift_snapshot", "reviewer_shift", "completion", "shift_closeout")
            logging.warning("clear all by=%s incomplete, shift kept: %s",
                            g.user.get("email"), e)
            _notify_admin_shift_ended(g.user.get("email"), 0, "End shift", error=str(e))
            return jsonify({"error": "The shift couldn't be fully cleared, so it was kept "
                                     "running. Try again in a moment."}), 503
        roles.invalidate_doc_cache(
            "shift_snapshot", "reviewer_shift", "completion", "shift_closeout")
        logging.info(
            "POST /api/shifts/clear by=%s mode=all reviewer=* snapshot_id=%s rows=%d completions=%d",
            g.user.get("email"), snap_id, cleared_rows, cleared_completions,
        )
        _notify_admin_shift_ended(g.user.get("email"), cleared_rows, "End shift")
        return jsonify({"data": {"mode": mode, "cleared_rows": cleared_rows,
                                 "cleared_completions": cleared_completions}})

    try:
        reviewer_docs = [
            d for d in roles.list_docs_by_kind("reviewer_shift")
            if (d.get("data") or {}).get("shift_snapshot_id") == snap_id
            and (
                reviewer_email is None
                or (d.get("data") or {}).get("reviewer_email", "").lower() == reviewer_email
            )
        ]
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)
    try:
        completions = _list_completions_for_snapshot(snap_id, reviewer_email=reviewer_email)
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e)

    done_set = {
        ((c.get("reviewer_email") or "").lower(), _completion_job_key(c))
        for c in completions
    }

    cleared_rows = 0
    cleared_completions = 0

    def _rewrite_or_delete(doc, kept_rows):
        path = f"{_STORAGE_PATH}/{doc['id']}"
        data = doc.get("data") or {}
        if kept_rows:
            new_data = {**data, "rows": kept_rows}
            internal_api.put(path, json={"data": new_data})
        else:
            internal_api.delete(path)

    if mode == "all":
        for d in reviewer_docs:
            rows = (d.get("data") or {}).get("rows") or []
            try:
                internal_api.delete(f"{_STORAGE_PATH}/{d['id']}")
                cleared_rows += len(rows)
            except requests.exceptions.HTTPError:
                pass
        for c in completions:
            try:
                internal_api.delete(f"{_STORAGE_PATH}/{c['id']}")
                cleared_completions += 1
            except requests.exceptions.HTTPError:
                pass
        # Drop close-out marks too, so a cleared reviewer is reopened for work
        # rather than staying closed out with no rows.
        for doc in roles.list_docs_by_kind("shift_closeout"):
            data = doc.get("data") or {}
            if data.get("shift_snapshot_id") != snap_id:
                continue
            if (reviewer_email is not None
                    and (data.get("reviewer_email") or "").strip().lower() != reviewer_email):
                continue
            _try_delete(doc.get("id"))
        # Per-reviewer only (a global "all" ends the shift above): the snapshot
        # stays so the shift stays live for everyone else.
    else:
        # Surgical modes rewrite each reviewer_shift doc to filter rows.
        keep_done = mode == "active"  # active: keep done rows, drop pending
        for d in reviewer_docs:
            data = d.get("data") or {}
            email = (data.get("reviewer_email") or "").lower()
            rows = data.get("rows") or []
            kept = []
            for r in rows:
                is_done = (email, _row_job_key(r)) in done_set
                if keep_done == is_done:
                    kept.append(r)
            cleared_rows += len(rows) - len(kept)
            if len(kept) == len(rows):
                continue
            try:
                _rewrite_or_delete(d, kept)
            except requests.exceptions.HTTPError as e:
                return _http_error_response(e)
        if mode == "completed":
            # Also delete the completion docs — the rows they pointed at are gone.
            for c in completions:
                try:
                    internal_api.delete(f"{_STORAGE_PATH}/{c['id']}")
                    cleared_completions += 1
                except requests.exceptions.HTTPError:
                    pass

    # A global surgical clear can empty every reviewer's rows (e.g. "clear
    # completed" on a fully-finished shift, or "clear pending" before anyone
    # started). That leaves a snapshot with zero assignments — a zombie that
    # _latest_snapshot rejects, so the app shows "no active shift" instead of a
    # clean slate. End the shift in that case. (Per-reviewer clears never touch
    # the snapshot; "all" already deletes it above.)
    if mode != "all" and reviewer_email is None:
        try:
            remaining = [
                # Strict: a failed read falls back to [] when cold, which
                # would read as "every row is gone" and end a live shift.
                d for d in _read_docs("reviewer_shift", force=True, strict=True)
                if (d.get("data") or {}).get("shift_snapshot_id") == snap_id
                and (d.get("data") or {}).get("rows")
            ]
            if not remaining:
                _try_delete(snap_id)
        except (requests.exceptions.HTTPError, roles.StorageReadError):
            pass  # best-effort cleanup; the zombie is harmless to a re-publish

    roles.invalidate_doc_cache(
        "shift_snapshot", "reviewer_shift", "completion", "shift_closeout"
    )
    logging.info(
        "POST /api/shifts/clear by=%s mode=%s reviewer=%s snapshot_id=%s rows=%d completions=%d",
        g.user.get("email"), mode, reviewer_email or "*", snap_id, cleared_rows, cleared_completions,
    )
    return jsonify({
        "data": {
            "mode": mode,
            "cleared_rows": cleared_rows,
            "cleared_completions": cleared_completions,
        }
    })


@app.route("/api/bloom/_probe", methods=["GET"])
def api_bloom_probe():
    """Admin debug: proxy arbitrary Internal API GETs to discover endpoint shapes."""
    denied = _require_admin()
    if denied is not None:
        return denied
    path = request.args.get("path") or "/api/jobs"
    # The path is appended to the Internal API's base URL, so anything but a
    # plain /api/ path could change the host: "@evil.example/x" sent the tool's
    # bearer token to evil.example.
    if (not path.startswith("/api/") or "@" in path or "\\" in path
            or "//" in path or ".." in path or ":" in path):
        return jsonify({"error": "path must be a plain /api/... path"}), 400
    params = {}
    for k, v in request.args.items():
        if k == "path":
            continue
        params[k] = v
    try:
        resp = internal_api.get(path, params=params or None)
    except requests.exceptions.HTTPError as e:
        return _http_error_response(e, source="bloom api")
    return jsonify({"data": resp})


# Start the Bloom cache warmer at import, not on first request. gunicorn loads
# main:app during container startup, so the ~11s upstream fetch is already in
# flight before the first user request arrives on a new revision. Without this
# the first reviewer to load a page after a deploy pays for it. Set
# BLOOM_WARMER=0 to opt out (the test suite does).
bloom._ensure_warmer_started()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    # threaded=True so a slow upstream call (e.g. the Bloom project-name
    # pagination) doesn't block a concurrent publish request — without it,
    # the browser's publish fetch queues behind the slow request and times
    # out as "Failed to fetch".
    app.run(host="0.0.0.0", port=port, threaded=True)
