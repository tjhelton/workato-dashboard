"""
app.py
======
Local Flask dashboard that polls every Workato workspace it finds credentials for
and serves a live health view.

Run:
    pip install -r requirements.txt
    python app.py
Then open http://127.0.0.1:5000

Credentials are read from a .env file (default: ./.env) using the cse-workato
convention: WORKATO_TOKEN_<PROFILE> and optional WORKATO_HOST_<PROFILE>.
"""

import os
import threading
import time
import json
import io
import re
import zipfile
import csv

from flask import Flask, jsonify, request, render_template, Response
from concurrent.futures import ThreadPoolExecutor, as_completed

from workato_client import (
    discover_profiles,
    load_env_file,
    validate_profile,
    WorkatoClient,
    WorkatoError,
    collect_workspace_health,
)

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
ENV_PATH = os.environ.get("WORKATO_ENV_FILE", os.path.join(os.path.dirname(__file__), ".env"))
HOST = os.environ.get("DASHBOARD_HOST", "127.0.0.1")
PORT = int(os.environ.get("DASHBOARD_PORT", "5000"))

DEFAULT_SETTINGS = {
    "poll_interval_seconds": 300,
    "rate_limit_rpm": 200,       # tested: 376 RPM burst with no 429s; 200 is a safe sustained target
    "health_rpm": 50,            # /recipes/:id/health is a separate limit; was hardcoded 18
    "scan_jobs": True,
    "only_failed_recipes": True,
    "max_job_recipes": 40,
    "failed_jobs_per_recipe": 5,
    "lookback_days": 30,               # 0 = all time; affects job detail scan date filter
    "include_deleted_recipes": False,  # experimental: attempt to include soft-deleted recipes
    "fetch_recipe_health": False,
    "max_health_recipes": 15,
    "max_workers": 8,
    "window_scan_cap": 150,    # max recipes to compute window-scoped job counts for
    "window_max_pages": 8,     # max job pages (per_page=100) scanned per recipe when windowing
    # Severity thresholds (failure rate %). Frontend reads these to tier recipes.
    "threshold_major": 50,
    "threshold_attention": 10,
    "threshold_minor": 1,
    # A bad connection is "major" only when a *regularly-used* active recipe
    # depends on it. "Regularly used" is a rate: the recipe must average at least
    # this many jobs/day over the lookback window (total jobs >= lookback_days x
    # this). Below that rate de-escalates to "attention".
    "conn_busy_jobs_per_day": 1,
}

# --------------------------------------------------------------------------- #
# Shared state
# --------------------------------------------------------------------------- #
app = Flask(__name__)

# --------------------------------------------------------------------------- #
# Cache policy: this is a LOCAL dashboard that is reinstalled in place. Browsers
# aggressively cache static JS/CSS/favicons, so after a reinstall users would
# keep seeing the OLD frontend ("nothing changed"). We (a) disable Flask's
# static max-age, (b) send no-store on every response, and (c) stamp static
# includes with a per-build version query string so the browser always refetches.
# --------------------------------------------------------------------------- #
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0
app.config["TEMPLATES_AUTO_RELOAD"] = True


def _asset_version():
    """Version token derived from the mtimes of the frontend assets, so the
    query string changes whenever style.css / dashboard.js are rewritten."""
    import os as _os
    base = _os.path.dirname(_os.path.abspath(__file__))
    newest = 0.0
    for rel in ("static/css/style.css", "static/js/dashboard.js"):
        try:
            newest = max(newest, _os.path.getmtime(_os.path.join(base, rel)))
        except OSError:
            pass
    return str(int(newest)) or "1"


@app.after_request
def _no_store(resp):
    """Force revalidation so frontend edits always show up after a reinstall."""
    try:
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    except Exception:
        pass
    return resp


STATE = {
    "workspaces": {},
    "order": [],
    "last_poll_started": None,
    "last_poll_finished": None,
    "polling_now": False,
    "poll_count": 0,
    "settings": dict(DEFAULT_SETTINGS),
    "env_path": ENV_PATH,
    "errors": [],
}
STATE_LOCK = threading.Lock()
WAKE = threading.Event()
STOP = threading.Event()


def _profiles():
    """Re-read the .env each cycle so newly added tokens are picked up without restart."""
    env = dict(os.environ)
    env.update(load_env_file(STATE["env_path"]))
    individual = discover_profiles(env)

    linked_path = env.get("WORKATO_LINKED_ENV_FILE", "").strip()
    linked_region = env.get("WORKATO_LINKED_ENV_REGION", "").strip()
    if linked_path:
        linked_env = load_env_file(linked_path)
        linked = discover_profiles(linked_env, default_host=linked_region or None)
        # Individual inline definitions take precedence over the linked file.
        return dict(sorted({**linked, **individual}.items()))

    return individual


def _find_profile(slug):
    """Resolve a workspace slug to its profile for download endpoints.

    Uses the same _profiles() resolution as the poller so workspaces defined in
    a LINKED .env file (WORKATO_LINKED_ENV_FILE) are found too. Falls back to a
    case-insensitive match because the UI may pass an upper/lower-case variant
    of the slug (e.g. 'HOLLOMAN' vs 'holloman')."""
    profiles = _profiles()
    if slug in profiles:
        return profiles[slug]
    low = str(slug).lower()
    for key, prof in profiles.items():
        if str(key).lower() == low:
            return prof
    return None


