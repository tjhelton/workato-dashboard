"""
workato_client.py
=================
Profile discovery + a rate-limited Workato Platform (Developer) API client and a
comprehensive per-workspace health collector.

Conventions match the cse-workato repo:
  - Tokens live in a .env as  WORKATO_TOKEN_<PROFILE>
  - Optional non-US data center host as  WORKATO_HOST_<PROFILE>
  - Auth is always  Authorization: Bearer <token>
  - <PROFILE> is the workspace/customer name uppercased with non-alphanumerics -> _

Docs: https://docs.workato.com/en/workato-api
"""

import os
import re
import time
import threading
import requests
from datetime import datetime, timedelta, timezone

# Default US data center. Other DCs are set per-profile via WORKATO_HOST_<PROFILE>.
DEFAULT_HOST = "https://www.workato.com"

# Known data-center hosts, for friendly validation / hints only.
KNOWN_HOSTS = {
    "us": "https://www.workato.com",
    "eu": "https://app.eu.workato.com",
    "jp": "https://app.jp.workato.com",
    "sg": "https://app.sg.workato.com",
    "au": "https://app.au.workato.com",
    "il": "https://app.il.workato.com",
    "kr": "https://app.kr.workato.com",
    "cn": "https://app.workatoapp.cn",
    "trial": "https://app.trial.workato.com",
}


# --------------------------------------------------------------------------- #
# Profile discovery
# --------------------------------------------------------------------------- #
def _normalize_host(raw):
    """Accept 'app.eu.workato.com', 'eu', or a full URL; return a clean base URL."""
    if not raw:
        return DEFAULT_HOST
    raw = raw.strip()
    if raw.lower() in KNOWN_HOSTS:
        return KNOWN_HOSTS[raw.lower()]
    if not raw.startswith("http"):
        raw = "https://" + raw
    return raw.rstrip("/")


def discover_profiles(env=None, default_host=None):
    """
    Scan an environment mapping for WORKATO_TOKEN_<PROFILE> entries.

    Returns a dict keyed by profile slug:
        { "CUMBERLANDFARMS": {"slug": ..., "token": ..., "host": ...}, ... }

    default_host: fallback host/region for profiles that have no explicit
        WORKATO_HOST_<PROFILE> entry.  Accepts the same formats as a regular
        WORKATO_HOST value (short code, bare hostname, or full URL).
    """
    env = env if env is not None else os.environ
    profiles = {}
    for key, val in env.items():
        m = re.match(r"^WORKATO_TOKEN_(.+)$", key)
        if not m:
            continue
        if not val or not val.strip():
            continue
        slug = m.group(1)
        explicit_host = env.get(f"WORKATO_HOST_{slug}", "")
        if explicit_host:
            host = _normalize_host(explicit_host)
        elif default_host:
            host = _normalize_host(default_host)
        else:
            host = DEFAULT_HOST
        profiles[slug] = {
            "slug": slug,
            "display_name": slug.replace("_", " ").title(),
            "token": val.strip(),
            "host": host,
        }
    return dict(sorted(profiles.items()))


def validate_profile(profile):
    """
    Validate a profile dict and return a list of issues (empty = OK).
    Does NOT make any network calls.
    """
    issues = []
    token = profile.get("token", "")
    if not token:
        issues.append("No token provided")
    elif len(token) < 16:
        issues.append(f"Token looks too short ({len(token)} chars) — check it was copied fully")
    elif " " in token or "\n" in token:
        issues.append("Token contains whitespace — check for copy/paste errors")

    host = profile.get("host", "")
    if not host.startswith("http"):
        issues.append(f"Host doesn't look like a URL: {host!r}")
    return issues


def load_env_file(path):
    """Minimal .env parser (KEY=VALUE, supports quotes and # comments). Does not touch os.environ."""
    data = {}
    if not path or not os.path.exists(path):
        return data
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.lower().startswith("export "):
                line = line[7:]
            if "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            data[key] = val
    return data


# --------------------------------------------------------------------------- #
# Rate limiting
# --------------------------------------------------------------------------- #
class RateLimiter:
    """Simple thread-safe minimum-interval limiter (requests per minute)."""

    def __init__(self, rpm):
        self.rpm = max(int(rpm), 1)
        self.min_interval = 60.0 / self.rpm
        self._lock = threading.Lock()
        self._last = 0.0

    def wait(self):
        with self._lock:
            now = time.monotonic()
            delta = now - self._last
            if delta < self.min_interval:
                time.sleep(self.min_interval - delta)
            self._last = time.monotonic()


