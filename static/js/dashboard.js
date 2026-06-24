/* Workato Instance Health — frontend controller */
(() => {
  "use strict";

  let LATEST = null;
  let SETTINGS = {};
  let uiTimer = null;
  let countdownTimer = null;
  let nextPollAt = null;

  // ---- persisted UI prefs ------------------------------------------------
  const PREF_KEY = "workato-health-prefs";
  const PREFS = loadPrefs();
  let VIEW_MODE = PREFS.view || "grid";        // grid | list | compact
  let SORT_BY = PREFS.sort || "tier";          // tier | name | failrate | failjobs | totaljobs | activity
  let CATEGORY = PREFS.category || "all";       // all | major | attention | minor | healthy
  let DC_FILTER = PREFS.dc || "all";            // all | US | EU | ...
  let SCOPE = PREFS.scope || "all";             // all | active | inactive

  function loadPrefs() {
    try { return JSON.parse(localStorage.getItem(PREF_KEY)) || {}; }
    catch { return {}; }
  }

  // ---- recipe overrides (persisted independently) -------------------------
  const OVERRIDES_KEY = "workato-health-overrides";
  let OVERRIDES = (() => { try { return JSON.parse(localStorage.getItem(OVERRIDES_KEY)) || {}; } catch { return {}; } })();
  function saveOverrides() { try { localStorage.setItem(OVERRIDES_KEY, JSON.stringify(OVERRIDES)); } catch {} }
  function isOverridden(slug, id) { return !!OVERRIDES[`${slug}:${id}`]; }
  function toggleOverride(slug, id) {
    const key = `${slug}:${id}`;
    if (OVERRIDES[key]) delete OVERRIDES[key]; else OVERRIDES[key] = true;
    saveOverrides();
  }
  function overrideToggleBtn(slug, id) {
    const ov = isOverridden(slug, id);
    const b = el("button", "dl-btn override-btn" + (ov ? " override-active" : ""));
    b.textContent = ov ? "✓ Overridden" : "Override";
    b.title = ov ? "Remove override — recipe will be flagged normally" : "Mark as overridden — acknowledge this recipe";
    b.onclick = (e) => {
      e.stopPropagation();
      toggleOverride(slug, id);
      LATEST && render();
      if (!$("#modal").hidden) renderModalBody();
    };
    return b;
  }

  function savePrefs() {
    try {
      localStorage.setItem(PREF_KEY, JSON.stringify({
        view: VIEW_MODE, sort: SORT_BY, category: CATEGORY, scope: SCOPE,
        scopeSel: msScope ? msScope.snapshot() : (PREFS.scopeSel || null),
        dcSel:    msDc    ? msDc.snapshot()    : (PREFS.dcSel    || null),
        sevSel:   msSev   ? msSev.snapshot()   : (PREFS.sevSel   || null),
        stateSel: msState ? msState.snapshot() : (PREFS.stateSel || null),
        tab: ACTIVE_TAB, rSort: R_SORT,
      }));
    } catch { /* ignore */ }
  }

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));
  const el = (tag, cls, html) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (html !== undefined) n.innerHTML = html;
    return n;
  };

  // Green medical-plus icon used by every triage action across the app.
  const TRIAGE_ICO = '<svg class="triage-ico" viewBox="0 0 24 24" width="16" height="16" aria-hidden="true"><circle cx="12" cy="12" r="11" fill="#30d158"/><rect x="9.4" y="4.6" width="5.2" height="14.8" rx="2" fill="white"/><rect x="4.6" y="9.4" width="14.8" height="5.2" rx="2" fill="white"/></svg>';

  // ===== Apple-style multi-select dropdown ===============================
  // A reusable, animated popover picklist with checkboxes, Select-all/Clear,
  // optional search, and "all selected" semantics (filtering bypassed when all).
  let msScope, msDc, msSev, msState, msWs;
  const OPEN_MENUS = new Set();
  document.addEventListener("click", (e) => {
    OPEN_MENUS.forEach((m) => { if (!m.root.contains(e.target)) m.close(); });
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") OPEN_MENUS.forEach((m) => m.close());
  });

  function createMultiSelect(mountId, config) {
    const mount = document.getElementById(mountId);
    if (!mount) return null;
    const summaryAll = config.summaryAll || mount.dataset.summary || "All";
    const noun = config.noun || "selected";
    const ms = { root: mount, items: (config.items || []).slice(),
                 selected: new Set(), allMode: true, onChange: config.onChange || (() => {}),
                 searchable: !!config.searchable, query: "", open: false, _sig: null, _pending: null };

    mount.classList.add("ms");
    mount.innerHTML =
      '<button type="button" class="ms-trigger"><span class="ms-trigger-text"></span>' +
        '<span class="ms-chevron" aria-hidden="true"></span></button>' +
      '<div class="ms-panel" hidden>' +
        '<div class="ms-actions">' +
          '<button type="button" class="ms-act" data-act="all">Select all</button>' +
          '<button type="button" class="ms-act" data-act="clear">Clear</button></div>' +
        (ms.searchable ? '<div class="ms-search-wrap"><input type="search" class="ms-search" placeholder="Search\u2026"/></div>' : '') +
        '<div class="ms-list"></div></div>';

    const trigger = mount.querySelector(".ms-trigger");
    const panel   = mount.querySelector(".ms-panel");
    const listEl  = mount.querySelector(".ms-list");
    const search  = mount.querySelector(".ms-search");
    const txtEl   = trigger.querySelector(".ms-trigger-text");

    const allValues = () => ms.items.map((i) => i.value);
    const effective = () => (ms.allMode ? new Set(allValues()) : ms.selected);
    function syncAllMode() { const a = allValues(); ms.allMode = a.length > 0 && a.every((v) => ms.selected.has(v)); }

    ms.isAll = () => ms.allMode;
    ms.has   = (v) => effective().has(v);
    ms.values = () => Array.from(effective());
    ms.snapshot = () => ({ all: ms.allMode, vals: Array.from(ms.selected) });

    function updateSummary() {
      trigger.classList.toggle("ms-filtered", !ms.allMode);
      if (ms.allMode) { txtEl.textContent = summaryAll; return; }
      const vals = Array.from(ms.selected);
      if (!vals.length) { txtEl.textContent = "None"; return; }
      if (vals.length === 1) {
        const it = ms.items.find((i) => i.value === vals[0]);
        txtEl.textContent = it ? it.label : vals[0]; return;
      }
      txtEl.textContent = vals.length + " " + noun;
    }
    function renderList() {
      listEl.innerHTML = "";
      const q = (ms.query || "").toLowerCase();
      const eff = effective();
      ms.items.forEach((it) => {
        if (q && !it.label.toLowerCase().includes(q)) return;
        const row = el("button", "ms-option" + (eff.has(it.value) ? " on" : ""));
        row.type = "button";
        const dot = it.dot ? '<span class="ms-dot" style="background:' + it.dot + '"></span>' : "";
        row.innerHTML = '<span class="ms-check" aria-hidden="true"></span><span class="ms-opt-label">' + dot + '</span>';
        row.querySelector(".ms-opt-label").appendChild(document.createTextNode(it.label));
        row.onclick = (e) => { e.stopPropagation(); toggle(it.value); };
        listEl.append(row);
      });
    }
    function refresh() { updateSummary(); renderList(); }
    function toggle(v) {
      if (ms.allMode) { ms.selected = new Set(allValues()); ms.allMode = false; }
      ms.selected.has(v) ? ms.selected.delete(v) : ms.selected.add(v);
      syncAllMode(); refresh(); ms.onChange();
    }

    ms.selectAll = () => { ms.selected = new Set(allValues()); ms.allMode = true; refresh(); ms.onChange(); };
    ms.clear     = () => { ms.selected = new Set(); ms.allMode = false; refresh(); ms.onChange(); };
    ms.setOnly   = (v) => { ms.selected = new Set([v]); syncAllMode(); refresh(); ms.onChange(); };
    ms.reset     = () => { ms.selected = new Set(allValues()); ms.allMode = true; refresh(); };
    ms.setItems  = (items) => {
      const wasAll = ms.allMode;
      ms.items = (items || []).slice();
      if (wasAll) ms.selected = new Set(allValues());
      else ms.selected = new Set(Array.from(ms.selected).filter((v) => allValues().includes(v)));
      syncAllMode(); refresh();
    };
    ms.restore = (saved) => {
      if (!saved || saved.all) { ms.selected = new Set(allValues()); ms.allMode = true; }
      else { ms.selected = new Set((saved.vals || []).filter((v) => allValues().includes(v))); syncAllMode(); }
      refresh();
    };

    const openMenu  = () => { panel.hidden = false; ms.open = true; mount.classList.add("ms-open"); OPEN_MENUS.add(ms); if (search) { search.value = ms.query; setTimeout(() => search.focus(), 10); } };
    ms.close = () => { panel.hidden = true; ms.open = false; mount.classList.remove("ms-open"); OPEN_MENUS.delete(ms); };

    trigger.onclick = (e) => {
      e.stopPropagation();
      if (ms.open) { ms.close(); return; }
      OPEN_MENUS.forEach((m) => { if (m !== ms) m.close(); });
      openMenu();
    };
    mount.querySelectorAll(".ms-act").forEach((b) => {
      b.onclick = (e) => { e.stopPropagation(); b.dataset.act === "all" ? ms.selectAll() : ms.clear(); };
    });
    if (search) search.oninput = (e) => { ms.query = e.target.value; renderList(); };

    ms.selected = new Set(allValues()); ms.allMode = true;
    refresh();
    return ms;
  }

  // Derive the legacy SCOPE string from the scope multi-select so every
  // downstream metric/tier calculation keeps working unchanged.
  function applyScopeFromMs() {
    if (!msScope) return;
    const v = msScope.values();
    const a = v.includes("active"), i = v.includes("inactive");
    SCOPE = (a && i) || (!a && !i) ? "all" : (a ? "active" : "inactive");
  }
  // ---- Linked Active/Inactive scope (Customers "Recipe scope" <-> Recipes "State") ----
  // These two pickers represent the same active/inactive concept, so a change in
  // one menu is mirrored to the other and persisted as a single shared selection.
  let SYNCING_SCOPE = false;
  function msSetSelection(ms, vals, allVals) {
    if (!ms) return;
    const all = allVals.length > 0 && allVals.every((v) => vals.includes(v));
    ms.restore({ all, vals });
  }
  function syncScopeState(source) {
    if (SYNCING_SCOPE || !msScope || !msState) return;
    SYNCING_SCOPE = true;
    try {
      if (source === "state") {
        const vals = [];
        if (msState.has("active")) vals.push("active");
        if (msState.has("inactive")) vals.push("inactive");
        msSetSelection(msScope, vals, ["active", "inactive"]);
        applyScopeFromMs();
      } else {
        const vals = [];
        if (msScope.has("active")) vals.push("active");
        if (msScope.has("inactive")) vals.push("inactive");
        if (msState.has("platform")) vals.push("platform");
        msSetSelection(msState, vals, ["active", "inactive", "platform"]);
      }
    } finally { SYNCING_SCOPE = false; }
    savePrefs();
  }
  // Keep both Job-window controls (Customers + Recipes) visually in lock-step.
  function syncJobWindowControls(days) {
    const jw = $("#job-window"); if (jw) jw.value = String(days);
    const rjw = $("#r-job-window"); if (rjw) rjw.value = String(days);
  }
  const esc = (s) => (s == null ? "" : String(s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])));
  const fmtTime = (iso) => {
    if (!iso) return "—";
    const d = new Date(iso);
    return isNaN(d) ? iso : d.toLocaleString();
  };
  const fmtDate = (iso) => {
    if (!iso) return "—";
    const d = new Date(iso);
    return isNaN(d) ? iso : d.toLocaleDateString();
  };
  const ago = (iso) => {
    if (!iso) return "never";
    // Workato sometimes returns last_run_at as a Unix timestamp (integer seconds).
    // new Date(seconds) would misinterpret them as milliseconds and land near epoch.
    let d;
    if (typeof iso === "number") {
      d = new Date(iso < 1e10 ? iso * 1000 : iso);
    } else {
      d = new Date(iso);
    }
    if (isNaN(d)) return String(iso);
    const s = Math.round((Date.now() - d.getTime()) / 1000);
    if (s < 0) return "just now";
    if (s < 60) return s + "s ago";
    if (s < 3600) return Math.round(s / 60) + "m ago";
    if (s < 86400) return Math.round(s / 3600) + "h ago";
    return Math.round(s / 86400) + "d ago";
  };
  // Like ago() but returns a <td> with the full date as a hover tooltip.
  const agoCell = (iso, cls) => {
    const rel = ago(iso);
    if (!iso || rel === "never") return `<td class="muted small">never</td>`;
    let d;
    if (typeof iso === "number") {
      d = new Date(iso < 1e10 ? iso * 1000 : iso);
    } else {
      d = new Date(iso);
    }
    const full = isNaN(d) ? "" : d.toLocaleString();
    const clsAttr = cls ? ` class="${esc(cls)}"` : ' class="muted small"';
    return `<td${clsAttr} title="${esc(full)}">${esc(rel)}</td>`;
  };
  const num = (n) => (n == null ? "—" : Number(n).toLocaleString());
  const pct = (n) => (n == null ? "—" : n.toFixed(1) + "%");

  // ---- scope-aware job stats --------------------------------------------
  // Returns the job-count block for a given scope (all | active | inactive).
  // The active-recipe scope now drives EVERYTHING downstream on the main screen:
  // metrics, tiers, the overall-customer category, summary counts and insights.
  function scopeStats(ws, scope) {
    const recs = ws.recipes || {};
    if (scope === "active") {
      const a = recs.active || {};
      return {
        failed: a.failed_jobs || 0, succeeded: a.succeeded_jobs || 0,
        total: a.total_jobs || 0, tasks: a.lifetime_tasks || 0,
        rate: a.failure_rate, recipeCount: a.recipe_count || 0,
        runningCount: a.recipe_count || 0, totalCount: a.recipe_count || 0, label: "active",
      };
    }
    if (scope === "inactive") {
      const i = recs.inactive || {};
      return {
        failed: i.failed_jobs || 0, succeeded: i.succeeded_jobs || 0,
        total: i.total_jobs || 0, tasks: i.lifetime_tasks || 0,
        rate: i.failure_rate, recipeCount: i.recipe_count || 0,
        runningCount: 0, totalCount: i.recipe_count || 0, label: "inactive",
      };
    }
    return {
      failed: recs.total_failed_jobs || 0, succeeded: recs.total_succeeded_jobs || 0,
      total: recs.total_jobs || ((recs.total_failed_jobs || 0) + (recs.total_succeeded_jobs || 0)),
      tasks: recs.total_lifetime_tasks || 0, rate: recs.workspace_failure_rate,
      recipeCount: recs.total || 0, runningCount: recs.running || 0,
      totalCount: recs.total || 0, label: "all",
    };
  }

  // Main-screen helper bound to the global SCOPE (active-recipe) filter.
  function scopedStats(ws) { return scopeStats(ws, SCOPE); }

  // ---- tier system -------------------------------------------------------
  function getThresholds() {
    return {
      major: Number(SETTINGS.threshold_major ?? 50),
      attention: Number(SETTINGS.threshold_attention ?? 10),
      minor: Number(SETTINGS.threshold_minor ?? 1),
    };
  }

  function recipeTier(failRate, thresholds) {
    if (failRate == null) return "healthy";
    const t = thresholds || getThresholds();
    if (failRate >= t.major) return "major";
    if (failRate >= t.attention) return "attention";
    if (failRate >= t.minor) return "minor";
    return "healthy";
  }

  // The overall-customer category. Scope-aware: when the Active-recipe filter is
  // set to active/inactive, the failure rate that drives the tier comes from that
  // subset, so the category reflects exactly what you're scoped to.
  // Bad-connection severity rolled up across a workspace. The backend tags each
  // unhealthy connection major/attention/minor based on the recipes that depend
  // on it; we fall back to "attention" for older snapshots without that tag.
  function connSeverities(conns) {
    const c = { major: 0, attention: 0, minor: 0 };
    ((conns || {}).unhealthy || []).forEach((x) => {
      const k = x.severity || "attention";
      c[k] = (c[k] || 0) + 1;
    });
    return c;
  }

  function workspaceTier(ws, thresholds, scope) {
    const t = thresholds || getThresholds();
    if (!ws.workspace && (ws.errors || []).length) return "major";

    const sc = scope || SCOPE;
    const recs = ws.recipes || {};
    const conns = ws.connections || {};
    const cs = connSeverities(conns);
    const slug = ws.slug;

    const allWf = recs.with_failures || [];
    const allPs = recs.platform_stopped || [];
    const filteredWf = allWf.filter(r => !isOverridden(slug, r.id));
    const filteredPs = allPs.filter(r => !isOverridden(slug, r.id));
    const hasOverrides = filteredWf.length < allWf.length || filteredPs.length < allPs.length;

    let failRate, platStopped;
    if (hasOverrides) {
      const scopedWf = filteredWf.filter(r => sc === "active" ? r.active : sc === "inactive" ? !r.active : true);
      let failed = 0, succeeded = 0;
      scopedWf.forEach(r => { failed += r.job_failed_count || 0; succeeded += r.job_succeeded_count || 0; });
      const total = failed + succeeded;
      failRate = total > 0 ? (failed / total) * 100 : null;
      platStopped = filteredPs.length;
    } else {
      failRate = scopeStats(ws, sc).rate;
      platStopped = allPs.length;
    }

    if (failRate != null && failRate >= t.major) return "major";
    // Major bad connections sit on active recipes averaging ≥1 job/day — promote to major
    // unless we are scoped purely to inactive recipes.
    if (sc !== "inactive" && cs.major > 0) return "major";
    // Platform-stopped recipes are inactive by definition.
    if (sc !== "active" && platStopped > 0) return "attention";
    // Attention-tier bad connections hit active-but-quiet recipes.
    if (sc !== "inactive" && cs.attention > 0) return "attention";
    if (failRate != null && failRate >= t.attention) return "attention";
    if (failRate != null && failRate >= t.minor) return "minor";
    // Minor bad connections only hold on stopped recipes — surfaced under all/inactive.
    if (sc !== "active" && cs.minor > 0) return "minor";
    if ((ws.errors || []).length) return "minor";
    return "healthy";
  }

  const TIER_LABEL = { major: "Major", attention: "Needs Attention", minor: "Minor", healthy: "Healthy" };
  const TIER_ORDER = { major: 0, attention: 1, minor: 2, healthy: 3 };
  const TIER_ICON  = { major: "🔴", attention: "🟠", minor: "🟡", healthy: "🟢" };
  const TIER_COLOR = { major: "var(--major)", attention: "var(--attention)", minor: "var(--minor)", healthy: "var(--ok)" };

  // ---- insight text -------------------------------------------------------
  function workspaceInsight(ws, tier) {
    const st = scopedStats(ws);
    const scopeNote = st.label === "all" ? "" : ` (${st.label} recipes)`;
    const fr = st.rate;
    const total = st.failed;
    const succeeded = st.succeeded;

    if (tier === "healthy") {
      if (total === 0 && succeeded > 0) return `All jobs succeeding${scopeNote} — looking good.`;
      if (total === 0) return `No job data yet${scopeNote}.`;
      return "All clear.";
    }
    if (tier === "major") {
      if (fr != null && fr >= 50) return `${fr.toFixed(1)}% failure rate${scopeNote} — needs immediate attention.`;
      return "Critical issues present.";
    }
    if (tier === "attention") {
      if (fr != null && fr < 10 && total > 0)
        return `Low rate (${fr.toFixed(1)}%)${scopeNote} but issues present — review recommended.`;
      if (fr != null) return `${fr.toFixed(1)}% failure rate${scopeNote} — worth reviewing.`;
      return "Issues detected.";
    }
    if (tier === "minor") {
      if (fr != null && fr < 5 && succeeded > 500)
        return `${fr.toFixed(1)}% failure rate${scopeNote} with high volume — cleanup candidate.`;
      if (fr != null) return `${fr.toFixed(1)}% failure rate${scopeNote} — minor issues.`;
      return "Minor issues.";
    }
    return "";
  }

  // Explain WHY a workspace carries its current tier — the "master flag" reason
  // surfaced as a notice flag inside the detail modal. Mirrors workspaceTier's
  // ordering so the headline always matches the badge.
  function statusReason(ws, tier, scope) {
    const t = getThresholds();
    const sc = scope || SCOPE;
    const recs = ws.recipes || {};
    const conns = ws.connections || {};
    const st = scopeStats(ws, sc);
    const fr = st.rate;
    const cs = connSeverities(conns);
    const platStopped = (recs.platform_stopped || []).filter(r => !isOverridden(ws.slug, r.id)).length;
    const badConns = (conns.unhealthy || []).length;
    const errs = ws.errors || [];
    const label = TIER_LABEL[tier];

    const connLead = (sev) => {
      const list = (conns.unhealthy || []).filter((x) => (x.severity || "attention") === sev);
      if (!list.length) return null;
      const extra = list.length > 1 ? ` (+${list.length - 1} more)` : "";
      return `${list.length} connection${list.length > 1 ? "s" : ""} expired / invalid — ${esc(list[0].name)}${extra}`;
    };

    if (tier === "healthy") {
      const body = (st.failed === 0 && st.succeeded > 0)
        ? "All jobs succeeding and every connection authorized — no action needed."
        : (badConns ? "Connections need a refresh, but no active recipe is affected." : "No failures detected and all connections authorized.");
      return { tier, label, body, factors: [] };
    }
    if (errs.length && !ws.workspace) {
      return { tier, label, body: `Workspace check failed: ${esc(errs[0])}`, factors: [] };
    }

    let body;
    let typeLabel = "";
    if (fr != null && fr >= t.major) {
      body = `Failure rate <strong>${pct(fr)}</strong> — at or above the major threshold (${t.major}%).`;
      typeLabel = "RECIPE ERRORS";
    } else if (sc !== "inactive" && cs.major > 0) {
      body = `${connLead("major")} on an active recipe averaging ≥1 job/day — connections failed.`;
      typeLabel = "CONNECTION";
    } else if (sc !== "active" && platStopped > 0) {
      body = `<strong>${platStopped}</strong> recipe${platStopped > 1 ? "s" : ""} platform-stopped by Workato.`;
      typeLabel = "RECIPE ERRORS";
    } else if (sc !== "inactive" && cs.attention > 0) {
      body = `${connLead("attention")} on an active recipe below ≥1 job/day — needs attention.`;
      typeLabel = "CONNECTION";
    } else if (fr != null && fr >= t.attention) {
      body = `Failure rate <strong>${pct(fr)}</strong> — above the attention threshold (${t.attention}%).`;
      typeLabel = "RECIPE ERRORS";
    } else if (fr != null && fr >= t.minor) {
      body = `Failure rate <strong>${pct(fr)}</strong> — minor failures above ${t.minor}%.`;
      typeLabel = "RECIPE ERRORS";
    } else if (sc !== "active" && cs.minor > 0) {
      body = `${connLead("minor")} — an outdated connection held on a stopped recipe.`;
      typeLabel = "CONNECTION";
    } else if (errs.length) {
      body = `Collector reported: ${esc(errs[0])}`;
    } else {
      body = esc(workspaceInsight(ws, tier));
    }

    const factors = [];
    if (fr != null && fr >= t.minor && !/Failure rate/.test(body)) factors.push(`failure rate ${pct(fr)}`);
    if (platStopped > 0 && !/platform-stopped/.test(body)) factors.push(`${platStopped} platform-stopped`);
    if (badConns > 0 && !/connection/.test(body)) factors.push(`${badConns} bad connection${badConns > 1 ? "s" : ""}`);
    return { tier, label, body, factors, typeLabel };
  }

  // ---- sorting ------------------------------------------------------------
  function sortWorkspaces(workspaces) {
    const t = getThresholds();
    return [...workspaces].sort((a, b) => {
      if (SORT_BY === "tier") {
        const ta = TIER_ORDER[workspaceTier(a, t)];
        const tb = TIER_ORDER[workspaceTier(b, t)];
        if (ta !== tb) return ta - tb;
        return (a.display_name || "").localeCompare(b.display_name || "");
      }
      if (SORT_BY === "name") {
        return (a.display_name || "").localeCompare(b.display_name || "");
      }
      if (SORT_BY === "failrate") {
        const fa = scopedStats(a).rate ?? -1;
        const fb = scopedStats(b).rate ?? -1;
        return fb - fa;
      }
      if (SORT_BY === "failjobs") {
        return scopedStats(b).failed - scopedStats(a).failed;
      }
      if (SORT_BY === "totaljobs") {
        return scopedStats(b).total - scopedStats(a).total;
      }
      if (SORT_BY === "activity") {
        const fa = (a.recipes || {}).last_activity_at || "";
        const fb = (b.recipes || {}).last_activity_at || "";
        return fb.localeCompare(fa);
      }
      return 0;
    });
  }

  // ---- data fetch --------------------------------------------------------
  async function fetchHealth() {
    try {
      const r = await fetch("/api/health");
      LATEST = await r.json();
      render();
    } catch (e) {
      console.error("fetchHealth failed", e);
    }
  }

  async function fetchSettings() {
    try {
      const r = await fetch("/api/settings");
      SETTINGS = await r.json();
    } catch (e) {
      console.error("fetchSettings failed", e);
    }
  }

  // ---- rendering ---------------------------------------------------------
  function render() {
    if (!LATEST) return;
    const meta = LATEST.meta || {};

    const pill = $("#poll-status");
    if (meta.polling_now) {
      pill.textContent = "polling…";
      pill.classList.add("live");
      pill.classList.remove("idle");
    } else {
      pill.textContent = "live";
      pill.classList.add("live");
      pill.classList.remove("idle");
    }
    $("#last-poll").textContent = "polled " + ago(meta.last_poll_finished) +
      " · " + (meta.poll_count || 0) + " cycles";

    if (meta.last_poll_finished) {
      const base = new Date(meta.last_poll_finished).getTime();
      nextPollAt = base + (meta.poll_interval_seconds || 300) * 1000;
    }

    // Sync both job-window controls with the backend value (without firing change).
    const jw = $("#job-window");
    if (meta.lookback_days != null && document.activeElement !== jw && document.activeElement !== $("#r-job-window")) {
      syncJobWindowControls(meta.lookback_days);
    }

    populateDcFilter(LATEST.workspaces || []);
    renderSummary(LATEST.workspaces || [], meta);
    renderGrid(LATEST.workspaces || []);
    if (ACTIVE_TAB === "recipes") renderRecipesView();
  }

  function populateDcFilter(workspaces) {
    if (!msDc) return;
    const present = new Set();
    workspaces.forEach((ws) => { if (ws) present.add(dcLabel(ws.host)); });
    const items = Array.from(present).sort().map((dc) => ({ value: dc, label: dc }));
    const sig = items.map((i) => i.value).join(",");
    if (sig !== msDc._sig) { msDc._sig = sig; msDc.setItems(items); }
    if (msDc._pending) { msDc.restore(msDc._pending); msDc._pending = null; }
  }

  function renderSummary(workspaces, meta) {
    const s = $("#summary");
    s.innerHTML = "";
    const t = getThresholds();

    // Tier distribution is computed over ALL workspaces so the clickable
    // category cards always show the full overall-customer-health picture
    // (they're the selector). Scope-aware so they track the Active-recipe filter.
    const tiers = { major: 0, attention: 0, minor: 0, healthy: 0 };
    workspaces.forEach((ws) => {
      if (!ws) return;
      tiers[workspaceTier(ws, t)] = (tiers[workspaceTier(ws, t)] || 0) + 1;
    });

    // Job metrics, by contrast, reflect the CURRENTLY FILTERED set (category /
    // data center / search / issues-only) AND the active-recipe scope — so the
    // job counts on the main screen actually respond to the filters.
    const shown = workspaces.filter(passesFilters);
    let totalFailed = 0, totalSucceeded = 0, totalBadConns = 0, totalRunning = 0, totalRecipes = 0;
    shown.forEach((ws) => {
      const st = scopedStats(ws);
      totalFailed    += st.failed;
      totalSucceeded += st.succeeded;
      totalBadConns  += ((ws.connections || {}).unhealthy || []).length;
      totalRunning   += st.runningCount;
      totalRecipes   += st.totalCount;
    });
    const totalJobs = totalFailed + totalSucceeded;
    const scopeSuffix = SCOPE === "all" ? "" : ` (${SCOPE})`;

    // Clickable tier cards act as the overall-customer category filter.
    const cards = [
      { num: shown.length, lbl: "Workspaces", cls: "", cat: "all" },
      { num: tiers.major,     lbl: "Major",          cls: tiers.major     ? "major"   : "", cat: "major" },
      { num: tiers.attention, lbl: "Needs Attention",cls: tiers.attention ? "attention": "", cat: "attention" },
      { num: tiers.minor,     lbl: "Minor",          cls: tiers.minor     ? "minor"   : "", cat: "minor" },
      { num: tiers.healthy,   lbl: "Healthy",        cls: "healthy", cat: "healthy" },
      { num: totalJobs,       lbl: "Total Jobs" + scopeSuffix,     cls: "" },
      { num: totalFailed,     lbl: "Failed Jobs" + scopeSuffix,    cls: totalFailed     ? "major"   : "" },
      { num: totalBadConns,   lbl: "Bad Connections",cls: totalBadConns   ? "attention": "" },
      { num: `${totalRunning}`, lbl: "Recipes Running", cls: "", raw: true },
    ];
    cards.forEach((c) => {
      const active = c.cat && c.cat === CATEGORY;
      const n = el("div", "stat " + c.cls + (c.cat ? " clickable" : "") + (active ? " active" : ""));
      const numEl = el("div", "num", c.raw ? esc(c.num) : num(c.num));
      n.append(numEl, el("div", "lbl", c.lbl));
      if (c.cat) {
        n.title = c.cat === "all" ? "Show all" : "Filter to " + TIER_LABEL[c.cat];
        n.onclick = () => { setCategory(CATEGORY === c.cat && c.cat !== "all" ? "all" : c.cat); };
      }
      s.append(n);
    });

    if (meta.errors && meta.errors.length) {
      const e = el("div", "stat major setup-err");
      e.append(el("div", "num", "!"), el("div", "lbl", esc(meta.errors[0])));
      e.title = "Click Validate to diagnose";
      e.onclick = openValidate;
      s.append(e);
    }
  }

  // ---- grid / list / compact rendering -----------------------------------
  function passesFilters(ws) {
    if (!ws) return false;
    const t = getThresholds();
    const filter = ($("#filter").value || "").toLowerCase();
    const name = (ws.display_name || ws.slug || "").toLowerCase();
    if (filter && !name.includes(filter)) return false;
    const tier = workspaceTier(ws, t);
    if (CATEGORY !== "all" && tier !== CATEGORY) return false;
    if (msDc && !msDc.isAll() && !msDc.has(dcLabel(ws.host))) return false;
    return true;
  }

  function renderGrid(workspaces) {
    const grid = $("#grid");
    grid.className = `grid view-${VIEW_MODE}`;
    grid.innerHTML = "";

    const filtered = workspaces.filter(passesFilters);
    const sorted = sortWorkspaces(filtered);

    if (VIEW_MODE === "list") {
      grid.append(buildListTable(sorted));
    } else {
      sorted.forEach((ws) => {
        grid.append(VIEW_MODE === "compact" ? buildCompactCard(ws) : buildCard(ws));
      });
    }

    // filter count readout
    const total = workspaces.filter(Boolean).length;
    const fc = $("#filter-count");
    if (fc) fc.textContent = sorted.length === total ? `${total} workspaces` : `${sorted.length} of ${total} shown`;

    const note = $("#empty-note");
    if (sorted.length === 0) {
      note.hidden = false;
      note.textContent = total
        ? "No workspaces match the current filters."
        : "No workspaces yet — waiting for the first poll, or no tokens found in .env. Click Validate to diagnose.";
    } else {
      note.hidden = true;
    }
  }

  // ---- Grid card ---------------------------------------------------------
  function buildCard(ws) {
    const t = getThresholds();
    const tier = workspaceTier(ws, t);
    const card = el("div", `card tier-${tier}`);
    card.onclick = () => openModal(ws);

    const recipes = ws.recipes || {};
    const conns   = ws.connections || {};
    const st      = scopedStats(ws);
    const fr      = st.rate;
    const badConns = (conns.unhealthy || []).length;

    // Head
    const head = el("div", "card-head");
    const left = el("div", "card-head-left");
    left.append(el("h3", null, esc(ws.display_name || ws.slug)));
    head.append(left);
    head.append(el("span", `badge tier-${tier}`, TIER_LABEL[tier]));
    card.append(head);

    // Metrics row — full job counts (scope-aware)
    const metrics = el("div", "metrics metrics-4");
    metrics.append(metricEl(`${num(recipes.running)}`, "recipes run", ""));
    metrics.append(metricEl(num(st.total), SCOPE === "all" ? "total jobs" : st.label + " jobs", ""));
    metrics.append(metricEl(num(st.failed), "failed jobs", st.failed > 0 ? "tier-text-major" : ""));
    metrics.append(metricEl(fr != null ? pct(fr) : "—", "fail rate", fr == null ? "" : tierClass(recipeTier(fr, t))));
    card.append(metrics);

    // Failure rate bar
    if (fr != null && fr > 0) {
      const barWrap = el("div", "fr-bar-wrap");
      const bar = el("div", `fr-bar tier-${recipeTier(fr, t)}`);
      bar.style.width = Math.min(fr, 100) + "%";
      barWrap.append(bar);
      card.append(barWrap);
    }

    // Status reason note — mirrors the detail modal's master flag/reason
    {
      const reason = statusReason(ws, tier, SCOPE);
      const note = el("div", `card-status-note card-status-note-${reason.tier}`);
      const factorsHtml = (reason.factors && reason.factors.length)
        ? ` <span class="csn-factors">· also ${reason.factors.map(esc).join(" · ")}</span>` : "";
      const reasonDisplayLabel = reason.typeLabel ? `Reason: ${reason.typeLabel}` : "Reason";
      note.innerHTML =
        `<span class="csn-label">${TIER_ICON[reason.tier]} ${reasonDisplayLabel}:</span>` +
        `<span class="csn-body">${reason.body}${factorsHtml}</span>`;
      card.append(note);
    }

    if ((ws.errors || []).length && !ws.workspace) {
      const ul = el("ul", "issues");
      ul.append(el("li", "err", esc(ws.errors[0])));
      card.append(ul);
    }

    // Footer
    const foot = el("div", "card-foot");
    foot.append(
      el("span", null, "checked " + ago(ws.collected_at) + (ws.duration_sec ? ` (${ws.duration_sec}s)` : ""))
    );
    card.append(foot);
    return card;
  }

  // ---- Compact card -------------------------------------------------------
  function buildCompactCard(ws) {
    const t = getThresholds();
    const tier = workspaceTier(ws, t);
    const card = el("div", `card-compact tier-${tier}`);
    card.onclick = () => openModal(ws);

    const recipes = ws.recipes || {};
    const conns   = ws.connections || {};
    const st      = scopedStats(ws);
    const fr      = st.rate;
    const badConns = (conns.unhealthy || []).length;

    card.append(el("div", "compact-name", esc(ws.display_name || ws.slug)));
    const row1 = el("div", "compact-row");
    row1.append(el("span", `badge tier-${tier}`, TIER_LABEL[tier]));
    if (fr != null) row1.append(el("span", `compact-fr tier-text-${tier}`, pct(fr)));
    card.append(row1);

    const row2 = el("div", "compact-stats");
    row2.innerHTML = `${num(recipes.running)} run · ${num(st.total)} jobs` +
      (st.failed > 0 ? ` · <span class="tier-text-major">${num(st.failed)} fail</span>` : "") +
      (badConns > 0 ? ` · <span class="tier-text-attention">${badConns} bad</span>` : "");
    card.append(row2);
    return card;
  }

  // ---- List table ---------------------------------------------------------
  function buildListTable(workspaces) {
    const t = getThresholds();
    const wrap = el("div", "list-wrap");
    const table = el("table", "list-table");
    const thead = el("thead");
    const trh = el("tr");
    ["Tier", "Workspace", "DC", "Active", "Inactive", "Total", "Total Jobs", "Fail Rate", "Failed", "Succeeded", "Bad Conns", "Last Activity"].forEach((h) => {
      trh.append(el("th", null, h));
    });
    thead.append(trh);
    table.append(thead);

    const tbody = el("tbody");
    workspaces.forEach((ws) => {
      const tier = workspaceTier(ws, t);
      const recipes = ws.recipes || {};
      const conns   = ws.connections || {};
      const st      = scopedStats(ws);
      const fr      = st.rate;
      const badConns = (conns.unhealthy || []).length;
      const a = recipes.active || {}, i = recipes.inactive || {};

      const tr = el("tr", `list-row tier-row-${tier}`);
      tr.onclick = () => openModal(ws);
      tr.title = "Click for details";

      const tierTd = el("td");
      tierTd.append(el("span", `badge tier-${tier}`, TIER_LABEL[tier]));
      const nameTd = el("td", "list-name", esc(ws.display_name || ws.slug));
      const dcTd = el("td", "list-dc");
      dcTd.innerHTML = `<span class="dc-badge">${esc(dcLabel(ws.host) || "US")}</span>`;

      const frTd = el("td", fr != null ? `tier-text-${recipeTier(fr, t)}` : "");
      if (fr != null) {
        frTd.innerHTML = `<span class="fr-inline">${pct(fr)}</span>
          <div class="fr-bar-wrap fr-mini"><div class="fr-bar tier-${recipeTier(fr, t)}" style="width:${Math.min(fr, 100)}%"></div></div>`;
      } else { frTd.textContent = "—"; }

      [
        tierTd, nameTd, dcTd,
        el("td", "rec-active-cell", num(a.recipe_count || 0)),
        el("td", "rec-inactive-cell", num(i.recipe_count || 0)),
        el("td", null, num(recipes.total)),
        el("td", null, num(st.total)),
        frTd,
        el("td", st.failed > 0 ? "tier-text-major" : "", num(st.failed)),
        el("td", null, num(st.succeeded)),
        el("td", badConns > 0 ? "tier-text-attention" : "", num(badConns)),
      ].forEach((td) => tr.append(td));
      // Last Activity uses insertAdjacentHTML to render the tooltip <td> from agoCell.
      tr.insertAdjacentHTML("beforeend", agoCell(recipes.last_activity_at));

      tbody.append(tr);
    });
    table.append(tbody);
    wrap.append(table);
    return wrap;
  }

  function metricEl(value, label, cls) {
    const m = el("div", "metric");
    m.append(el("div", "v " + (cls || ""), String(value)), el("div", "k", label));
    return m;
  }

  function tierClass(tier) { return `tier-text-${tier}`; }

  // Data-center short code from host URL
  function dcLabel(host) {
    if (!host) return "US";
    const map = {
      "eu.workato.com": "EU", "jp.workato.com": "JP", "sg.workato.com": "SG",
      "au.workato.com": "AU", "il.workato.com": "IL", "kr.workato.com": "KR",
      "workatoapp.cn": "CN", "trial.workato.com": "TRIAL", "www.workato.com": "US",
    };
    for (const [key, val] of Object.entries(map)) {
      if (host.includes(key)) return val;
    }
    return "US";
  }

  // ---- detail modal -------------------------------------------------------
  let MODAL_WS = null;
  // Per-customer filter state. Scoped to the open pop-up ONLY and reset on open,
  // so "the way I have it filtered" lasts just for the duration I'm in the window.
  let MODAL_SCOPE = "all";       // all | active | inactive
  let MODAL_SEVERITY = "all";    // all | major | attention | minor | healthy
  let MODAL_WINDOW = 0;          // days; 0 = all time

  // Does a recipe pass the modal's active-recipe + severity filters?
  function modalRecipePass(active, failRate, t) {
    if (MODAL_SCOPE === "active" && !active) return false;
    if (MODAL_SCOPE === "inactive" && active) return false;
    if (MODAL_SEVERITY !== "all" && recipeTier(failRate, t) !== MODAL_SEVERITY) return false;
    return true;
  }
  // Is a job's start time inside the modal's time-frame window? (client-side only)
  function withinModalWindow(iso) {
    if (!MODAL_WINDOW) return true;          // all time
    if (!iso) return false;
    const ts = new Date(iso).getTime();
    if (isNaN(ts)) return true;
    return ts >= Date.now() - MODAL_WINDOW * 86400000;
  }

  // ---- Resizable detail modals — persist a unique size per modal type ----
  function applyModalScale(inner, w) {
    if (!inner) return;
    var width = w || inner.offsetWidth || 860;
    var s = Math.max(0.85, Math.min(1.5, width / 860));
    inner.style.setProperty("--ms", s.toFixed(3));
  }
  function applyModalSize(modalEl, key) {
    const inner = modalEl && modalEl.querySelector(".modal-inner");
    if (!inner) return;
    let w = 0;
    try {
      const s = JSON.parse(localStorage.getItem(key) || "null");
      if (s && s.w) { inner.style.width = s.w + "px"; w = s.w; }
      if (s && s.h) inner.style.height = s.h + "px";
    } catch (e) {}
    applyModalScale(inner, w || 860);
  }
  // Custom, discoverable drag handle (bottom-right). Each modal stores its own size.
  function setupModalResize(modalEl, key) {
    const inner = modalEl && modalEl.querySelector(".modal-inner");
    if (!inner || inner.querySelector(".modal-resize-handle")) return;
    const handle = document.createElement("div");
    handle.className = "modal-resize-handle";
    handle.title = "Drag to resize";
    handle.innerHTML = '<svg width="15" height="15" viewBox="0 0 15 15" aria-hidden="true"><path d="M14 6 L6 14 M14 10 L10 14 M14 2 L2 14" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" fill="none"/></svg>';
    inner.appendChild(handle);
    let dragging = false, sx = 0, sy = 0, sw = 0, sh = 0;
    handle.addEventListener("pointerdown", (e) => {
      dragging = true; sx = e.clientX; sy = e.clientY;
      sw = inner.offsetWidth; sh = inner.offsetHeight;
      inner.classList.add("is-resizing");
      try { handle.setPointerCapture(e.pointerId); } catch (_) {}
      e.preventDefault(); e.stopPropagation();
    });
    handle.addEventListener("pointermove", (e) => {
      if (!dragging) return;
      const maxW = window.innerWidth * 0.97, maxH = window.innerHeight * 0.92;
      const w = Math.max(460, Math.min(maxW, sw + (e.clientX - sx)));
      const h = Math.max(320, Math.min(maxH, sh + (e.clientY - sy)));
      inner.style.width = w + "px";
      inner.style.height = h + "px";
      applyModalScale(inner);
    });
    const end = (e) => {
      if (!dragging) return;
      dragging = false;
      inner.classList.remove("is-resizing");
      try { handle.releasePointerCapture(e.pointerId); } catch (_) {}
      localStorage.setItem(key, JSON.stringify({ w: inner.offsetWidth, h: inner.offsetHeight }));
    };
    handle.addEventListener("pointerup", end);
    handle.addEventListener("pointercancel", end);
  }

  function openModal(ws) {
    MODAL_WS = ws;
    // Reset per-customer filters and their controls every time we open.
    MODAL_SCOPE = "all"; MODAL_SEVERITY = "all"; MODAL_WINDOW = 0;
    const sc = $("#m-scope"), wd = $("#m-window"), sv = $("#m-severity");
    if (sc) sc.value = "all";
    if (wd) wd.value = "0";
    if (sv) sv.value = "all";
    renderModalBody();
    applyModalSize($("#modal"), "whd:modalSize:customer");
    $("#modal").hidden = false;
  }

  // Re-render the modal body honouring the per-customer filters. Called on open
  // and on every modal-filter change.
  function renderModalBody() {
    const ws = MODAL_WS;
    if (!ws) return;
    const t = getThresholds();
    const tier  = workspaceTier(ws, t, MODAL_SCOPE);  // header tier tracks the scope
    const recs  = ws.recipes   || {};
    const conns = ws.connections || {};
    const wInfo = ws.workspace || {};
    const sst   = scopeStats(ws, MODAL_SCOPE);        // scoped job stats
    let fr      = sst.rate;

    // ---- Header (tracks active-recipe scope) ----
    $("#modal-title").textContent = ws.display_name || ws.slug;
    $("#modal-tier-dot").style.background = TIER_COLOR[tier];
    $("#modal-tier-dot").style.boxShadow = `0 0 12px ${TIER_COLOR[tier]}`;
    $("#modal-subtitle").innerHTML =
      `<span class="badge tier-${tier}">${TIER_LABEL[tier]}</span>` +
      `<span class="dc-badge">${esc(dcLabel(ws.host))}</span>` +
      (wInfo.plan_id ? `<span class="plan-badge">${esc(wInfo.plan_id)}</span>` : "");

    // Tier-coloured top border on modal
    const modalInner = document.querySelector(".modal-inner");
    if (modalInner) modalInner.setAttribute("data-tier", tier);

    // ---- Filtered collections ----
    const allWf = recs.with_failures || [];
    const wf = allWf.filter((r) => modalRecipePass(r.active, r.failure_rate, t));
    // recipe ids that pass the active+severity filters — used to cross-filter jobs.
    const passIds = new Set(wf.map((r) => r.id));

    const allJobs = ws.failed_jobs || [];
    const jobs = allJobs.filter((j) => {
      if (MODAL_SCOPE === "active" && !j.recipe_active) return false;
      if (MODAL_SCOPE === "inactive" && j.recipe_active) return false;
      if (!withinModalWindow(j.started_at)) return false;
      if (MODAL_SEVERITY !== "all" && !passIds.has(j.recipe_id)) return false;
      return true;
    });

    const health = (ws.recipe_health || []).filter((h) => {
      if (MODAL_SCOPE === "active" && !h.recipe_active) return false;
      if (MODAL_SCOPE === "inactive" && h.recipe_active) return false;
      return true;
    });

    // Platform-stopped recipes are inactive; hide them when scoped to active,
    // or when filtering to low-severity tiers (they're always serious).
    const showPlatform = MODAL_SCOPE !== "active"
      && (MODAL_SEVERITY === "all" || MODAL_SEVERITY === "major" || MODAL_SEVERITY === "attention");
    const platform = showPlatform ? (recs.platform_stopped || []) : [];


    const body = $("#modal-body");
    body.innerHTML = "";

    // Errors only (warnings suppressed — info is surfaced elsewhere)
    (ws.errors || []).forEach((e) => body.append(el("div", "errbox", esc(e))));

    const badConns = (conns.unhealthy || []).length;

    // ---- KPI section + Workspace details side-by-side ----
    // Filtered KPI stats — honour ALL modal filters (scope + window + severity)
    // so the headline counts always agree with the lists shown below them.
    const narrowed = MODAL_SEVERITY !== "all" || MODAL_WINDOW !== 0;
    const vFailed    = narrowed ? (MODAL_WINDOW ? jobs.length : wf.reduce((a, r) => a + (r.job_failed_count || 0), 0)) : sst.failed;
    const vSucceeded = narrowed ? wf.reduce((a, r) => a + (r.job_succeeded_count || 0), 0) : sst.succeeded;
    const vTotal     = narrowed ? (vFailed + vSucceeded) : sst.total;
    const vRate      = narrowed ? (vTotal > 0 ? (vFailed / vTotal) * 100 : (vFailed > 0 ? 100 : 0)) : sst.rate;
    const vTasks     = narrowed ? (wf.reduce((a, r) => a + (r.lifetime_task_count || 0), 0) || null) : sst.tasks;
    fr = vRate;

    const winLbl = MODAL_WINDOW ? `${MODAL_WINDOW}d` : null;
    const scLbl = winLbl || (sst.label === "all" ? "lifetime" : sst.label);
    const recipesCard = narrowed
      ? { val: num(wf.length), lbl: MODAL_SEVERITY !== "all" ? `${TIER_LABEL[MODAL_SEVERITY]} recipes` : "Recipes w/ failures", sub: `of ${num(allWf.length)}` }
      : (MODAL_SCOPE === "all"
        ? { val: num(recs.running), lbl: "Recipes running", sub: `${num(recs.stopped||0)} stopped` }
        : { val: num(sst.recipeCount), lbl: `${MODAL_SCOPE === "active" ? "Active" : "Inactive"} recipes` });

    const kpiSection = el("div", "modal-kpi-section");
    const hasFails = vFailed > 0;

    // ---- Row 1: Spotlight pair — Failure rate (with bar) + Failed jobs ----
    const spotPair = el("div", "kpi-spotlight-pair");

    const rateTile = el("div", "hero-card hero-card-spotlight");
    const rateTierKey = fr != null ? recipeTier(fr, t) : "healthy";
    rateTile.append(el("div", `hero-val ${fr != null ? `tier-text-${rateTierKey}` : ""}`, fr != null ? pct(fr) : "—"));
    rateTile.append(el("div", "hero-lbl", "Failure rate"));
    {
      const barWrap = el("div", "hero-rate-bar");
      const barFill = el("div", `hero-rate-fill tier-fill-${rateTierKey}`);
      barFill.style.width = Math.min(fr || 0, 100) + "%";
      barWrap.append(barFill);
      rateTile.append(barWrap);
    }
    spotPair.append(rateTile);

    const failTile = el("div", "hero-card hero-card-spotlight");
    failTile.append(el("div", `hero-val ${hasFails ? `tier-text-${tier}` : "tier-text-ok"}`, num(vFailed)));
    failTile.append(el("div", "hero-lbl", "Failed jobs"));
    spotPair.append(failTile);

    kpiSection.append(spotPair);

    // ---- Row 2: Recipe tier breakdown (scope-aware, severity-independent) ----
    // Classify recipes-with-failures by tier; everything else rolls up to healthy
    // so the four cards always sum to the workspace's total recipe count.
    const scopeWf = allWf.filter((r) =>
      MODAL_SCOPE === "all" ? true : (MODAL_SCOPE === "active" ? r.active : !r.active));
    const tierCounts = { major: 0, attention: 0, minor: 0, healthy: 0 };
    scopeWf.forEach((r) => { tierCounts[recipeTier(r.failure_rate, t)]++; });
    const totalRecipes = sst.recipeCount || 0;
    const nonHealthy = tierCounts.major + tierCounts.attention + tierCounts.minor;
    tierCounts.healthy = Math.max(0, totalRecipes - nonHealthy);

    const tierRow = el("div", "kpi-tier-row");
    [
      { key: "major",     lbl: "Major recipes" },
      { key: "attention", lbl: "Needs attention" },
      { key: "minor",     lbl: "Minor recipes" },
      { key: "healthy",   lbl: "Healthy recipes" },
    ].forEach(({ key, lbl }) => {
      const active = tierCounts[key] > 0;
      const c = el("div", `hero-card hero-card-sm hero-card-tier tier-card-${key}` + (active ? " is-active" : ""));
      c.append(el("div", `hero-val tier-text-${key === "healthy" ? "healthy" : key}`, num(tierCounts[key])));
      c.append(el("div", "hero-lbl", lbl));
      tierRow.append(c);
    });
    kpiSection.append(tierRow);

    // ---- Row 3: Supporting totals — jobs, tasks, recipes, connections ----
    const taskLbl = (sst.label === "all" && !winLbl) ? "Lifetime tasks" : `Tasks (${scLbl})`;
    const recipesSub = (MODAL_SCOPE === "all" && recs.running != null)
      ? `${num(recs.running)} running` : null;
    const secCards = [
      { val: num(vTotal), lbl: `Total jobs (${scLbl})` },
      { val: vTasks != null ? num(vTasks) : "—", lbl: taskLbl },
      { val: num(totalRecipes), lbl: "Total recipes", sub: recipesSub },
      { val: `${num(conns.healthy)}/${num(conns.total)}`, lbl: "Connections OK", cls: badConns ? `tier-text-${conns.worst_severity || "attention"}` : "tier-text-ok" },
    ];

    const secRow = el("div", "kpi-secondary-row");
    secCards.forEach(({ val, lbl, cls, sub }) => {
      const c = el("div", "hero-card hero-card-sm");
      c.append(el("div", ["hero-val", cls].filter(Boolean).join(" "), val));
      c.append(el("div", "hero-lbl", lbl));
      if (sub) c.append(el("div", "hero-sub", sub));
      secRow.append(c);
    });
    kpiSection.append(secRow);

    // Workspace details sidebar
    const metaSec = el("section", "modal-meta-aside");
    metaSec.append(sectionHead("Workspace details"));
    const kv = el("dl", "kv");
    [
      ["Workspace", wInfo.name],
      ["Plan", wInfo.plan_id || "—"],
      ["Host / DC", `${ws.host || "—"} (${dcLabel(ws.host)})`],
      ["Last activity", fmtTime(recs.last_activity_at)],
      ["Native excluded", ((ws.excluded || {}).recipes || (ws.excluded || {}).connections || (ws.excluded || {}).folders)
        ? `${(ws.excluded).folders||0} folders · ${(ws.excluded).recipes||0} recipes · ${(ws.excluded).connections||0} conns` : "none"],
      ["Data collected", fmtTime(ws.collected_at) + (ws.duration_sec ? ` (${ws.duration_sec}s)` : "")],
    ].forEach(([k, v]) => {
      kv.append(el("dt", null, esc(k)));
      kv.append(el("dd", null, esc(v)));
    });
    metaSec.append(kv);

    // ---- Status reason flag — sits directly under the filters, above the tiles ----
    {
      const reason = statusReason(ws, tier, MODAL_SCOPE);
      const banner = el("div", `modal-status-banner modal-status-banner-${reason.tier}`);
      const factorsHtml = (reason.factors && reason.factors.length)
        ? ` <span class="banner-factors">· also ${reason.factors.map(esc).join(" · ")}</span>` : "";
      const bannerLabel = reason.typeLabel ? `${esc(reason.label)}: ${reason.typeLabel}` : esc(reason.label);
      banner.innerHTML =
        `<span class="banner-label">${TIER_ICON[reason.tier]} ${bannerLabel}</span>` +
        `<span class="banner-body">${reason.body}${factorsHtml}</span>`;
      body.append(banner);
    }

    const heroWrap = el("div", "modal-hero-wrap");
    heroWrap.append(kpiSection);
    heroWrap.append(metaSec);
    body.append(heroWrap);

    // ---- Recipes with failures — expandable rows show inline jobs ----
    if (allWf.length) {
      const s2 = el("section");
      const sub = wf.length === allWf.length
        ? "Click a recipe to see its failed jobs"
        : `Showing ${wf.length} of ${allWf.length} · click a recipe to see its failed jobs`;
      s2.append(sectionHead("Recipes with failures", sub));

      if (!wf.length) {
        s2.append(el("p", "muted small empty-filter", "No recipes match the current filters."));
      } else {
        // Build a job lookup map keyed by recipe id
        const jobsByRecipe = {};
        jobs.forEach((j) => {
          if (!jobsByRecipe[j.recipe_id]) jobsByRecipe[j.recipe_id] = [];
          jobsByRecipe[j.recipe_id].push(j);
        });

        const grouped = { major: [], attention: [], minor: [], healthy: [] };
        wf.forEach((r) => { (grouped[recipeTier(r.failure_rate, t)] || grouped.minor).push(r); });

        ["major", "attention", "minor", "healthy"].forEach((tierKey) => {
          const group = grouped[tierKey];
          if (!group.length) return;
          const gh = el("div", `recipe-group-head tier-${tierKey}`);
          gh.textContent = `${TIER_ICON[tierKey]} ${TIER_LABEL[tierKey]} (${group.length})`;
          s2.append(gh);

          const table = document.createElement("table");
          const thead = document.createElement("thead");
          thead.innerHTML = `<tr><th></th><th>Recipe</th><th>State</th><th>Fail Rate</th><th>Failed</th><th>Succeeded</th><th>Last Run</th><th></th></tr>`;
          table.append(thead);
          const tbody = document.createElement("tbody");

          group.forEach((x) => {
            const rt = recipeTier(x.failure_rate, t);
            const recipeJobs = jobsByRecipe[x.id] || [];
            const hasJobs = recipeJobs.length > 0;

            // Recipe row
            const tr = document.createElement("tr");
            tr.className = "recipe-row" + (hasJobs ? " recipe-row-expandable" : "");
            tr.innerHTML = `
              <td class="expand-arrow">${hasJobs ? "▸" : ""}</td>
              <td class="fw-bold">${esc(x.name)}</td>
              <td>${x.active ? '<span class="rec-flag rec-active">▶ active</span>' : '<span class="rec-flag rec-inactive">■ inactive</span>'}</td>
              <td class="tier-text-${rt} fw-bold">${pct(x.failure_rate)}</td>
              <td class="tier-text-major">${num(x.job_failed_count)}</td>
              <td>${num(x.job_succeeded_count)}</td>
              ${agoCell(x.last_run_at)}
              <td class="dl-cell">
                <button class="dl-btn tool-triage" onclick="event.stopPropagation();dlTriage('${esc(ws.slug)}',${x.id},'${escAttr(x.name)}')" title="Complete triage package — tech + human context">${TRIAGE_ICO} Triage</button>
                <button class="dl-btn" onclick="event.stopPropagation();dlJobs('${esc(ws.slug)}',${x.id},'${escAttr(x.name)}')" title="Download full job reports">⬇ Jobs</button>
                <button class="dl-btn" onclick="event.stopPropagation();dlManifest('${esc(ws.slug)}',${x.id},'${escAttr(x.name)}')" title="Download recipe manifest">⬇ Manifest</button>
              </td>`;
            tr.querySelector(".dl-cell").prepend(overrideToggleBtn(ws.slug, x.id));
            if (isOverridden(ws.slug, x.id)) tr.classList.add("recipe-overridden");
            tbody.append(tr);

            // Expandable jobs detail row
            if (hasJobs) {
              const detailTr = document.createElement("tr");
              detailTr.className = "recipe-jobs-detail-row";
              detailTr.hidden = true;
              const detailTd = document.createElement("td");
              detailTd.colSpan = 8;
              detailTd.className = "recipe-jobs-td";
              detailTd.append(buildTable(
                ["Error Type", "Message", "Started", "Retry?"],
                recipeJobs.map((j) => [
                  `<td><span class="tag">${esc(j.error_type || j.adapter || "—")}</span></td>`,
                  `<td class="tier-text-major msg-cell">${esc((j.message || "").slice(0, 160))}</td>`,
                  `<td class="muted small">${fmtTime(j.started_at)}</td>`,
                  j.is_retry ? '<td class="muted">↩ yes</td>' : "<td>—</td>",
                ])
              ));
              detailTr.append(detailTd);
              tbody.append(detailTr);

              tr.onclick = () => {
                detailTr.hidden = !detailTr.hidden;
                const arrow = tr.querySelector(".expand-arrow");
                if (arrow) arrow.textContent = detailTr.hidden ? "▸" : "▾";
                tr.classList.toggle("recipe-row-open", !detailTr.hidden);
              };
            }
          });

          table.append(tbody);
          s2.append(table);
        });
      }
      body.append(s2);
    }

    // ---- Active vs Inactive breakdown ----
    const a = recs.active || {}, i = recs.inactive || {};
    const splitRows = [];
    if (MODAL_SCOPE !== "inactive") {
      splitRows.push([
        '<td><span class="rec-flag rec-active">▶ Active</span></td>',
        num(a.recipe_count || 0), num(a.total_jobs || 0),
        `<td class="${(a.failed_jobs||0)>0?'tier-text-major':''}">${num(a.failed_jobs || 0)}</td>`,
        num(a.succeeded_jobs || 0),
        `<td class="${a.failure_rate!=null?'tier-text-'+recipeTier(a.failure_rate,t):''} fw-bold">${pct(a.failure_rate)}</td>`,
        num(a.lifetime_tasks || 0),
      ]);
    }
    if (MODAL_SCOPE !== "active") {
      splitRows.push([
        '<td><span class="rec-flag rec-inactive">■ Inactive</span></td>',
        num(i.recipe_count || 0), num(i.total_jobs || 0),
        `<td class="${(i.failed_jobs||0)>0?'tier-text-major':''}">${num(i.failed_jobs || 0)}</td>`,
        num(i.succeeded_jobs || 0),
        `<td class="${i.failure_rate!=null?'tier-text-'+recipeTier(i.failure_rate,t):''} fw-bold">${pct(i.failure_rate)}</td>`,
        num(i.lifetime_tasks || 0),
      ]);
    }
    const split = el("section");
    split.append(sectionHead("Active vs Inactive recipes", "Job counts split by whether the recipe is currently running."));
    split.append(buildTable(
      ["Scope", "Recipes", "Total Jobs", "Failed", "Succeeded", "Fail Rate", "Tasks"], splitRows));
    body.append(split);

    // ---- Connections ----
    const s3 = el("section");
    s3.append(sectionHead(`Connections`, `${num(conns.healthy)} healthy / ${num(conns.total)} total` +
      ((ws.excluded||{}).connections ? ` · ${(ws.excluded).connections} native excluded` : "")));
    if ((conns.unhealthy || []).length) {
      s3.append(buildTable(
        ["Connection", "App", "Severity", "Status", "Detail"],
        conns.unhealthy.map((x) => {
          const sev = x.severity || "attention";
          return [
            esc(x.name),
            `<td><span class="tag">${esc(x.application)}</span></td>`,
            `<td><span class="badge tier-${sev}" title="${escAttr(x.severity_reason || "")}">${TIER_LABEL[sev]}</span></td>`,
            `<td class="tier-text-major">${esc(x.authorization_status || "lost")}</td>`,
            esc(x.severity_reason || x.authorization_error || x.connection_lost_reason || (x.connection_lost_at ? "lost " + fmtTime(x.connection_lost_at) : "")),
          ];
        })
      ));
    } else {
      s3.append(el("p", "ok-note", "✓ All connections authorized."));
    }
    body.append(s3);

    // ---- Platform-stopped recipes ----
    if (platform.length) {
      const sp = el("section");
      sp.append(sectionHead("Platform-stopped recipes", "Recipes Workato halted automatically."));
      sp.append(buildTable(
        ["Recipe", "Reason", "Stopped at"],
        platform.map((x) => [
          esc(x.name),
          `<td class="tier-text-major">${esc(x.reason || x.stop_cause)}</td>`,
          fmtTime(x.stopped_at),
        ])
      ));
      body.append(sp);
    }

    // ---- Recipe health (Perf Copilot, filtered by scope) ----
    if ((ws.recipe_health || []).length && health.length) {
      const s5 = el("section");
      s5.append(sectionHead("Recipe health — Performance Copilot"));
      s5.append(buildTable(
        ["Recipe", "State", "Score", "Scanned at"],
        health.map((h) => {
          const score = h.total_score;
          const cls = score == null ? "" : score >= 85 ? "tier-text-ok" : score >= 60 ? "tier-text-minor" : "tier-text-major";
          return [
            esc(h.recipe_name),
            h.recipe_active
              ? '<td><span class="rec-flag rec-active">▶</span></td>'
              : '<td><span class="rec-flag rec-inactive">■</span></td>',
            `<td class="${cls} fw-bold">${score == null ? "—" : score}</td>`,
            fmtTime(h.completed_at),
          ];
        })
      ));
      body.append(s5);
    }
  }

  function sectionHead(title, sub) {
    const h = el("div", "sec-head");
    h.append(el("h4", null, esc(title)));
    if (sub) h.append(el("span", "sec-sub", sub));
    return h;
  }

  // Global download helpers (called from inline onclick). Files are named after
  // the recipe so they're human-friendly instead of "..._<slug>_<id>.json".
  window.dlJobs = (slug, recipeId, name) => {
    const fn = `${slugifyName(name, "recipe_" + recipeId)}__job-reports.json`;
    triggerDownload(`/api/workspace/${slug}/recipe/${recipeId}/job-reports?name=${encodeURIComponent(name || "")}`, fn);
  };
  window.dlManifest = (slug, recipeId, name) => {
    const fn = `${slugifyName(name, "recipe_" + recipeId)}__manifest.json`;
    triggerDownload(`/api/workspace/${slug}/recipe/${recipeId}/manifest?name=${encodeURIComponent(name || "")}`, fn);
  };
  window.dlBoth = (slug, recipeId, name) => {
    const fn = `${slugifyName(name, "recipe_" + recipeId)}__bundle.zip`;
    triggerDownload(`/api/workspace/${slug}/recipe/${recipeId}/bundle?name=${encodeURIComponent(name || "")}`, fn);
  };
  window.dlTriage = (slug, recipeId, name) => {
    const fn = `${slugifyName(name, "recipe_" + recipeId)}__triage-package.zip`;
    const t = showToast("Building complete triage package… gathering jobs, manifest & context");
    return triggerDownload(`/api/workspace/${slug}/recipe/${recipeId}/triage?name=${encodeURIComponent(name || "")}`, fn)
      .finally(() => hideToast(t));
  };

  function slugifyName(name, fallback) {
    const base = (name == null ? "" : String(name)).trim()
      .replace(/[^A-Za-z0-9 ._-]+/g, "").replace(/\s+/g, "_")
      .replace(/_+/g, "_").replace(/^[._]+|[._]+$/g, "");
    return base.slice(0, 80) || fallback || "recipe";
  }
  function showToast(msg) { const t = el("div", "dash-toast", esc(msg)); document.body.append(t); return t; }
  function hideToast(t) { if (t && t.remove) t.remove(); }

  async function triggerDownload(url, filename) {
    try {
      const r = await fetch(url);
      if (!r.ok) {
        const err = await r.json().catch(() => ({ error: r.statusText }));
        alert(`Download failed: ${err.error || r.statusText}`);
        return;
      }
      const blob = await r.blob();
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = filename;
      a.click();
      URL.revokeObjectURL(a.href);
    } catch (e) {
      alert(`Download error: ${e.message}`);
    }
  }

  function downloadJson(obj, filename) {
    const blob = new Blob([JSON.stringify(obj, null, 2)], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = filename;
    a.click();
    URL.revokeObjectURL(a.href);
  }

  function buildTable(headers, rows) {
    const t = el("table");
    const thead = el("thead");
    const trh = el("tr");
    headers.forEach((h) => trh.append(el("th", null, h)));
    thead.append(trh);
    t.append(thead);
    const tb = el("tbody");
    rows.forEach((cells) => {
      const tr = el("tr");
      cells.forEach((c) => {
        if (typeof c === "string" && c.trim().startsWith("<td")) tr.insertAdjacentHTML("beforeend", c);
        else tr.append(el("td", null, c));
      });
      tb.append(tr);
    });
    t.append(tb);
    return t;
  }

  // ---- validate modal ----------------------------------------------------
  async function openValidate() {
    const body = $("#validate-body");
    body.innerHTML = '<p class="muted">Testing connections…</p>';
    $("#validate-modal").hidden = false;

    try {
      const r = await fetch("/api/validate");
      const data = await r.json();
      body.innerHTML = "";

      if (!data.profiles || !data.profiles.length) {
        body.append(el("div", "errbox",
          `No profiles found in ${esc(data.env_path)}. ` +
          (data.env_exists ? "File exists but contains no WORKATO_TOKEN_* entries." : "File does not exist.") +
          " Copy .env.example to .env and add your tokens."
        ));
        return;
      }

      body.append(el("p", "muted small", `Env file: ${esc(data.env_path)}`));

      const t = el("table", "validate-table");
      const trh = el("tr");
      ["Profile", "Host", "Status", "Workspace / Error"].forEach((h) => trh.append(el("th", null, h)));
      t.append(trh);

      data.profiles.forEach((p) => {
        const tr = el("tr");
        const icon = p.status === "ok" ? "✅" : "❌";
        tr.append(
          el("td", "fw-bold", esc(p.slug)),
          el("td", "muted small", esc(p.host)),
          el("td", null, `${icon} ${esc(p.status)}`),
          el("td", null, p.status === "ok"
            ? esc(`${p.workspace_name} (${p.plan_id || "—"})`)
            : esc((p.error || "") + (p.hint ? ` — ${p.hint}` : "")))
        );
        if (p.status !== "ok") tr.classList.add("val-error");
        t.append(tr);
      });
      body.append(t);
    } catch (e) {
      body.innerHTML = `<div class="errbox">Validation request failed: ${esc(e.message)}</div>`;
    }
  }

  // ---- countdown ---------------------------------------------------------
  function tickCountdown() {
    const span = $("#next-poll");
    if (!span) return;
    if (!nextPollAt) { span.textContent = "—"; return; }
    const left = Math.max(0, Math.round((nextPollAt - Date.now()) / 1000));
    if (left <= 0) { span.textContent = "due"; return; }
    const m = Math.floor(left / 60), s = left % 60;
    span.textContent = m > 0 ? `${m}m ${s}s` : `${s}s`;
  }

  // ---- settings ----------------------------------------------------------
  const DEFAULT_SETTINGS_CLIENT = {
    poll_interval_seconds: 300, rate_limit_rpm: 55, scan_jobs: true,
    only_failed_recipes: true, max_job_recipes: 40, failed_jobs_per_recipe: 5,
    lookback_days: 30, include_deleted_recipes: false, fetch_recipe_health: false,
    max_health_recipes: 15, max_workers: 4,
    threshold_major: 50, threshold_attention: 10, threshold_minor: 1,
    conn_busy_jobs_per_day: 1,
  };

  async function loadSettings() {
    await fetchSettings();
    const form = $("#settings-form");
    Object.entries(SETTINGS).forEach(([k, v]) => {
      const field = form.elements[k];
      if (!field) return;
      if (field.type === "checkbox") field.checked = !!v;
      else field.value = v;
    });
  }

  async function saveSettings(ev) {
    ev.preventDefault();
    const form = $("#settings-form");
    const payload = {};
    Array.from(form.elements).forEach((f) => {
      if (!f.name) return;
      if (f.type === "checkbox") payload[f.name] = f.checked;
      else if (f.value !== "") payload[f.name] = Number(f.value);
    });
    const r = await fetch("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    SETTINGS = (await r.json()).settings || SETTINGS;
    $("#settings-drawer").hidden = true;
    setTimeout(fetchHealth, 600);
  }

  function resetDefaults() {
    const form = $("#settings-form");
    Object.entries(DEFAULT_SETTINGS_CLIENT).forEach(([k, v]) => {
      const field = form.elements[k];
      if (!field) return;
      if (field.type === "checkbox") field.checked = !!v;
      else field.value = v;
    });
  }

  function setUiRefresh(seconds) {
    if (uiTimer) clearInterval(uiTimer);
    uiTimer = setInterval(fetchHealth, seconds * 1000);
  }

  // ---- live job-window control -------------------------------------------
  async function setJobWindow(days) {
    syncJobWindowControls(days);
    const spin = $("#job-window-spin");
    if (spin) spin.hidden = false;
    SETTINGS.lookback_days = days;
    try {
      const r = await fetch("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ lookback_days: days }),
      });
      SETTINGS = (await r.json()).settings || SETTINGS;
      // Give the backend a moment to re-poll with the new window, then refresh.
      setTimeout(async () => { await fetchHealth(); if (spin) spin.hidden = true; }, 1200);
    } catch (e) {
      if (spin) spin.hidden = true;
    }
  }

  // ---- filter setters ----------------------------------------------------
  // The overall-customer category is driven entirely by the clickable summary
  // tier cards now (the picklist was removed from the main screen).
  function setCategory(cat) {
    CATEGORY = cat;
    savePrefs();
    LATEST && render();
  }

  // ---- wire up -----------------------------------------------------------
  function init() {
    // Apply persisted prefs to controls.
    $("#sort-by").value = SORT_BY;
    // Apple-style multi-select filters (default = all selected).
    msScope = createMultiSelect("ms-scope", {
      items: [{ value: "active", label: "Active recipes" }, { value: "inactive", label: "Inactive recipes" }],
      summaryAll: "All recipes", noun: "states",
      onChange: () => { applyScopeFromMs(); syncScopeState("scope"); savePrefs(); LATEST && render(); try { renderRecipesView(); } catch (e) {} },
    });
    msDc = createMultiSelect("ms-dc", {
      items: [], summaryAll: "All regions", noun: "regions", searchable: true,
      onChange: () => { savePrefs(); LATEST && render(); },
    });
    if (PREFS.scopeSel) msScope.restore(PREFS.scopeSel);
    if (PREFS.dcSel) msDc._pending = PREFS.dcSel;
    applyScopeFromMs();
    $$(".view-btn").forEach((b) => b.classList.toggle("active", b.dataset.view === VIEW_MODE));

    $("#refresh-btn").onclick = async () => {
      await fetch("/api/refresh", { method: "POST" });
      setTimeout(fetchHealth, 800);
    };
    $("#export-btn").onclick = () => {
      window.location.href = "/api/export";
    };
    $("#validate-btn").onclick = openValidate;
    $("#validate-close").onclick = () => { $("#validate-modal").hidden = true; };
    $("#validate-modal").onclick = (e) => { if (e.target.id === "validate-modal") $("#validate-modal").hidden = true; };

    $("#settings-btn").onclick = async () => { await loadSettings(); $("#settings-drawer").hidden = false; };
    $("#settings-close").onclick = () => { $("#settings-drawer").hidden = true; };
    $("#settings-form").onsubmit = saveSettings;
    $("#reset-defaults").onclick = resetDefaults;
    $("#settings-drawer").onclick = (e) => { if (e.target.id === "settings-drawer") $("#settings-drawer").hidden = true; };

    $("#modal-close").onclick = () => { $("#modal").hidden = true; };
    $("#modal").onclick = (e) => { if (e.target.id === "modal") $("#modal").hidden = true; };
    $("#modal-export").onclick = () => {
      if (MODAL_WS) downloadJson(MODAL_WS, `workspace_${MODAL_WS.slug}.json`);
    };

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        $("#modal").hidden = true;
        $("#validate-modal").hidden = true;
        $("#settings-drawer").hidden = true;
      }
    });

    // Search re-renders the summary too, so job counts respond.
    $("#filter").oninput = () => LATEST && render();
    $("#ui-refresh").onchange = (e) => setUiRefresh(Number(e.target.value));
    $("#sort-by").onchange = (e) => { SORT_BY = e.target.value; savePrefs(); LATEST && renderGrid(LATEST.workspaces || []); };

    $("#job-window").onchange = (e) => setJobWindow(Number(e.target.value));
    $("#clear-filters").onclick = () => {
      CATEGORY = "all"; SCOPE = "all";
      $("#filter").value = "";
      if (msScope) msScope.reset();
      if (msDc) msDc.reset();
      syncScopeState("scope");
      savePrefs();
      LATEST && render();
    };

    // ---- Per-customer modal filters (scoped to the open pop-up only) ----
    $("#m-scope").onchange    = (e) => { MODAL_SCOPE = e.target.value; renderModalBody(); };
    $("#m-window").onchange   = (e) => { MODAL_WINDOW = Number(e.target.value); renderModalBody(); };
    $("#m-severity").onchange = (e) => { MODAL_SEVERITY = e.target.value; renderModalBody(); };
    $("#m-clear").onclick = () => {
      MODAL_SCOPE = "all"; MODAL_WINDOW = 0; MODAL_SEVERITY = "all";
      $("#m-scope").value = "all"; $("#m-window").value = "0"; $("#m-severity").value = "all";
      renderModalBody();
    };

    // ---- Master triage: bundle every non-healthy recipe for this customer ----
    $("#m-master-triage").onclick = () => {
      const ws = MODAL_WS;
      if (!ws) return;
      const t = getThresholds();
      const recs = ws.recipes || {};
      const affected = (recs.with_failures || []).filter((r) => recipeTier(r.failure_rate, t) !== "healthy");
      const ids = new Set(affected.map((r) => r.id));
      (recs.platform_stopped || []).forEach((p) => ids.add(p.id));
      const n = ids.size;
      if (!n) {
        const tt = showToast("\u2713 No recipes with errors \u2014 nothing to triage \ud83c\udf89");
        setTimeout(() => hideToast(tt), 2600);
        return;
      }
      const cust = ws.display_name || ws.slug;
      const fn = `${slugifyName(cust, "customer")}__MASTER-triage.zip`;
      const to = showToast(`\ud83e\ude7a Building master triage package for ${n} recipe(s)\u2026 gathering jobs, manifests & context`);
      triggerDownload(`/api/workspace/${ws.slug}/master-triage?name=${encodeURIComponent(cust)}`, fn)
        .finally(() => hideToast(to));
    };

    // ---- Refresh this customer: full truncate + re-pull from Workato ----
    $("#m-refresh").onclick = async () => {
      const ws = MODAL_WS;
      if (!ws) return;
      const btn = $("#m-refresh");
      const orig = btn.textContent;
      btn.disabled = true;
      btn.classList.add("is-loading");
      btn.textContent = "\u21bb Refreshing\u2026";
      const cust = ws.display_name || ws.slug;
      const to = showToast(`\u21bb Refreshing ${cust} \u2014 truncating & re-pulling from Workato\u2026`);
      try {
        const r = await fetch(`/api/workspace/${ws.slug}/refresh`, { method: "POST" });
        const data = await r.json();
        if (!r.ok || data.error) throw new Error(data.error || r.statusText);
        if (LATEST && Array.isArray(LATEST.workspaces)) {
          const i = LATEST.workspaces.findIndex((w) => w && w.slug === data.slug);
          if (i >= 0) LATEST.workspaces[i] = data; else LATEST.workspaces.push(data);
        }
        MODAL_WS = data;
        renderModalBody();
        render();
        const ok = showToast(`\u2713 ${data.display_name || data.slug} refreshed`);
        setTimeout(() => hideToast(ok), 2400);
      } catch (e) {
        const er = showToast(`\u26a0 Refresh failed: ${e.message}`);
        setTimeout(() => hideToast(er), 3600);
      } finally {
        hideToast(to);
        btn.disabled = false;
        btn.classList.remove("is-loading");
        btn.textContent = orig;
      }
    };


    $$(".view-btn").forEach((btn) => {
      btn.onclick = () => {
        $$(".view-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        VIEW_MODE = btn.dataset.view;
        savePrefs();
        LATEST && renderGrid(LATEST.workspaces || []);
      };
    });

    initRecipesTab();
    syncScopeState("scope");

    fetchSettings().then(() => {
      fetchHealth();
      setUiRefresh(Number($("#ui-refresh").value));
      countdownTimer = setInterval(tickCountdown, 1000);
    });
  }

  // ======================================================================= //
  // RECIPES TAB — advanced cross-workspace recipe performance analysis.     //
  // A "problem children" deep-analysis surface: aggregates every recipe with //
  // failures or platform stops across all workspaces, with rich filtering,   //
  // per-recipe deep dives, and downloadable context (incl. triage package).  //
  // ======================================================================= //
  let ACTIVE_TAB  = PREFS.tab   || "customers";   // customers | recipes
  let R_SORT      = PREFS.rSort || "failrate";
  let R_SEVERITY  = "all";   // all | major | attention | minor | healthy
  let R_STATE     = "all";   // all | active | inactive | platform
  let R_WORKSPACE = "all";   // all | <slug>
  let R_FILTER    = "";

  // Attribute-safe + JS-string-safe escaping for values dropped into inline
  // onclick handlers (recipe names can contain quotes/apostrophes).
  function escAttr(s) {
    return (s == null ? "" : String(s))
      .replace(/\\/g, "\\\\").replace(/'/g, "\\'")
      .replace(/&/g, "&amp;").replace(/"/g, "&quot;")
      .replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }

  // Flatten all recipes worth analysing across every workspace.
  function allProblemRecipes() {
    const out = [];
    (LATEST && LATEST.workspaces || []).forEach((ws) => {
      if (!ws) return;
      const recs  = ws.recipes || {};
      const wsName = ws.display_name || ws.slug;
      const dc = dcLabel(ws.host);
      const jobsByRecipe = {};
      (ws.failed_jobs || []).forEach((j) => {
        (jobsByRecipe[j.recipe_id] = jobsByRecipe[j.recipe_id] || []).push(j);
      });
      const healthByRecipe = {};
      (ws.recipe_health || []).forEach((h) => { healthByRecipe[h.recipe_id] = h; });
      const seen = new Set();

      (recs.with_failures || []).forEach((r) => {
        seen.add(r.id);
        out.push({
          id: r.id, name: r.name, slug: ws.slug, ws_name: wsName, host: ws.host, dc,
          active: !!r.active, state: r.active ? "active" : "inactive",
          failure_rate: r.failure_rate,
          failed: r.job_failed_count || 0, succeeded: r.job_succeeded_count || 0,
          tasks: r.lifetime_task_count || 0, last_run_at: r.last_run_at,
          tier: recipeTier(r.failure_rate, getThresholds()),
          jobs: jobsByRecipe[r.id] || [], health: healthByRecipe[r.id] || null,
        });
      });

      (recs.platform_stopped || []).forEach((r) => {
        if (seen.has(r.id)) return;
        out.push({
          id: r.id, name: r.name, slug: ws.slug, ws_name: wsName, host: ws.host, dc,
          active: false, state: "platform", failure_rate: null,
          failed: 0, succeeded: 0, tasks: 0, last_run_at: r.stopped_at,
          tier: "major", platform_reason: r.reason || r.stop_cause,
          jobs: jobsByRecipe[r.id] || [], health: healthByRecipe[r.id] || null,
        });
      });
    });
    return out;
  }

  function recipePasses(r) {
    if (msSev && !msSev.isAll() && !msSev.has(r.tier)) return false;
    if (msState && !msState.isAll() && !msState.has(r.state)) return false;
    if (msWs && !msWs.isAll() && !msWs.has(r.slug)) return false;
    if (R_FILTER) {
      const hay = `${r.name} ${r.ws_name}`.toLowerCase();
      if (!hay.includes(R_FILTER)) return false;
    }
    return true;
  }

  function sortRecipes(list) {
    const by = R_SORT;
    const arr = list.slice();
    const fr = (x) => (x.failure_rate == null ? -1 : x.failure_rate);
    arr.sort((a, b) => {
      switch (by) {
        case "failjobs":  return b.failed - a.failed;
        case "totaljobs": return (b.failed + b.succeeded) - (a.failed + a.succeeded);
        case "tasks":     return b.tasks - a.tasks;
        case "activity":  return new Date(b.last_run_at || 0) - new Date(a.last_run_at || 0);
        case "name":      return (a.name || "").localeCompare(b.name || "");
        case "workspace": return (a.ws_name || "").localeCompare(b.ws_name || "") || fr(b) - fr(a);
        default:          return fr(b) - fr(a);  // failrate
      }
    });
    return arr;
  }

  const TIER_RANK = { major: 0, attention: 1, minor: 2, healthy: 3 };

  function renderRecipesView() {
    populateRecipeWorkspaceFilter();
    const all = allProblemRecipes();
    const shown = sortRecipes(all.filter(recipePasses));

    // ---- summary KPIs (respond to the active filters, exclude overridden) ----
    const tiers = { major: 0, attention: 0, minor: 0, healthy: 0 };
    let sumFailed = 0, sumTasks = 0; const wsSet = new Set();
    const shownActive = shown.filter(r => !isOverridden(r.slug, r.id));
    shownActive.forEach((r) => { tiers[r.tier] = (tiers[r.tier] || 0) + 1; sumFailed += r.failed; sumTasks += r.tasks; wsSet.add(r.slug); });

    const sEl = $("#recipes-summary");
    sEl.innerHTML = "";
    const cards = [
      { num: shownActive.length, lbl: "Problem recipes", cls: "", cat: "all" },
      { num: tiers.major,     lbl: "Major",     cls: tiers.major ? "major" : "", cat: "major" },
      { num: tiers.attention, lbl: "Attention", cls: tiers.attention ? "attention" : "", cat: "attention" },
      { num: tiers.minor,     lbl: "Minor",     cls: tiers.minor ? "minor" : "", cat: "minor" },
      { num: sumFailed, lbl: "Failed jobs", cls: sumFailed ? "major" : "" },
      { num: sumTasks,  lbl: "Lifetime tasks", cls: "" },
      { num: wsSet.size, lbl: "Workspaces affected", cls: "" },
    ];
    cards.forEach((c) => {
      const onlySev = (msSev && !msSev.isAll() && msSev.values().length === 1) ? msSev.values()[0] : null;
      const active = c.cat && c.cat === onlySev;
      const n = el("div", "stat " + c.cls + (c.cat ? " clickable" : "") + (active ? " active" : ""));
      n.append(el("div", "num", num(c.num)), el("div", "lbl", c.lbl));
      if (c.cat) {
        n.title = c.cat === "all" ? "Show all severities" : "Filter to " + TIER_LABEL[c.cat];
        n.onclick = () => {
          if (!msSev) return;
          if (c.cat === "all" || onlySev === c.cat) msSev.selectAll();
          else msSev.setOnly(c.cat);
        };
      }
      sEl.append(n);
    });

    $("#r-count").textContent = `${shown.length} of ${all.length} recipes`;

    // ---- table ----
    const wrap = $("#recipes-table");
    wrap.innerHTML = "";
    const empty = $("#recipes-empty");
    if (!shown.length) {
      empty.hidden = false;
      empty.textContent = all.length ? "No recipes match the current filters." : "No problem recipes detected. 🎉";
      return;
    }
    empty.hidden = true;

    const table = el("table", "recipes-table");
    const thead = el("thead");
    thead.innerHTML = "<tr><th>Recipe</th><th>Workspace</th><th>State</th><th>Fail Rate</th>"
      + "<th>Failed</th><th>Succeeded</th><th>Tasks</th><th>Last Run</th><th>Tools</th></tr>";
    table.append(thead);
    const tbody = el("tbody");

    shown.forEach((r) => {
      const tr = document.createElement("tr");
      const stateBadge = r.state === "platform"
        ? '<span class="rec-flag rec-inactive">■ platform-stopped</span>'
        : (r.active ? '<span class="rec-flag rec-active">▶ active</span>'
                    : '<span class="rec-flag rec-inactive">■ inactive</span>');
      tr.innerHTML = `
        <td class="r-name"><span class="r-tier-pip" style="background:${TIER_COLOR[r.tier]}"></span>${esc(r.name)}</td>
        <td class="r-ws">${esc(r.ws_name)}<span class="r-sub">${esc(r.dc)}</span></td>
        <td>${stateBadge}</td>
        <td class="tier-text-${r.tier} fw-bold">${r.failure_rate == null ? "—" : pct(r.failure_rate)}</td>
        <td class="tier-text-major">${num(r.failed)}</td>
        <td>${num(r.succeeded)}</td>
        <td>${num(r.tasks)}</td>
        ${agoCell(r.last_run_at)}
        <td class="dl-cell">
          <button class="dl-btn tool-triage" onclick="event.stopPropagation();dlTriage('${esc(r.slug)}',${r.id},'${escAttr(r.name)}')" title="Download the complete triage package">${TRIAGE_ICO} Triage</button>
          <button class="dl-btn" onclick="event.stopPropagation();dlJobs('${esc(r.slug)}',${r.id},'${escAttr(r.name)}')" title="Download full job reports (JSON)">⬇ Jobs</button>
          <button class="dl-btn" onclick="event.stopPropagation();dlManifest('${esc(r.slug)}',${r.id},'${escAttr(r.name)}')" title="Download recipe definition (JSON)">⬇ Manifest</button>
        </td>`;
      tr.querySelector(".dl-cell").prepend(overrideToggleBtn(r.slug, r.id));
      if (isOverridden(r.slug, r.id)) tr.classList.add("recipe-overridden");
      tr.onclick = () => openRecipeModal(r);
      tbody.append(tr);
    });
    table.append(tbody);
    wrap.append(table);
  }

  function populateRecipeWorkspaceFilter() {
    if (!msWs) return;
    const opts = new Map();
    (LATEST && LATEST.workspaces || []).forEach((ws) => { if (ws) opts.set(ws.slug, ws.display_name || ws.slug); });
    const items = Array.from(opts, ([value, label]) => ({ value, label }));
    const sig = items.map((i) => i.value).join(",");
    if (sig !== msWs._sig) { msWs._sig = sig; msWs.setItems(items); }
  }

  // ---- Recipe deep-dive modal -------------------------------------------
  let RECIPE_MODAL = null;

  function openRecipeModal(r) {
    RECIPE_MODAL = r;
    renderRecipeModalBody(r);
    applyModalSize($("#recipe-modal"), "whd:modalSize:recipe");
    $("#recipe-modal").hidden = false;
  }

  function renderRecipeModalBody(r) {
    $("#recipe-modal-title").textContent = r.name;
    $("#recipe-modal-dot").style.background = TIER_COLOR[r.tier];
    $("#recipe-modal-dot").style.boxShadow = `0 0 12px ${TIER_COLOR[r.tier]}`;
    const _ri = $("#recipe-modal").querySelector(".modal-inner");
    if (_ri) _ri.setAttribute("data-tier", r.tier);
    $("#recipe-modal-subtitle").innerHTML =
      `<span class="badge tier-${r.tier}">${TIER_LABEL[r.tier]}</span>` +
      `<span class="dc-badge">${esc(r.ws_name)} · ${esc(r.dc)}</span>` +
      (r.state === "platform" ? `<span class="plan-badge">platform-stopped</span>` : "");

    // Tools bar
    const tools = $("#recipe-modal-tools");
    tools.innerHTML = "";
    const mkBtn = (label, title, fn, cls) => {
      const b = el("button", "btn btn-ghost btn-sm" + (cls ? " " + cls : ""), label);
      b.title = title; b.onclick = fn; return b;
    };
    tools.append(
      mkBtn("⬇ Jobs", "Download full job reports (JSON)", () => dlJobs(r.slug, r.id, r.name)),
      mkBtn("⬇ Manifest", "Download recipe definition (JSON)", () => dlManifest(r.slug, r.id, r.name)),
      el("span", "tool-sep", ""),
      mkBtn(TRIAGE_ICO + " Complete Triage Package", "Everything needed to troubleshoot: tech + human context", () => dlTriage(r.slug, r.id, r.name), "tool-triage"),
    );
    if (r.host) {
      const a = el("a", "btn btn-ghost btn-sm", "↗ Open in Workato");
      var rh = String(r.host || "").replace(/^https?:\/\//, "").replace(/\/+$/, "").replace(/^www\./, "app.");
      a.href = `https://${rh}/recipes/${r.id}#jobs`; a.target = "_blank"; a.rel = "noopener";
      tools.append(a);
    }
    tools.append(el("div", "triage-note", "The triage package bundles the manifest, full job reports, a failure analysis, workspace/connection context, and relevant human context (emails, Slack, Gong) as markdown."));

    const body = $("#recipe-modal-body");
    body.innerHTML = "";

    // KPI hero row
    const total = r.failed + r.succeeded;
    const kpis = [
      { val: num(r.failed), lbl: "Failed jobs", cls: r.failed ? `tier-text-${r.tier}` : "" },
      { val: r.failure_rate == null ? "—" : pct(r.failure_rate), lbl: "Failure rate", cls: r.failure_rate != null ? `tier-text-${recipeTier(r.failure_rate, getThresholds())}` : "" },
      { val: num(r.succeeded), lbl: "Succeeded jobs" },
      { val: num(total), lbl: "Total jobs" },
      { val: num(r.tasks), lbl: "Lifetime tasks" },
      { val: r.state === "platform" ? "stopped" : (r.active ? "active" : "inactive"), lbl: "State" },
    ];
    const row = el("div", "kpi-secondary-row kpi-secondary-row-6");
    kpis.forEach((k) => {
      const c = el("div", "hero-card");
      c.append(el("div", ["hero-val", k.cls].filter(Boolean).join(" "), k.val));
      c.append(el("div", "hero-lbl", k.lbl));
      row.append(c);
    });
    body.append(row);

    if (r.platform_reason) {
      body.append(el("div", "errbox", esc("Platform-stopped: " + r.platform_reason)));
    }

    // Error-type breakdown
    const byType = {};
    (r.jobs || []).forEach((j) => {
      const et = j.error_type || j.adapter || "unknown";
      byType[et] = (byType[et] || 0) + 1;
    });
    const ranked = Object.entries(byType).sort((a, b) => b[1] - a[1]);
    if (ranked.length) {
      body.append(sectionHead("Error-type breakdown", `${r.jobs.length} failed job(s) analysed`));
      const chips = el("div", "err-breakdown");
      ranked.forEach(([et, n]) => chips.append(el("div", "err-chip", `${esc(et)} · <b>${n}</b>`)));
      body.append(chips);
    }

    // Recipe health (Performance Copilot)
    if (r.health) {
      body.append(sectionHead("Recipe health (Performance Copilot)"));
      const hd = el("dl", "kv");
      Object.entries(r.health).forEach(([k, v]) => {
        if (k === "recipe_id" || v == null || typeof v === "object") return;
        hd.append(el("dt", null, esc(k)), el("dd", null, esc(String(v))));
      });
      body.append(hd);
    }

    // Failed jobs table
    if ((r.jobs || []).length) {
      body.append(sectionHead("Failed jobs", "Most recent failures (capped by collection settings)"));
      body.append(buildTable(
        ["Error Type", "Message", "Started", "Retry?"],
        r.jobs.map((j) => [
          `<td><span class="tag">${esc(j.error_type || j.adapter || "—")}</span></td>`,
          `<td class="tier-text-major msg-cell">${esc((j.message || "").slice(0, 200))}</td>`,
          `<td class="muted small">${fmtTime(j.started_at)}</td>`,
          j.is_retry ? '<td class="muted">↩ yes</td>' : "<td>—</td>",
        ])
      ));
    } else {
      body.append(el("p", "muted small", "No detailed failed-job reports were collected for this recipe in the current window."));
    }
  }

  // ---- tab switching -----------------------------------------------------
  function setTab(tab) {
    ACTIVE_TAB = tab === "recipes" ? "recipes" : "customers";
    savePrefs();
    $$(".tab").forEach((b) => {
      const on = b.dataset.tab === ACTIVE_TAB;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
    });
    $("#view-customers").hidden = ACTIVE_TAB !== "customers";
    $("#view-recipes").hidden   = ACTIVE_TAB !== "recipes";
    if (ACTIVE_TAB === "recipes") LATEST && renderRecipesView();
  }

  function initRecipesTab() {
    $$(".tab").forEach((b) => { b.onclick = () => setTab(b.dataset.tab); });
    $("#r-sort").value = R_SORT;
    $("#r-sort").onchange = (e) => { R_SORT = e.target.value; savePrefs(); renderRecipesView(); };

    msSev = createMultiSelect("ms-severity", {
      items: [
        { value: "major", label: "Major", dot: "var(--major)" },
        { value: "attention", label: "Attention", dot: "var(--attention)" },
        { value: "minor", label: "Minor", dot: "var(--minor)" },
        { value: "healthy", label: "Healthy", dot: "var(--ok)" },
      ],
      summaryAll: "All severities", noun: "tiers",
      onChange: () => { savePrefs(); renderRecipesView(); },
    });
    msState = createMultiSelect("ms-state", {
      items: [
        { value: "active", label: "Active" },
        { value: "inactive", label: "Inactive" },
        { value: "platform", label: "Platform-stopped" },
      ],
      summaryAll: "All states", noun: "states",
      onChange: () => { syncScopeState("state"); savePrefs(); renderRecipesView(); try { LATEST && render(); } catch (e) {} },
    });
    msWs = createMultiSelect("ms-workspace", {
      items: [], summaryAll: "All workspaces", noun: "workspaces", searchable: true,
      onChange: () => renderRecipesView(),
    });
    // Restore persisted Recipes-tab filters so they survive reloads / auto-refresh
    // (scope stays authoritative — init() reconciles via syncScopeState afterwards).
    if (PREFS.sevSel) msSev.restore(PREFS.sevSel);
    if (PREFS.stateSel) msState.restore(PREFS.stateSel);

    $("#r-filter").oninput = (e) => { R_FILTER = (e.target.value || "").toLowerCase(); renderRecipesView(); };
    $("#r-job-window").onchange = (e) => setJobWindow(Number(e.target.value));
    $("#r-clear").onclick = () => {
      R_FILTER = ""; $("#r-filter").value = "";
      if (msSev) msSev.reset();
      if (msState) msState.reset();
      if (msWs) msWs.reset();
      syncScopeState("state");
      renderRecipesView();
    };
    $("#recipe-modal-close").onclick = () => { $("#recipe-modal").hidden = true; };
    $("#recipe-modal").onclick = (e) => { if (e.target.id === "recipe-modal") $("#recipe-modal").hidden = true; };
    setupModalResize($("#modal"), "whd:modalSize:customer");
    setupModalResize($("#recipe-modal"), "whd:modalSize:recipe");
    setTab(ACTIVE_TAB);
  }


  document.addEventListener("DOMContentLoaded", init);
})();
