def poll_all():
    profiles = _profiles()
    with STATE_LOCK:
        STATE["polling_now"] = True
        STATE["last_poll_started"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        STATE["order"] = list(profiles.keys())
        settings = dict(STATE["settings"])

    opts = {
        "scan_jobs": settings["scan_jobs"],
        "only_failed_recipes": settings["only_failed_recipes"],
        "max_job_recipes": settings["max_job_recipes"],
        "failed_jobs_per_recipe": settings["failed_jobs_per_recipe"],
        "lookback_days": settings["lookback_days"],
        "include_deleted_recipes": settings["include_deleted_recipes"],
        "fetch_recipe_health": settings["fetch_recipe_health"],
        "max_health_recipes": settings["max_health_recipes"],
        "window_scan_cap": settings.get("window_scan_cap", 150),
        "window_max_pages": settings.get("window_max_pages", 8),
        "conn_busy_jobs_per_day": settings.get("conn_busy_jobs_per_day", 1),
    }

    def work(profile):
        client = WorkatoClient(profile, rpm=settings["rate_limit_rpm"], health_rpm=settings["health_rpm"])
        return collect_workspace_health(client, opts)

    results = {}
    if profiles:
        with ThreadPoolExecutor(max_workers=max(1, int(settings["max_workers"]))) as pool:
            futures = {pool.submit(work, p): slug for slug, p in profiles.items()}
            for fut in as_completed(futures):
                slug = futures[fut]
                try:
                    results[slug] = fut.result()
                except Exception as exc:
                    results[slug] = {
                        "slug": slug,
                        "display_name": profiles[slug].get("display_name", slug),
                        "host": profiles[slug].get("host"),
                        "status": "error",
                        "issues": [f"collector crashed: {exc}"],
                        "errors": [str(exc)],
                        "collected_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    }

    with STATE_LOCK:
        STATE["workspaces"] = results
        STATE["polling_now"] = False
        STATE["last_poll_finished"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        STATE["poll_count"] += 1
        if not profiles:
            STATE["errors"] = [f"No WORKATO_TOKEN_<PROFILE> entries found in {STATE['env_path']}"]
        else:
            STATE["errors"] = []


def poller_loop():
    poll_all()
    while not STOP.is_set():
        with STATE_LOCK:
            interval = int(STATE["settings"]["poll_interval_seconds"])
        triggered = WAKE.wait(timeout=max(5, interval))
        WAKE.clear()
        if STOP.is_set():
            break
        poll_all()


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
@app.route("/")
def index():
    return render_template("index.html", asset_version=_asset_version())


@app.route("/api/health")
def api_health():
    with STATE_LOCK:
        workspaces = [STATE["workspaces"].get(slug) for slug in STATE["order"] if slug in STATE["workspaces"]]
        for slug, ws in STATE["workspaces"].items():
            if slug not in STATE["order"]:
                workspaces.append(ws)
        summary = _summarize(workspaces)
        env_path = STATE["env_path"]

    _env = dict(os.environ)
    _env.update(load_env_file(env_path))
    _linked_path = _env.get("WORKATO_LINKED_ENV_FILE", "").strip() or None
    _linked_region = _env.get("WORKATO_LINKED_ENV_REGION", "").strip() or None

    with STATE_LOCK:
        payload = {
            "workspaces": workspaces,
            "summary": summary,
            "meta": {
                "last_poll_started": STATE["last_poll_started"],
                "last_poll_finished": STATE["last_poll_finished"],
                "polling_now": STATE["polling_now"],
                "poll_count": STATE["poll_count"],
                "poll_interval_seconds": STATE["settings"]["poll_interval_seconds"],
                "lookback_days": STATE["settings"]["lookback_days"],
                "env_path": env_path,
                "linked_env_path": _linked_path,
                "linked_env_region": _linked_region,
                "errors": STATE["errors"],
            },
        }
    return jsonify(payload)


@app.route("/api/settings", methods=["GET", "POST"])
def api_settings():
    if request.method == "GET":
        with STATE_LOCK:
            return jsonify(STATE["settings"])
    body = request.get_json(force=True, silent=True) or {}
    repoll = False
    with STATE_LOCK:
        for key, val in body.items():
            if key not in DEFAULT_SETTINGS:
                continue
            if isinstance(DEFAULT_SETTINGS[key], bool):
                STATE["settings"][key] = bool(val)
            elif isinstance(DEFAULT_SETTINGS[key], int):
                try:
                    new_val = max(0, int(val))
                except (TypeError, ValueError):
                    continue
                if STATE["settings"].get(key) != new_val:
                    repoll = True
                STATE["settings"][key] = new_val
        settings = dict(STATE["settings"])
    # Only wake the poller when a value actually changed.
    if repoll or body:
        WAKE.set()
    return jsonify({"ok": True, "settings": settings})


@app.route("/api/refresh", methods=["POST"])
def api_refresh():
    WAKE.set()
    return jsonify({"ok": True})


@app.route("/api/export")
def api_export():
    """Download the full current dashboard snapshot as JSON."""
    with STATE_LOCK:
        workspaces = [STATE["workspaces"].get(slug) for slug in STATE["order"] if slug in STATE["workspaces"]]
        payload = {
            "exported_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "summary": _summarize(workspaces),
            "settings": dict(STATE["settings"]),
            "workspaces": workspaces,
        }
    filename = "workato-health-snapshot_" + time.strftime("%Y%m%d-%H%M%S") + ".json"
    return Response(
        json.dumps(payload, indent=2),
        mimetype="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.route("/api/validate")
def api_validate():
    """
    Validate credentials without a full poll — returns one entry per profile
    with a quick /users/me test.
    """
    profiles = _profiles()
    if not profiles:
        return jsonify({
            "ok": False,
            "env_path": STATE["env_path"],
            "env_exists": os.path.exists(STATE["env_path"]),
            "profiles": [],
            "hint": (
                "No WORKATO_TOKEN_<PROFILE> entries found. "
                "Copy .env.example to .env and add your tokens."
            ),
        })

    with STATE_LOCK:
        settings = dict(STATE["settings"])

    results = []
    for slug, profile in profiles.items():
        entry = {"slug": slug, "host": profile["host"], "display_name": profile["display_name"]}
        # Static validation first (no network)
        issues = validate_profile(profile)
        if issues:
            entry["status"] = "invalid"
            entry["error"] = "; ".join(issues)
            results.append(entry)
            continue
        # Live check
        try:
            client = WorkatoClient(profile, rpm=settings["rate_limit_rpm"], timeout=10, max_retries=0)
            ws = client.workspace()
            entry["status"] = "ok"
            entry["workspace_name"] = ws.get("name")
            entry["plan_id"] = ws.get("plan_id")
        except WorkatoError as exc:
            entry["status"] = "error"
            entry["error"] = str(exc)
            if exc.status == 401:
                entry["hint"] = (
                    "401 Unauthorized: check the token is correct AND that "
                    f"WORKATO_HOST_{slug} matches the workspace's data center."
                )
            elif exc.status == 403:
                entry["hint"] = (
                    "403 Forbidden: the API client is missing required scopes. "
                    "Grant read access to: users/me, recipes, connections, jobs."
                )
        except Exception as exc:
            entry["status"] = "error"
            entry["error"] = str(exc)
        results.append(entry)

    ok = all(r["status"] == "ok" for r in results)
    return jsonify({"ok": ok, "env_path": STATE["env_path"], "profiles": results})


@app.route("/api/workspace/<slug>/recipe/<int:recipe_id>/job-reports")
@app.route("/api/workspace/<slug>/recipe/<int:recipe_id>/failed-jobs")  # legacy alias
def api_recipe_job_reports(slug, recipe_id):
    """
    Download the FULL job reports for a recipe's recent failed jobs.

    For each failed job we fetch the complete job detail via
    GET /recipes/:id/jobs/:job_id, which includes per-step input/output data,
    the execution trace, error context, and all other available JSON — not just
    the trimmed summary record. Each entry pairs the job-list `summary` with the
    `full_report`. Use ?limit=<n> to cap how many jobs are expanded (default 50).
    """
    with STATE_LOCK:
        settings = dict(STATE["settings"])

    try:
        limit = int(request.args.get("limit", 50))
    except (TypeError, ValueError):
        limit = 50
    limit = max(1, min(limit, 200))

    profile = _find_profile(slug)
    if not profile:
        return jsonify({"error": f"Workspace '{slug}' not found in credentials"}), 404

    errors = []
    reports = []
    try:
        client = WorkatoClient(profile, rpm=settings["rate_limit_rpm"])
        jobs_resp = client.failed_jobs(recipe_id)
        items = jobs_resp.get("items", []) if isinstance(jobs_resp, dict) else (jobs_resp or [])
        for j in items[:limit]:
            job_id = j.get("id")
            entry = {"job_id": job_id, "summary": j}
            try:
                # Full report: per-step inputs/outputs, trace, error context, etc.
                entry["full_report"] = client.job_detail(recipe_id, job_id)
            except WorkatoError as exc:
                entry["full_report"] = None
                entry["report_error"] = str(exc)
                errors.append(f"job {job_id}: {exc}")
            reports.append(entry)
    except WorkatoError as exc:
        return jsonify({"error": str(exc), "status": exc.status}), (exc.status or 500)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    data = {
        "source": "full-job-reports",
        "workspace": slug,
        "recipe_id": recipe_id,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "job_count": len(reports),
        "limit": limit,
        "note": (
            "Each entry includes the complete job detail (per-step inputs/outputs, "
            "trace, and error context) from GET /recipes/:id/jobs/:job_id, alongside "
            "the job-list summary record."
        ),
        "jobs": reports,
        "errors": errors,
    }
    filename = f"job-reports_{slug}_{recipe_id}.json"
    return Response(
        json.dumps(data, indent=2),
        mimetype="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.route("/api/workspace/<slug>/recipe/<int:recipe_id>/manifest")
def api_recipe_manifest(slug, recipe_id):
    """Download the full recipe definition (manifest/code) as JSON."""
    with STATE_LOCK:
        settings = dict(STATE["settings"])

    profile = _find_profile(slug)

    if not profile:
        return jsonify({"error": f"Workspace '{slug}' not found in credentials"}), 404

    try:
        client = WorkatoClient(profile, rpm=settings["rate_limit_rpm"])
        recipe = client.get_recipe(recipe_id)
        filename = f"recipe-manifest_{slug}_{recipe_id}.json"
        return Response(
            json.dumps(recipe, indent=2),
            mimetype="application/json",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except WorkatoError as exc:
        return jsonify({"error": str(exc), "status": exc.status}), (exc.status or 500)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


# === injected: recipe download helpers (bundle + complete triage package) ===
def _safe_filename(name, fallback):
    base = (name or "").strip()
    base = re.sub(r"[^A-Za-z0-9 ._-]+", "", base).strip().replace(" ", "_")
    base = re.sub(r"_+", "_", base).strip("._")
    return base[:80] or fallback


def _as_dict(v):
    """Defensive: the Workato API occasionally returns a list / scalar / None where
    a dict is expected. Always hand callers a dict so `.get(...)` never explodes."""
    return v if isinstance(v, dict) else {}


def _count(v):
    """Robust count: len() for collections, the value itself for numeric counts
    (the health collector stores `connections.healthy` as an int, not a list),
    else 0. Prevents `object of type 'int' has no len()`."""
    if isinstance(v, (list, tuple, set, dict)):
        return len(v)
    if isinstance(v, (int, float)):
        return int(v)
    return 0


def _recipe_meta_from_state(slug, recipe_id):
    """Pull cached recipe + workspace context from the last poll, if present."""
    with STATE_LOCK:
        ws = (STATE.get("workspaces") or {}).get(slug)
        ws = dict(ws) if ws else None
    if not ws:
        return {}
    recs = ws.get("recipes") or {}
    pools = (recs.get("with_failures") or []) + (recs.get("top_offenders") or []) \
        + (recs.get("platform_stopped") or [])
    rec = next((r for r in pools if r.get("id") == recipe_id), None)
    wsinfo = ws.get("workspace") or {}
    return {
        "recipe": rec,
        "workspace_name": ws.get("display_name") or wsinfo.get("name") or slug,
        "host": ws.get("host"),
        "data_center": None,
        "failed_jobs": ws.get("failed_jobs") or [],
        "recipe_health": ws.get("recipe_health") or [],
        "connections": ws.get("connections") or {},
    }


def _collect_job_reports(client, recipe_id, limit=50):
    """Shared job-report collection (used by job-reports, bundle and triage)."""
    errors, reports = [], []
    jobs_resp = client.failed_jobs(recipe_id)
    items = jobs_resp.get("items", []) if isinstance(jobs_resp, dict) else (jobs_resp or [])
    for j in items[:limit]:
        job_id = j.get("id")
        entry = {"job_id": job_id, "summary": j}
        try:
            entry["full_report"] = client.job_detail(recipe_id, job_id)
        except WorkatoError as exc:
            entry["full_report"] = None
            entry["report_error"] = str(exc)
            errors.append(f"job {job_id}: {exc}")
        reports.append(entry)
    return reports, errors


def _failure_analysis_md(slug, recipe_id, recipe_name, reports, ctx):
    """Build a human-readable failure-analysis markdown from collected jobs."""
    rec = (ctx or {}).get("recipe") or {}
    by_type = {}
    samples = []
    for entry in reports:
        summ = _as_dict(entry.get("summary"))
        full = _as_dict(entry.get("full_report"))
        etype = summ.get("error_type") or summ.get("adapter") or full.get("error_type") or "unknown"
        by_type[etype] = by_type.get(etype, 0) + 1
        msg = (summ.get("message") or full.get("error") or "").strip()
        if msg and len(samples) < 8:
            samples.append((etype, summ.get("started_at"), msg[:300]))
    ranked = sorted(by_type.items(), key=lambda kv: kv[1], reverse=True)

    out = [f"# Failure analysis — {recipe_name}", ""]
    out.append(f"- **Workspace:** {(ctx or {}).get('workspace_name') or slug}")
    out.append(f"- **Recipe id:** {recipe_id}")
    if rec:
        out.append(f"- **State:** {'active' if rec.get('active') else 'inactive'}")
        out.append(f"- **Failure rate:** {rec.get('failure_rate')}%")
        out.append(f"- **Failed / Succeeded jobs:** {rec.get('job_failed_count')} / {rec.get('job_succeeded_count')}")
        out.append(f"- **Last run:** {rec.get('last_run_at')}")
    out.append(f"- **Failed jobs analysed:** {len(reports)}")
    out.append("")
    out.append("## Error type breakdown")
    out.append("")
    if ranked:
        out.append("| Error type | Count |")
        out.append("| --- | --- |")
        for et, n in ranked:
            out.append(f"| `{et}` | {n} |")
    else:
        out.append("_No failed jobs in the collected window._")
    out.append("")
    if samples:
        out.append("## Sample error messages")
        out.append("")
        for et, ts, msg in samples:
            out.append(f"- **`{et}`** ({ts or '—'}): {msg}")
        out.append("")
    return "\n".join(out)


@app.route("/api/workspace/<slug>/recipe/<int:recipe_id>/bundle")
def api_recipe_bundle(slug, recipe_id):
    """Download job reports + recipe manifest together as a single .zip."""
    with STATE_LOCK:
        settings = dict(STATE["settings"])
    try:
        limit = max(1, min(int(request.args.get("limit", 50)), 200))
    except (TypeError, ValueError):
        limit = 50

    profile = _find_profile(slug)
    if not profile:
        return jsonify({"error": f"Workspace '{slug}' not found in credentials"}), 404

    ctx = _recipe_meta_from_state(slug, recipe_id)
    recipe_name = request.args.get("name") or ((ctx.get("recipe") or {}).get("name")) or f"recipe_{recipe_id}"
    safe = _safe_filename(recipe_name, f"recipe_{recipe_id}")

    try:
        client = WorkatoClient(profile, rpm=settings["rate_limit_rpm"])
        reports, errors = _collect_job_reports(client, recipe_id, limit)
        try:
            manifest = client.get_recipe(recipe_id)
        except WorkatoError as exc:
            manifest = {"error": str(exc)}
    except WorkatoError as exc:
        return jsonify({"error": str(exc), "status": exc.status}), (exc.status or 500)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    job_data = {
        "source": "full-job-reports", "workspace": slug, "recipe_id": recipe_id,
        "recipe_name": recipe_name, "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "job_count": len(reports), "jobs": reports, "errors": errors,
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"{safe}__job-reports.json", json.dumps(job_data, indent=2))
        z.writestr(f"{safe}__manifest.json", json.dumps(manifest, indent=2))
    buf.seek(0)
    filename = f"{safe}__bundle.zip"
    return Response(buf.getvalue(), mimetype="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.route("/api/workspace/<slug>/recipe/<int:recipe_id>/triage")
def api_recipe_triage(slug, recipe_id):
    """
    Complete triage package: a single .zip with EVERYTHING needed to troubleshoot
    a recipe — technical artifacts (manifest, full job reports, failure analysis,
    workspace + connection context) PLUS human context (emails, Slack, Gong, ...)
    rendered to markdown via the scriptable `triage_context` module.
    """
    with STATE_LOCK:
        settings = dict(STATE["settings"])
    try:
        limit = max(1, min(int(request.args.get("limit", 50)), 200))
    except (TypeError, ValueError):
        limit = 50

    profile = _find_profile(slug)
    if not profile:
        return jsonify({"error": f"Workspace '{slug}' not found in credentials"}), 404

    ctx = _recipe_meta_from_state(slug, recipe_id)
    rec = ctx.get("recipe") or {}
    recipe_name = request.args.get("name") or rec.get("name") or f"recipe_{recipe_id}"
    safe = _safe_filename(recipe_name, f"recipe_{recipe_id}")

    try:
        client = WorkatoClient(profile, rpm=settings["rate_limit_rpm"])
        reports, errors = _collect_job_reports(client, recipe_id, limit)
        try:
            manifest = client.get_recipe(recipe_id)
        except WorkatoError as exc:
            manifest = {"error": str(exc)}
    except WorkatoError as exc:
        return jsonify({"error": str(exc), "status": exc.status}), (exc.status or 500)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    # Top error types for the human-context search kit.
    by_type = {}
    for entry in reports:
        summ = _as_dict(entry.get("summary"))
        et = summ.get("error_type") or summ.get("adapter") or "unknown"
        by_type[et] = by_type.get(et, 0) + 1
    top_error_types = [k for k, _ in sorted(by_type.items(), key=lambda kv: kv[1], reverse=True)]

    meta = {
        "recipe_id": recipe_id, "recipe_name": recipe_name,
        "workspace_slug": slug, "workspace_name": ctx.get("workspace_name") or slug,
        "host": ctx.get("host"), "data_center": ctx.get("data_center"),
        "failure_rate": rec.get("failure_rate"),
        "failed_jobs": rec.get("job_failed_count"), "succeeded_jobs": rec.get("job_succeeded_count"),
        "top_error_types": top_error_types, "lookback_days": settings.get("lookback_days"),
    }

    # Human context via the scriptable module (degrades gracefully).
    try:
        import triage_context
        human_md = triage_context.build_human_context(meta)
    except Exception as exc:
        human_md = f"# Human context\n\n> triage_context module error: `{exc}`\n"

    failure_md = _failure_analysis_md(slug, recipe_id, recipe_name, reports, ctx)

    conns = ctx.get("connections") or {}
    ws_md = [f"# Workspace context — {ctx.get('workspace_name') or slug}", ""]
    ws_md.append(f"- **Slug:** {slug}")
    ws_md.append(f"- **Host / DC:** {ctx.get('host') or '—'} ({ctx.get('data_center') or '—'})")
    ws_md.append(f"- **Connections OK:** {_count(conns.get('healthy'))} / {conns.get('total') or '—'}")
    bad = conns.get("unhealthy") or []
    if bad:
        ws_md.append("")
        ws_md.append("## Unhealthy connections")
        for c in bad:
            ws_md.append(f"- **{c.get('name')}** ({c.get('application') or '—'}): {c.get('status') or 'unknown'}")
    ws_md.append("")

    readme = [
        f"# Triage package — {recipe_name}", "",
        f"_Workspace **{ctx.get('workspace_name') or slug}** · recipe `{recipe_id}` · "
        f"generated {time.strftime('%Y-%m-%dT%H:%M:%S%z')}_", "",
        "This package contains everything needed to troubleshoot this recipe:", "",
        "| File | What it is |",
        "| --- | --- |",
        "| `01_failure-analysis.md` | Error-type breakdown + sample messages |",
        "| `02_human-context.md` | Relevant emails / Slack / Gong / tickets (or search kit) |",
        "| `03_workspace-context.md` | Workspace + connection health |",
        f"| `{safe}__manifest.json` | Full recipe definition (code) |",
        f"| `{safe}__job-reports.json` | Full failed-job reports (per-step trace) |",
        "| `metadata.json` | Machine-readable summary of this package |",
        "",
    ]
    if errors:
        readme.append(f"> Note: {len(errors)} job report(s) could not be fully fetched.")
        readme.append("")

    job_data = {
        "source": "full-job-reports", "workspace": slug, "recipe_id": recipe_id,
        "recipe_name": recipe_name, "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "job_count": len(reports), "jobs": reports, "errors": errors,
    }

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("00_README.md", "\n".join(readme))
        z.writestr("01_failure-analysis.md", failure_md)
        z.writestr("02_human-context.md", human_md)
        z.writestr("03_workspace-context.md", "\n".join(ws_md))
        z.writestr(f"{safe}__manifest.json", json.dumps(manifest, indent=2))
        z.writestr(f"{safe}__job-reports.json", json.dumps(job_data, indent=2))
        z.writestr("metadata.json", json.dumps(meta, indent=2))
    buf.seek(0)
    filename = f"{safe}__triage-package_{time.strftime('%Y%m%d-%H%M%S')}.zip"
    return Response(buf.getvalue(), mimetype="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


def _recipe_tier(fail_rate, settings):
    """Server-side mirror of the frontend recipeTier(): classify a recipe's
    failure rate into major / attention / minor / healthy using the live
    severity thresholds. Used to exclude healthy recipes from master triage."""
    if fail_rate is None:
        return "healthy"
    try:
        fr = float(fail_rate)
    except (TypeError, ValueError):
        return "healthy"
    if fr >= float(settings.get("threshold_major", 50)):
        return "major"
    if fr >= float(settings.get("threshold_attention", 10)):
        return "attention"
    if fr >= float(settings.get("threshold_minor", 1)):
        return "minor"
    return "healthy"


@app.route("/api/workspace/<slug>/master-triage")
def api_master_triage(slug):
    """
    MASTER triage package for an entire customer: one .zip bundling a full triage
    dossier for EVERY non-healthy recipe (healthy recipes excluded) plus
    customer-level rollups that only make sense across recipes.
    """
    try:
        with STATE_LOCK:
            settings = dict(STATE["settings"])
            wsmap = dict(STATE.get("workspaces") or {})

        ws = wsmap.get(slug)
        if ws is None:
            for k, v in wsmap.items():
                if str(k).lower() == str(slug).lower():
                    ws, slug = v, k
                    break
        profile = _find_profile(slug)
        if not profile:
            return jsonify({"error": f"Workspace '{slug}' not found in credentials"}), 404
        if not ws:
            return jsonify({"error": f"No cached data for '{slug}' yet - let it poll once first."}), 404

        try:
            per_recipe_limit = max(1, min(int(request.args.get("limit", 25)), 200))
        except (TypeError, ValueError):
            per_recipe_limit = 25
        try:
            max_recipes = max(1, min(int(request.args.get("max_recipes", 60)), 300))
        except (TypeError, ValueError):
            max_recipes = 60

        recs = ws.get("recipes") or {}
        wf = recs.get("with_failures") or []
        platform = recs.get("platform_stopped") or []

        order_rank = {"major": 0, "attention": 1, "minor": 2, "healthy": 3}
        selected, seen = [], {}
        for r in wf:
            tier = _recipe_tier(r.get("failure_rate"), settings)
            if tier == "healthy":
                continue
            rid = r.get("id")
            item = {
                "id": rid, "name": r.get("name"), "active": bool(r.get("active")),
                "failure_rate": r.get("failure_rate"),
                "job_failed_count": r.get("job_failed_count"),
                "job_succeeded_count": r.get("job_succeeded_count"),
                "lifetime_task_count": r.get("lifetime_task_count"),
                "last_run_at": r.get("last_run_at"),
                "tier": tier, "platform_stopped": False, "stop_reason": None,
            }
            selected.append(item)
            seen[rid] = item
        for p in platform:
            rid = p.get("id")
            if rid in seen:
                seen[rid]["platform_stopped"] = True
                seen[rid]["stop_reason"] = p.get("reason") or p.get("stop_cause")
                continue
            item = {
                "id": rid, "name": p.get("name"), "active": False, "failure_rate": None,
                "job_failed_count": 0, "job_succeeded_count": 0, "lifetime_task_count": None,
                "last_run_at": None, "tier": "attention", "platform_stopped": True,
                "stop_reason": p.get("reason") or p.get("stop_cause"),
            }
            selected.append(item)
            seen[rid] = item

        if not selected:
            return jsonify({"error": "No non-healthy recipes with errors in this customer - nothing to triage."}), 404

        selected.sort(key=lambda s: (order_rank.get(s["tier"], 9), -(s.get("failure_rate") or 0)))
        truncated = len(selected) > max_recipes
        if truncated:
            selected = selected[:max_recipes]

        wsinfo = ws.get("workspace") or {}
        customer = request.args.get("name") or ws.get("display_name") or wsinfo.get("name") or slug
        safe_customer = _safe_filename(customer, slug)
        host = ws.get("host")
        conns = ws.get("connections") or {}
        generated = time.strftime("%Y-%m-%dT%H:%M:%S%z")

        import triage_context
        try:
            client = WorkatoClient(profile, rpm=settings["rate_limit_rpm"], health_rpm=settings["health_rpm"])
        except Exception as exc:
            return jsonify({"error": f"Could not init client: {exc}"}), 500

        agg_types = {}
        recipe_records = []
        per_recipe_files = []
        collection_errors = []

        for idx, s in enumerate(selected, start=1):
            rid = s["id"]
            rname = s["name"] or f"recipe_{rid}"
            safe = _safe_filename(rname, f"recipe_{rid}")
            folder = f"recipes/{idx:02d}_{s['tier']}_{safe}"
            reports, errs = [], []
            manifest = None
            try:
                reports, errs = _collect_job_reports(client, rid, per_recipe_limit)
            except WorkatoError as exc:
                errs.append(str(exc)); collection_errors.append(f"{rname}: {exc}")
            except Exception as exc:
                errs.append(str(exc)); collection_errors.append(f"{rname}: {exc}")
            try:
                manifest = client.get_recipe(rid)
            except Exception as exc:
                manifest = {"error": str(exc)}

            by_type = {}
            for entry in reports:
                summ = _as_dict(entry.get("summary"))
                full = _as_dict(entry.get("full_report"))
                et = summ.get("error_type") or summ.get("adapter") or full.get("error_type") or "unknown"
                by_type[et] = by_type.get(et, 0) + 1
                slot = agg_types.setdefault(et, {"count": 0, "recipes": set()})
                slot["count"] += 1
                slot["recipes"].add(rname)
            top_types = [k for k, _ in sorted(by_type.items(), key=lambda kv: kv[1], reverse=True)]

            ctx = {
                "recipe": {
                    "id": rid, "name": rname, "active": s["active"],
                    "failure_rate": s["failure_rate"],
                    "job_failed_count": s["job_failed_count"],
                    "job_succeeded_count": s["job_succeeded_count"],
                    "last_run_at": s["last_run_at"],
                },
                "workspace_name": customer,
            }
            fa_md = _failure_analysis_md(slug, rid, rname, reports, ctx)
            if s["platform_stopped"]:
                fa_md += f"\n\n> **Platform-stopped** by Workato - reason: `{s.get('stop_reason') or 'unknown'}`.\n"

            job_data = {
                "source": "full-job-reports", "workspace": slug, "recipe_id": rid,
                "recipe_name": rname, "tier": s["tier"], "generated_at": generated,
                "job_count": len(reports), "jobs": reports, "errors": errs,
            }
            per_recipe_files.append((folder, fa_md, manifest, job_data))

            recipe_records.append({
                "order": idx, "folder": folder, "recipe_id": rid, "recipe_name": rname,
                "tier": s["tier"], "active": s["active"], "failure_rate": s["failure_rate"],
                "job_failed_count": s["job_failed_count"], "job_succeeded_count": s["job_succeeded_count"],
                "lifetime_task_count": s["lifetime_task_count"], "last_run_at": s["last_run_at"],
                "platform_stopped": s["platform_stopped"], "stop_reason": s.get("stop_reason"),
                "top_error_types": top_types, "job_reports_collected": len(reports),
                "collection_errors": errs,
            })

        agg_ranked = sorted(
            ({"error_type": et, "occurrences": d["count"], "recipe_count": len(d["recipes"]),
              "recipes": sorted(d["recipes"])} for et, d in agg_types.items()),
            key=lambda x: (x["recipe_count"], x["occurrences"]), reverse=True,
        )
        systemic = [a for a in agg_ranked if a["recipe_count"] >= 2]

        tier_counts = {"major": 0, "attention": 0, "minor": 0}
        for s in selected:
            tier_counts[s["tier"]] = tier_counts.get(s["tier"], 0) + 1
        total_failed = sum((r["job_failed_count"] or 0) for r in recipe_records)
        total_succeeded = sum((r["job_succeeded_count"] or 0) for r in recipe_records)
        denom = total_failed + total_succeeded
        agg_rate = round(100.0 * total_failed / denom, 2) if denom else None
        bad_conns = conns.get("unhealthy") or []

        ex = [f"# Executive summary - {customer}", ""]
        ex.append(f"_Host **{host or '-'}** - generated {generated} - lookback {settings.get('lookback_days')}d - "
                  f"thresholds major>={settings.get('threshold_major')}% / attention>={settings.get('threshold_attention')}% / minor>={settings.get('threshold_minor')}%_")
        ex += ["", "## Headline", "", "| Metric | Value |", "| --- | --- |"]
        ex.append(f"| Recipes triaged (non-healthy) | **{len(selected)}** |")
        ex.append(f"| Major / Attention / Minor | {tier_counts['major']} / {tier_counts['attention']} / {tier_counts['minor']} |")
        ex.append(f"| Failed jobs analysed | {total_failed} |")
        ex.append(f"| Succeeded jobs (same recipes) | {total_succeeded} |")
        ex.append(f"| Aggregate failure rate | {agg_rate if agg_rate is not None else '-'}% |")
        ex.append(f"| Platform-stopped recipes | {sum(1 for s in selected if s['platform_stopped'])} |")
        ex.append(f"| Unhealthy connections | {len(bad_conns)} of {conns.get('total') or '-'} |")
        if truncated:
            ex.append(f"| Truncated to | first {max_recipes} recipes |")
        ex += ["", "## Worst offenders", "",
               "| # | Recipe | Tier | State | Fail rate | Failed | Succeeded | Last run |",
               "| --- | --- | --- | --- | --- | --- | --- | --- |"]
        for r in recipe_records[:10]:
            ex.append(f"| {r['order']} | {r['recipe_name']} | {r['tier']} | "
                      f"{'active' if r['active'] else 'inactive'} | {r['failure_rate']}% | "
                      f"{r['job_failed_count']} | {r['job_succeeded_count']} | {r['last_run_at'] or '-'} |")
        ex += ["", "## Error types across the customer", ""]
        if agg_ranked:
            ex.append("Ranked by how many recipes each error touches - error types spanning multiple "
                      "recipes are likely **systemic** (a shared connection, credential, or upstream change).")
            ex += ["", "| Error type | Recipes affected | Total occurrences |", "| --- | --- | --- |"]
            for a in agg_ranked[:20]:
                ex.append(f"| `{a['error_type']}` | {a['recipe_count']} | {a['occurrences']} |")
        else:
            ex.append("_No failed-job error details were collected in the window._")
        ex.append("")
        if systemic:
            ex += ["### Likely systemic (>=2 recipes)", ""]
            for a in systemic[:10]:
                ex.append(f"- **`{a['error_type']}`** - {a['recipe_count']} recipes: {', '.join(a['recipes'][:6])}"
                          + (" ..." if len(a['recipes']) > 6 else ""))
            ex.append("")
        if bad_conns:
            ex += ["## Unhealthy connections", "",
                   "A lost/expired connection often explains many recipe failures at once - check these first.",
                   "", "| Connection | App | Status |", "| --- | --- | --- |"]
            for c in bad_conns:
                ex.append(f"| {c.get('name')} | {c.get('application') or '-'} | {c.get('authorization_status') or c.get('status') or 'lost'} |")
            ex.append("")
        plat = [s for s in selected if s["platform_stopped"]]
        if plat:
            ex += ["## Platform-stopped recipes", "", "| Recipe | Reason |", "| --- | --- |"]
            for s in plat:
                ex.append(f"| {s['name']} | {s.get('stop_reason') or 'unknown'} |")
            ex.append("")
        ex += ["## Recommended triage order", "",
               "1. Resolve any **unhealthy connections** above - they can cascade across recipes.",
               "2. Address **systemic error types** (shared across recipes) before one-offs.",
               "3. Then work the **major -> attention -> minor** recipes in the folder order below.",
               "", "## Recipe folder map", "", "| # | Folder | Tier | Recipe |", "| --- | --- | --- | --- |"]
        for r in recipe_records:
            ex.append(f"| {r['order']} | `{r['folder']}/` | {r['tier']} | {r['recipe_name']} |")
        ex.append("")

        ws_md = [f"# Workspace context - {customer}", "",
                 f"- **Slug:** {slug}", f"- **Host:** {host or '-'}",
                 f"- **Plan:** {wsinfo.get('plan_id') or '-'}",
                 f"- **Connections OK:** {_count(conns.get('healthy'))} / {conns.get('total') or '-'}",
                 f"- **Last activity:** {recs.get('last_activity_at') or '-'}",
                 f"- **Data collected:** {ws.get('collected_at') or '-'}"]
        if bad_conns:
            ws_md += ["", "## Unhealthy connections"]
            for c in bad_conns:
                ws_md.append(f"- **{c.get('name')}** ({c.get('application') or '-'}): {c.get('authorization_status') or c.get('status') or 'unknown'}")
        ws_md.append("")

        hk = [f"# Human context - {customer} (master triage)", "",
              f"_{len(selected)} affected recipe(s) - generated {generated}_", ""]
        top_all = [a["error_type"] for a in agg_ranked[:5]]
        if top_all:
            hk.append("**Top error types across customer:** " + ", ".join(f"`{t}`" for t in top_all))
            hk.append("")
        hk += ["> No live data sources are wired into `triage_context.py` yet, so this package ships "
               "the exact searches to gather human context. Run them in Glean (or each native tool).",
               "", "## Customer-wide searches", "", "| Source | Suggested query |", "| --- | --- |"]
        hk.append(f"| Glean (all) | `\"{customer}\" (workato OR recipe OR integration OR failing OR error)` |")
        hk.append(f"| Email | `\"{customer}\" (error OR failing OR escalation OR broken)` |")
        hk.append(f"| Slack | `\"{customer}\" (failing OR error OR down OR alert)` |")
        hk.append(f"| Gong | `{customer} (integration OR workato OR recipe)` |")
        hk.append(f"| Tickets | `\"{customer}\" (failure OR incident OR bug)` |")
        hk += ["", "## Per-recipe search kit", "", "| Recipe | Tier | Suggested query |", "| --- | --- | --- |"]
        for r in recipe_records:
            meta_r = {"recipe_name": r["recipe_name"], "recipe_id": r["recipe_id"],
                      "workspace_name": customer, "top_error_types": r["top_error_types"]}
            try:
                q = triage_context.build_search_queries(meta_r)["all"]
            except Exception:
                q = f'"{r["recipe_name"]}" "{customer}"'
            hk.append(f"| {r['recipe_name']} | {r['tier']} | `{q}` |")
        hk += ["", "> To automate this, implement the connector stubs in `triage_context.py` "
               "(`fetch_emails`, `fetch_slack`, `fetch_gong`, `fetch_tickets`).", ""]

        meta = {
            "kind": "master-triage", "customer": customer, "slug": slug, "host": host,
            "generated_at": generated, "lookback_days": settings.get("lookback_days"),
            "thresholds": {"major": settings.get("threshold_major"),
                           "attention": settings.get("threshold_attention"),
                           "minor": settings.get("threshold_minor")},
            "per_recipe_job_limit": per_recipe_limit, "max_recipes": max_recipes,
            "truncated": truncated,
            "summary": {
                "recipes_triaged": len(selected), "tier_counts": tier_counts,
                "failed_jobs": total_failed, "succeeded_jobs": total_succeeded,
                "aggregate_failure_rate": agg_rate,
                "platform_stopped": sum(1 for s in selected if s["platform_stopped"]),
                "unhealthy_connections": len(bad_conns),
            },
            "aggregated_error_types": agg_ranked,
            "systemic_error_types": systemic,
            "unhealthy_connections": [
                {"name": c.get("name"), "application": c.get("application"),
                 "status": c.get("authorization_status") or c.get("status")} for c in bad_conns
            ],
            "recipes": recipe_records,
            "collection_errors": collection_errors,
        }

        csv_buf = io.StringIO()
        writer = csv.writer(csv_buf)
        writer.writerow(["order", "folder", "recipe_id", "recipe_name", "tier", "state",
                         "failure_rate", "failed_jobs", "succeeded_jobs", "lifetime_tasks",
                         "last_run", "platform_stopped", "stop_reason", "top_error_type",
                         "job_reports_collected"])
        for r in recipe_records:
            writer.writerow([
                r["order"], r["folder"], r["recipe_id"], r["recipe_name"], r["tier"],
                "active" if r["active"] else "inactive", r["failure_rate"],
                r["job_failed_count"], r["job_succeeded_count"], r["lifetime_task_count"],
                r["last_run_at"], r["platform_stopped"], r.get("stop_reason") or "",
                (r["top_error_types"][0] if r["top_error_types"] else ""), r["job_reports_collected"],
            ])

        readme = [
            f"# Master triage package - {customer}", "",
            f"_Generated {generated} - {len(selected)} non-healthy recipe(s) - healthy recipes excluded_", "",
            "Everything Customer Success / Support needs to triage this customer's failing automations in one place.",
            "", "## Read in this order", "", "| File | What it is |", "| --- | --- |",
            "| `01_EXECUTIVE-SUMMARY.md` | Start here - customer rollup, worst offenders, cross-recipe error patterns, triage order |",
            "| `02_workspace-context.md` | Workspace identity + connection health |",
            "| `03_human-context.md` | Search kit (email / Slack / Gong / tickets) across all affected recipes |",
            "| `recipes/NN_<tier>_<name>/` | Per-recipe dossier: failure-analysis.md + manifest.json + job-reports.json |",
            "| `master-metadata.json` | Machine-readable aggregation of the whole package |",
            "| `master-index.csv` | One row per recipe - open in a spreadsheet |",
            "", "Recipes are ordered by severity (major -> attention -> minor), then by failure rate.", "",
        ]
        if collection_errors:
            readme += [f"> Note: {len(collection_errors)} recipe(s) had partial collection errors - see `master-metadata.json`.", ""]

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("00_MASTER-README.md", "\n".join(readme))
            z.writestr("01_EXECUTIVE-SUMMARY.md", "\n".join(ex))
            z.writestr("02_workspace-context.md", "\n".join(ws_md))
            z.writestr("03_human-context.md", "\n".join(hk))
            z.writestr("master-metadata.json", json.dumps(meta, indent=2, default=str))
            z.writestr("master-index.csv", csv_buf.getvalue())
            for folder, fa_md, manifest, job_data in per_recipe_files:
                z.writestr(f"{folder}/failure-analysis.md", fa_md)
                z.writestr(f"{folder}/manifest.json", json.dumps(manifest, indent=2, default=str))
                z.writestr(f"{folder}/job-reports.json", json.dumps(job_data, indent=2, default=str))
        buf.seek(0)
        filename = f"{safe_customer}__MASTER-triage_{time.strftime('%Y%m%d-%H%M%S')}.zip"
        return Response(buf.getvalue(), mimetype="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})
    except Exception as exc:
        import traceback as _tb
        _tb.print_exc()
        return jsonify({"error": f"Master triage failed: {exc}"}), 500


@app.route("/api/workspace/<slug>/refresh", methods=["POST"])
def api_workspace_refresh(slug):
    """Full truncate + re-pull for a SINGLE customer, synchronously; returns the
    fresh workspace payload so the UI can update in place."""
    with STATE_LOCK:
        settings = dict(STATE["settings"])

    profile = _find_profile(slug)
    if not profile:
        return jsonify({"error": f"Workspace '{slug}' not found in credentials"}), 404

    canon = slug
    profs = _profiles()
    if slug not in profs:
        for k in profs:
            if str(k).lower() == str(slug).lower():
                canon = k
                break

    opts = {
        "scan_jobs": settings["scan_jobs"],
        "only_failed_recipes": settings["only_failed_recipes"],
        "max_job_recipes": settings["max_job_recipes"],
        "failed_jobs_per_recipe": settings["failed_jobs_per_recipe"],
        "lookback_days": settings["lookback_days"],
        "include_deleted_recipes": settings["include_deleted_recipes"],
        "fetch_recipe_health": settings["fetch_recipe_health"],
        "max_health_recipes": settings["max_health_recipes"],
        "window_scan_cap": settings.get("window_scan_cap", 150),
        "window_max_pages": settings.get("window_max_pages", 8),
        "conn_busy_jobs_per_day": settings.get("conn_busy_jobs_per_day", 1),
    }

    with STATE_LOCK:
        STATE["workspaces"].pop(canon, None)

    try:
        client = WorkatoClient(profile, rpm=settings["rate_limit_rpm"], health_rpm=settings["health_rpm"])
        result = collect_workspace_health(client, opts)
    except Exception as exc:
        result = {
            "slug": canon, "display_name": profile.get("display_name", canon),
            "host": profile.get("host"), "status": "error",
            "issues": [f"refresh failed: {exc}"], "errors": [str(exc)],
            "collected_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }

    with STATE_LOCK:
        STATE["workspaces"][canon] = result
        if canon not in STATE["order"]:
            STATE["order"].append(canon)

    status = 200 if result.get("status") != "error" else 502
    return jsonify(result), status



# === end injected ===


def _summarize(workspaces):
    counts = {"healthy": 0, "warning": 0, "error": 0, "unknown": 0}
    total_failed_jobs = 0
    total_succeeded_jobs = 0
    total_unhealthy_conns = 0
    active_failed = active_succeeded = 0
    inactive_failed = inactive_succeeded = 0
    total_recipes = total_running = 0
    excluded_conns = excluded_recipes = 0
    for ws in workspaces:
        if not ws:
            continue
        s = ws.get("status", "unknown")
        counts[s] = counts.get(s, 0) + 1
        recs = ws.get("recipes") or {}
        total_failed_jobs += recs.get("total_failed_jobs", 0) or 0
        total_succeeded_jobs += recs.get("total_succeeded_jobs", 0) or 0
        total_recipes += recs.get("total", 0) or 0
        total_running += recs.get("running", 0) or 0
        active_failed += (recs.get("active") or {}).get("failed_jobs", 0) or 0
        active_succeeded += (recs.get("active") or {}).get("succeeded_jobs", 0) or 0
        inactive_failed += (recs.get("inactive") or {}).get("failed_jobs", 0) or 0
        inactive_succeeded += (recs.get("inactive") or {}).get("succeeded_jobs", 0) or 0
        total_unhealthy_conns += len((ws.get("connections") or {}).get("unhealthy", []) or [])
        excl = ws.get("excluded") or {}
        excluded_conns += excl.get("connections", 0) or 0
        excluded_recipes += excl.get("recipes", 0) or 0
    return {
        "total_workspaces": len([w for w in workspaces if w]),
        "by_status": counts,
        "total_failed_jobs": total_failed_jobs,
        "total_succeeded_jobs": total_succeeded_jobs,
        "total_jobs": total_failed_jobs + total_succeeded_jobs,
        "total_recipes": total_recipes,
        "total_running": total_running,
        "active_failed_jobs": active_failed,
        "active_succeeded_jobs": active_succeeded,
        "inactive_failed_jobs": inactive_failed,
        "inactive_succeeded_jobs": inactive_succeeded,
        "total_unhealthy_connections": total_unhealthy_conns,
        "excluded_native_connections": excluded_conns,
        "excluded_native_recipes": excluded_recipes,
    }


def start_background():
    t = threading.Thread(target=poller_loop, daemon=True)
    t.start()
    return t


if __name__ == "__main__":
    print(f"\n{'='*60}")
    print("  Workato Instance Health Dashboard")
    print(f"{'='*60}")
    print(f"  Credentials file : {ENV_PATH}")

    _main_env = load_env_file(ENV_PATH)
    _linked_path = os.environ.get("WORKATO_LINKED_ENV_FILE", _main_env.get("WORKATO_LINKED_ENV_FILE", "")).strip()
    if _linked_path:
        _linked_region = os.environ.get("WORKATO_LINKED_ENV_REGION", _main_env.get("WORKATO_LINKED_ENV_REGION", "")).strip() or "us (default)"
        print(f"  Linked .env file : {_linked_path}")
        print(f"  Linked region    : {_linked_region}")

    found = _profiles()
    if found:
        print(f"  Profiles found   : {len(found)}")
        for slug, p in found.items():
            issues = validate_profile(p)
            flag = " ⚠ " + "; ".join(issues) if issues else " ✓"
            print(f"    [{flag}] {slug}  ({p['host']})")
    else:
        print("  ⚠  No WORKATO_TOKEN_<PROFILE> entries found!")
        print(f"     → Copy .env.example to .env and add your tokens, or")
        print(f"     → Set WORKATO_LINKED_ENV_FILE=/path/to/.env and WORKATO_LINKED_ENV_REGION=us in your .env")

    print(f"\n  Dashboard URL    : http://{HOST}:{PORT}")
    print(f"  Validate tokens  : http://{HOST}:{PORT}/api/validate")
    print(f"{'='*60}\n")

    start_background()
    app.run(host=HOST, port=PORT, debug=False, use_reloader=True)
