# --------------------------------------------------------------------------- #
# API client
# --------------------------------------------------------------------------- #
class WorkatoClient:
    """Thin REST client for one Workato workspace, with pacing + defensive parsing."""

    def __init__(self, profile, rpm=55, health_rpm=18, timeout=30, max_retries=2):
        self.slug = profile["slug"]
        self.display_name = profile.get("display_name", self.slug)
        self.host = profile["host"]
        self.base = profile["host"] + "/api"
        self.timeout = timeout
        self.max_retries = max_retries
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {profile['token']}",
                "Accept": "application/json",
            }
        )
        # Most endpoints are 60/min; recipe health is 20/min. We stay just under.
        self.limiter = RateLimiter(rpm)
        self.health_limiter = RateLimiter(health_rpm)

    # -- low level ---------------------------------------------------------- #
    def _request(self, path, params=None, limiter=None):
        limiter = limiter or self.limiter
        url = self.base + path
        attempt = 0
        while True:
            limiter.wait()
            try:
                resp = self.session.get(url, params=params, timeout=self.timeout)
            except requests.RequestException as exc:
                if attempt >= self.max_retries:
                    raise WorkatoError(f"network error: {exc}", status=None)
                attempt += 1
                time.sleep(1.5 * attempt)
                continue

            if resp.status_code == 429:
                retry_after = resp.headers.get("Retry-After")
                wait = float(retry_after) if retry_after and retry_after.isdigit() else 5.0
                if attempt >= self.max_retries:
                    raise WorkatoError("rate limited (429)", status=429)
                attempt += 1
                time.sleep(wait)
                continue

            if resp.status_code in (500, 502, 503, 504):
                if attempt >= self.max_retries:
                    raise WorkatoError(f"server error ({resp.status_code})", status=resp.status_code)
                attempt += 1
                time.sleep(1.5 * attempt)
                continue

            if resp.status_code == 401:
                # Wrong token OR wrong data-center host both surface here.
                raise WorkatoError(
                    "unauthorized (401) — verify the token is valid and WORKATO_HOST matches the workspace data center",
                    status=401,
                )
            if resp.status_code == 403:
                raise WorkatoError("forbidden (403) — the API client role is missing a required scope", status=403)
            if resp.status_code == 404:
                raise WorkatoError("not found (404)", status=404)
            if not resp.ok:
                raise WorkatoError(f"http {resp.status_code}: {resp.text[:200]}", status=resp.status_code)

            try:
                data = resp.json()
            except ValueError:
                raise WorkatoError("non-JSON response", status=resp.status_code)
            # Some endpoints wrap their body in {"result": {...}}; unwrap defensively.
            if isinstance(data, dict) and set(data.keys()) == {"result"}:
                return data["result"]
            return data

    # -- endpoints ---------------------------------------------------------- #
    def workspace(self):
        """GET /users/me - cheap workspace sanity check."""
        return self._request("/users/me")

    def list_recipes(self, page=1, per_page=100, **extra):
        """GET /recipes - one page, code excluded (heavy)."""
        params = {"page": page, "per_page": per_page, "exclude_code": "true"}
        params.update(extra)
        return self._request("/recipes", params=params)

    def all_recipes(self, hard_cap=5000, include_deleted=False):
        """Paginate the full recipe inventory the API client can see."""
        recipes, page = [], 1
        # scope=all is a best-effort attempt to include soft-deleted recipes;
        # the Workato API may ignore or reject this parameter — errors are caught by the caller.
        extra = {"scope": "all"} if include_deleted else {}
        while True:
            payload = self.list_recipes(page=page, **extra)
            items = payload.get("items", []) if isinstance(payload, dict) else (payload or [])
            recipes.extend(items)
            if len(items) < 100 or len(recipes) >= hard_cap:
                break
            page += 1
        return recipes

    def connections(self):
        """GET /connections - returns an array directly."""
        data = self._request("/connections")
        return data if isinstance(data, list) else data.get("items", [])

    def failed_jobs(self, recipe_id, since_iso=None):
        """GET /recipes/:id/jobs?status=failed - returns recent failed jobs."""
        params = {"status": "failed"}
        if since_iso:
            params["since"] = since_iso
        return self._request(f"/recipes/{recipe_id}/jobs", params=params)

    def recipe_health(self, recipe_id):
        """GET /recipes/:id/health - latest Performance Copilot report (private beta; may be null)."""
        return self._request(f"/recipes/{recipe_id}/health", limiter=self.health_limiter)

    def get_recipe(self, recipe_id):
        """GET /recipes/:id - full recipe definition including steps/code."""
        return self._request(f"/recipes/{recipe_id}")

    def recent_jobs(self, recipe_id, per_page=1, status=None):
        """GET /recipes/:id/jobs - jobs newest-first. Used to find the latest
        execution timestamp regardless of status (success or failure)."""
        params = {"per_page": per_page}
        if status:
            params["status"] = status
        return self._request(f"/recipes/{recipe_id}/jobs", params=params)

    def job_detail(self, recipe_id, job_id):
        """GET /recipes/:id/jobs/:job_id - the FULL job report: per-step input/output
        data, trace, error context and all available JSON for a single job run."""
        return self._request(f"/recipes/{recipe_id}/jobs/{job_id}")


    def list_jobs(self, recipe_id, page=1, per_page=100, status=None):
        """GET /recipes/:id/jobs - one page of jobs (newest-first, any status)."""
        params = {"page": page, "per_page": per_page}
        if status:
            params["status"] = status
        return self._request(f"/recipes/{recipe_id}/jobs", params=params)

    def count_window_jobs(self, recipe_id, cutoff_dt, max_pages=8, per_page=100):
        """Count failed vs succeeded jobs whose start time is >= cutoff_dt.

        Jobs come back newest-first, so we page until a job older than the cutoff
        is seen (or pages run out). This is what makes the dashboard's date window
        real: the /recipes list only exposes LIFETIME counters, so any window-scoped
        figure has to be derived from the jobs endpoint."""
        failed = succeeded = 0
        for page in range(1, max(1, int(max_pages)) + 1):
            resp = self.list_jobs(recipe_id, page=page, per_page=per_page)
            items = resp.get("items", []) if isinstance(resp, dict) else (resp or [])
            if not items:
                break
            crossed = False
            for j in items:
                ts = _parse_job_dt(j.get("started_at") or j.get("created_at") or j.get("completed_at"))
                if cutoff_dt and ts and ts < cutoff_dt:
                    crossed = True
                    break
                if str(j.get("status") or "").lower() == "failed":
                    failed += 1
                else:
                    succeeded += 1
            if crossed or len(items) < per_page:
                break
        return {"failed": failed, "succeeded": succeeded}

    def folders(self):
        """GET /folders - returns the folder hierarchy for this workspace."""
        try:
            data = self._request("/folders")
            if isinstance(data, list):
                return data
            return data.get("items", [])
        except WorkatoError:
            return []


