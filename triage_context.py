"""
triage_context.py
=================
Scriptable, pluggable context gatherer for the "Complete Triage Package".

The dashboard's /triage endpoint calls `build_human_context(meta)` to produce
the human-readable markdown that gets bundled alongside the technical artifacts
(recipe manifest, full job reports, failure analysis). The goal: whoever opens
the triage package has EVERYTHING they need to troubleshoot — not just the tech
context, but the relevant human context too (recent emails, Slack threads, Gong
calls, tickets, etc.).

This module is intentionally provider-agnostic and safe-by-default:

  * If a connector is configured (via env vars / your own code) it is called and
    its results are rendered to markdown.
  * If nothing is configured, we emit a ready-to-run "search kit" instead — the
    exact queries a human (or an agent like Glean) should run to pull the
    context — so the package is still useful out of the box and never fabricates
    data.

HOW TO WIRE IN A REAL SOURCE
----------------------------
Implement any of the connector functions below (or register your own via
`register_connector`). Each connector receives the `meta` dict and returns a
list of `ContextItem`. Example for Glean:

    from triage_context import register_connector, ContextItem

    def glean_connector(meta):
        client = MyGleanClient(token=os.environ["GLEAN_TOKEN"])
        hits = client.search(meta["search_queries"]["all"], page_size=10)
        return [ContextItem(source="Glean", title=h.title, url=h.url,
                            timestamp=h.updated, body=h.snippet) for h in hits]

    register_connector("glean", glean_connector)

CLI USAGE
---------
    python triage_context.py --workspace acme --recipe-id 12345 \
        --recipe-name "Sync Orders" --out ./human-context.md
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass
class ContextItem:
    source: str                      # "Email" | "Slack" | "Gong" | "Glean" | ...
    title: str
    url: Optional[str] = None
    timestamp: Optional[str] = None  # ISO-8601 preferred
    participants: List[str] = field(default_factory=list)
    body: str = ""                   # markdown-ready snippet / summary

    def to_markdown(self) -> str:
        head = f"#### {self.title}".strip()
        meta_bits = []
        if self.timestamp:
            meta_bits.append(f"*{self.timestamp}*")
        if self.participants:
            meta_bits.append("with " + ", ".join(self.participants))
        if self.url:
            meta_bits.append(f"[open]({self.url})")
        lines = [head]
        if meta_bits:
            lines.append(" · ".join(meta_bits))
        if self.body:
            lines.append("")
            lines.append(self.body.strip())
        return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Connector registry — register real sources here (or from your own code)
# --------------------------------------------------------------------------- #
_CONNECTORS: Dict[str, Callable[[dict], List[ContextItem]]] = {}


def register_connector(name: str, fn: Callable[[dict], List[ContextItem]]) -> None:
    """Register a connector callable: fn(meta) -> List[ContextItem]."""
    _CONNECTORS[name] = fn


def _safe_call(name: str, fn: Callable[[dict], List[ContextItem]], meta: dict) -> List[ContextItem]:
    try:
        items = fn(meta) or []
        return [i for i in items if isinstance(i, ContextItem)]
    except Exception as exc:  # never let a connector break the package
        return [ContextItem(source=name, title=f"[{name}] connector error",
                            body=f"> Connector raised: `{exc}`")]


# --------------------------------------------------------------------------- #
# Built-in stub connectors (no-ops unless you implement them)
# --------------------------------------------------------------------------- #
# These return [] by default. Replace the body with a real integration, or
# register_connector(...) from outside. Kept here so the extension points are
# obvious and documented.
def fetch_emails(meta: dict) -> List[ContextItem]:
    """Recent, relevant email interactions. Wire to Gmail/Glean/Outlook."""
    return []


def fetch_slack(meta: dict) -> List[ContextItem]:
    """Relevant Slack threads. Wire to Slack search / Glean."""
    return []


def fetch_gong(meta: dict) -> List[ContextItem]:
    """Relevant Gong call summaries. Wire to Gong API / Glean."""
    return []


def fetch_tickets(meta: dict) -> List[ContextItem]:
    """Relevant support tickets / Jira / Zendesk."""
    return []


# Register the built-ins so they participate automatically once implemented.
for _n, _f in (("Email", fetch_emails), ("Slack", fetch_slack),
               ("Gong", fetch_gong), ("Tickets", fetch_tickets)):
    register_connector(_n, _f)


# --------------------------------------------------------------------------- #
# Search-query kit — derived from the recipe/workspace metadata
# --------------------------------------------------------------------------- #
def _keywords(meta: dict) -> List[str]:
    kws = []
    for k in ("recipe_name", "workspace_name", "workspace_slug"):
        v = meta.get(k)
        if v:
            kws.append(str(v))
    for et in (meta.get("top_error_types") or [])[:3]:
        if et:
            kws.append(str(et))
    # de-dupe preserving order
    seen, out = set(), []
    for k in kws:
        if k.lower() not in seen:
            seen.add(k.lower())
            out.append(k)
    return out


def build_search_queries(meta: dict) -> Dict[str, str]:
    rn = meta.get("recipe_name") or f"recipe {meta.get('recipe_id')}"
    ws = meta.get("workspace_name") or meta.get("workspace_slug") or ""
    base = f'"{rn}"'
    ws_clause = f' "{ws}"' if ws else ""
    return {
        "all": f"{base}{ws_clause}",
        "email": f"{base}{ws_clause} (error OR failing OR broken OR escalation)",
        "slack": f"{base}{ws_clause} (failing OR error OR down OR alert)",
        "gong": f"{ws} {rn} (integration OR workato OR recipe)".strip(),
        "tickets": f"{base}{ws_clause} (failure OR incident OR bug)",
    }


# --------------------------------------------------------------------------- #
# Main entry point used by app.py
# --------------------------------------------------------------------------- #
def build_human_context(meta: dict) -> str:
    """
    Returns markdown for human-context.md.

    `meta` keys (all optional, but the richer the better):
      recipe_id, recipe_name, workspace_slug, workspace_name, host, data_center,
      failure_rate, failed_jobs, succeeded_jobs, top_error_types (list),
      lookback_days, owner, generated_at
    """
    meta = dict(meta or {})
    meta.setdefault("generated_at", _dt.datetime.now().astimezone().isoformat(timespec="seconds"))
    queries = build_search_queries(meta)
    meta["search_queries"] = queries

    out: List[str] = []
    out.append(f"# Human context — {meta.get('recipe_name') or 'recipe ' + str(meta.get('recipe_id'))}")
    out.append("")
    out.append(f"_Workspace: **{meta.get('workspace_name') or meta.get('workspace_slug') or '—'}** "
               f"({meta.get('data_center') or '—'}) · generated {meta['generated_at']}_")
    out.append("")
    if meta.get("top_error_types"):
        out.append("**Top error types:** " + ", ".join(f"`{e}`" for e in meta["top_error_types"][:5]))
        out.append("")

    # Run every registered connector.
    any_results = False
    for name, fn in _CONNECTORS.items():
        items = _safe_call(name, fn, meta)
        if not items:
            continue
        any_results = True
        out.append(f"## {name}")
        out.append("")
        for it in items:
            out.append(it.to_markdown())
            out.append("")

    if not any_results:
        out.append("## No connectors configured — run these searches")
        out.append("")
        out.append("> No live data sources are wired into `triage_context.py` yet, so this "
                   "package ships the exact searches to gather the human context. Run them in "
                   "Glean (or each native tool) and drop the results next to this file.")
        out.append("")
        out.append("| Source | Suggested search query |")
        out.append("| --- | --- |")
        out.append(f"| 📧 Email | `{queries['email']}` |")
        out.append(f"| 💬 Slack | `{queries['slack']}` |")
        out.append(f"| 📞 Gong | `{queries['gong']}` |")
        out.append(f"| 🎫 Tickets | `{queries['tickets']}` |")
        out.append(f"| 🔎 Glean (all) | `{queries['all']}` |")
        out.append("")
        out.append("Keywords to pivot on: " + ", ".join(f"`{k}`" for k in _keywords(meta)))
        out.append("")
        out.append("> To make this automatic, implement the connector stubs in "
                   "`triage_context.py` (`fetch_emails`, `fetch_slack`, `fetch_gong`, "
                   "`fetch_tickets`) or `register_connector(name, fn)` from your own module.")

    out.append("")
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _main() -> None:
    ap = argparse.ArgumentParser(description="Generate triage human-context markdown for a recipe.")
    ap.add_argument("--workspace", dest="workspace_slug", default="")
    ap.add_argument("--workspace-name", dest="workspace_name", default="")
    ap.add_argument("--recipe-id", dest="recipe_id", default="")
    ap.add_argument("--recipe-name", dest="recipe_name", default="")
    ap.add_argument("--data-center", dest="data_center", default="")
    ap.add_argument("--error-types", dest="error_types", default="", help="comma-separated")
    ap.add_argument("--lookback-days", dest="lookback_days", type=int, default=30)
    ap.add_argument("--meta-json", dest="meta_json", default="", help="path to a JSON file of extra meta")
    ap.add_argument("--out", dest="out", default="-", help="output file or - for stdout")
    args = ap.parse_args()

    meta = {
        "workspace_slug": args.workspace_slug,
        "workspace_name": args.workspace_name,
        "recipe_id": args.recipe_id,
        "recipe_name": args.recipe_name,
        "data_center": args.data_center,
        "lookback_days": args.lookback_days,
        "top_error_types": [e.strip() for e in args.error_types.split(",") if e.strip()],
    }
    if args.meta_json and os.path.exists(args.meta_json):
        with open(args.meta_json) as fh:
            meta.update(json.load(fh))

    md = build_human_context(meta)
    if args.out == "-":
        print(md)
    else:
        with open(args.out, "w") as fh:
            fh.write(md)
        print(f"wrote {args.out}")


if __name__ == "__main__":
    _main()