class WorkatoError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------------------- #
# Health collection helpers
# --------------------------------------------------------------------------- #
# Match folders that are Workato's managed "Native Integrations" area. We keep the
# pattern broad on purpose — these folders show up under a few slightly different
# names across workspaces/data centers.
NATIVE_INTEGRATIONS_PATTERN = re.compile(
    r"native\s*integrations?|^native$|managed\s+integrations?", re.IGNORECASE
)


def _find_excluded_folder_ids(folders):
    """
    Walk the folder tree and return the set of folder IDs whose name matches a
    "native integrations" pattern (case-insensitive), plus ALL of their
    descendants (recipes AND connections living anywhere under them).

    Returns (excluded_ids, excluded_names) where excluded_names maps the matched
    root folder ids to their display names for reporting.
    """
    # Index children for an efficient subtree walk.
    children = {}
    by_id = {}
    for f in folders:
        by_id[f.get("id")] = f
        children.setdefault(f.get("parent_id"), []).append(f.get("id"))

    excluded = set()
    matched_roots = {}

    def mark_subtree(folder_id):
        if folder_id in excluded:
            return
        excluded.add(folder_id)
        for child_id in children.get(folder_id, []):
            mark_subtree(child_id)

    for f in folders:
        if NATIVE_INTEGRATIONS_PATTERN.search(f.get("name", "") or ""):
            matched_roots[f.get("id")] = f.get("name")
            mark_subtree(f.get("id"))

    return excluded, matched_roots


# Workato's native / managed integrations (SafetyCulture Connect, telematics, etc.)
# are auto-provisioned. Their connections and recipes are NOT hand-named by a human:
# they read like machine identifiers — long, no spaces, concatenated segments,
# random alphanumeric tokens, pipe-delimited recipe paths, and connector app slugs.
# We fingerprint that "machine-generated" look so these items are excluded even when
# they don't live under a folder literally named "Native Integrations".

# Definitive name tokens that only appear on auto-provisioned items.
_NATIVE_NAME_TOKENS = re.compile(r"scconnect|_by_safety_culture", re.IGNORECASE)

# Connector application slugs (e.g. "geotab_by_safety_culture__connector_564744_1",
# "i_auditor_by_safety_culture_connector_564744_1665028753").
_NATIVE_APP_PATTERN = re.compile(r"_by_safety_culture|connector_\d{3,}", re.IGNORECASE)

# A random-looking identifier segment: length >= 6 and mixing lower-case, upper-case
# AND a digit (e.g. "A3KKGWEk", "xy26mLk0", "7hLTJMLs", "6mguXQRH", "27rzqt8b").
# Human-chosen names almost never combine all three inside one >=6-char token.
_RANDOM_TOKEN = re.compile(r"^(?=[A-Za-z0-9]*[a-z])(?=[A-Za-z0-9]*[A-Z])(?=[A-Za-z0-9]*[0-9])[A-Za-z0-9]{6,}$")


def _looks_machine_generated(name):
    """
    True if a name reads like an auto-provisioned (native) identifier rather than
    something a person would type. Heuristics, in order of confidence:
      1. Contains a known native token ("scconnect", "_by_safety_culture").
      2. Contains a pipe — Workato's generated recipe paths look like
         "samsara-scconnect-A3KKGWEk|4|ALWAYS|IngestTelematicReadings".
      3. Has NO spaces and contains a high-entropy random token segment.
    """
    n = (name or "").strip()
    if not n:
        return False
    if _NATIVE_NAME_TOKENS.search(n):
        return True
    if "|" in n:
        return True
    if " " not in n:
        for seg in re.split(r"[-_|/.]+", n):
            if _RANDOM_TOKEN.match(seg):
                return True
    return False


def _is_native_named(name):
    """A name is 'native' if it matches the managed-folder wording OR looks machine-generated."""
    if NATIVE_INTEGRATIONS_PATTERN.search(name or ""):
        return True
    return _looks_machine_generated(name)


def _is_native_item(name, application=None):
    """Full item-level native check: name fingerprint OR a SafetyCulture connector app slug."""
    if _is_native_named(name):
        return True
    if application and _NATIVE_APP_PATTERN.search(str(application)):
        return True
    return False


PLATFORM_STOP_CAUSES = {
    "trigger_errors_limit": "stopped: too many trigger errors",
    "action_quota_limit": "stopped: task/action quota exceeded",
    "txn_quota_limit": "stopped: job/transaction quota exceeded",
    "trial_expired": "stopped: trial expired",
}


def _parse_job_dt(value):
    """Parse a Workato job timestamp into an aware UTC datetime, or None."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _failure_rate(failed, succeeded):
    """Returns failure rate 0.0–100.0, or None if no jobs have ever run."""
    total = (failed or 0) + (succeeded or 0)
    if total == 0:
        return None
    return round((failed or 0) / total * 100, 2)


def _recipe_row(r, last_run_override=None):
    """Standardised recipe summary dict used in with_failures and top_offenders."""
    failed = int(r.get("job_failed_count") or 0)
    succeeded = int(r.get("job_succeeded_count") or 0)
    return {
        "id": r.get("id"),
        "name": r.get("name"),
        "running": bool(r.get("running")),
        "active": bool(r.get("running")),  # explicit active/inactive flag
        "job_failed_count": failed,
        "job_succeeded_count": succeeded,
        "lifetime_task_count": r.get("lifetime_task_count"),
        "failure_rate": _failure_rate(failed, succeeded),
        "last_run_at": last_run_override or r.get("last_run_at"),
        "deleted": r.get("deleted", False),
    }


def _aggregate_jobs(recipes):
    """Roll up job counts across a list of recipes (active or inactive subset)."""
    failed = sum(int(r.get("job_failed_count") or 0) for r in recipes)
    succeeded = sum(int(r.get("job_succeeded_count") or 0) for r in recipes)
    tasks = sum(int(r.get("lifetime_task_count") or 0) for r in recipes)
    return {
        "recipe_count": len(recipes),
        "failed_jobs": failed,
        "succeeded_jobs": succeeded,
        "total_jobs": failed + succeeded,
        "lifetime_tasks": tasks,
        "failure_rate": _failure_rate(failed, succeeded),
    }


def _recipe_total_jobs(r):
    return int(r.get("job_failed_count") or 0) + int(r.get("job_succeeded_count") or 0)


def _build_connection_recipe_map(recipes):
    """Map connection (account) id -> list of recipe dicts that reference it.

    Primary signal is each recipe's ``config[].account_id`` block. When that is
    unavailable (e.g. the API stripped it) callers fall back to a coarser
    application-name match instead."""
    by_id = {}
    have_config = False
    for r in recipes:
        cfg = r.get("config")
        if isinstance(cfg, list):
            for c in cfg:
                acc = c.get("account_id")
                if acc is None:
                    continue
                have_config = True
                by_id.setdefault(acc, []).append(r)
    return by_id, have_config


def _recipes_for_connection(conn, by_id, have_config, recipes):
    """Resolve the recipes that depend on a given (unhealthy) connection."""
    cid = conn.get("id")
    if have_config and cid in by_id:
        return by_id[cid]
    # Fallback: application-name match (used only when config bindings are absent).
    app = (conn.get("application") or "").lower()
    if not app:
        return []
    out = []
    for r in recipes:
        names = [str(a).lower() for a in (r.get("applications") or [])]
        if app in names or app == (r.get("trigger_application") or "").lower():
            out.append(r)
    return out


def _classify_connection(recipes_using, lookback_days, jobs_per_day=1):
    """Severity for an expired / invalid connection, derived from the recipes
    that depend on it:

      - ``major``     -> tied to an active recipe averaging >= jobs_per_day job/day
      - ``attention`` -> tied to an active recipe below that rate
      - ``minor``     -> only stopped recipe(s) depend on it (outdated connection)

    "Regularly used" is a *rate*, not a flat job count: the recipe must average at
    least ``jobs_per_day`` job(s) per day across the lookback window, i.e. its total
    jobs must be >= ``lookback_days * jobs_per_day`` (lookback_days defaults to 30
    when unset / all-time).

    Returns ``(severity, reason, counts)``.
    """
    window = lookback_days if (lookback_days and lookback_days > 0) else 30
    try:
        rate = float(jobs_per_day) if jobs_per_day else 1.0
    except (TypeError, ValueError):
        rate = 1.0
    if rate <= 0:
        rate = 1.0
    busy_threshold = max(1, int(round(window * rate)))
    rate_label = str(int(rate)) if float(rate).is_integer() else f"{rate:g}"

    active = [r for r in recipes_using if r.get("running")]
    stopped = [r for r in recipes_using if not r.get("running")]
    busy = [r for r in active if _recipe_total_jobs(r) >= busy_threshold]
    counts = {"linked": len(recipes_using), "active": len(active),
              "busy": len(busy), "stopped": len(stopped)}

    def _ex(group):
        nm = group[0].get("name") or "recipe"
        return f"'{nm}'" + (f" (+{len(group) - 1} more)" if len(group) > 1 else "")

    if busy:
        return "major", f"Tied to active recipe averaging \u2265{rate_label} job/day {_ex(busy)}", counts
    if active:
        return "attention", f"Tied to active recipe {_ex(active)} below \u2265{rate_label} job/day", counts
    if stopped:
        return "minor", f"Only stopped recipe {_ex(stopped)} depends on this outdated connection", counts
    return "minor", "Not linked to any active recipe", counts


# --------------------------------------------------------------------------- #
# Health collector
# --------------------------------------------------------------------------- #
def collect_workspace_health(client, opts):
    """
    Run a comprehensive health pass for one workspace and return a JSON-able dict.

    opts keys:
      scan_jobs (bool), only_failed_recipes (bool), max_job_recipes (int),
      failed_jobs_per_recipe (int), lookback_days (int, 0=all),
      include_deleted_recipes (bool),
      fetch_recipe_health (bool), max_health_recipes (int)
    """
    started = time.time()
    out = {
        "slug": client.slug,
        "display_name": client.display_name,
        "host": client.host,
        "status": "unknown",
        "issues": [],
        "errors": [],
        "warnings": [],   # non-fatal notices
        "workspace": None,
        "recipes": {},
        "connections": {},
        "failed_jobs": [],
        "recipe_health": [],
        "excluded": {"folders": 0, "folder_names": [], "recipes": 0, "connections": 0},
        "collected_at": None,
        "duration_sec": None,
    }

    # 1) Workspace sanity check -----------------------------------------------
    try:
        ws = client.workspace()
        out["workspace"] = {
            "id": ws.get("id"),
            "name": ws.get("name"),
            "plan_id": ws.get("plan_id"),
            "recipes_count": ws.get("recipes_count"),
            "active_recipes_count": ws.get("active_recipes_count"),
            "last_seen": ws.get("last_seen"),
            "current_billing_period_start": ws.get("current_billing_period_start"),
            "current_billing_period_end": ws.get("current_billing_period_end"),
            "root_folder_id": ws.get("root_folder_id"),
        }
        if not out["display_name"] or out["display_name"] == client.slug:
            out["display_name"] = ws.get("name") or client.display_name
    except WorkatoError as exc:
        out["status"] = "error"
        out["errors"].append(f"workspace: {exc}")
        out["issues"].append(f"Workspace unreachable — {exc}")
        out["collected_at"] = _now_iso()
        out["duration_sec"] = round(time.time() - started, 2)
        return out

    # 1b) Folder hierarchy → identify Native Integrations folders to exclude --
    #     Computed up-front so it applies consistently to recipes, connections,
    #     and the per-recipe job scan.
    excluded_folder_ids = set()
    matched_roots = {}
    try:
        all_folders = client.folders()
        excluded_folder_ids, matched_roots = _find_excluded_folder_ids(all_folders)
        if excluded_folder_ids:
            out["excluded"]["folders"] = len(excluded_folder_ids)
            out["excluded"]["folder_names"] = sorted(set(matched_roots.values()))
            out["warnings"].append(
                f"Excluding {len(excluded_folder_ids)} Native Integrations folder(s) "
                f"and everything inside them (recipes, connections, jobs)."
            )
    except Exception:
        pass  # folder fetch is best-effort; don't block the rest

    def _in_native(item):
        """True if an item (recipe/connection) lives in an excluded folder, OR its
        name/application looks machine-generated (native auto-provisioned).

        Unlike before, the name/application fingerprint is applied to EVERY item —
        not only folderless ones — because native connections & recipes frequently
        sit inside ordinary-looking folders."""
        fid = item.get("folder_id")
        if fid in excluded_folder_ids:
            return True
        if _is_native_item(item.get("name"), item.get("application")):
            return True
        return False

    # 2) Recipe inventory ------------------------------------------------------
    recipes = []
    include_deleted = bool(opts.get("include_deleted_recipes", False))
    try:
        recipes = client.all_recipes(include_deleted=include_deleted)

        # Filter out recipes in Native Integrations folders.
        if excluded_folder_ids or True:
            before = len(recipes)
            recipes = [r for r in recipes if not _in_native(r)]
            out["excluded"]["recipes"] = before - len(recipes)

        if include_deleted:
            out["warnings"].append(
                "include_deleted_recipes is experimental; "
                "the Workato API may not expose soft-deleted recipes regardless of this flag."
            )

        # --- Date-window re-scoping ------------------------------------------
        # The /recipes list only carries LIFETIME job counters, so applying a date
        # filter to those numbers is a no-op (this is the root cause of "the date
        # filters never worked"). When a lookback window is configured we derive
        # window-bounded counts from the jobs API and OVERWRITE each recipe's job
        # counts in place. Because every downstream rollup (totals, active/inactive
        # aggregates, per-recipe fail rates, top offenders, tiers) reads those same
        # fields, the entire dashboard becomes window-scoped automatically.
        _lookback_days = int(opts.get("lookback_days", 0) or 0)
        out["window"] = {"lookback_days": _lookback_days, "scoped": False}
        if _lookback_days > 0 and opts.get("scan_jobs"):
            _cutoff_dt = datetime.now(timezone.utc) - timedelta(days=_lookback_days)
            _cap = int(opts.get("window_scan_cap", 150) or 150)
            _max_pages = int(opts.get("window_max_pages", 8) or 8)
            for _r in recipes:
                _r["lifetime_job_failed_count"] = int(_r.get("job_failed_count") or 0)
                _r["lifetime_job_succeeded_count"] = int(_r.get("job_succeeded_count") or 0)
            # Only recipes that have ever run can have jobs inside the window.
            _ran = [
                _r for _r in recipes
                if (int(_r.get("job_failed_count") or 0) + int(_r.get("job_succeeded_count") or 0)) > 0
            ]
            _ran.sort(
                key=lambda _r: int(_r.get("job_failed_count") or 0) + int(_r.get("job_succeeded_count") or 0),
                reverse=True,
            )
            _scanned = 0
            for _r in _ran[:_cap]:
                try:
                    _wc = client.count_window_jobs(_r.get("id"), _cutoff_dt, max_pages=_max_pages)
                    _r["job_failed_count"] = _wc["failed"]
                    _r["job_succeeded_count"] = _wc["succeeded"]
                    _scanned += 1
                except WorkatoError:
                    pass
            if len(_ran) > _cap:
                out["warnings"].append(
                    f"Window counts computed for the {_cap} busiest recipes; "
                    f"{len(_ran) - _cap} lower-volume recipes still reflect lifetime counts."
                )
            out["window"].update({
                "scoped": True,
                "recipes_scanned": _scanned,
                "cutoff": _cutoff_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            })

        running = [r for r in recipes if r.get("running")]
        stopped = [r for r in recipes if not r.get("running")]
        platform_stopped = [r for r in stopped if r.get("stop_cause") in PLATFORM_STOP_CAUSES]

        total_failed = sum(int(r.get("job_failed_count") or 0) for r in recipes)
        total_succeeded = sum(int(r.get("job_succeeded_count") or 0) for r in recipes)
        total_tasks = sum(int(r.get("lifetime_task_count") or 0) for r in recipes)
        last_activity = max(
            [r.get("last_run_at") for r in recipes if r.get("last_run_at")] or [None]
        )

        workspace_failure_rate = _failure_rate(total_failed, total_succeeded)

        # Active / inactive job-count breakdowns (used everywhere downstream).
        active_jobs = _aggregate_jobs(running)
        inactive_jobs = _aggregate_jobs(stopped)

        recipes_with_failures = [r for r in recipes if int(r.get("job_failed_count") or 0) > 0]

        # Top offenders: ranked by failure rate (minimum 5 total jobs to avoid 1/1 = 100% noise)
        top_offenders_pool = [
            r for r in recipes_with_failures
            if (int(r.get("job_failed_count") or 0) + int(r.get("job_succeeded_count") or 0)) >= 5
        ]
        top_offenders_pool.sort(
            key=lambda r: _failure_rate(int(r.get("job_failed_count") or 0), int(r.get("job_succeeded_count") or 0)) or 0,
            reverse=True,
        )

        # Sort with_failures by failure_rate descending so worst recipes surface first
        recipes_with_failures.sort(
            key=lambda r: _failure_rate(int(r.get("job_failed_count") or 0), int(r.get("job_succeeded_count") or 0)) or 0,
            reverse=True,
        )

        # --- Accurate "last run" = latest job execution timestamp -------------
        # The /recipes list `last_run_at` is unreliable (it can be stale or reflect
        # a non-execution event), so for every recipe we DISPLAY we query its most
        # recent job (any status) and use that job's started_at. Bounded by
        # max_job_recipes and gated on scan_jobs to respect the rate limiter.
        latest_run_by_id = {}
        if opts.get("scan_jobs"):
            display_pool = list(
                {rr.get("id"): rr for rr in (recipes_with_failures + top_offenders_pool[:5])}.values()
            )
            cap = int(opts.get("max_job_recipes", 40))
            for rr in display_pool[:cap]:
                try:
                    jr = client.recent_jobs(rr.get("id"), per_page=1)
                    jitems = jr.get("items", []) if isinstance(jr, dict) else (jr or [])
                    if jitems:
                        j0 = jitems[0]
                        latest_run_by_id[rr.get("id")] = j0.get("started_at") or j0.get("completed_at")
                except WorkatoError:
                    pass

        out["recipes"] = {
            "total": len(recipes),
            "running": len(running),
            "stopped": len(stopped),
            "platform_stopped": [
                {
                    "id": r.get("id"),
                    "name": r.get("name"),
                    "stop_cause": r.get("stop_cause"),
                    "reason": PLATFORM_STOP_CAUSES.get(r.get("stop_cause")),
                    "stopped_at": r.get("stopped_at"),
                }
                for r in platform_stopped
            ],
            "total_failed_jobs": total_failed,
            "total_succeeded_jobs": total_succeeded,
            "total_jobs": total_failed + total_succeeded,
            "total_lifetime_tasks": total_tasks,
            "workspace_failure_rate": workspace_failure_rate,
            "last_activity_at": last_activity,
            # Active vs inactive job-count breakdowns.
            "active": active_jobs,
            "inactive": inactive_jobs,
            "with_failures": [_recipe_row(r, latest_run_by_id.get(r.get("id"))) for r in recipes_with_failures],
            "top_offenders": [_recipe_row(r, latest_run_by_id.get(r.get("id"))) for r in top_offenders_pool[:5]],
        }

        if platform_stopped:
            for r in platform_stopped:
                out["issues"].append(
                    f"Recipe '{r.get('name')}' {PLATFORM_STOP_CAUSES.get(r.get('stop_cause'))}"
                )
        if total_failed > 0:
            rate_str = f" ({workspace_failure_rate:.1f}% failure rate)" if workspace_failure_rate else ""
            out["issues"].append(f"{total_failed:,} failed job(s) recorded across recipes{rate_str}")
    except WorkatoError as exc:
        out["errors"].append(f"recipes: {exc}")

    # 3) Connection auth status ------------------------------------------------
    #    IMPORTANT: connections living inside Native Integrations folders are
    #    excluded here too (previously they leaked into "bad connections").
    try:
        conns = client.connections()
        before_conns = len(conns)
        conns = [c for c in conns if not _in_native(c)]
        out["excluded"]["connections"] = before_conns - len(conns)

        # Surface a note when native items were stripped even if no Native
        # Integrations folder was matched (i.e. caught purely by name/app heuristic).
        _excl_recipes = out["excluded"].get("recipes", 0) or 0
        _excl_conns = out["excluded"].get("connections", 0) or 0
        if (_excl_recipes or _excl_conns) and not out["excluded"].get("folders"):
            out["warnings"].append(
                f"Excluded {_excl_recipes} native recipe(s) and {_excl_conns} native "
                f"connection(s) detected by name/app fingerprint (auto-provisioned integrations)."
            )

        unhealthy = [
            c
            for c in conns
            if c.get("authorization_status") != "success" or c.get("connection_lost_at")
        ]
        # Classify each bad connection by the recipes that depend on it:
        # major  -> active recipe averaging >= 1 job/day, attention -> active but
        # quieter than that rate, minor -> only stopped recipes hold the connection.
        conn_lookback_days = int(opts.get("lookback_days", 30) or 30)
        try:
            conn_jobs_per_day = float(opts.get("conn_busy_jobs_per_day", 1) or 1)
        except (TypeError, ValueError):
            conn_jobs_per_day = 1.0
        conn_map, have_cfg = _build_connection_recipe_map(recipes)
        sev_counts = {"major": 0, "attention": 0, "minor": 0}
        unhealthy_rows = []
        for c in unhealthy:
            using = _recipes_for_connection(c, conn_map, have_cfg, recipes)
            sev, reason, counts = _classify_connection(using, conn_lookback_days, conn_jobs_per_day)
            sev_counts[sev] += 1
            unhealthy_rows.append({
                "id": c.get("id"),
                "name": c.get("name"),
                "application": c.get("application"),
                "authorization_status": c.get("authorization_status"),
                "authorization_error": c.get("authorization_error"),
                "connection_lost_at": c.get("connection_lost_at"),
                "connection_lost_reason": c.get("connection_lost_reason"),
                "folder_id": c.get("folder_id"),
                "severity": sev,
                "severity_reason": reason,
                "linked_recipe_count": counts["linked"],
                "linked_active_count": counts["active"],
                "linked_busy_count": counts["busy"],
            })
        _sev_order = {"major": 0, "attention": 1, "minor": 2}
        unhealthy_rows.sort(key=lambda x: _sev_order.get(x["severity"], 3))
        worst_severity = ("major" if sev_counts["major"]
                          else "attention" if sev_counts["attention"]
                          else "minor" if sev_counts["minor"] else None)
        out["connections"] = {
            "total": len(conns),
            "healthy": len(conns) - len(unhealthy),
            "unhealthy": unhealthy_rows,
            "severity_counts": sev_counts,
            "worst_severity": worst_severity,
            "link_method": "config" if have_cfg else "application",
        }
        if unhealthy:
            out["issues"].append(f"{len(unhealthy)} connection(s) not authorized / lost")
    except WorkatoError as exc:
        out["errors"].append(f"connections: {exc}")

    # 4) Per-recipe recent failed-job scan ------------------------------------
    #    Operates only on the already-native-filtered `recipes` list, so native
    #    integration job history never appears.
    lookback_days = int(opts.get("lookback_days", 0))
    since_iso = None
    if lookback_days > 0:
        since_dt = datetime.now(timezone.utc) - timedelta(days=lookback_days)
        since_iso = since_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    if opts.get("scan_jobs") and recipes:
        if opts.get("only_failed_recipes", True):
            scan_targets = [r for r in recipes if int(r.get("job_failed_count") or 0) > 0]
        else:
            scan_targets = [r for r in recipes if r.get("running")] or recipes
        scan_targets = scan_targets[: int(opts.get("max_job_recipes", 40))]
        per_recipe = int(opts.get("failed_jobs_per_recipe", 5))
        for r in scan_targets:
            try:
                jobs = client.failed_jobs(r.get("id"), since_iso=since_iso)
                items = jobs.get("items", []) if isinstance(jobs, dict) else []
                for j in items[:per_recipe]:
                    ep = j.get("error_parts") or {}
                    # Client-side date filter as fallback if the API ignores `since`
                    started_at = j.get("started_at")
                    if since_iso and started_at:
                        try:
                            job_dt = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
                            cutoff_dt = datetime.fromisoformat(since_iso.replace("Z", "+00:00"))
                            if job_dt.astimezone(timezone.utc) < cutoff_dt.astimezone(timezone.utc):
                                continue
                        except (ValueError, AttributeError):
                            if str(started_at) < since_iso:
                                continue
                    out["failed_jobs"].append(
                        {
                            "recipe_id": r.get("id"),
                            "recipe_name": r.get("name"),
                            "recipe_active": bool(r.get("running")),
                            "job_id": j.get("id"),
                            "status": j.get("status"),
                            "started_at": j.get("started_at"),
                            "completed_at": j.get("completed_at"),
                            "is_retry": bool(
                                j.get("master_job_id") and j.get("master_job_id") != j.get("id")
                            ),
                            "error_type": ep.get("error_type"),
                            "adapter": ep.get("adapter"),
                            "message": ep.get("message") or j.get("error"),
                            "error_id": ep.get("error_id"),
                        }
                    )
            except WorkatoError as exc:
                out["errors"].append(f"jobs[{r.get('id')}]: {exc}")

    # 5) Optional recipe health report ----------------------------------------
    if opts.get("fetch_recipe_health") and recipes:
        targets = [r for r in recipes if r.get("running")] or recipes
        targets = targets[: int(opts.get("max_health_recipes", 15))]
        for r in targets:
            try:
                health = client.recipe_health(r.get("id"))
                if not health or not health.get("data"):
                    continue
                report = (health.get("data") or {}).get("report") or {}
                out["recipe_health"].append(
                    {
                        "recipe_id": r.get("id"),
                        "recipe_name": r.get("name"),
                        "recipe_active": bool(r.get("running")),
                        "total_score": report.get("total_score"),
                        "impact": report.get("impact"),
                        "completed_at": report.get("completed_at"),
                    }
                )
            except WorkatoError as exc:
                out["errors"].append(f"health[{r.get('id')}]: {exc}")

    # 6) Roll up overall status -----------------------------------------------
    out["status"] = _rollup_status(out)
    out["collected_at"] = _now_iso()
    out["duration_sec"] = round(time.time() - started, 2)
    return out


def _rollup_status(out):
    conns = out.get("connections") or {}
    recs = out.get("recipes") or {}
    if out["errors"] and not out.get("workspace"):
        return "error"
    if conns.get("unhealthy") or recs.get("platform_stopped"):
        return "error"
    if out.get("failed_jobs") or recs.get("total_failed_jobs") or out["errors"]:
        return "warning"
    return "healthy"


def _now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")
















