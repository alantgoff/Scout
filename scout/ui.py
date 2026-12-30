"""scout — a deal-flow workspace over the CLI, in Headline's editorial design
language (headline.com): warm cream paper, ink serif display, butter-yellow
accents, uppercase tracked labels.

Six pages, in the order the work happens (scout/nav.py is the map; a page's
views are the switch at the top of the left rail):

  STARTUPS  — what sourcing found, and where a run starts ("Run scout", with
              its options and live progress). Feed (the cockpit: a list and
              the dossier) · Database (every tracked startup as a table, your
              own columns, bulk triage) · Graph (who connects to whom)
  PIPELINE  — the startups the firm chose to look at, by stage: Longlist ·
              Shortlist · In talks · Allocated · Passed, with the partner
              meeting (contested startups) on top
  MEMOS     — the investment memo per startup: generate (in the tab, or
              queued to the worker), edit in place, review, version history,
              export .md/.pdf, the outreach draft alongside
  ACTIVITY  — Feed (everything the firm did, unread since your last visit) ·
              Your taste (what your votes say, where the model disagreed)
  THESIS    — Define (the thesis library, the statement, the AI strategy
              designer) · Tune (targeting, query bank, watchlist, scoring) ·
              Evidence (the hindsight backtest)
  SETTINGS  — General (spend, readiness, shared defaults) · Integrations
              (Slack, CRM, phone app) · Automation (schedules, the worker,
              jobs) · Workspace (members and roles, access, your network)

One dossier (_detail_pane) renders a startup wherever one is opened, and
every triage move goes through _set_status (the CRM write-back hook). Routes
go through _route / _apply_route, so Slack deep links (?p=&s=) and the old
ten-page names (nav.ALIASES) keep working.

Scoring is transparent and overridable: every dossier breaks the score into
quality / fit / signals with per-dimension evidence, and Adjust scoring
persists the investor's own numbers (store.score_overrides) on top.

Firm-wide configuration lives in scout.db (theses, settings) with
thesis.yaml / seeds.yaml as readable exports; the UI never stores or shows
secrets. Launch with `./scout-cli ui`.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import math
import os
import re
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from urllib.parse import urlparse

import pandas as pd
import streamlit as st

from scout.agents import (
    apply_strategy,
    categorize_startups,
    generate_strategy,
    investment_memo,
    suggest_weights,
    validate_watchlist,
)
from scout.config import (
    CURATED_PRIORITIES,
    CURATED_USE_CASES,
    CURATED_VERTICALS,
    CUSTOMER_TYPES,
    QUALITY_DIMENSIONS,
    STAGES,
    Seeds,
    Settings,
    SignalParams,
    Thesis,
    ensure_thesis_id,
    load_seeds,
    load_thesis,
    save_seeds,
    save_thesis,
    slugify,
    switch_thesis,
    thesis_version,
)
from scout.collab import (
    STANCE_LABELS,
    STANCES,
    contested_sort_key,
    disagreements,
    email_allowed,
    parse_mentions,
    vote_summary,
)
from scout.companies import display_name, group_by_company, startup_identity
from scout.dbfields import (
    ATTR_TYPE_LABELS,
    DB_COMPUTED_LABELS,
    attr_display,
    editor_changes,
    slugify_key,
)

# Pure helpers live in scout.dbfields (importable without executing this
# Streamlit script) — aliased to the underscore names used throughout.
_slugify_key = slugify_key
_editor_changes = editor_changes
_attr_display = attr_display
_DB_COMPUTED_LABELS = DB_COMPUTED_LABELS
from scout.export import leads_csv_bytes, memo_pdf_bytes, pipeline_csv_bytes, pipeline_rows
from scout.hindsight import default_limitations as hindsight_limitations
from scout.hindsight import render_report as hindsight_report_markdown
from scout.insights import (
    actor_stats,
    model_disagreements,
    performance_block_for,
    query_yield,
    source_yield,
    stats_prompt,
    triage_stats,
)
from scout import jobs as jobs_mod
from scout import crm as crm_mod
from scout import forward as forward_mod
from scout import intros as intros_mod
from scout import nav as nav_mod
from scout import notify
from scout import theses as theses_mod
from scout.models import (
    COMPANY_STATUS_LABELS,
    FUNDING_STAGE_LABELS,
    FUNDING_STAGE_ORDER,
    Lead,
    LedgerEntry,
    LLMVerdict,
)
from scout.outreach import CHANNELS, draft_outreach
from scout.present import memo_for_display, relative_time, run_label
from scout import rubric as rubric_mod
from scout.score import (
    apply_override,
    company_quality,
    quality_score,
    rescore_stale,
    rescore_stale_entries,
    score_breakdown,
    score_components,
    scorecard_score,
)
from scout.signals.llm import DEFAULT_PROMPT_TEMPLATE
from scout.store import Store
from scout.web import bundle_text, fetch_site_bundle, normalize_site_url

PROJECT_ROOT = Path(__file__).resolve().parent.parent
THESIS_PATH = PROJECT_ROOT / "thesis.yaml"
SEEDS_PATH = PROJECT_ROOT / "seeds.yaml"
ENV_PATH = PROJECT_ROOT / ".env"

SIGNAL_HELP = {
    "bio_intent": "Bio matches a thesis keyword ('stealth', 'building something new', …)",
    "smart_money_convergence": "Multiple watchlist investors NEWLY followed this account — the strongest X signal",
    "departure_signal": "Bio shows a departure marker from target_bios ('ex-OpenAI', …)",
    "bio_change": "Stealth/intent language newly appeared in the bio, or it stopped naming a target employer, since last seen",
    "smart_money_follow": "Followed by watchlist members at all, any age (saturates at 3)",
    "launch_traction": "Recent tweet with launch language and high engagement/followers",
    "builder_evidence": "GitHub or personal-site link in the bio",
    "github_evidence": "Discovered via a recent, starred GitHub repo in your thesis topics",
    "star_velocity": "Stars the discovery repo gained over the signal window — a launch that landed (needs daily runs for the baseline)",
    "source_corroboration": "Independently surfaced by 2+ discovery strategies (search + GitHub + graph…)",
}

from scout.tracks import TRACK_LABELS, TRACK_ROUNDS, TRACKS, track_of  # noqa: E402
from scout.window import early_call  # noqa: E402
from scout.status import (  # noqa: E402 — vocabulary shared with non-UI writers
    FUNNEL_STAGES,
    LABEL_TO_STATUS,
    STATUS_LABELS,
    WIN_STAGES,
)

STAGE_LABEL = {"idea": "Idea", "stealth": "Stealth", "launched": "Launched", "scaling": "Scaling"}
TYPE_LABEL = {"founder": "Founder", "startup": "Startup", "other": "Other"}
CUSTOMER_TYPE_LABEL = {"b2b": "B2B", "b2c": "B2C", "b2b2c": "B2B2C", "mixed": "B2B+B2C"}


def _funding_label(verdict, with_amount: bool = True) -> str:
    """"Seed · $10M" — the round and what was raised, or "" when unknown.

    Unknown renders as nothing rather than the word "Unknown": most companies
    have not announced, so printing it on every row would be noise on the
    common case and would dilute the rounds that ARE known.
    """
    stage = getattr(verdict, "funding_stage", None) if verdict else None
    if not stage or stage == "unknown":
        return ""
    label = FUNDING_STAGE_LABELS.get(stage, stage)
    amount = (getattr(verdict, "funding_amount", None) or "").strip()
    return f"{label} · {amount}" if with_amount and amount else label
QUALITY_DIM_LABEL = {
    "team": "Team", "tech_product": "Tech & product", "market": "Market",
    "defensibility": "Defensibility", "traction": "Traction", "investors": "Investors",
}
# Scorecard interpretation bands (rubric.band_for over the 0-100 total).
BAND_LABELS = rubric_mod.BAND_LABELS

# "research" is the company-research agent's grounding (agents.research_company):
# cited pages it fetched live. Strongest evidence available for a company with
# no X presence for the classifier to read.
GROUNDED_SOURCES = {"website", "pinned_tweet", "tweets", "github", "research"}


def _empty_state(title: str, guidance: str) -> None:
    """The one empty-state shape: what is empty, then what to do about it.

    Longlist/Shortlist/Memos already used this markup inline; Graph used a
    bare st.info, which read as a different product. An empty state that
    only states emptiness wastes the moment a new user most needs a next
    step, so `guidance` is required, not optional."""
    st.markdown(
        f'<div class="section-title">{title}</div>'
        f'<div class="section-sub">{guidance}</div>',
        unsafe_allow_html=True,
    )


def _warm_paths_of(lead: Lead) -> list:
    from scout.graph import company_node

    return WARM.get(company_node(lead)[0], [])


def _warm_paths_html(lead: Lead) -> str:
    """Who in the firm's network connects to this company, strongest first
    (scout.intros). Before Connections on purpose: a route to the founders
    outranks a fact about the graph. Empty when nothing connects."""
    paths = _warm_paths_of(lead)
    if not paths:
        return ""
    dots = {3: "●●●", 2: "●●○", 1: "●○○"}
    items = "".join(
        f'<div>{dots[x.strength]} {_e(x.text)} — <i>ask {_e(x.via)}</i></div>'
        for x in paths[:4])
    return (f'<div class="subtle" style="margin-top:6px">'
            f'<b>Warm paths</b>{items}</div>')


def _render_crm_row(lead: Lead, key_ns: str) -> None:
    """Where this startup stands in the firm's CRM, and a way to send it.

    Linked records open in the CRM; a failed push says why. The button
    queues a push for the worker when one is running (the click never waits
    on the CRM), else pushes inline. A startup with no company domain can't
    be matched to a CRM record, and says so instead of offering a button
    that would only fail."""
    hk = lead.account.handle.lower()
    links = {row["provider"]: row for row in CRM_LINKS.get(hk, [])}
    bits = []
    for row in links.values():
        label = "Attio" if row["provider"] == "attio" else "Affinity"
        if row.get("last_error"):
            bits.append(f'<span title="{_e(row["last_error"])}">⚠ {label}: last push '
                        'failed</span>')
        elif row.get("remote_url"):
            bits.append(f'<a href="{_e(row["remote_url"])}" target="_blank">In {label} ↗</a>')
        elif row.get("remote_id"):
            bits.append(f"In {label}")
    domain = crm_mod.company_domain_for(lead)
    if domain is None:
        bits.append("CRM: no company domain to match a record on")
    if bits:
        st.markdown(f'<div class="subtle" style="margin:4px 0">{" · ".join(bits)}</div>',
                    unsafe_allow_html=True)
    clean = [p for p, row in links.items() if row.get("remote_id") and not row.get("last_error")]
    if domain is None or len(clean) >= len(CRM_LABELS):
        return
    if st.button(f"Send to {' + '.join(CRM_LABELS)}", key=f"{key_ns}_crm_{hk}",
                 width="stretch"):
        worker = store.worker_status()
        if worker and worker.get("alive"):
            store.enqueue_job(jobs_mod.KIND_CRM, {"handles": [hk]}, actor=ACTOR, dedupe=True)
            st.session_state["toast"] = (f"Queued for {' + '.join(CRM_LABELS)} — "
                                         "the worker sends it within seconds.")
        else:
            with st.spinner(f"Sending to {' + '.join(CRM_LABELS)}…"):
                results = crm_mod.sync(store, settings, handles=[hk],
                                       thesis_name=thesis.name or "")
            failed = [r for r in results if r.error]
            st.session_state["toast"] = (
                f"CRM push failed: {failed[0].error[:120]}" if failed else
                f"Sent to {' + '.join(CRM_LABELS)}")
        st.rerun()


def _connections_html(lead: Lead) -> str:
    """The dossier's knowledge-graph block: this startup's cross-links to the
    REST of the database. Per-company facts (its own investors, founders)
    already render as chips; what earns space here is what links sideways —
    a backer with other portfolio companies in the pipeline, the acquirer
    and its other purchases, a shared smart-money watcher. Empty string when
    nothing cross-links: a Connections block with no connections is noise.
    """
    from scout.graph import company_node

    ckey, _ = company_node(lead)
    lines: list[str] = []

    # Backers of this company → their other portfolio companies here.
    for edge in _GRAPH_BY_DST.get(ckey, []):
        if edge["rel"] != "invested_in":
            continue
        siblings = [
            e["dst_label"] for e in _GRAPH_BY_SRC.get(edge["src_key"], [])
            if e["rel"] == "invested_in" and e["dst_key"] != ckey
        ]
        if siblings:
            shown = ", ".join(_e(x) for x in sorted(set(siblings))[:4])
            lines.append(f"<b>{_e(edge['src_label'])}</b> also backs {shown}")

    # The acquirer, and what else it bought from this database.
    for edge in _GRAPH_BY_SRC.get(ckey, []):
        if edge["rel"] != "acquired_by":
            continue
        others = [
            e["src_label"] for e in _GRAPH_BY_DST.get(edge["dst_key"], [])
            if e["rel"] == "acquired_by" and e["src_key"] != ckey
        ]
        line = f"Acquired by <b>{_e(edge['dst_label'])}</b>"
        if others:
            line += " — which also bought " + ", ".join(
                _e(x) for x in sorted(set(others))[:3])
        lines.append(line)

    # Shared smart-money watchers (capped: follows are the commonest edge).
    shared_watch: list[str] = []
    for edge in _GRAPH_BY_DST.get(ckey, []):
        if edge["rel"] != "follows":
            continue
        siblings = [
            e["dst_label"] for e in _GRAPH_BY_SRC.get(edge["src_key"], [])
            if e["rel"] == "follows" and e["dst_key"] != ckey
        ]
        if siblings:
            shown = ", ".join(_e(x) for x in sorted(set(siblings))[:3])
            shared_watch.append(f"{_e(edge['src_label'])} also follows {shown}")
    lines += shared_watch[:2]

    if not lines:
        return ""
    items = "".join(f"<div>· {line}</div>" for line in lines[:6])
    return f'<h4 class="dpane-h">Connections</h4><div class="subtle">{items}</div>'


def _grounding_chip(verdict: LLMVerdict) -> tuple[str, str] | None:
    """The evidence-trust chip: audit outcome first, else the classifier's
    own grounding claim. None for legacy verdicts (no claim either way)."""
    domain = urlparse(verdict.company_url or "").netloc.removeprefix("www.")
    suffix = f" · {domain}" if domain else ""
    if verdict.verification == "confirmed":
        return (f"✓ verified{suffix}", "accent")
    if verdict.verification == "corrected":
        return (f"✓ corrected{suffix}", "accent")
    if verdict.verification == "unverifiable":
        return ("⚠ unverifiable", "")
    if verdict.grounding in GROUNDED_SOURCES:
        return (f"grounded: {verdict.grounding.replace('_', ' ')}", "")
    if verdict.grounding is not None:
        return ("⚠ ungrounded", "")
    return None


# --------------------------------------------------------------------- styling


def _inject_css() -> None:
    st.markdown(
        """
        <style>
        /* Committed light appearance — matches .streamlit/config.toml [theme],
           which pins Streamlit's native widgets to the same look.
           Headline (headline.com) design language: warm cream paper, warm-black
           ink, butter-yellow brand accent, high-contrast serif display type
           (Fraunces ≈ Headline's serif), geometric sans for UI text (Figtree),
           uppercase letter-spaced micro-labels, hairline rules, pill buttons. */
        @import url('https://fonts.googleapis.com/css2?family=Fraunces:ital,opsz,wght@0,9..144,300..700;1,9..144,300..700&family=Figtree:ital,wght@0,300..700;1,300..700&display=swap');
        :root {
          --bg:#f4ebe0; --surface:#fbf5ec; --ink:#20180f; --ink-2:#4a4034;
          /* warm taupe secondary label; ≥4.5:1 on --bg, passes AA for text */
          --muted:#6b6052; --hair:rgba(32,24,15,0.14); --hair-strong:rgba(32,24,15,0.26);
          --ink-hover:#3a2e1f;  /* lifted --ink, for pressed/hovered dark fills */
          --accent:#20180f; --butter:#f2dc6c; --accent-soft:rgba(226,196,90,0.28);
          --track:rgba(32,24,15,0.08);
          /* ---- Semantic status colours. ONE value per meaning, each with a
             soft fill and a line variant, all warm to sit on the paper
             palette. Every status surface — chips, stance badges, banners,
             dots, job rows, chart marks — draws from these and nothing else.
             Do not introduce a second green for "good": there were briefly
             two greens and two reds meaning the same things, in cooler hues
             that fought the background. */
          --good:#2e6b34; --good-soft:rgba(46,107,52,0.14);
          --good-line:rgba(46,107,52,0.34); --good-wash:rgba(46,107,52,0.07);
          --bad:#7c2d20;  --bad-soft:rgba(178,58,44,0.12);
          --bad-line:rgba(178,58,44,0.32);
          /* 5.5:1 on --bg (AA); the old #8a6d1f was 4.1:1. */
          --warn:#735a14; --warn-soft:rgba(217,184,63,0.14);
          --warn-line:rgba(217,184,63,0.45);
          --split:#8a4d1f; --split-soft:rgba(200,110,40,0.14);
          --split-line:rgba(200,110,40,0.34);
          /* Deeper butter, for filled meters (score bars, run progress) —
             --butter is the highlight, this is the ink-on-paper version that
             holds up as a thin 4px bar. */
          --fill:#d9b83f;
          /* Radius scale. This was already implicit and consistent — meters
             at 3, controls at 10, cards at 12, readouts and popovers at 14,
             large containers at 16, pills. Naming it is what keeps a new
             surface picking a ROLE instead of inventing a seventh number. */
          --r-ctl:10px; --r-card:12px; --r-panel:14px; --r-lg:16px;
          /* Also the cap for meters: on a 4-6px bar it clamps to height/2,
             so every track and fill is a capsule without hand-computing
             2px / 2.5px / 3px per bar height. */
          --r-pill:980px;
          --shadow:0 1px 2px rgba(32,24,15,0.04), 0 8px 24px rgba(32,24,15,0.05);
          --serif:"Fraunces","Iowan Old Style",Georgia,"Times New Roman",serif;
          --sans:"Figtree",-apple-system,BlinkMacSystemFont,"Helvetica Neue",
            system-ui,sans-serif;
        }
        html, body, [class*="css"], .stMarkdown, button, input, textarea {
          font-family:var(--sans) !important;
          -webkit-font-smoothing:antialiased;
        }
        .stApp { background:var(--bg); }
        .block-container { padding-top:1.4rem; padding-bottom:4rem; max-width:1080px; }
        #MainMenu, footer, [data-testid="stToolbar"],
        [data-testid="stDecoration"] { visibility:hidden; height:0; }
        /* The header is hidden for chrome, NOT collapsed away: it carries the
           sidebar expand arrow, and the Startups rail is the only route to
           track, scope, thesis, search, sort, filters and the Feed/Database
           switch. Zeroing its height took that arrow with it, so collapsing
           the rail once left the page with no visible way to get it back. */
        header[data-testid="stHeader"] { background:transparent !important;
          height:0 !important; pointer-events:none; }
        header[data-testid="stHeader"] > * { visibility:hidden; }
        /* …except the » that reopens it. Streamlit 1.59 names this
           stExpandSidebarButton and renders it INSIDE the header, so the
           blanket rule above hid the only way back to the rail. */
        [data-testid="stExpandSidebarButton"] {
          visibility:visible !important; pointer-events:auto !important;
          position:fixed !important; top:14px; left:14px; z-index:1000; }
        /* The testid sits ON the button in 1.59, not on a wrapper — style the
           element itself, and the collapse side via its wrapper's child. */
        [data-testid="stExpandSidebarButton"],
        [data-testid="stSidebarCollapseButton"] button {
          background:var(--surface) !important; border:1px solid var(--hair) !important;
          border-radius:var(--r-ctl) !important; color:var(--ink) !important;
          box-shadow:0 1px 3px rgba(0,0,0,.07); }
        [data-testid="stExpandSidebarButton"]:hover,
        [data-testid="stSidebarCollapseButton"] button:hover {
          background:var(--bg) !important; border-color:var(--accent) !important; }
        /* The « that closes it, styled to match so the pair reads as one control. */
        [data-testid="stSidebarCollapseButton"] { visibility:visible !important; }

        /* Typography — serif display over sans body, like the Headline site */
        h1,h2,h3,h4 { font-family:var(--serif) !important; font-weight:600;
          letter-spacing:-0.01em; color:var(--ink); }
        /* Slim masthead — small wordmark + a one-line thesis, so content keeps
           the fold. Full thesis lives on the Thesis page. */
        .masthead { display:flex; align-items:baseline; gap:14px; margin:0 0 2px;
          min-width:0; }
        .masthead .brand { font-family:var(--serif); font-size:1.5rem; font-weight:600;
          letter-spacing:-0.015em; color:var(--ink); line-height:1; flex:none; }
        .masthead .thesis-line { font-family:var(--serif); font-style:italic;
          color:var(--muted); font-size:0.95rem; font-weight:400; line-height:1.3;
          white-space:nowrap; overflow:hidden; text-overflow:ellipsis; min-width:0;
          border-left:1px solid var(--hair); padding-left:14px; }
        /* Top bar — nav sits on the wordmark's row, pushed to the right edge. */
        .st-key-topnav [data-testid="stSegmentedControl"] { width:100%; }
        .st-key-topnav [role="radiogroup"] { justify-content:flex-end; }

        /* Left rail (sidebar) — the Startups feed's controls, so the results
           column is just results. Warm surface, hairline divider, full-width
           controls with visible labels. */
        section[data-testid="stSidebar"] { background:var(--surface);
          border-right:1px solid var(--hair); }
        section[data-testid="stSidebar"] [data-testid="stSidebarUserContent"] {
          padding-top:0.6rem; }
        .rail-title { font-family:var(--serif); font-size:1.35rem; font-weight:600;
          color:var(--ink); line-height:1.1; }
        section[data-testid="stSidebar"] [data-testid="stSegmentedControl"],
        section[data-testid="stSidebar"] [role="radiogroup"] { width:100%;
          flex-wrap:wrap; }
        section[data-testid="stSidebar"] label p { font-size:0.7rem !important;
          text-transform:uppercase; letter-spacing:0.09em; color:var(--muted);
          font-weight:600; }

        /* Cockpit feed rows. Each row is a REAL st.button (reliable click) with
           the warm-row visual painted as a decorative markdown overlay on top —
           pointer-events:none so a click anywhere on the row falls through to
           the button beneath. This inverts the old (broken) hack: the button is
           the normal in-flow element with real height, so it can't collapse to
           0px; the markdown is the absolute decorative layer. Scoped by the
           st-key-frow_ container class. */
        [class*="st-key-frow_"] { position:relative; margin-bottom:0; }
        /* Stance buttons: never break a label mid-word. The pane is narrow
           and "Strong yes" was rendering as "STRO NG YES". */
        [class*="st-key-voterow_"] [data-testid="stButton"] > button {
          white-space:nowrap; font-size:0.7rem; padding-left:4px;
          padding-right:4px; letter-spacing:0.02em; }
        [class*="st-key-frow_"] [data-testid="stButton"] { margin:0; }
        [class*="st-key-frow_"] [data-testid="stButton"] > button { width:100%;
          min-height:70px; padding:0; border:none; border-bottom:1px solid var(--hair);
          border-radius:0; background:transparent; outline:none; }
        [class*="st-key-frow_"] [data-testid="stButton"] > button:hover {
          background:var(--surface) !important; border-color:var(--hair); color:inherit; }
        [class*="st-key-frow_"] [data-testid="stButton"] > button:focus,
        [class*="st-key-frow_"] [data-testid="stButton"] > button:focus:not(:active) {
          outline:none; color:inherit; box-shadow:none; }
        /* …but a keyboard user must see where they are. */
        [class*="st-key-frow_"] [data-testid="stButton"] > button:focus-visible {
          box-shadow:inset 0 0 0 2px var(--ink) !important; }
        /* Selected row: light surface + accent bar, held across hover/focus
           (!important beats Streamlit's built-in primary-button theme hover). */
        [class*="st-key-frow_"] [data-testid="stButton"] > button[kind="primary"],
        [class*="st-key-frow_"] [data-testid="stButton"] > button[kind="primary"]:hover,
        [class*="st-key-frow_"] [data-testid="stButton"] > button[kind="primary"]:focus {
          background:var(--surface) !important; color:inherit;
          box-shadow:inset 3px 0 0 var(--accent) !important; }
        /* Hide the button's own label VISUALLY but keep it in the a11y tree, so
           the button's accessible name stays the startup title (display:none
           would strip it and leave an unnamed button). The overlay carries the
           visible row. */
        [class*="st-key-frow_"] [data-testid="stButton"] > button [data-testid="stMarkdownContainer"] {
          position:absolute; width:1px; height:1px; padding:0; margin:-1px;
          overflow:hidden; clip:rect(0,0,0,0); white-space:nowrap; border:0; }
        /* The visual row: absolutely overlaid, ignores pointer events, stretched
           to the button so its own grid can vertically center the content. */
        [class*="st-key-frow_"] [data-testid="stElementContainer"]:has(.frow) {
          position:absolute; inset:0; z-index:2; pointer-events:none; }
        [class*="st-key-frow_"] [data-testid="stElementContainer"]:has(.frow) [data-testid="stMarkdown"],
        [class*="st-key-frow_"] [data-testid="stElementContainer"]:has(.frow) [data-testid="stMarkdownContainer"] {
          width:100%; height:100%; }
        .frow { display:grid; grid-template-columns:38px 1fr 120px 48px; gap:14px;
          align-items:center; padding:0 16px; width:100%; height:100%; }
        .frow-av { width:34px; height:34px; border-radius:50%; background:var(--butter);
          display:flex; align-items:center; justify-content:center; font-family:var(--serif);
          font-weight:600; font-size:13px; color:var(--ink); }
        .frow-body { min-width:0; }
        .frow-nm { font-family:var(--serif); font-size:16px; font-weight:600; line-height:1.15;
          color:var(--ink); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
        .frow-sub { color:var(--muted); font-size:11.5px; margin-top:1px; white-space:nowrap;
          overflow:hidden; text-overflow:ellipsis; }
        /* One line, never more: the row is a fixed-height button, so anything
           that wraps spills into the next row (votes used to). */
        .frow-tags { display:flex; gap:5px; margin-top:5px; flex-wrap:nowrap;
          overflow:hidden; align-items:center; }
        .frow-tags .stance-inline { display:inline-flex; gap:3px; align-items:center;
          flex-shrink:0; }
        .frow-tags .stance-badge { height:18px; font-size:11px; }
        .frow-tags .stance-split { padding:1px 6px; font-size:11px; }
        .frow-tag { font-size:11px; letter-spacing:.04em; text-transform:uppercase;
          font-weight:600; padding:2px 7px; border-radius:var(--r-pill); border:1px solid var(--hair);
          color:var(--ink-2); white-space:nowrap; }
        .frow-fit .frow-fitlab { display:flex; justify-content:space-between;
          font-size:11px; color:var(--muted); letter-spacing:.04em; }
        .frow-fit .frow-fitlab b { font-family:var(--serif); font-size:12px; color:var(--ink); }
        .frow-bar { height:5px; background:var(--track); border-radius:var(--r-pill); overflow:hidden;
          margin-top:3px; }
        .frow-bar > i { display:block; height:100%; background:var(--accent); }
        .frow-bar.gold > i { background:var(--fill); }
        .frow-sc { font-family:var(--serif); font-size:24px; font-weight:600; text-align:right;
          color:var(--ink); }

        /* Cockpit detail pane (right column) — full-width dossier for the picked
           lead: header, score readout, reasoning, triage. */
        .dpane-head { display:flex; gap:12px; align-items:flex-start; }
        .dpane-av { width:44px; height:44px; border-radius:50%; background:var(--butter);
          display:flex; align-items:center; justify-content:center; font-family:var(--serif);
          font-weight:600; font-size:16px; color:var(--ink); flex:none; }
        .dpane-nm { font-family:var(--serif); font-size:22px; font-weight:600; line-height:1.1;
          color:var(--ink); }
        .dpane-sub { color:var(--muted); font-size:12.5px; margin-top:3px; }
        .dpane-summary { font-size:13.5px; line-height:1.5; color:var(--ink-2); margin-top:12px; }
        .dpane-meta { font-size:11px; letter-spacing:.04em; text-transform:uppercase;
          color:var(--muted); font-weight:600; margin-top:9px; }
        /* Stale = scored under an older tuning of the active thesis. Warned,
           not hidden: the number is still the best available, just older. */
        .stale-flag { color:var(--warn); font-weight:600; }
        /* The shared callout. It was named for ONE of its seven uses
           (thesis staleness); the rest are a stopped worker, an
           under-powered sample, a circular backtest. Severity is a
           modifier, so a disqualifying "do not trust these numbers" no
           longer looks identical to an advisory. */
        .notice { border:1px solid var(--warn-line); background:var(--warn-soft);
          border-radius:var(--r-card); padding:11px 14px; margin:4px 0 12px;
          font-size:13px; color:var(--ink-2); }
        .notice.bad { border-color:var(--bad-line); background:var(--bad-soft); }
        /* ---- collaboration: stances, splits, activity.
           A stance badge is one partner's initials, coloured by conviction;
           a row of them answers "who thinks what" without opening anything. */
        .stance-row { display:flex; gap:5px; align-items:center; margin:7px 0 2px;
          flex-wrap:wrap; }
        .stance-badge { display:inline-flex; align-items:center; justify-content:center;
          min-width:22px; height:22px; padding:0 5px; border-radius:var(--r-pill);
          font-size:11px; font-weight:700; letter-spacing:.02em;
          border:1px solid transparent; }
        /* The stance as a symbol beside the initials — colour alone can't
           carry it (colour-blind readers, greyscale printouts). */
        .stance-badge i { font-style:normal; margin-left:2px; }
        .stance-badge.strong_yes { background:var(--good); color:var(--surface); }
        .stance-badge.yes { background:var(--good-soft); color:var(--good);
          border-color:var(--good-line); }
        .stance-badge.unsure { background:var(--surface); color:var(--muted);
          border-color:var(--hair); }
        .stance-badge.pass { background:var(--bad-soft); color:var(--bad);
          border-color:var(--bad-line); }
        /* A split is the most interesting state a startup can be in here —
           it earns its own mark, not a muted one. */
        .stance-split { font-size:11px; font-weight:700; letter-spacing:.06em;
          text-transform:uppercase; color:var(--split);
          background:var(--split-soft); border:1px solid var(--split-line);
          border-radius:var(--r-pill); padding:2px 8px; }
        .act-row { display:flex; gap:10px; padding:9px 0; border-bottom:1px solid var(--hair);
          font-size:13px; align-items:baseline; }
        .act-who { font-weight:650; color:var(--ink); min-width:78px; }
        .act-what { color:var(--ink-2); flex:1; }
        .act-when { color:var(--muted); font-size:11.5px; white-space:nowrap; }
        .act-unread { background:var(--good-wash); margin:0 -10px; padding:9px 10px;
          border-radius:var(--r-ctl); }
        .cmt { border:1px solid var(--hair); border-radius:var(--r-card); padding:10px 12px;
          margin:7px 0; background:var(--bg); }
        .cmt-head { font-size:11.5px; color:var(--muted); margin-bottom:4px; }
        .cmt-body { font-size:13.5px; line-height:1.5; color:var(--ink-2);
          white-space:pre-wrap; }
        /* Status tones. Application code names the MEANING ("good", "bad"),
           never a colour — so a palette change is a CSS edit, not a Python
           one, and no surface can drift to its own private hex. */
        /* A secondary line set off from what precedes it — nine sites had
           been writing `style="margin-top:10px"` by hand. */
        .subtle.lead-in { margin-top:10px; }
        .tone { font-weight:650; }
        .tone-good { color:var(--good); }
        .tone-bad { color:var(--bad); }
        .tone-warn { color:var(--warn); }
        .tone-muted { color:var(--muted); }
        /* ---- backtest separation strip. Every scored company as a dot on
           the 0–100 axis: what AUC is a number for. The overlap between the
           rows is the honest part, and a chart shows it where a metric
           cannot. */
        .sep { width:100%; height:78px; display:block; overflow:visible; }
        .sep-win { fill:var(--good); fill-opacity:.75; }
        .sep-lose { fill:var(--bad); fill-opacity:.5; }
        .sep-th { stroke:var(--muted); stroke-width:.35; stroke-dasharray:1.5 1.5; }
        .sep-wrap { border:1px solid var(--hair); border-radius:var(--r-panel);
          background:var(--bg); padding:12px 14px 6px; margin:6px 0 4px; }
        .sep-lab { display:flex; justify-content:space-between; font-size:11px;
          letter-spacing:.04em; text-transform:uppercase; color:var(--muted);
          font-weight:600; }
        .sep-key { font-size:12px; color:var(--ink-2); margin-top:2px; }
        .sep-key b.win { color:var(--good); }
        .sep-key b.lose { color:var(--bad); }
        .dpane-readout { margin:16px 0 4px; border:1px solid var(--hair); border-radius:var(--r-panel);
          background:var(--bg); padding:16px; }
        .dpane-top { display:flex; align-items:baseline; justify-content:space-between; }
        .dpane-big { font-family:var(--serif); font-size:38px; font-weight:600; line-height:1;
          color:var(--ink); }
        .dpane-big small { font-size:14px; color:var(--muted); font-weight:500; }
        .dpane-fit { font-family:var(--serif); font-size:22px; font-weight:600; color:var(--ink); }
        .dpane-dims { display:flex; flex-direction:column; gap:10px; margin-top:14px; }
        .dpane-dim { display:grid; grid-template-columns:64px 1fr 26px; gap:10px; align-items:center; }
        .dpane-dlab { font-size:11px; letter-spacing:.06em; text-transform:uppercase;
          color:var(--muted); font-weight:600; }
        .dpane-bar { height:6px; background:var(--track); border-radius:var(--r-pill); overflow:hidden; }
        .dpane-bar > i { display:block; height:100%; background:var(--accent); }
        .dpane-dval { font-family:var(--serif); font-size:14px; text-align:right; font-weight:600;
          color:var(--ink); }
        .dpane-legend { font-size:11px; color:var(--muted); margin-top:11px; line-height:1.5; }
        .dpane-h { margin:16px 0 6px; font-size:11px; letter-spacing:.12em; text-transform:uppercase;
          color:var(--muted); }
        .dpane-p { margin:0 0 10px; font-size:13.5px; line-height:1.55; color:var(--ink-2); }
        /* Scoring breakdown inside the NARROW detail pane: reflow each .sigrow so
           the evidence text wraps to its own full-width line under [name·bar·pts]
           instead of a cramped fixed 34% column (the card face has room; the pane
           does not). */
        .dscore { margin-top:2px; }
        .dscore .subtle { display:block; margin-top:12px; }
        .dscore .sigrow { flex-wrap:wrap; gap:3px 8px; margin:7px 0; }
        .dscore .signame { flex:1 1 auto; min-width:0; font-size:0.82rem; }
        .dscore .sigtrack { flex:0 0 60px; order:2; }
        .dscore .sigpts { flex:0 0 auto; order:3; font-size:0.82rem; }
        .dscore .sigdetail { flex:1 1 100%; order:4; margin-left:0; font-size:0.76rem;
          line-height:1.4; color:var(--muted); white-space:normal; overflow:visible;
          text-overflow:clip; }
        .dscore .math-step { font-size:0.8rem; }

        .section-title { font-family:var(--serif); font-size:1.45rem; font-weight:600;
          letter-spacing:-0.01em; color:var(--ink); margin:0 0 2px; }
        .section-sub { color:var(--muted); font-size:0.92rem; margin:0 0 14px; }
        .subtle { color:var(--muted); font-size:0.88rem; }

        /* Tabs → centered pill control (Streamlit ≥1.59 react-aria markup);
           uppercase tracked labels, selected pill inverts to ink */
        .stTabs [role="tablist"] { gap:2px; background:var(--track); padding:3px;
          border-radius:var(--r-pill); width:fit-content; margin:1.4rem auto 1.6rem;
          border-bottom:none !important; }
        .stTabs [data-testid="stTab"] { height:34px; border-radius:var(--r-pill); padding:0 20px;
          background:transparent; border:none; display:flex; align-items:center; }
        .stTabs [data-testid="stTab"] p { font-size:0.74rem !important; font-weight:600;
          text-transform:uppercase; letter-spacing:0.08em; color:var(--ink-2); }
        .stTabs [data-testid="stTab"][aria-selected="true"] { background:var(--ink);
          box-shadow:none; }
        .stTabs [data-testid="stTab"][aria-selected="true"] p { color:var(--bg);
          font-weight:600; }
        .stTabs .react-aria-SelectionIndicator { display:none !important; }

        /* Buttons — thin-outline pills with uppercase tracked labels ("MORE") */
        .stButton button, .stDownloadButton button, .stFormSubmitButton button,
        [data-testid="stPopoverButton"] {
          border-radius:var(--r-pill); font-weight:600; font-size:0.74rem;
          text-transform:uppercase; letter-spacing:0.08em;
          border:1px solid var(--hair-strong); background:transparent; color:var(--ink);
          padding:0.38rem 1.05rem; transition:all .12s ease; box-shadow:none; }
        .stButton button:hover, .stDownloadButton button:hover,
        [data-testid="stPopoverButton"]:hover { border-color:var(--ink);
          color:var(--bg); background:var(--ink); }
        [data-testid="stPopoverButton"] p { font-size:0.74rem !important; }
        .stButton button[kind="primary"], .stFormSubmitButton button[kind="primary"] {
          background:var(--ink); border-color:var(--ink); color:var(--bg); }
        .stButton button[kind="primary"]:hover { background:var(--ink-hover);
          border-color:var(--ink-hover); color:var(--bg); }
        .stButton button:active { transform:scale(0.97); }
        .stButton button:disabled { opacity:0.4; cursor:not-allowed; }
        .stButton button:disabled:hover { border-color:var(--hair-strong);
          color:var(--ink); background:transparent; }
        .stButton button[kind="primary"]:disabled:hover { background:var(--ink);
          border-color:var(--ink); color:var(--bg); }

        /* Top-level nav — a segmented control styled exactly like the old
           tab pills, centered. Session-state-driven so buttons anywhere in
           the app can route to a page (card → Memos). */
        .st-key-topnav [role="radiogroup"] { margin:1.4rem auto 1.6rem; }
        .st-key-topnav [data-testid="stButtonGroup"] { display:flex;
          justify-content:center; }
        /* On a phone the six pages scroll sideways in one strip rather than
           wrapping into a second row of pills. */
        @media (max-width: 640px) {
          .st-key-topnav [role="radiogroup"] { flex-wrap:nowrap; overflow-x:auto;
            justify-content:flex-start;
            max-width:100%; margin:0.8rem 0 1rem; scrollbar-width:none; }
          .st-key-topnav [role="radiogroup"]::-webkit-scrollbar { display:none; }
          .st-key-topnav [data-testid="stButtonGroup"] button { flex:0 0 auto; }
        }
        /* Six pages on one row beside the wordmark: a touch tighter than the
           rail's pills (those have room to spare). */
        .st-key-topnav [data-testid="stButtonGroup"] button {
          padding:0.18rem 0.62rem !important; }
        .st-key-topnav [data-testid="stButtonGroup"] button p {
          letter-spacing:0.05em; }

        /* Segmented controls → the same pill group as the tabs. The track is
           the inner radiogroup (the outer testid node also wraps the label). */
        [data-testid="stButtonGroup"] [role="radiogroup"] { gap:2px;
          background:var(--track); padding:3px; border-radius:var(--r-pill); width:fit-content; }
        [data-testid="stButtonGroup"] button { border:none !important;
          border-radius:var(--r-pill) !important; min-height:30px;
          padding:0.18rem 0.9rem !important; background:transparent !important;
          box-shadow:none !important; }
        [data-testid="stButtonGroup"] button p { font-size:0.72rem !important;
          font-weight:600; text-transform:uppercase; letter-spacing:0.07em;
          color:var(--ink-2); }
        [data-testid="stButtonGroup"] button:hover p { color:var(--ink); }
        [data-testid="stButtonGroup"] button[aria-checked="true"] {
          background:var(--ink) !important; box-shadow:none !important; }
        [data-testid="stButtonGroup"] button[aria-checked="true"] p {
          color:var(--bg); font-weight:600; }
        [data-testid="stButtonGroup"] button:focus-visible,
        .stButton button:focus-visible {
          box-shadow:0 0 0 2px var(--bg), 0 0 0 4px var(--ink) !important; }

        /* Motion is decoration here: the pulsing dot and the sliding bar stop
           for readers who asked their system for less of it. */
        @media (prefers-reduced-motion: reduce) {
          *, *::before, *::after { animation:none !important; transition:none !important; }
        }

        /* Cards & tiles — cream paper panels with hairline rules */
        [data-testid="stVerticalBlockBorderWrapper"] {
          background:var(--surface); border:1px solid var(--hair); border-radius:var(--r-lg);
          box-shadow:var(--shadow);
          transition:box-shadow .18s ease, border-color .18s ease; }
        [data-testid="stVerticalBlockBorderWrapper"]:hover {
          border-color:var(--hair-strong);
          box-shadow:0 2px 4px rgba(32,24,15,0.05), 0 14px 36px rgba(32,24,15,0.08); }
        [data-testid="stVerticalBlockBorderWrapper"] > div > [data-testid="stVerticalBlock"] {
          padding:0.65rem 0.75rem; }
        .tile { background:var(--surface); border:1px solid var(--hair); border-radius:var(--r-lg);
          padding:16px 18px; box-shadow:var(--shadow); }
        .tile .label { color:var(--muted); font-size:0.7rem; text-transform:uppercase;
          letter-spacing:0.1em; font-weight:600; }
        .tile .value { font-family:var(--serif); color:var(--ink); font-size:1.8rem;
          font-weight:600; letter-spacing:-0.01em; line-height:1.15; margin-top:4px; }
        .tile .sub { color:var(--muted); font-size:0.8rem; margin-top:2px; }

        /* Chips — uppercase tracked micro-labels in tonal pills
           ("INFRASTRUCTURE" / "FINTECH" on the Headline portfolio page) */
        .chiprow { display:flex; flex-wrap:wrap; gap:6px; margin-top:9px; }
        .chip { display:inline-block; padding:3.5px 11px; border-radius:var(--r-pill);
          font-size:0.7rem; font-weight:600; text-transform:uppercase;
          letter-spacing:0.07em; background:var(--track); color:var(--ink-2);
          white-space:nowrap; }
        .chip.accent { background:var(--butter); color:var(--ink); font-weight:600; }
        .chip.status { background:var(--ink); color:var(--bg); }
        /* An alert is not a status: "acquired" must not look like "Shortlisted". */
        .chip.alert { background:var(--bad-soft); color:var(--bad);
          box-shadow:inset 0 0 0 1px var(--bad-line); }
        .chip.invalid { text-decoration:line-through; opacity:0.55; }

        .scorecap { color:var(--muted); font-size:0.7rem; text-transform:uppercase;
          letter-spacing:0.1em; font-weight:600; margin-top:2px; }

        /* Signal bars (single hue — magnitude) */
        .sigrow { display:flex; align-items:center; gap:10px; margin:5px 0; }
        .signame { flex:0 0 190px; font-size:0.82rem; color:var(--ink-2); }
        .sigtrack { flex:1; height:5px; border-radius:var(--r-pill); background:var(--track); }
        .sigfill { height:5px; border-radius:var(--r-pill); background:var(--ink); }
        .sigpts { flex:0 0 46px; text-align:right; font-size:0.82rem; color:var(--ink);
          font-variant-numeric:tabular-nums; font-weight:550; }
        .sigdetail { flex:0 0 34%; font-size:0.76rem; color:var(--muted);
          overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }

        .math-step { font-size:0.84rem; color:var(--muted); padding:2px 0;
          font-variant-numeric:tabular-nums; }
        .math-step b { color:var(--ink); font-weight:600; }

        /* Expanders — quiet */
        [data-testid="stExpander"] { border:none !important; box-shadow:none !important;
          background:transparent !important; }
        [data-testid="stExpander"] details { border:none !important; background:transparent; }
        [data-testid="stExpander"] summary { font-size:0.84rem; color:var(--muted);
          font-weight:500; }
        [data-testid="stExpander"] summary:hover { color:var(--ink);
          text-decoration:underline; text-underline-offset:3px; }

        /* Memo document — editorial reading layout inside the memo container */
        .memo-title { font-family:var(--serif); font-size:1.5rem; font-weight:600;
          letter-spacing:-0.01em; color:var(--ink); }
        .chip.pass { background:var(--bad-soft); color:var(--bad); }
        .chip.big { font-size:0.72rem; padding:4.5px 13px; vertical-align:3px;
          margin-left:10px; }
        .st-key-memodoc h2 { font-family:var(--serif); font-size:1.28rem;
          font-weight:600; letter-spacing:-0.01em; color:var(--ink);
          border-bottom:1px solid var(--hair); padding-bottom:6px;
          margin:1.5rem 0 0.6rem; }
        .st-key-memodoc p, .st-key-memodoc li { font-size:0.95rem;
          line-height:1.6; color:var(--ink-2); }
        .st-key-memodoc strong { color:var(--ink); }
        .st-key-memodoc table { border-collapse:collapse; width:100%;
          margin:8px 0 4px; }
        .st-key-memodoc th { font-size:0.7rem; text-transform:uppercase;
          letter-spacing:0.08em; color:var(--muted); font-weight:600;
          text-align:left; padding:6px 12px 6px 0;
          border-bottom:1px solid var(--hair-strong); }
        .st-key-memodoc td { font-size:0.88rem; color:var(--ink-2);
          padding:7px 12px 7px 0; border-bottom:1px solid var(--hair);
          vertical-align:top; }
        .st-key-memotldr { background:var(--accent-soft); border-radius:var(--r-card);
          padding:4px 16px 6px; margin:6px 0 4px; }
        .st-key-memotldr p, .st-key-memotldr li { font-size:0.92rem;
          color:var(--ink-2); }
        .st-key-memotldr [data-testid="stMarkdownContainer"] { padding:0; }

        /* Live scan banner (auto-refreshing fragment) — butter-yellow wash */
        .scanbar { background:var(--accent-soft); border-radius:var(--r-card); padding:10px 16px;
          font-size:0.88rem; color:var(--ink-2); margin:14px 0 0;
          display:flex; align-items:center; gap:9px; }
        .scanbar b { color:var(--ink); }
        .scanbar.failed { background:var(--bad-soft); }
        .scandot { width:8px; height:8px; border-radius:50%; background:var(--ink);
          flex:0 0 8px; animation:scanpulse 1.6s ease-in-out infinite; }
        @keyframes scanpulse { 0%,100% { opacity:1; transform:scale(1); }
          50% { opacity:0.35; transform:scale(0.8); } }

        /* Run progress panel — the pipeline stepper (Startups page) */
        .runpanel { background:var(--surface); border:1px solid var(--hair);
          border-radius:var(--r-lg); padding:16px 20px 14px; box-shadow:var(--shadow);
          margin:14px 0 4px; }
        .rp-head { display:flex; align-items:baseline; gap:12px; flex-wrap:wrap; }
        .rp-title { font-family:var(--serif); font-size:1.12rem; font-weight:600;
          color:var(--ink); }
        .rp-title .scandot { display:inline-block; margin-right:7px;
          vertical-align:1px; }
        .rp-meta { margin-left:auto; color:var(--muted); font-size:0.82rem;
          font-variant-numeric:tabular-nums; }
        .rp-meta b { color:var(--ink); font-weight:600; }
        .rp-steps { margin-top:10px; }
        .rp-step { display:flex; align-items:center; gap:12px; padding:8px 0;
          border-top:1px solid var(--hair); }
        .rp-dot { width:10px; height:10px; border-radius:50%; flex:0 0 10px; }
        .rp-dot.done { background:var(--good); }
        .rp-dot.current { background:var(--ink);
          animation:scanpulse 1.6s ease-in-out infinite; }
        .rp-dot.pending { background:transparent; border:1.5px solid var(--hair-strong); }
        .rp-name { flex:0 0 190px; font-size:0.88rem; color:var(--ink);
          font-weight:550; }
        .rp-name.pending { color:var(--muted); font-weight:400; }
        .rp-track { flex:1; height:5px; border-radius:var(--r-pill); background:var(--track);
          overflow:hidden; position:relative; }
        .rp-fill { height:5px; border-radius:var(--r-pill); background:var(--fill); }
        .rp-fill.done { background:var(--good); opacity:0.45; }
        .rp-fill.indet { width:32%; position:absolute; left:0; top:0;
          animation:rp-slide 1.9s ease-in-out infinite; }
        @keyframes rp-slide { 0% { left:-32%; } 100% { left:100%; } }
        .rp-right { flex:0 0 175px; text-align:right; font-size:0.79rem;
          color:var(--muted); font-variant-numeric:tabular-nums;
          overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
        .rp-detail { margin-top:9px; color:var(--ink-2); font-size:0.85rem; }
        .rp-est { color:var(--muted); font-size:0.84rem; margin:6px 0 10px; }
        .rp-est b { color:var(--ink); }

        hr { border-color:var(--hair) !important; margin:1.9rem 0 1.5rem !important; }
        [data-testid="stWidgetLabel"] p { font-size:0.83rem; color:var(--ink-2);
          font-weight:500; }

        /* Inputs — hairline borders, butter focus ring, one radius everywhere */
        .stTextInput [data-baseweb="input"], .stNumberInput [data-baseweb="input"],
        .stTextArea [data-baseweb="textarea"] {
          border-radius:var(--r-ctl) !important; border-color:var(--hair-strong) !important;
          background:var(--surface) !important; transition:border-color .12s ease,
          box-shadow .12s ease; }
        .stTextInput [data-baseweb="input"]:focus-within,
        .stNumberInput [data-baseweb="input"]:focus-within,
        .stTextArea [data-baseweb="textarea"]:focus-within {
          border-color:var(--ink) !important;
          box-shadow:0 0 0 3px var(--accent-soft); }
        .stSelectbox [data-baseweb="select"] > div,
        .stMultiSelect [data-baseweb="select"] > div {
          border-radius:var(--r-ctl) !important; border-color:var(--hair-strong) !important;
          background:var(--surface) !important; }
        .stSelectbox [data-baseweb="select"]:focus-within > div,
        .stMultiSelect [data-baseweb="select"]:focus-within > div {
          border-color:var(--ink) !important;
          box-shadow:0 0 0 3px var(--accent-soft); }

        /* Data tables — framed like cards */
        [data-testid="stDataFrame"], [data-testid="stDataFrameResizable"] {
          border-radius:var(--r-card); overflow:hidden; }
        [data-testid="stDataFrame"] > div { border-radius:var(--r-card); }

        /* Alerts & toasts — same rounding as everything else */
        [data-testid="stAlert"] { border-radius:var(--r-card); }
        [data-testid="stPopoverBody"] { border-radius:var(--r-panel); }
        </style>
        """,
        unsafe_allow_html=True,
    )


def _e(text: str | None) -> str:
    return html.escape(text or "", quote=True)


def _tile(label: str, value: str, sub: str = "") -> str:
    sub_html = f'<div class="sub">{sub}</div>' if sub else ""
    return f'<div class="tile"><div class="label">{label}</div><div class="value">{value}</div>{sub_html}</div>'


def _chips(items: list[tuple[str, str]]) -> str:
    """items: (text, css_class) — css_class in {"", "accent", "status", "alert"}.
    Deduped case-insensitively (a tag often repeats the sector or model)."""
    seen: set[str] = set()
    spans = []
    for text, cls in items:
        key = (text or "").strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        spans.append(f'<span class="chip {cls}">{_e(text)}</span>')
    return f'<div class="chiprow">{"".join(spans)}</div>' if spans else ""


def _initials(name: str, handle: str) -> str:
    src = (name or handle).strip()
    parts = [p for p in src.split() if p]
    if len(parts) >= 2:
        return (parts[0][0] + parts[1][0]).upper()
    return src[:2].upper() if src else "?"


# --------------------------------------------------------------------- helpers


def _ago(ts: str | datetime | None) -> str:
    """Compact relative time — "5m ago" or "in 10h" (scout.present)."""
    return relative_time(ts)


def _to_lines(items: list[str]) -> str:
    return "\n".join(items)


def _from_lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


# --------------------------------------------------- run launching & progress

PHASE_LABELS = {
    "starting": "Starting",
    "discovering": "Discover accounts",
    "fetching timelines": "Fetch timelines",
    "reading websites": "Read company websites",
    "classifying": "Claude classification",
    "verifying": "Adversarial verification",
    "scoring & saving": "Score & save",
    "hydrating": "Hydrate via X API",
    "preparing": "Load cached startups",
}
PHASE_BLURB = {
    "discovering": "X searches, watchlist follow-diff, GitHub & Hacker News legs",
    "fetching timelines": "recent tweets per candidate (wall-clock budgeted)",
    "reading websites": "fetch each candidate's site so Claude classifies from "
                        "real product copy, not bio pedigree",
    "classifying": "Claude reads each dossier: product, stage, sector, thesis fit",
    "verifying": "Claude re-reads each top startup's evidence and corrects "
                 "speculative verdicts",
    "scoring & saving": "weighted signals × fit multipliers → ranked startups",
    "hydrating": "fresh official X API reads for the shortlist",
    "preparing": "reload the latest run's startups and cached evidence",
}


def _fmt_dur(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60:02d}s" if seconds % 60 else f"{seconds // 60}m"
    return f"{seconds // 3600}h {(seconds % 3600) // 60}m"


def _iso_ts(ts: str | None) -> float:
    try:
        return datetime.fromisoformat(ts).timestamp() if ts else 0.0
    except ValueError:
        return 0.0


def _as_int(value) -> int | None:
    """Robust int coercion — SQLite may hand counters back as TEXT when the
    column was created from a NULL first write."""
    try:
        return int(value) if value is not None and value != "" else None
    except (TypeError, ValueError):
        return None


def _tail_log(path: str, max_lines: int = 30) -> str:
    """Last lines of a scan log without reading the whole file."""
    p = Path(path)
    if not path or not p.exists():
        return ""
    try:
        with open(p, "rb") as fh:
            fh.seek(max(p.stat().st_size - 16_000, 0))
            text = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    return "\n".join(lines[-max_lines:])


def _launch_scan(args: list[str], kind_hint: str, job_kind: str = "",
                 payload: dict | None = None) -> None:
    """Start background work — via the worker's queue when one is deployed,
    otherwise as a detached child of this process.

    Both paths matter. On a server with the worker running, queueing is
    correct: the job survives a Streamlit restart, both partners see it, and
    it serializes against scheduled runs. On a laptop running only
    `scout ui`, queueing would mean nothing ever happens, so the original
    subprocess launch stays the fallback. Either way the UI never blocks —
    progress comes from polling the store, and the log is tailed on demand.
    """
    # Click-time guard: the page may have rendered before another scan
    # started (buttons enabled), so re-check right before launching.
    if (store.current_scan() or {}).get("status") == "running":
        st.warning("A run is already in progress — wait for it to finish.")
        return

    worker = store.worker_status()
    if job_kind and worker and worker["alive"]:
        job_id = store.enqueue_job(job_kind, payload or {}, actor=ACTOR,
                                   dedupe=True)
        st.session_state["toast"] = (
            f"Queued — the worker picks it up within seconds (job {job_id})."
            if job_id else
            "That job is already queued or running."
        )
        st.rerun()
    log_dir = Path(settings.db_path).parent / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{kind_hint}-{datetime.now():%Y%m%d-%H%M%S}.log"
    env = {**os.environ, "TERM": "dumb", "NO_COLOR": "1", "COLUMNS": "120",
           "PYTHONUNBUFFERED": "1", "SCOUT_SCAN_LOG": str(log_path),
           # Attribute the run to the member who clicked, not the machine.
           "SCOUT_ACTOR": ACTOR}
    with open(log_path, "wb") as fh:
        fh.write(f"$ scout {' '.join(args)}\n".encode())
        subprocess.Popen([sys.executable, "-u", "-m", "scout.cli", *args],
                         cwd=PROJECT_ROOT, stdout=fh, stderr=subprocess.STDOUT,
                         env=env, start_new_session=True)
    st.session_state["launch_pending"] = time.time()
    st.session_state["last_log_path"] = str(log_path)
    st.session_state["toast"] = f"{run_label(kind_hint)} started — live progress below."
    st.rerun()


def _last_scan_durations(kind: str) -> dict[str, float] | None:
    """Per-phase seconds from the most recent successful scan of this kind."""
    if not store.db["scan_history"].exists():
        return None
    rows = list(store.db["scan_history"].rows_where(
        "kind = ? AND status = 'done'", [kind],
        order_by="finished_at DESC", limit=1))
    if not rows:
        return None
    log = json.loads(rows[0].get("phase_log_json") or "[]")
    if not log:
        return None
    out: dict[str, float] = {}
    for entry, nxt in zip(log, log[1:] + [{"at": rows[0].get("finished_at")}]):
        if entry["phase"] == "starting":
            continue
        dur = _iso_ts(nxt.get("at")) - _iso_ts(entry.get("at"))
        out[entry["phase"]] = out.get(entry["phase"], 0.0) + max(dur, 0.0)
    return out or None


def _estimate_scan(kind: str, max_accounts: int | None = None,
                   n_verify: int | None = None) -> tuple[float, float, dict[str, tuple[float, float]], str]:
    """(lo_s, hi_s, per-phase (lo, hi), caption). Empirical when a completed
    scan of this kind exists; otherwise a settings-based first-run estimate."""
    hist = _last_scan_durations(kind)
    if hist:
        per = {ph: (d * 0.6, d * 1.5) for ph, d in hist.items()}
        label = f"based on your last completed {kind}"
    elif kind == "run":
        budget = float(settings.sourcing_time_budget_s)
        n = float(max_accounts or settings.max_accounts)
        n_class = min(max(n * 0.5, 10.0), float(settings.llm_max_candidates))
        batch_waves = (math.ceil(n_class / max(settings.classify_batch_size, 1))
                       / max(settings.llm_concurrency, 1))
        per = {
            # discovery + timelines share one wall-clock budget — the pair
            # can't exceed it, which caps the whole network phase.
            "discovering": (min(60.0, budget * 0.15), budget * 0.45),
            "fetching timelines": (budget * 0.10, budget * 0.55),
            "reading websites": (10.0, min(100.0, n_class * 0.7)),
            "classifying": (batch_waves * 10.0, batch_waves * 25.0),
            "verifying": (settings.verify_top_n * 1.5, settings.verify_top_n * 4.0)
            if settings.verify_top_n else (0.0, 0.0),
            "scoring & saving": (5.0, 20.0),
        }
        label = ("first-run estimate — the network phase is hard-capped at "
                 f"{_fmt_dur(budget)}; real timings are learned after one run")
    elif kind == "verify":
        n = float(n_verify or 20)
        waves = (math.ceil(min(n, settings.llm_max_candidates)
                           / max(settings.classify_batch_size, 1))
                 / max(settings.llm_concurrency, 1))
        per = {"hydrating": (n * 0.6, n * 1.5),
               "reading websites": (5.0, min(60.0, n * 0.7)),
               "classifying": (waves * 10.0, waves * 25.0),
               "scoring & saving": (5.0, 15.0)}
        label = "first-run estimate"
    elif kind == "reclassify":
        n_class = float(settings.llm_max_candidates)
        waves = (math.ceil(n_class / max(settings.classify_batch_size, 1))
                 / max(settings.llm_concurrency, 1))
        per = {"preparing": (2.0, 10.0),
               "reading websites": (5.0, 60.0),
               "classifying": (waves * 10.0, waves * 25.0),
               "verifying": (settings.verify_top_n * 1.5, settings.verify_top_n * 4.0)
               if settings.verify_top_n else (0.0, 0.0),
               "scoring & saving": (5.0, 15.0)}
        label = "cache-first — unchanged verdicts and cached websites are free"
    else:  # source preview
        budget = float(settings.sourcing_time_budget_s)
        per = {"discovering": (min(60.0, budget * 0.2), budget)}
        label = "first-run estimate"
    lo = sum(v[0] for v in per.values())
    hi = sum(v[1] for v in per.values())
    return lo, hi, per, label


# ----------------------------------------------------------------------- page


# initial_sidebar_state="expanded": the Startups rail holds the ONLY controls
# for track, scope, thesis, search, sort and filters, and the Feed/Database
# switch. Streamlit's default ("auto") remembers a collapse across reloads and
# collapses on narrow viewports, which leaves that page looking like it simply
# has no controls — the reopen affordance is one small arrow. Forcing expanded
# means every fresh load starts usable; collapsing it by hand still works.
# "auto": open beside the page on a desktop, tucked away on a phone (where
# an open rail covered the whole list).
st.set_page_config(page_title="Scout", page_icon="🔭", layout="wide",
                   initial_sidebar_state="auto")
_inject_css()

# Toasts queued before an st.rerun() would be lost with a direct call —
# actions stash the message here and it fires on the following run.
if _pending_toast := st.session_state.pop("toast", None):
    st.toast(_pending_toast)
# A cockpit click that needs the whole page redrawn sets this (see
# _render_cockpit); a full run is that redraw, so it never carries over.
st.session_state.pop("_full_rerun", None)

settings = Settings(_env_file=ENV_PATH if ENV_PATH.exists() else None)


@st.cache_data(show_spinner=False, max_entries=4)
def _load_seeds(path: str, mtime_ns: int):
    """seeds.yaml, parsed once per file version — a YAML parse on every
    click was a fixed ~3 ms of each rerun."""
    return load_seeds(Path(path))


try:
    _seeds_mtime = SEEDS_PATH.stat().st_mtime_ns
except OSError:
    _seeds_mtime = 0  # missing: load_seeds raises its own clear error
seeds = _load_seeds(str(SEEDS_PATH), _seeds_mtime)
store = Store(Path(settings.db_path), cross_thread=True)
# Firm-shared runtime knobs (spend cap, model, run sizes) live in the DB and
# win over .env defaults, so every session and worker run agrees on them.
store.apply_settings_overrides(settings)


# ------------------------------------------------------------------ identity
# Streamlit-native OIDC when an [auth] block exists in secrets.toml (Google
# Workspace in production); a named dev identity otherwise, so local use and
# AppTest need no IdP. Every judgment write below is attributed to ACTOR.


def _current_user():
    """The authenticated identity, or None while login is still required.

    A wrapper (rather than st.user inline) so tests can monkeypatch identity
    and offline/dev sessions resolve to a stable local user."""
    try:
        auth_configured = "auth" in st.secrets
    except Exception:  # no secrets.toml at all
        auth_configured = False
    if not auth_configured:
        email = os.environ.get("SCOUT_DEV_USER", "local@scout")
        return SimpleNamespace(
            email=email, name=email.split("@")[0].title(), is_logged_in=True
        )
    try:
        user = st.user
        if not getattr(user, "is_logged_in", False):
            return None
        return user
    except Exception:
        # st.user unavailable (e.g. AppTest with auth secrets but no real
        # OIDC handshake) — treat as not signed in; the gate renders.
        return None


def _is_admin_email(email: str) -> bool:
    row = store.get_user(email) or {}
    always = {e.strip().lower() for e in
              os.environ.get("SCOUT_ADMIN_EMAILS", "").split(",") if e.strip()}
    return row.get("role") == "admin" or email in always


def _user_allowed(email: str) -> bool:
    """Allowlist from the settings table: an email domain and/or explicit
    emails (collab.email_allowed). Nothing configured = open — the bootstrap
    state; the first login becomes admin and locks it down in Settings.
    Admins always get in."""
    return email_allowed(email, store.get_setting("allowed_email_domain") or "",
                         store.get_setting("allowed_emails") or "",
                         is_admin=_is_admin_email(email))


_login_user = _current_user()
if _login_user is None:
    st.markdown(
        '<div class="masthead" style="margin-top:18vh;justify-content:center">'
        '<span class="brand">Scout</span></div>'
        '<div class="subtle" style="text-align:center;margin-top:8px">'
        "Sign in with your firm Google account to open the workspace.</div>",
        unsafe_allow_html=True,
    )
    _l, _c, _r = st.columns([2, 1, 2])
    if _c.button("Sign in with Google", type="primary", width="stretch"):
        st.login()
    st.stop()

ACTOR = (getattr(_login_user, "email", "") or "local@scout").strip().lower()
if not _user_allowed(ACTOR):
    st.error(
        f"{ACTOR} is not on this workspace's allowlist — "
        "ask an admin to add you (Settings → Workspace)."
    )
    if st.button("Sign out"):
        st.logout()
    st.stop()

store.actor = ACTOR
# Provision on first login; presence heartbeat throttled to ~once a minute.
if time.time() - st.session_state.get("user_seen_at", 0.0) > 60:
    st.session_state["current_user_row"] = store.ensure_user(
        ACTOR, name=getattr(_login_user, "name", "") or ""
    )
    st.session_state["user_seen_at"] = time.time()
# Read fresh every run (one primary-key lookup): the role is an
# authorization decision, and a cached row kept a demoted admin's rights
# alive in their open session.
CURRENT_USER = store.get_user(ACTOR) or st.session_state.get("current_user_row") or {}
IS_ADMIN = CURRENT_USER.get("role") == "admin"

# --- status changes -----------------------------------------------------------
# Every triage click funnels through _set_status so CRM write-back has ONE
# hook: a status at or past the firm's push threshold queues a CRM push for
# the worker (scout/crm.py). The click never waits on the CRM — and a
# Slack-style outage there can never break triage.
CRM_LABELS = crm_mod.configured(settings)


def _set_status(handle: str, *, status: str, **fields) -> None:
    store.set_pipeline(handle, status=status, **fields)
    if not CRM_LABELS or (store.get_setting("crm_auto_push") or "1") == "0":
        return
    if status in crm_mod.push_statuses(store.get_setting("crm_push_threshold")):
        store.enqueue_job(jobs_mod.KIND_CRM, {"handles": [handle.lstrip("@").lower()]},
                          actor=ACTOR, dedupe=True)

# --- thesis provenance ------------------------------------------------------
# Runs recorded before thesis identity existed carry only a strategy hash;
# backfilling on load means the pickers and provenance lines are populated for
# an existing database without a migration step the investor has to run.
# Gated to once per session per thesis tuning: Streamlit re-executes this
# script on EVERY interaction, and the backfills (window-function scans) plus
# the registry upsert are pure rework within an unchanged session.
# The thesis is resolved PER MEMBER (see scout.theses): an explicit id, then
# this member's own pointer, then the workspace default, then thesis.yaml.
# Loaded here rather than at import time because it needs both the store and
# the signed-in identity, neither of which exists further up.
if st.session_state.get("thesis_files_synced") != str(THESIS_PATH):
    # One-time adoption for installs whose theses only ever lived on disk.
    theses_mod.sync_files_to_db(store, THESIS_PATH)
    st.session_state["thesis_files_synced"] = str(THESIS_PATH)
thesis = theses_mod.resolve(store, actor=ACTOR, path=THESIS_PATH)
ACTIVE_THESIS_ID = ensure_thesis_id(thesis)
ACTIVE_VERSION = thesis_version(thesis, seeds)
if st.session_state.get("thesis_synced") != (ACTIVE_THESIS_ID, ACTIVE_VERSION):
    store.backfill_thesis_ids()
    # Naming a thesis that has already been running must not strand its
    # history under the slug the backfill derived from its statement.
    store.adopt_history(ACTIVE_THESIS_ID, thesis.thesis)
    store.backfill_verdict_provenance()
    store.upsert_thesis(
        ACTIVE_THESIS_ID,
        name=thesis.name or ACTIVE_THESIS_ID,
        statement=thesis.thesis,
        version=ACTIVE_VERSION,
        make_active=True,
    )
    st.session_state["thesis_synced"] = (ACTIVE_THESIS_ID, ACTIVE_VERSION)
_THESIS_ROWS = store.list_theses()


# Test mode (SCOUT_CACHE_GUARD=1): fingerprint the shared workspace when it is
# built and check it at the end of every run, so a mutation of the cached
# objects fails a test instead of leaking into every other session.
_CACHE_GUARD = os.environ.get("SCOUT_CACHE_GUARD") == "1"


def _workspace_fingerprint(leads, ledger, stale, edges) -> str:
    digest = hashlib.sha1()
    for lead in leads:
        digest.update(lead.model_dump_json().encode())
    for entry in ledger:
        digest.update(entry.model_dump_json().encode())
    digest.update(json.dumps(sorted(stale)).encode())
    digest.update(json.dumps(list(edges), sort_keys=True, default=str).encode())
    return digest.hexdigest()


@st.cache_resource(show_spinner=False, max_entries=4)
def _load_workspace(db_path: str, stamp: tuple, thesis_id: str, version: str):
    """The EXPENSIVE reads — the ledger window query, re-parsing ~every
    stored lead's JSON, and the edge table — as one cached unit.

    Keyed on store.ledger_stamp() (content), NOT the database file's mtime.
    That distinction is the whole point: triage is the most frequent action
    in the product, and an mtime key meant every "Longlist" click
    invalidated this and re-parsed the entire database to record one status
    change. Judgment state (pipeline, votes, overrides, attrs) is read
    fresh below instead — it is small, and it is exactly what a click
    changes.

    SHARED, NOT COPIED (st.cache_resource): every session and every rerun
    gets these same objects. cache_data unpickled a fresh copy per rerun —
    at 600 startups that cost more than re-querying, and left ~100 ms of
    garbage per click to collect. The price is a contract: everything
    returned here is READ-ONLY. Containers are tuples; a lead that needs
    changing (a manual override) is copied first; rankings are new lists
    (sorted(), never .sort()). SCOUT_CACHE_GUARD enforces it in tests.
    """
    stale = frozenset(store.stale_handles(thesis_id, version))
    leads = tuple(rescore_stale(store.load_latest_leads(), thesis, stale))
    latest_is_demo = bool(leads) and all(x.account.source == "demo" for x in leads)
    # The ledger is the person-centric view: best-known state per handle
    # across ALL runs. It backs the "All runs" scope and — always — the
    # Pipeline and Memos pages, so a triaged lead never degrades just
    # because it missed the latest run.
    ledger = tuple(rescore_stale_entries(
        store.load_lead_ledger(include_demo=latest_is_demo), thesis, stale))
    # The knowledge graph, whole: one row per relationship, so the
    # Connections block on each dossier is pure-python lookups, not a query
    # per render.
    edges = tuple(store.all_graph_edges())
    fingerprint = (_workspace_fingerprint(leads, ledger, stale, edges)
                   if _CACHE_GUARD else "")
    return leads, latest_is_demo, ledger, stale, edges, fingerprint


@st.cache_data(show_spinner=False, max_entries=8)
def _load_filtered_ledger(
    stamp: tuple,
    include_demo: bool,
    strategy_hash: str | None,
    thesis_id: str | None,
) -> list[LedgerEntry]:
    """The thesis/version-filtered ledger for the All-runs scope, cached the
    same way as the workspace loads (each filter combination is one entry)."""
    return store.load_lead_ledger(
        include_demo=include_demo,
        strategy_hash=strategy_hash,
        thesis_id=thesis_id,
    )


_WORKSPACE = _load_workspace(str(store.db_path), store.ledger_stamp(),
                             ACTIVE_THESIS_ID, ACTIVE_VERSION)
(
    leads, latest_is_demo, ledger, _stale, GRAPH_EDGES, _ws_fingerprint,
) = _WORKSPACE

# Judgment state, read fresh every rerun: small dict reads (one row per
# triaged startup), and the thing a triage click actually changes. Keeping
# these OUT of the cache above is what lets that click stay cheap while
# still showing the new status immediately.
pipeline = store.all_pipeline()
overrides = store.all_overrides()
filings_on_file = store.filings_by_handle()  # SEC Form Ds matched to tracked rows
attrs_by_handle = store.all_attrs()
votes_by_handle = store.all_votes()
comment_counts = store.all_comment_counts()
# What has been written to the firm's CRM (scout/crm.py), per handle.
CRM_LINKS = store.crm_links() if CRM_LABELS else {}
USERS = store.list_users()

# Graph lookups for the Connections block: connector node → the companies it
# touches, and company → its inbound/outbound edges. Built once per rerun
# from the cached edge list.
_GRAPH_BY_SRC: dict[str, list[dict]] = {}
_GRAPH_BY_DST: dict[str, list[dict]] = {}
for _edge in GRAPH_EDGES:
    _GRAPH_BY_SRC.setdefault(_edge["src_key"], []).append(_edge)
    _GRAPH_BY_DST.setdefault(_edge["dst_key"], []).append(_edge)
# Warm-intro paths: who in the firm's network connects to each company.
# Pure dict work over the cached edges; the network itself is judgment
# state (statuses, the firm's lists) and so is read fresh like pipeline.
NETWORK = intros_mod.network_for(store, ledger, pipeline, firm_name=thesis.firm_name or "")
WARM = intros_mod.warm_paths(GRAPH_EDGES, NETWORK)
counts: dict[str, int] = {}
for _row in pipeline.values():
    _status = _row.get("status") or "new"
    counts[_status] = counts.get(_status, 0) + 1

# Stance tallies per startup — what the cards, the Contested sort, and the
# partner-meeting agenda all read from.
VOTE_SUMMARIES = {
    handle: summary
    for handle, vs in votes_by_handle.items()
    if (summary := vote_summary(vs)) is not None
}
USER_NAMES = {u["id"]: (u.get("name") or u["id"].split("@")[0]) for u in USERS}


def _who(actor: str) -> str:
    """Short display name for an actor id (machine actors read as 'Scout')."""
    if not actor:
        return "—"
    if actor.startswith(("agent:", "system:", "schedule:")):
        return "Scout"
    return USER_NAMES.get(actor) or actor.split("@")[0]


def _actor_initials(actor: str) -> str:
    """Initials for a stance badge — distinct from _initials(name, handle),
    which builds a startup avatar."""
    parts = [p for p in re.split(r"[\s.]+", _who(actor)) if p]
    return "".join(p[0].upper() for p in parts[:2]) or "?"


def _my_stance(handle: str) -> str:
    """The signed-in member's own stance on a startup ("" if none)."""
    for vote in votes_by_handle.get(handle.lower(), []):
        if vote.actor == ACTOR:
            return vote.stance
    return ""


# The stance as a symbol, so a badge reads without its colour.
_STANCE_GLYPH = {"strong_yes": "++", "yes": "+", "unsure": "?", "pass": "−"}


def _stance_chips_html(handle: str, *, inline: bool = False) -> str:
    """Each partner's stance as an initial-badge row — who thinks what, at a
    glance, without opening anything. `inline` returns a span that sits in
    a one-line tag row (the feed row) instead of a block of its own."""
    summary = VOTE_SUMMARIES.get(handle.lower())
    if summary is None:
        return ""
    badges = "".join(
        f'<span class="stance-badge {stance}" role="img" '
        f'title="{_e(_who(actor))}: {_e(STANCE_LABELS.get(stance, stance))}" '
        f'aria-label="{_e(_who(actor))}: {_e(STANCE_LABELS.get(stance, stance))}">'
        f'{_e(_actor_initials(actor))}<i aria-hidden="true">{_STANCE_GLYPH.get(stance, "")}</i>'
        '</span>'
        for actor, stance in sorted(summary.by_actor.items())
    )
    split = '<span class="stance-split">Split</span>' if summary.contested else ""
    if inline:
        return f'<span class="stance-inline">{badges}{split}</span>'
    return f'<div class="stance-row">{badges}{split}</div>'


def _version_number(thesis_id: str, version: str) -> int:
    """1-based version ordinal — 'v3' reads where a 16-char hash does not."""
    history = store.thesis_version_history(thesis_id)
    return next(
        (h["n"] for h in history if h["version"] == version), len(history) + 1
    )


def _save_thesis(updated) -> str:
    """Persist a thesis edit.

    Database first — that is the copy both partners read, litestream backs
    up, and a replaced container keeps. thesis.yaml is only rewritten when
    the edited thesis IS the workspace default, so one member refining their
    own thesis cannot silently re-aim the scheduled run or their partner's
    workspace.
    """
    default_id = store.active_thesis_id()
    is_default = default_id in (None, "", ensure_thesis_id(updated))
    return theses_mod.persist(store, updated, path=THESIS_PATH,
                              write_active_file=is_default)


def _active_thesis_label() -> str:
    name = thesis.name or ACTIVE_THESIS_ID.replace("-", " ").title()
    return f"{name} · v{_version_number(ACTIVE_THESIS_ID, ACTIVE_VERSION)}"


def _lead_scored_under(lead: Lead) -> tuple[str, str] | None:
    """(thesis_id, version) a lead's current verdict was produced under."""
    row = store.verdict_provenance(lead.account.handle)
    if not row or not row.get("thesis_id"):
        return None
    return row["thesis_id"], row.get("thesis_version") or ""


def _is_stale(lead: Lead) -> bool:
    """True when this lead's score predates the active thesis's current tuning."""
    under = _lead_scored_under(lead)
    if under is None:
        return False
    thesis_id, version = under
    return thesis_id == ACTIVE_THESIS_ID and bool(version) and version != ACTIVE_VERSION


STALE_HANDLES = set(_stale)

# The investor's manual scoring, layered on top of every loaded lead BEFORE
# anything renders or ranks — adjusted dims/fit re-enter the score math, a
# pinned score wins outright (score.apply_override).
# The cached leads are shared and read-only (see _load_workspace), so an
# overridden lead is COPIED before its numbers change — only those few;
# everything else is the cached object itself.


def _with_override(lead: Lead) -> Lead:
    override = overrides.get(lead.account.handle.lower())
    if not override:
        return lead
    adjusted = lead.model_copy(deep=True)
    apply_override(adjusted, override, thesis)
    return adjusted


if overrides:
    leads = sorted((_with_override(x) for x in leads), key=lambda x: -x.score)
    ledger = sorted(
        (entry if not overrides.get(entry.lead.account.handle.lower())
         else entry.model_copy(update={"lead": _with_override(entry.lead)})
         for entry in ledger),
        key=lambda e: -e.lead.score,
    )
else:
    leads, ledger = list(leads), list(ledger)

entry_by_handle = {e.lead.account.handle.lower(): e for e in ledger}
lead_by_handle = {h: e.lead for h, e in entry_by_handle.items()}
latest_handles = {x.account.handle.lower() for x in leads}

# The user-owned data layer behind the startup database: a column schema
# (curated selects seeded once; user-managed afterwards) + per-startup
# values. Deleting a builtin column sticks — seeding only ever runs when
# the schema table has never existed.
store.ensure_default_columns([
    {"key": "vertical", "label": "Vertical", "type": "select",
     "options": CURATED_VERTICALS},
    {"key": "use_case", "label": "Use case", "type": "multiselect",
     "options": CURATED_USE_CASES},
    # Priority is the fund's judgment — auto-categorize must never fill it.
    {"key": "priority", "label": "Priority", "type": "select",
     "options": CURATED_PRIORITIES, "ai_fill": False},
])
db_columns = store.list_columns()


def _status_of(lead: Lead) -> str:
    return pipeline.get(lead.account.handle.lower(), {}).get("status") or "new"


# Top bar — wordmark + one-line thesis (left) and the page nav (right), on one
# slim row. Session-state-driven nav (unlike st.tabs) so any button can route to
# a page (_route below). The full thesis lives on the Thesis page.
PAGES = nav_mod.PAGES

# ---- Routing. Every way into a page goes through _route (buttons) or
# _apply_route (links): a Slack deep link ?p=<page>&s=<handle>, a button that
# jumps across pages, an alias (an old page name) set in `nav`. Routes are
# applied at the top of the NEXT run, before any widget renders — the only
# moment widget-backed state (the nav itself, a view switch, a filter) may be
# written.


def _route(page: str, view: str | None = None, *, handle: str | None = None,
           state: dict | None = None, rerun: bool = True) -> None:
    """Go to `page` (a page name or alias), optionally a `view` inside it,
    opening `handle`, with extra session `state` set on arrival. Callbacks
    pass rerun=False (Streamlit reruns after a callback anyway)."""
    st.session_state["_route"] = {"page": page, "view": view, "handle": handle,
                                  "state": state or {}}
    if rerun:
        st.rerun()


def _focus(handle: str, page: str) -> tuple[str, str | None]:
    """Open one startup on arrival. Returns (page, view) it ends up on: the
    Pipeline opens the stage the startup is actually in (a Slack link says
    "Shortlist" but the company may have moved on to a meeting since), and
    a page without a list (Activity, Settings…) — or a Pipeline link to a
    startup no longer in the pipeline — opens it in the Startups feed."""
    if page == "Memos":
        st.session_state["memo_pick"] = handle
        return page, None
    view = None
    if page == "Pipeline":
        view = nav_mod.stage_for_status((pipeline.get(handle) or {}).get("status"))
        if view is None:
            page = "Startups"
    sel_key = nav_mod.SELECTION_KEYS.get(page)
    if sel_key is None or page == "Startups":
        page, view, sel_key = "Startups", "Feed", nav_mod.SELECTION_KEYS["Startups"]
    st.session_state[sel_key] = handle
    # Explicit: if this startup isn't in the list, say so — never quietly
    # open the first row instead (deep links used to land on the wrong one).
    st.session_state[f"{sel_key}_explicit"] = handle
    if page == "Startups":
        st.session_state["feed_focus"] = handle
    return page, view


def _apply_route() -> None:
    route = st.session_state.pop("_route", None)
    qp_page, qp_handle = st.query_params.get("p"), st.query_params.get("s")
    if qp_page or qp_handle:
        route = {"page": qp_page or "Startups", "handle": qp_handle}
        st.query_params.clear()
    legacy = st.session_state.pop("nav_target", None)
    if legacy and not route:
        route = {"page": legacy}
    current = st.session_state.get("nav")
    if not route and current and current not in PAGES:
        route = {"page": current}  # an alias set directly
    if not route:
        st.session_state.setdefault("nav", nav_mod.LANDING)
        return
    page, view = nav_mod.resolve(route.get("page")) or (nav_mod.LANDING, None)
    view = route.get("view") or view
    state = dict(route.get("state") or {})
    if message := state.pop("toast", None):
        st.toast(message)  # the queued-toast pop has already run this pass
    for key, value in state.items():
        st.session_state[key] = value
    if handle := (route.get("handle") or "").lstrip("@").lower():
        page, focus_view = _focus(handle, page)
        view = focus_view or view
    st.session_state["nav"] = page
    if view and (vk := nav_mod.view_key(page)):
        st.session_state[vk] = view


_apply_route()


def _rail_view(page: str, format_func=None) -> str:
    """The page's title and view switch at the top of the rail; returns the
    selected view. Seeded rather than defaulted (a widget with both a
    default and a session value warns), and reset when a stored view no
    longer exists."""
    key, options = nav_mod.PAGE_VIEWS[page]
    if st.session_state.get(key) not in options:
        st.session_state[key] = options[0]
    st.sidebar.markdown(f'<div class="rail-title">{_e(page)}</div>',
                        unsafe_allow_html=True)
    return st.sidebar.segmented_control(
        "View", options, key=key, persist_state="session", required=True,
        label_visibility="collapsed", format_func=format_func or str,
    ) or options[0]


def _open_memo(handle: str) -> None:
    """The Memo / Write memo buttons: open the startup on Memos, and when it
    has no memo yet, start one — an explicit click is the only thing that
    spends on a memo (a deep link merely opens the page)."""
    has_memo = bool((pipeline.get(handle) or {}).get("brief"))
    _route("Memos", handle=handle,
           state={} if has_memo else {"memo_generate_for": handle})
def _on_quickfind() -> None:
    """Quick-find, from any page: one exact match opens that startup; any
    other term searches the feed across every run and track. A callback, so
    the box clears and the same name typed twice still works."""
    term = (st.session_state.get("quickfind") or "").strip()
    st.session_state["quickfind"] = ""
    if not term:
        return
    needle = term.lower().lstrip("@")
    exact = [h for h, lead in lead_by_handle.items()
             if needle in (h, display_name(lead).lower())]
    widen = {"leads_time_scope": "All runs", "leads_track": "Everything"}
    if len(exact) == 1:
        _route("Startups", "Feed", handle=exact[0], state=widen, rerun=False)
    else:
        _route("Startups", "Feed", state={**widen, "feed_q": term}, rerun=False)


_hdr_l, _hdr_find, _hdr_r = st.columns([0.8, 0.36, 1.84],
                                       vertical_alignment="center")
with _hdr_l:
    st.markdown(
        f'<div class="masthead"><span class="brand">Scout</span>'
        f'<span class="thesis-line">{_e(_active_thesis_label())} · '
        f'{_e(thesis.thesis) or "No thesis yet — open Thesis and describe one."}</span></div>',
        unsafe_allow_html=True,
    )
with _hdr_find:
    # Quick-find: the affordance missing from every page but Startups —
    # "where is that company again" shouldn't cost a page change and a
    # re-filter. Routes to the feed with the search applied. It sits in the
    # masthead ROW (its own column) rather than above the nav, so finding a
    # company never pushes the wordmark and nav down the page.
    st.text_input(
        "Find a startup", key="quickfind", label_visibility="collapsed",
        placeholder="⌕ Find…", on_change=_on_quickfind,
    )

with _hdr_r:
    with st.container(key="topnav"):
        # Opening the Activity feed (unfiltered) reads everything — mark it
        # BEFORE the badge is counted, so the badge doesn't lag a click
        # behind. The old cursor is kept so this visit still highlights what
        # was new. "Your taste" shows no events, so arriving there doesn't.
        _here = (st.session_state.get("nav"), st.session_state.get("activity_view", "Feed"))
        if _here == ("Activity", "Feed") and st.session_state.get("nav_last") != _here:
            st.session_state["act_seen_to"] = store.read_cursor(ACTOR)
            if (st.session_state.get("act_who", "Everyone") == "Everyone"
                    and st.session_state.get("act_kind", "Everything") == "Everything"):
                store.mark_read(ACTOR)
        _unread = store.unread_count(ACTOR)
        nav = st.segmented_control(
            "Page", PAGES, key="nav", label_visibility="collapsed", required=True,
            # The only decoration in the nav: how much happened while you
            # were asleep. With partners eight hours apart that is the first
            # question on opening the app.
            format_func=lambda p: (
                f"Activity ({_unread})" if p == "Activity" and _unread else p
            ),
        )
st.session_state["nav_last"] = (nav, st.session_state.get("activity_view", "Feed"))

st.session_state.setdefault(
    "page_loaded_at", datetime.now(timezone.utc).isoformat()
)


@st.fragment(run_every="4s")
def _scan_indicator() -> None:
    """Live scan status, visible on every tab. Auto-polls the store every few
    seconds (fragment rerun — the rest of the page is untouched). Shows a
    pulsing banner while a scan runs, and a refresh prompt when one finished
    after this page was loaded."""
    # The Startups page shows the full run panel (progress, then the
    # finished/failed state); a second banner there would say it twice.
    if st.session_state.get("nav") == "Startups":
        return
    scan = store.current_scan()
    if not scan:
        return
    label = run_label(scan.get("kind"))
    detail = f' · {scan["detail"]}' if scan.get("detail") else ""
    if scan.get("status") == "running":
        st.markdown(
            f'<div class="scanbar"><span class="scandot"></span>'
            f'<b>{_e(label)} in progress</b> — {_e(scan.get("phase") or "…")}'
            f'{_e(detail)} · started {_ago(scan.get("started_at"))} · '
            f'live progress on the <b>Startups</b> page</div>',
            unsafe_allow_html=True,
        )
    elif (scan.get("finished_at") or "") > st.session_state["page_loaded_at"]:
        outcome = "finished" if scan.get("status") == "done" else "failed"
        st.markdown(
            f'<div class="scanbar {"" if outcome == "finished" else "failed"}">'
            f'<b>{_e(label)} {outcome}</b> {_ago(scan.get("finished_at"))}'
            f'{_e(detail)}</div>',
            unsafe_allow_html=True,
        )
        # Done → refresh to see results; failed → dismiss. Either way the
        # banner goes away once acknowledged (it used to stay all session
        # after a failure).
        done = scan.get("status") == "done"
        if st.button("Refresh results" if done else "Dismiss",
                     key="scan_refresh" if done else "scan_dismiss"):
            st.session_state["page_loaded_at"] = datetime.now(timezone.utc).isoformat()
            st.rerun(scope="app")


_scan_indicator()


def _phase_durations(plog: list[dict], finished_at: str | None) -> dict[str, float]:
    """Seconds spent per phase, from the scan's phase log. The open phase
    (no successor) runs until finished_at, or until now while live."""
    end_default = _iso_ts(finished_at) if finished_at else time.time()
    durs: dict[str, float] = {}
    for entry, nxt in zip(plog, plog[1:] + [{"at": None}]):
        end = _iso_ts(nxt["at"]) if nxt.get("at") else end_default
        durs[entry["phase"]] = durs.get(entry["phase"], 0.0) + max(end - _iso_ts(entry.get("at")), 0.0)
    return durs


@st.fragment(run_every="2s")
def _run_panel() -> None:
    """The run cockpit (Startups page): a phase stepper with live progress bars,
    per-phase timings, an ETA, the current detail line, a Stop button, and a
    tail of the console log. Polls the store every 2s."""
    scan = store.current_scan()
    running = bool(scan) and scan.get("status") == "running"

    # Smooth the launch gap: the child takes a few seconds to import and
    # write its first scan row — show a starting state instead of nothing.
    pending = st.session_state.get("launch_pending")
    if pending:
        if running and _iso_ts(scan.get("started_at")) >= pending - 5:
            st.session_state.pop("launch_pending", None)
        elif time.time() - pending < 45:
            st.markdown(
                '<div class="runpanel"><div class="rp-head">'
                '<span class="rp-title"><span class="scandot"></span>Starting the pipeline…</span>'
                '</div><div class="rp-detail">Booting the scout process — the first phase '
                'reports in a few seconds.</div></div>',
                unsafe_allow_html=True,
            )
            return
        else:
            st.session_state.pop("launch_pending", None)
            st.error("The run never reported back — the log below has the reason.")
            tail = _tail_log(st.session_state.get("last_log_path", ""))
            if tail:
                st.code(tail, language=None)
            return

    just_finished = (
        bool(scan) and not running
        and (scan.get("finished_at") or "") > st.session_state["page_loaded_at"]
    )
    if not scan or (not running and not just_finished):
        return

    kind = scan.get("kind") or "run"
    phases: list[str] = json.loads(scan.get("phases_json") or "[]")
    current = scan.get("phase") or ""
    if not phases:  # legacy row (run started under old code)
        phases = [current] if current else []
    plog = json.loads(scan.get("phase_log_json") or "[]")
    durs = _phase_durations(plog, scan.get("finished_at"))
    _, _, per_est, _ = _estimate_scan(kind)
    cur_idx = phases.index(current) if current in phases else -1
    elapsed = max(time.time() - _iso_ts(scan.get("started_at")), 0.0)
    done_n, total_n = _as_int(scan.get("done")), _as_int(scan.get("total"))
    unit = scan.get("unit") or ""

    # ETA: finish the current phase (items → observed rate; seconds → budget
    # remainder; else estimate midpoint), then estimate midpoints for the rest.
    remaining = 0.0
    if running:
        phase_elapsed = durs.get(current, 0.0)
        if unit == "items" and done_n and total_n:
            rate = done_n / max(phase_elapsed, 1e-6)
            remaining += (total_n - done_n) / max(rate, 1e-6)
        elif unit == "s" and total_n:
            remaining += max(float(total_n) - phase_elapsed, 0.0)
        else:
            lo, hi = per_est.get(current, (30.0, 120.0))
            remaining += max((lo + hi) / 2 - phase_elapsed, (lo + hi) * 0.08)
        for ph in phases[cur_idx + 1:]:
            lo, hi = per_est.get(ph, (10.0, 30.0))
            remaining += (lo + hi) / 2

    rows_html = []
    for i, ph in enumerate(phases):
        if not running and scan.get("status") == "done":
            state = "done"
        elif i < cur_idx or (i == cur_idx and not running):
            state = "done" if i < cur_idx or scan.get("status") == "done" else "failed"
        elif i == cur_idx:
            state = "current"
        else:
            state = "pending"
        label = PHASE_LABELS.get(ph, ph.capitalize())
        blurb = PHASE_BLURB.get(ph, "")

        if state == "done":
            bar = '<div class="rp-fill done" style="width:100%"></div>'
            right = _fmt_dur(durs[ph]) if ph in durs else "—"
        elif state == "current":
            if unit == "items" and done_n is not None and total_n:
                frac = min(done_n / total_n, 1.0)
                bar = f'<div class="rp-fill" style="width:{frac * 100:.0f}%"></div>'
                right = f"{done_n}/{total_n} · {_fmt_dur(durs.get(ph, 0))}"
            elif unit == "s" and total_n:
                frac = min(durs.get(ph, 0.0) / float(total_n), 1.0)
                bar = f'<div class="rp-fill" style="width:{frac * 100:.0f}%"></div>'
                right = f"{_fmt_dur(durs.get(ph, 0))} of ≤{_fmt_dur(float(total_n))}"
            else:
                bar = '<div class="rp-fill indet"></div>'
                right = _fmt_dur(durs.get(ph, 0))
        elif state == "failed":
            bar = ""
            right = "failed here"
        else:
            lo, hi = per_est.get(ph, (0.0, 0.0))
            bar = ""
            right = f"~{_fmt_dur((lo + hi) / 2)}" if hi else ""
        dot_cls = {"done": "done", "current": "current",
                   "failed": "pending", "pending": "pending"}[state]
        name_cls = " pending" if state == "pending" else ""
        rows_html.append(
            f'<div class="rp-step"><div class="rp-dot {dot_cls}"></div>'
            f'<div class="rp-name{name_cls}" title="{_e(blurb)}">{_e(label)}</div>'
            f'<div class="rp-track">{bar}</div>'
            f'<div class="rp-right">{_e(right)}</div></div>'
        )

    if running:
        title = f'<span class="scandot"></span>{_e(run_label(kind))} in progress'
        meta = (f'elapsed <b>{_fmt_dur(elapsed)}</b> · '
                f'≈ <b>{_fmt_dur(remaining)}</b> left')
    elif scan.get("status") == "done":
        title = f'{_e(run_label(kind))} finished'
        meta = f'took <b>{_fmt_dur(_iso_ts(scan.get("finished_at")) - _iso_ts(scan.get("started_at")))}</b>'
    else:
        title = f'{_e(run_label(kind))} failed'
        meta = f'after {_fmt_dur(_iso_ts(scan.get("finished_at")) - _iso_ts(scan.get("started_at")))}'
    detail = scan.get("detail") or ""
    st.markdown(
        f'<div class="runpanel"><div class="rp-head">'
        f'<span class="rp-title">{title}</span>'
        f'<span class="rp-meta">{meta}</span></div>'
        f'<div class="rp-steps">{"".join(rows_html)}</div>'
        + (f'<div class="rp-detail">{_e(detail)}</div>' if detail else "")
        + '</div>',
        unsafe_allow_html=True,
    )

    b1, b2, _sp = st.columns([1, 1.3, 3.7])
    if running:
        if b1.button("Stop run", key="rp_stop"):
            # Cooperative first: the flag reaches whoever owns the process.
            # A worker-run scan is stopped by the worker (and not requeued);
            # only a run this UI launched on this machine is killed here — a
            # pid from another container means nothing (or something else).
            store.request_scan_stop(ACTOR)
            worker_owned = bool(store.jobs(status="running", limit=5))
            local = (scan.get("host") or socket.gethostname()) == socket.gethostname()
            if local and not worker_owned:
                pid = int(scan.get("pid") or 0)
                try:
                    os.killpg(pid, signal.SIGTERM)  # launched with its own session
                except (ProcessLookupError, PermissionError, ValueError, OSError):
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except (ProcessLookupError, PermissionError, ValueError, OSError):
                        pass
                store.scan_finish("failed", f"stopped by {_who(ACTOR)}")
                st.session_state["toast"] = "Run stopped."
            else:
                st.session_state["toast"] = (
                    "Stop requested — the worker ends the run within seconds.")
            st.rerun(scope="app")
    elif scan.get("status") == "failed":
        if b1.button("Dismiss", key="rp_dismiss"):
            st.session_state["page_loaded_at"] = datetime.now(timezone.utc).isoformat()
            st.rerun(scope="app")
    elif scan.get("status") == "done":
        if b1.button("View results", key="rp_refresh", type="primary"):
            st.session_state["page_loaded_at"] = datetime.now(timezone.utc).isoformat()
            # Land on the lead feed showing this run — the whole point of the
            # button. Clearing the scope key snaps it back to "Latest run".
            _route("Startups", "Feed", state={"leads_time_scope": "Latest run"})
    log_path = scan.get("log_path") or st.session_state.get("last_log_path", "")
    tail = _tail_log(log_path)
    if tail:
        with st.expander("Console log"):
            st.code(tail, language=None)

# ============================================================ STARTUPS · feed


def _override_editor(lead: Lead, ov: dict, key_ns: str) -> None:
    """The manual-scoring form (inside a card's Adjust-scoring popover).

    Sliders default to the CURRENT effective value; a dimension is persisted
    only when it was already overridden or the slider moved — untouched
    model scores are never frozen, so reclassification keeps updating them."""
    handle_key = lead.account.handle.lower()
    verdict = lead.llm
    st.markdown(
        '<div class="subtle">Your judgment on top of Claude\'s: adjusted sections '
        're-enter the same score math (bars, chips, and steps update everywhere); '
        'pinning the final score wins outright. Saved per startup, kept across '
        'runs. Use <b>Clear</b> to return to Claude\'s scoring.</div>',
        unsafe_allow_html=True,
    )
    existing_q = {k: float(v) for k, v in (ov.get("quality") or {}).items()}
    existing_s = {k: float(v) for k, v in (ov.get("sections") or {}).items()}
    new_quality: dict[str, float] = {}
    new_sections: dict[str, float] = {}
    fit_out: float | None = None
    if verdict is not None and verdict.quality and not verdict.scorecard:
        # LEGACY verdict (pre-scorecard cache): the flat v7 dim sliders.
        st.markdown("**Quality dimensions** (legacy rubric)")
        for dim, weight in thesis.quality_weights.items():
            if weight <= 0:
                continue
            effective = verdict.quality.get(dim)
            default = int(round((effective if effective is not None else 0.0) * 100))
            suffix = "" if effective is not None else " (no evidence — was excluded)"
            val = st.slider(
                f"{QUALITY_DIM_LABEL.get(dim, dim)}{suffix}", 0, 100, default,
                key=f"{key_ns}_ovq_{dim}_{handle_key}", format="%d%%",
                help=QUALITY_DIMENSIONS.get(dim, ""),
            )
            if dim in existing_q or val != default:
                new_quality[dim] = val / 100.0
    elif verdict is not None:
        # Scorecard verdict (or no rubric at all): section-level 0–100
        # sliders. An adjusted section replaces its computed score inside
        # the rollup — and can add a section that had no evidence.
        rb = rubric_mod.rubric_for(verdict.customer_type)
        sc = scorecard_score(verdict, thesis)
        computed = {s.key: s for s in (sc[1] if sc is not None else [])}
        st.markdown(f"**Scorecard sections — {rb.label}**")
        if existing_q:
            st.markdown(
                '<div class="subtle">Adjustments saved on the old flat rubric no '
                'longer apply to this verdict — <b>Clear</b> removes them.</div>',
                unsafe_allow_html=True,
            )
        for section in rb.sections:
            s = computed.get(section.key)
            score_now = s.score if s is not None else None
            default = int(round(score_now)) if score_now is not None else 0
            suffix = "" if score_now is not None else " (no evidence — was excluded)"
            val = st.slider(
                f"{section.label}{suffix}", 0, 100, default,
                key=f"{key_ns}_ovsec_{section.key}_{handle_key}",
                help="Criteria: " + ", ".join(c.label for c in section.criteria),
            )
            if section.key in existing_s or val != default:
                new_sections[section.key] = float(val)
    if verdict is not None:
        st.markdown("**Thesis fit**")
        fit_default = int(round((verdict.thesis_fit
                                 if verdict.thesis_fit is not None else 0.0) * 100))
        fit_val = st.slider("Thesis fit", 0, 100, fit_default,
                            key=f"{key_ns}_ovf_{handle_key}", format="%d%%",
                            label_visibility="collapsed",
                            help="How squarely the product matches the thesis.")
        if ov.get("fit") is not None or fit_val != fit_default:
            fit_out = fit_val / 100.0
    else:
        st.markdown(
            '<div class="subtle">No Claude verdict on this lead yet — only a '
            'pinned final score applies here.</div>',
            unsafe_allow_html=True,
        )
    pin = st.checkbox(
        "Pin the final score", value=ov.get("score") is not None,
        key=f"{key_ns}_ovp_{handle_key}",
        help="Bypass the math entirely and set the 0–100 score yourself.",
    )
    pin_val = None
    if pin:
        pin_val = float(st.number_input(
            "Pinned score", 0.0, 100.0,
            float(ov["score"]) if ov.get("score") is not None else float(lead.score),
            1.0, key=f"{key_ns}_ovs_{handle_key}", label_visibility="collapsed",
        ))
    note = st.text_input(
        "Why (kept with the adjustment)", value=ov.get("note") or "",
        key=f"{key_ns}_ovn_{handle_key}",
        placeholder="e.g. spoke to a customer — traction is real",
    )
    c1, c2 = st.columns(2)
    if c1.button("Save adjustments", type="primary",
                 key=f"{key_ns}_ovsave_{handle_key}", width="stretch"):
        store.set_override(handle_key, quality=new_quality or None,
                           sections=new_sections or None,
                           fit=fit_out, score=pin_val, note=note)
        st.session_state["toast"] = f"Scoring adjusted — {display_name(lead)}"
        st.rerun()
    if ov and c2.button("Clear", key=f"{key_ns}_ovclear_{handle_key}",
                        width="stretch"):
        store.clear_override(handle_key)
        st.session_state["toast"] = f"Back to Claude's scoring — {display_name(lead)}"
        st.rerun()


def _score_detail_html(lead: Lead, comps: dict) -> str:
    """The per-dimension scoring breakdown as one HTML block — the readiness
    scorecard (Q, section by section with its 1–3 criteria), thesis fit (F), X
    signals (S), and the firm value-add levers — in the shared .sigrow layout.
    Reused by the lead card (Database dossier) and the cockpit detail pane so
    the two never drift. `comps` is a score_components(lead, thesis) result."""
    verdict = lead.llm
    params = thesis.signal_params
    parts: list[str] = []
    # ---- Provenance. A score is meaningless without the thesis behind it:
    # "58.9" answers nothing until you know it was measured against THIS
    # thesis at THIS tuning. Rendered first, and flagged when the thesis has
    # moved on since — a stale number is still shown, never silently trusted.
    under = _lead_scored_under(lead)
    if under is not None:
        thesis_id, version = under
        row = next((r for r in _THESIS_ROWS if r["id"] == thesis_id), None)
        label = (row or {}).get("name") or thesis_id.replace("-", " ").title()
        vlabel = f" · v{_version_number(thesis_id, version)}" if version else ""
        stale = _is_stale(lead)
        parts.append(
            f'<div class="subtle lead-in">Scored against '
            f'<b>{_e(label)}{_e(vlabel)}</b>'
            + (
                ' · <span class="stale-flag">thesis has changed since</span>'
                if stale else ""
            )
            + "</div>"
        )
    # ---- Company quality (Q): the readiness scorecard, section by section with
    # the 1–3 criteria under each — hover a name for what it measures; the note
    # is the evidence each score rests on. Sections/criteria Claude could NOT
    # evidence show as excluded, never guessed. Legacy verdicts fall back to the
    # flat v7 rubric below.
    if verdict is not None and comps["scorecard"] is not None:
        result, sections = comps["scorecard"]
        parts.append(
            f'<div class="subtle lead-in">Scorecard '
            f'<b>Q {result.total:.0f} · {_e(BAND_LABELS[result.band])}</b> · '
            f'{params.score_weight_quality:.0%} of the blend — '
            f'{_e(result.rubric_label)} rubric, {result.n_present_sections} of '
            f'{result.n_sections} sections evidence-backed. Criteria are scored '
            '1–3 (● = point) from cited evidence only; unscored criteria are '
            'excluded and their weight renormalizes. Hover a row for what it '
            'measures.</div>'
        )
        wsum_s = sum(s.weight for s in sections) or 1.0
        sc_rows: list[str] = []
        for s in sections:
            tip = f"{100 * s.weight / wsum_s:.0f}% of the scorecard"
            if s.score is None:
                sc_rows.append(
                    f'<div class="sigrow" style="opacity:0.55">'
                    f'<div class="signame" title="{_e(tip)}"><b>{_e(s.label)}</b></div>'
                    f'<div class="sigtrack"></div>'
                    f'<div class="sigpts">—</div>'
                    f'<div class="sigdetail">no evidence — excluded, weight renormalizes</div></div>'
                )
                continue
            note = ("manual override — your number" if s.manual
                    else f"{s.n_present}/{s.n_total} criteria scored")
            sc_rows.append(
                f'<div class="sigrow"><div class="signame" title="{_e(tip)}"><b>{_e(s.label)}</b></div>'
                f'<div class="sigtrack"><div class="sigfill" style="width:{s.score:.0f}%"></div></div>'
                f'<div class="sigpts">{s.score:.0f}</div>'
                f'<div class="sigdetail">{_e(note)}</div></div>'
            )
            for c in s.criteria:
                if c.value is None:
                    continue
                pips = "●" * int(round(c.value)) + "○" * (3 - int(round(c.value)))
                sc_rows.append(
                    f'<div class="sigrow" style="margin-left:16px">'
                    f'<div class="signame" title="{_e(c.purpose)}">{_e(c.label)}</div>'
                    f'<div class="sigtrack"><div class="sigfill" style="width:{50 * (c.value - 1):.0f}%"></div></div>'
                    f'<div class="sigpts">{pips}</div>'
                    f'<div class="sigdetail" title="{_e(c.reason)}">{_e(c.reason)}</div></div>'
                )
            missing = [c.label for c in s.criteria if c.value is None]
            if missing and s.n_present:
                sc_rows.append(
                    f'<div class="sigrow" style="margin-left:16px;opacity:0.55">'
                    f'<div class="signame">not scored</div>'
                    f'<div class="sigtrack"></div><div class="sigpts">—</div>'
                    f'<div class="sigdetail" title="{_e(", ".join(missing))}">'
                    f'no evidence: {_e(", ".join(missing))}</div></div>'
                )
        parts.append(f'<div style="margin-top:4px">{"".join(sc_rows)}</div>')
        # ---- Thesis fit (F): one number, with Claude's reasoning.
        if verdict.thesis_fit is not None:
            parts.append(
                f'<div class="subtle lead-in">Thesis fit '
                f'<b>F {100 * min(max(verdict.thesis_fit, 0.0), 1.0):.0f}</b> · '
                f'{params.score_weight_fit:.0%} of the blend — '
                f'{_e(verdict.fit_reason or "no reasoning recorded")}</div>'
            )
    elif verdict is not None:
        weighted_dims = [(k, w) for k, w in thesis.quality_weights.items() if w > 0]
        wsum_q = sum(w for _, w in weighted_dims) or 1.0
        q = quality_score(verdict, thesis)
        if q is not None:
            lens = CUSTOMER_TYPE_LABEL.get(verdict.customer_type or "", "")
            known_n = sum(1 for k, _w in weighted_dims if k in verdict.quality)
            parts.append(
                f'<div class="subtle lead-in">Company quality '
                f'<b>Q {q:.0f}</b> · {params.score_weight_quality:.0%} of the blend — '
                f'legacy flat rubric, {known_n} of {len(weighted_dims)} dimensions '
                'evidence-backed'
                + (f", scored through the {_e(lens)} lens" if lens else "")
                + '. <b>Rescore latest run</b> (Startups → Run options) re-scores '
                'it on the new readiness scorecard. Hover a dimension for what it '
                'measures.</div>'
            )
            q_rows: list[str] = []
            for k, w in sorted(weighted_dims,
                               key=lambda kw: -(verdict.quality.get(kw[0], -1.0))):
                label = QUALITY_DIM_LABEL.get(k, k)
                tip = (f"{QUALITY_DIMENSIONS.get(k, '')} — "
                       f"{100 * w / wsum_q:.0f}% of the quality score")
                value = verdict.quality.get(k)
                if value is None:
                    q_rows.append(
                        f'<div class="sigrow" style="opacity:0.55">'
                        f'<div class="signame" title="{_e(tip)}">{_e(label)}</div>'
                        f'<div class="sigtrack"></div>'
                        f'<div class="sigpts">—</div>'
                        f'<div class="sigdetail">no evidence — excluded, weight renormalizes</div></div>'
                    )
                else:
                    value = min(max(value, 0.0), 1.0)
                    reason = verdict.quality_reasons.get(k, "")
                    q_rows.append(
                        f'<div class="sigrow"><div class="signame" title="{_e(tip)}">{_e(label)}</div>'
                        f'<div class="sigtrack"><div class="sigfill" style="width:{100 * value:.0f}%"></div></div>'
                        f'<div class="sigpts">{value:.0%}</div>'
                        f'<div class="sigdetail" title="{_e(reason)}">{_e(reason)}</div></div>'
                    )
            parts.append(f'<div style="margin-top:4px">{"".join(q_rows)}</div>')
        else:
            parts.append(
                '<div class="subtle lead-in">No scorecard on '
                'this verdict (older cache) — <b>Rescore latest run</b> (Startups → '
                'Run options) scores it on the readiness scorecard, or set the '
                'section scores yourself in <b>Adjust scoring</b>.</div>'
            )
        # ---- Thesis fit (F): one number, with Claude's reasoning.
        if verdict.thesis_fit is not None:
            parts.append(
                f'<div class="subtle lead-in">Thesis fit '
                f'<b>F {100 * min(max(verdict.thesis_fit, 0.0), 1.0):.0f}</b> · '
                f'{params.score_weight_fit:.0%} of the blend — '
                f'{_e(verdict.fit_reason or "no reasoning recorded")}</div>'
            )
    # ---- Signals (S): the deterministic momentum score — every signal that
    # fired, its weighted points, and the evidence. Not "X signals": they
    # include GitHub, Hacker News, arXiv, SEC and cross-source corroboration.
    hits = [s for s in lead.signals if s.value > 0]
    if comps["signals"] is not None:
        s_note = (f'{len(hits)} signal{"s" if len(hits) != 1 else ""} fired '
                  f'of {len(thesis.weights)} tracked'
                  if hits else "no signals fired")
        parts.append(
            f'<div class="subtle lead-in">Signals '
            f'<b>S {comps["signals"]:.0f}</b> · {params.score_weight_signals:.0%} '
            f'of the blend — {s_note}. Hover a signal for what it means; '
            'points = value × weight.</div>'
        )
    if hits:
        max_pts = max(s.contribution for s in hits) or 1.0
        parts.append("".join(
            f'<div class="sigrow"><div class="signame" title="{_e(SIGNAL_HELP.get(s.name, ""))}">{_e(s.name)}</div>'
            f'<div class="sigtrack"><div class="sigfill" style="width:{100 * s.contribution / max_pts:.0f}%"></div></div>'
            f'<div class="sigpts">{s.contribution:.1f}</div>'
            f'<div class="sigdetail" title="{_e(s.detail)}">{_e(s.detail)}</div></div>'
            for s in sorted(hits, key=lambda s: -s.contribution)
        ))
    # ---- Firm value-add: which of the firm's specific levers would accelerate
    # this startup, per the classifier.
    if verdict and verdict.value_add_fit is not None:
        firm = thesis.firm_name or "Firm"
        reason = f" — {verdict.value_add_reason}" if verdict.value_add_reason else ""
        parts.append(
            f'<div class="subtle lead-in">{_e(firm)} lift '
            f'{verdict.value_add_fit:.0%}{_e(reason)}</div>'
        )
        lever_labels = {x.key: x.label for x in thesis.firm_value_add}
        lever_help = {x.key: x.description for x in thesis.firm_value_add}
        levers = [(k, min(max(v, 0.0), 1.0))
                  for k, v in verdict.value_add_levers.items() if v > 0]
        if levers:
            parts.append('<div style="margin-top:4px">' + "".join(
                f'<div class="sigrow"><div class="signame" title="{_e(lever_help.get(k, ""))}">{_e(lever_labels.get(k, k))}</div>'
                f'<div class="sigtrack"><div class="sigfill" style="width:{100 * v:.0f}%"></div></div>'
                f'<div class="sigpts">{v:.0%}</div>'
                f'<div class="sigdetail"></div></div>'
                for k, v in sorted(levers, key=lambda kv: -kv[1])
            ) + '</div>')
    return "".join(parts)


def _score_math_html(lead: Lead, manual_score: float | None = None) -> str:
    """The step-by-step score math as one HTML block — how Q, F and S blend and
    which trust multipliers moved the number. The last step IS the score."""
    steps = "".join(
        f'<div class="math-step">{_e(desc)} → <b>{running:.1f}</b></div>'
        for desc, running in score_breakdown(lead, thesis, manual_score=manual_score)
    )
    return ('<div class="subtle lead-in">Score math — the blend '
            'renormalizes over the components this startup actually evidences, then '
            'trust multipliers apply:</div>'
            f'<div style="margin-top:2px">{steps}</div>')


def _cast_vote(handle: str, stance: str, why_key: str, name: str,
               surface: str = "feed") -> None:
    """A stance (or "" to clear it) with the reason typed so far — a
    callback, so the click's own rerun shows it. `name` empty = the reason
    alone was saved."""
    store.set_vote(handle, stance, st.session_state.get(why_key, ""),
                   thesis_id=ACTIVE_THESIS_ID)
    st.session_state["toast"] = (
        "Reason saved" if not name else
        f"Vote cleared — {name}" if not stance else
        f"{STANCE_LABELS[stance]} — {name}")
    if nav_mod.vote_needs_full_rerun(surface):
        st.session_state["_full_rerun"] = True


def _render_vote_row(lead: Lead, key_ns: str) -> None:
    """The four stance buttons + your rationale.

    A vote is separate from the pipeline status on purpose: status is the
    firm's shared state (whoever moved it last), a vote is YOUR named
    judgment. Two partners can hold opposite views without overwriting each
    other — which is what makes the Split badge and the meeting agenda
    possible."""
    handle = lead.account.handle
    hk = handle.lower()
    mine = _my_stance(hk)
    # Proportional widths + the nowrap rule below: at equal widths in the
    # narrow dossier pane "Strong yes" broke mid-word into "STRO NG YES".
    with st.container(key=f"voterow_{key_ns}_{hk}"):
        cols = st.columns([1.5, 1, 1.2, 1][: len(STANCES)] or [1] * len(STANCES))
    why_key = f"{key_ns}_why_{hk}"
    for col, (stance, _value) in zip(cols, STANCES.items()):
        selected = stance == mine
        # Clicking your current stance clears it — no separate control.
        col.button(
            STANCE_LABELS[stance],
            key=f"{key_ns}_vote_{stance}_{hk}",
            type="primary" if selected else "secondary",
            width="stretch",
            help="Click again to clear your vote" if selected else None,
            on_click=_cast_vote,
            args=(handle, "" if selected else stance, why_key, display_name(lead),
                  _SURFACE.get(key_ns, "feed")),
        )
    my_vote = next((v for v in votes_by_handle.get(hk, []) if v.actor == ACTOR), None)
    why = st.text_input(
        "Why (optional)", value=(my_vote.rationale if my_vote else ""),
        key=why_key, placeholder="One line — the reason you'd defend",
        label_visibility="collapsed",
    )
    if my_vote is not None and why.strip() != (my_vote.rationale or ""):
        st.button("Save reason", key=f"{key_ns}_savewhy_{hk}", on_click=_cast_vote,
                  args=(handle, my_vote.stance, why_key, "", _SURFACE.get(key_ns, "feed")))
    # Everyone else's stance, with their reasons — the disagreement, in full.
    others = [v for v in votes_by_handle.get(hk, []) if v.actor != ACTOR]
    if others:
        st.markdown(
            "".join(
                f'<div class="cmt-head">{_e(_who(v.actor))} · '
                f'<b>{_e(STANCE_LABELS.get(v.stance, v.stance))}</b>'
                + (f" — {_e(v.rationale)}" if v.rationale else "")
                + "</div>"
                for v in others
            ),
            unsafe_allow_html=True,
        )


def _render_comments(lead: Lead, key_ns: str, memo_version_id: int | None = None) -> None:
    """The comment thread for one startup. Append-only with soft delete, so
    a thread stays readable; @mentions ping Slack."""
    handle = lead.account.handle
    hk = handle.lower()
    thread = store.comments_for(hk)
    for comment in thread:
        st.markdown(
            f'<div class="cmt"><div class="cmt-head">{_e(_who(comment.actor))} · '
            f'{_e(_ago(comment.created_at.isoformat() if comment.created_at else ""))}'
            "</div>"
            f'<div class="cmt-body">{_e(comment.body)}</div></div>',
            unsafe_allow_html=True,
        )
    box_key = f"{key_ns}_cmt_{hk}"
    st.text_area(
        "Add a comment", key=box_key, height=72,
        placeholder="Context, a question, or @mention a partner…",
        label_visibility="collapsed",
    )
    # A callback, not an if-block: it runs before the next render, which is
    # the only moment the text box may be cleared — so a posted comment
    # never sits there inviting a second click. The button is never
    # disabled: a text area commits on blur, so a disabled button ate the
    # first click after typing.
    st.button("Comment", key=f"{key_ns}_cmtbtn_{hk}", on_click=_post_comment,
              args=(lead, box_key, memo_version_id))


def _post_comment(lead: Lead, box_key: str, memo_version_id: int | None) -> None:
    draft = (st.session_state.get(box_key) or "").strip()
    if not draft:
        return
    hk = lead.account.handle.lower()
    mentions = parse_mentions(draft, USERS)
    store.add_comment(hk, draft, mentions=mentions, memo_version_id=memo_version_id)
    if mentions:
        # Inline, not queued: a mention is worth a real-time ping, and
        # post_slack swallows its own failures.
        event = store.events(handle=hk, verbs=["comment_added"], limit=1)
        if event:
            notify.ping_mentions(store, event[0], display_name(lead))
    st.session_state[box_key] = ""
    st.session_state["toast"] = "Comment added"


def _render_assignment(lead: Lead, key_ns: str) -> None:
    """Who owns this startup. Freely reassignable — partners hand off."""
    hk = lead.account.handle.lower()
    current = (pipeline.get(hk, {}) or {}).get("assignee") or ""
    options = [""] + [u["id"] for u in USERS]
    labels = {"": "Unassigned", **{u["id"]: _who(u["id"]) for u in USERS}}
    # Keyed on the CURRENT owner: when a partner reassigns, the key changes
    # and the select remounts showing their choice. With a fixed key the
    # widget kept its old value and "picked != current" wrote it back over
    # the partner's change.
    st.selectbox(
        "Owner", options,
        index=options.index(current) if current in options else 0,
        format_func=lambda uid: labels.get(uid, uid),
        key=f"{key_ns}_assign_{hk}_{current or 'none'}",
        on_change=_assign_changed,
        args=(lead, f"{key_ns}_assign_{hk}_{current or 'none'}"),
    )


def _assign_changed(lead: Lead, widget_key: str) -> None:
    picked = st.session_state.get(widget_key) or ""
    hk = lead.account.handle.lower()
    store.set_assignment(lead.account.handle, picked or None)
    if picked and picked != ACTOR:
        event = store.events(handle=hk, verbs=["assigned"], limit=1)
        if event:
            notify.ping_assignment(store, event[0], display_name(lead))
    st.session_state["toast"] = f"Assigned to {_who(picked)}" if picked else "Owner cleared"


def _select_row(sel_key: str, handle: str) -> None:
    """Row click (a callback: the click's own rerun renders the selection —
    a button → st.rerun() cost a second full pass per click)."""
    st.session_state[sel_key] = handle


def _feed_row(lead: Lead, selected: bool, sel_key: str) -> None:
    """One compact, clickable lead row for the cockpit list (left column). The
    whole row is a real st.button (reliable click target); the warm-row visual
    is painted as a decorative markdown overlay on top of it (pointer-events:
    none, scoped by the container's st-key class), so a click anywhere on the
    row registers. Selection is shown by rendering the button as `primary`.
    A click selects the row through _select_row. The full dossier renders
    in the detail pane; the row shows just enough to scan and pick."""
    account, verdict = lead.account, lead.llm
    hk = account.handle.lower()
    identity = startup_identity(lead)
    title = identity[0] if identity else (account.name or account.handle)
    fit = verdict.thesis_fit if (verdict and verdict.thesis_fit is not None) else None
    fit_pct = f"{fit:.0%}" if fit is not None else "—"
    fit_w = fit * 100 if fit is not None else 0
    gold = " gold" if (fit is not None and fit >= 0.7) else ""
    # Orientation tags in priority order — the row is one line, so when it
    # fills, the least useful tag is the one that doesn't show: where it is
    # in the funnel (or its stage), a strong warm path ("we can reach them"
    # changes what gets opened first), the round ("already priced past our
    # entry point?"), then B2B/B2C.
    tags: list[str] = []
    status = _status_of(lead)
    if status != "new":
        tags.append(STATUS_LABELS.get(status, status))
    elif verdict and verdict.stage:
        tags.append(STAGE_LABEL.get(verdict.stage, verdict.stage))
    warm_paths = _warm_paths_of(lead)
    if warm_paths and warm_paths[0].strength >= 2:
        via = warm_paths[0].via
        tags.append(f"🤝 {via if len(via) <= 18 else via[:17] + '…'}")
    round_label = _funding_label(verdict, with_amount=False)
    if round_label:
        tags.append(round_label)
    if verdict and verdict.customer_type:
        tags.append(CUSTOMER_TYPE_LABEL.get(verdict.customer_type, verdict.customer_type))
    # Partners' stances ride along first: a split is the thing you most want
    # to notice without opening anything. They take room, so fewer tags fit.
    stances = _stance_chips_html(hk, inline=True)
    tag_html = stances + "".join(
        f'<span class="frow-tag">{_e(t)}</span>' for t in tags[:2 if stances else 4])
    html = (
        f'<div class="frow">'
        f'<div class="frow-av">{_e(_initials(title, account.handle))}</div>'
        f'<div class="frow-body"><div class="frow-nm">{_e(title)}</div>'
        f'<div class="frow-sub">@{_e(account.handle)} · {account.followers:,} followers</div>'
        f'<div class="frow-tags">{tag_html}</div></div>'
        f'<div class="frow-fit"><div class="frow-fitlab"><span>FIT</span><b>{_e(fit_pct)}</b></div>'
        f'<div class="frow-bar{gold}"><i style="width:{fit_w:.0f}%"></i></div></div>'
        f'<div class="frow-sc">{lead.score:.0f}</div></div>'
    )
    with st.container(key=f"frow_{hk}"):
        st.button(title or account.handle, key=f"fpick_{hk}", width="stretch",
                  type="primary" if selected else "secondary",
                  on_click=_select_row, args=(sel_key, hk))
        st.markdown(html, unsafe_allow_html=True)


def _dossier_chips(lead: Lead, entry: LedgerEntry | None, fresh: bool) -> list[tuple[str, str]]:
    """The dossier's state chips, most consequential first. A company that
    is no longer its own company leads — an acquired or wound-down company
    keeps its site, its X account and its press, so everything else here
    can look healthy while the deal does not exist. Then whether the
    product claim traced to evidence, where it sits in the funnel, and
    what changed since the last run."""
    account, verdict = lead.account, lead.llm
    hk = account.handle.lower()
    chips: list[tuple[str, str]] = []
    if verdict and verdict.company_status in ("acquired", "merged", "shut_down"):
        label = COMPANY_STATUS_LABELS[verdict.company_status]
        note = verdict.company_status_note.strip()
        chips.append((f"⚠ {label}" + (f" — {note}" if note else ""), "alert"))
    if verdict is not None and (g_chip := _grounding_chip(verdict)) is not None:
        chips.append(g_chip)
    status = _status_of(lead)
    if status != "new":
        chips.append((STATUS_LABELS.get(status, status), "status"))
    if overrides.get(hk):
        chips.append(("Adjusted", "accent"))
    if filed := filings_on_file.get(hk):
        # A government record of a raise: the one funding chip that is not
        # a model's reading of a bio.
        from scout.ingest.sec_src import money

        latest = filed[0]
        amount = latest.get("amount_sold") or latest.get("amount_offered")
        chips.append(("🏛 Form D" + (f" {money(amount)}" if amount else "")
                      + (f" · {latest['first_sale']}" if latest.get("first_sale") else ""),
                      "accent"))
    if entry and entry.is_new:
        chips.append(("New", "accent"))
    if entry and entry.score_delta is not None and abs(entry.score_delta) >= 1:
        arrow = "▲" if entry.score_delta > 0 else "▼"
        chips.append((f"{arrow} {abs(entry.score_delta):.0f} since last run",
                      "accent" if entry.score_delta > 0 else ""))
    # Run-scoped: only meaningful on a startup from the latest run.
    if fresh and account.recent_followed_by:
        chips.append((f"New follows: {', '.join(account.recent_followed_by[:3])}", "accent"))
    return chips


# Where a dossier sits, from its widget namespace — what decides whether a
# click inside the cockpit fragment needs the whole page redrawn.
_SURFACE = {"feeddet": "feed", "pipedet": "pipeline", "dbdet": "database"}


def _triage_move(handle: str, status: str, toast: str,
                 stage_key: str | None = None, notes_key: str | None = None,
                 surface: str = "feed", old_status: str = "new") -> None:
    """One funnel move, as a callback (no second full pass). A Save reads
    the stage and notes widgets' values from session state. A move that
    changes what the page lists asks for a full redraw (nav rules)."""
    fields = {}
    if stage_key is not None:
        status = LABEL_TO_STATUS.get(st.session_state.get(stage_key), "shortlisted")
    if notes_key is not None:
        fields["notes"] = st.session_state.get(notes_key, "")
    _set_status(handle, status=status, **fields)
    st.session_state["toast"] = toast
    if nav_mod.triage_needs_full_rerun(surface, old_status, status):
        st.session_state["_full_rerun"] = True


def _triage_actions(lead: Lead, ns: str) -> None:
    """The funnel move for this startup — one state machine wherever a
    dossier renders: new → Longlist / Pass; longlisted → Shortlist /
    Remove; in the pipeline → stage + notes; passed → Restore. Every move
    goes through _set_status (the CRM hook), from a click callback."""
    account = lead.account
    hk = account.handle.lower()
    name = display_name(lead)
    status = _status_of(lead)

    surface = _SURFACE.get(ns, "feed")

    def move(col, label: str, key: str, new_status: str, toast: str,
             primary: bool = False, **extra) -> None:
        col.button(label, key=key, type="primary" if primary else "secondary",
                   width="stretch", on_click=_triage_move,
                   args=(account.handle, new_status, toast),
                   kwargs={**extra, "surface": surface, "old_status": status})

    if status == "longlisted":
        c1, c2 = st.columns(2)
        move(c1, "Shortlist", f"{ns}_short_{hk}", "shortlisted", f"Shortlisted {name}",
             primary=True)
        move(c2, "Remove", f"{ns}_rm_{hk}", "new", f"Removed {name} from the longlist")
    elif status in WIN_STAGES:
        # In the funnel: move the stage (including back to Longlist) and keep
        # notes right here.
        stage_opts = [STATUS_LABELS["longlisted"]] + [STATUS_LABELS[s] for s in WIN_STAGES]
        cur_label = STATUS_LABELS.get(status, STATUS_LABELS["shortlisted"])
        st.selectbox("Pipeline stage", stage_opts,
                     index=stage_opts.index(cur_label) if cur_label in stage_opts else 0,
                     key=f"{ns}_stage_{hk}")
        st.text_area("Notes", value=(pipeline.get(hk, {}).get("notes") or ""),
                     key=f"{ns}_notes_{hk}", height=84,
                     placeholder="Call notes, next step, owner…")
        c1, c2 = st.columns(2)
        move(c1, "Save", f"{ns}_save_{hk}", status, f"Saved {name}", primary=True,
             stage_key=f"{ns}_stage_{hk}", notes_key=f"{ns}_notes_{hk}")
        move(c2, "Remove", f"{ns}_rm_{hk}", "new", f"Removed {name} from the pipeline")
    elif status == "passed":
        move(st, "Restore", f"{ns}_restore_{hk}", "new", f"Restored {name}")
    else:
        c1, c2 = st.columns(2)
        move(c1, "Longlist", f"{ns}_long_{hk}", "longlisted", f"Longlisted {name}",
             primary=True)
        move(c2, "Pass on it", f"{ns}_pass_{hk}", "passed", f"Passed on {name}")


def _detail_pane(lead: Lead, *, entry: LedgerEntry | None = None, key_ns: str = "feeddet",
                 secondary: list[Lead] | None = None) -> None:
    """THE dossier — the cockpit's right pane (Startups feed, Pipeline) and
    the Database's selected row render this one function, so the two can
    no longer disagree about what a startup is or how to move it (they used
    to: the Database card had its own triage rules and chips).

    Order is the order of questions: what is it and is it still a company
    (header, state chips, summary), how good (score readout), can we reach
    them (warm paths), what do I think (vote), what do we do (triage, memo,
    scoring), what does the firm think (discussion) — then the reasoning
    for whoever wants it: why, how it scored, connections, audit, evidence,
    and what it scored under earlier theses. `key_ns` namespaces widget
    keys; `entry` (cross-run movement) defaults to the ledger's."""
    account, verdict = lead.account, lead.llm
    hk = account.handle.lower()
    ns = key_ns
    entry = entry or entry_by_handle.get(hk)
    status = _status_of(lead)
    comps = score_components(lead, thesis)
    identity = startup_identity(lead)
    title = identity[0] if identity else (account.name or account.handle)
    fit = verdict.thesis_fit if (verdict and verdict.thesis_fit is not None) else None
    fit_str = f"{fit:.0%}" if fit is not None else "—"
    dims = [(dl, dv) for dl, dv in (("Quality", comps["quality"]),
                                    ("Fit", comps["fit"]), ("Signal", comps["signals"]))
            if dv is not None]
    dim_html = "".join(
        f'<div class="dpane-dim"><span class="dpane-dlab">{dl}</span>'
        f'<div class="dpane-bar"><i style="width:{dv:.0f}%"></i></div>'
        f'<span class="dpane-dval">{dv:.0f}</span></div>' for dl, dv in dims)
    company_url = (verdict.company_url or "").strip() if verdict else ""
    link = f'<a href="{_e(company_url or account.url)}" target="_blank">↗ site</a>'
    summary = ((verdict.product_summary if verdict else "")
               or (verdict.one_line_summary if verdict else "") or account.bio or "")
    # Sector context: "what space is this in" is the first question asked
    # of any startup, and the dense list row has no room for it.
    funding = _funding_label(verdict)
    model = (verdict.business_model if verdict else "") or ""
    customers = (CUSTOMER_TYPE_LABEL.get(verdict.customer_type, verdict.customer_type)
                 if verdict and verdict.customer_type else "")
    if customers and customers.lower() in model.lower():
        customers = ""  # "B2B SaaS · B2B" says it twice
    meta_line = " · ".join(
        x for x in (
            (verdict.stage if verdict else "") or "",
            funding,
            (verdict.sector if verdict else "") or "",
            (verdict.subsector if verdict else "") or "",
            model,
            customers,
        ) if x
    )
    chips = _dossier_chips(lead, entry, fresh=hk in latest_handles)
    also = ('<div class="dpane-meta">Also tracking: '
            + ", ".join(f"@{_e(x.account.handle)}" for x in secondary) + "</div>"
            if secondary else "")
    why = (verdict.why_interesting if verdict else "") or ""
    audit = (verdict.verification_note if verdict else "") or ""
    st.markdown(
        '<div class="dpane">'
        f'<div class="dpane-head"><div class="dpane-av">{_e(_initials(title, account.handle))}</div>'
        f'<div style="min-width:0"><div class="dpane-nm">{_e(title)}</div>'
        f'<div class="dpane-sub">@{_e(account.handle)} · {account.followers:,} followers · {link}</div>'
        f'</div></div>'
        + (_chips(chips) if chips else "")
        + (f'<div class="dpane-summary">{_e(summary)}</div>' if summary else "")
        + (f'<div class="dpane-meta">{_e(meta_line)}</div>' if meta_line else "")
        + also
        + '<div class="dpane-readout"><div class="dpane-top">'
        f'<div class="dpane-big">{lead.score:.0f}<small> / 100</small></div>'
        '<div style="text-align:right"><div class="scorecap">Thesis fit</div>'
        f'<div class="dpane-fit">{_e(fit_str)}</div></div></div>'
        f'<div class="dpane-dims">{dim_html}</div>'
        '<div class="dpane-legend">Quality = product &amp; founder strength · '
        'Fit = match to your thesis · Signal = public momentum (investor follows, '
        'launches, GitHub, filings).</div></div>'
        + '</div>',
        unsafe_allow_html=True,
    )
    # How to reach them, right under the score: the first question after
    # "is this interesting" is "who do we know". Empty when nothing connects.
    if warm := _warm_paths_html(lead):
        st.markdown(warm, unsafe_allow_html=True)
    # Your stance, above the funnel move: what YOU think is a separate
    # question from where the startup sits in the firm's pipeline, and it is
    # the one only you can answer.
    st.markdown('<div class="dpane-meta">Your call</div>', unsafe_allow_html=True)
    _render_vote_row(lead, ns)
    st.write("")

    # Triage directly under the score, so you can act the instant you select
    # a startup, without scrolling past the reasoning below.
    _triage_actions(lead, ns)
    ov = overrides.get(hk) or {}
    m1, m2 = st.columns(2)
    memo_label = "Open memo" if pipeline.get(hk, {}).get("brief") else "Write memo"
    if m1.button(memo_label, key=f"{ns}_memo_{hk}", width="stretch",
                 help="The investment memo lives on the Memos page — this opens "
                      "it there, or starts one."):
        _open_memo(hk)
    with m2.popover("Adjust scoring", width="stretch"):
        _override_editor(lead, ov, ns)

    # Where it stands in the firm's CRM — only for startups in the funnel.
    if CRM_LABELS and status in crm_mod.THRESHOLDS + ["won"]:
        _render_crm_row(lead, ns)

    # Discussion sits between the action and the reasoning: it is the firm's
    # own evidence, and it belongs next to the model's.
    n_comments = comment_counts.get(hk, 0)
    with st.expander(f"Discussion{f' ({n_comments})' if n_comments else ''}",
                     expanded=bool(n_comments)):
        _render_assignment(lead, ns)
        _render_comments(lead, ns)

    # Reasoning lives BELOW the action: why this score, the full per-dimension
    # breakdown (readiness scorecard + criteria, thesis fit, signals, firm
    # lift, score math), then connections, the audit and the evidence. Read
    # it when you want it; act above when you don't.
    if why:
        st.markdown(f'<h4 class="dpane-h">Why this score</h4><p class="dpane-p">{_e(why)}</p>',
                    unsafe_allow_html=True)
    detail_html = _score_detail_html(lead, comps)
    if detail_html:
        adjusted = (
            '<div class="subtle" style="margin-bottom:6px">✎ Manually adjusted'
            + (f' — “{_e(ov["note"])}”' if ov.get("note") else "")
            + ' · your numbers are folded into everything below; revisit them '
            'in <b>Adjust scoring</b>.</div>' if ov else "")
        st.markdown(
            '<h4 class="dpane-h">How it scored</h4>'
            f'<div class="dscore">{adjusted}{detail_html}'
            f'{_score_math_html(lead, ov.get("score"))}</div>',
            unsafe_allow_html=True,
        )
    if connections := _connections_html(lead):
        st.markdown(connections, unsafe_allow_html=True)
    if audit:
        st.markdown(f'<h4 class="dpane-h">Audit</h4><p class="dpane-p">{_e(audit)}</p>',
                    unsafe_allow_html=True)

    # Evidence: the links the verdict rests on, what else is known, the
    # firm's own categorization (Database columns), and how long it has been
    # on the radar.
    link_urls = list(lead.evidence_links)
    if company_url and company_url not in link_urls:
        link_urls.insert(1, company_url)
    facts = [(t, "") for t in (verdict.tags if verdict else [])]
    if verdict and verdict.hq:
        facts.append((verdict.hq, ""))
    if verdict and verdict.founded_year:
        facts.append((f"founded {verdict.founded_year}", ""))
    facts += [(f, "") for f in (verdict.founders if verdict else [])[:4]]
    sources = sorted({x for x in account.sources if x})
    if len(sources) > 1:
        facts.append((f"sources: {', '.join(sources)}", ""))
    attr_chips = [
        (f'{col["label"]}: {text}', "")
        for col in db_columns
        if (text := _attr_display((attrs_by_handle.get(hk) or {}).get(col["key"])))
    ]
    seen = ""
    if entry and entry.times_seen > 1 and entry.first_seen_at:
        seen = (f'<div class="subtle">Seen {entry.times_seen}× since '
                f'{entry.first_seen_at:%b %d}'
                + (f" · previous score {entry.prev_score:.0f}"
                   if entry.prev_score is not None else "") + "</div>")
    if link_urls or facts or attr_chips or seen:
        links = " · ".join(
            f'<a href="{_e(u)}" target="_blank">'
            f'{_e(u.removeprefix("https://").removeprefix("http://"))}</a>'
            for u in link_urls)
        st.markdown(
            '<h4 class="dpane-h">Evidence</h4>'
            + (f'<div class="subtle">{links}</div>' if links else "")
            + (_chips(facts) if facts else "")
            + (_chips(attr_chips) if attr_chips else "")
            + seen,
            unsafe_allow_html=True,
        )
    # What this company scored under earlier theses. A verdict is overwritten
    # on every rescore, so without this the fact that a company was judged
    # 0.20 under one thesis and 0.75 under the next simply disappears — and
    # that contrast is the most useful thing a thesis change produces.
    history = store.verdict_history(account.handle)
    if history:
        rows = []
        for past in history[:4]:
            prior = past["verdict"]
            if prior.thesis_fit is None:
                continue
            row = next((r for r in _THESIS_ROWS if r["id"] == past["thesis_id"]), None)
            label = (row or {}).get("name") or (
                past["thesis_id"].replace("-", " ").title() or "an earlier thesis"
            )
            when = (past["created_at"] or "")[:10]
            rows.append(
                f'<div class="sigrow"><span>{_e(label)}</span>'
                f'<b>fit {prior.thesis_fit:.0%}</b>'
                f'<span class="subtle">{_e(when)}</span></div>'
            )
        if rows:
            st.markdown(
                '<h4 class="dpane-h">Under earlier theses</h4>' + "".join(rows),
                unsafe_allow_html=True,
            )


def _refresh_judgment_state() -> None:
    """Re-read what a cockpit click can change, for a fragment rerun.

    A fragment rerun executes with the module namespace of the FULL run that
    registered it, so these globals would still hold that run's pipeline and
    votes — the list would show the state from before the click. Assigning
    them here updates that shared namespace, so every helper the cockpit
    calls (_status_of, _stance_chips_html, _detail_pane…) sees the write.
    On a full run it re-reads what was just read: about a millisecond."""
    global pipeline, votes_by_handle, VOTE_SUMMARIES, comment_counts
    pipeline = store.all_pipeline()
    votes_by_handle = store.all_votes()
    VOTE_SUMMARIES = {h: summary for h, vs in votes_by_handle.items()
                      if (summary := vote_summary(vs)) is not None}
    comment_counts = store.all_comment_counts()


@st.fragment
def _render_cockpit(leads: list[Lead], sel_key: str, more=None,
                    secondaries: dict[str, list[Lead]] | None = None) -> None:
    """Shared triage cockpit: a scannable warm-row list (left) drives the
    selected lead's dossier (right). `sel_key` persists the selection per page,
    so the Feed and the Pipeline each keep their own. `more`, when set, is a
    (label, callback) rendered as a Show-more button under the list.

    A FRAGMENT: a click in here (row, vote, comment, owner, feed Longlist)
    re-renders only the list and the dossier — not the masthead, the styles
    or the rest of the page. That is safe because the state it draws from is
    re-read on entry (_refresh_judgment_state) and its toasts fire here. A
    write that changes what the page lists sets "_full_rerun" (rules in
    nav.py) and the whole page is redrawn instead; button handlers that call
    st.rerun() (memo, scoring, CRM, Show more) rerun the app as before.
    AppTest only runs full reruns — check fragment behaviour in a browser."""
    if st.session_state.pop("_full_rerun", False):
        st.rerun(scope="app")
    _refresh_judgment_state()
    # Module code doesn't run on a fragment rerun, so a toast a callback
    # queued would otherwise wait for the next full run.
    if message := st.session_state.pop("toast", None):
        st.toast(message)
    if not leads:
        return
    handles = [l.account.handle.lower() for l in leads]
    sel = st.session_state.get(sel_key)
    explicit = st.session_state.pop(f"{sel_key}_explicit", None)
    if sel not in handles:
        if explicit and explicit == sel:
            # Asked for by name (a link, an Open button) but not in this
            # list: say so, and offer the way to it — never silently open
            # the first row as if it were the one asked for.
            missing = lead_by_handle.get(sel)
            name = display_name(missing) if missing else f"@{sel}"
            c1, c2 = st.columns([4, 1.2], vertical_alignment="center")
            c1.markdown(f'<div class="notice"><b>{_e(name)}</b> isn\'t in this list.'
                        + ("" if missing else " Scout has no data on it yet.")
                        + '</div>', unsafe_allow_html=True)
            if missing is not None and c2.button("Show it", key=f"{sel_key}_showit",
                                                 width="stretch"):
                _route("Startups", "Feed", handle=sel)
        sel = handles[0]
        st.session_state[sel_key] = sel
    by_handle = {l.account.handle.lower(): l for l in leads}
    # Fixed-height panes so the list and detail scroll INDEPENDENTLY (like the
    # cockpit mockup) instead of the whole page scrolling as one.
    list_col, detail_col = st.columns([1.5, 1], gap="medium")
    with list_col:
        with st.container(height=640, border=False):
            for lead in leads:
                _feed_row(lead, selected=lead.account.handle.lower() == sel,
                          sel_key=sel_key)
            if more is not None:
                label, cb = more
                if st.button(label, width="stretch", key=f"{sel_key}_more"):
                    cb()
    with detail_col:
        with st.container(height=640, border=False):
            _detail_pane(by_handle[sel], key_ns="pipedet" if sel_key == "pipe_selected"
                         else "feeddet", secondary=(secondaries or {}).get(sel))


def _render_startup_feed() -> None:
    """The sourcing feed: startup-first lead cards over the latest run (or the
    all-runs ledger), with track / scope / filters and inline triage."""
    if not leads and not ledger:
        _empty_state(
            "No startups yet",
            "Press <b>Run scout</b> above — the free sources need no keys. Describe "
            "what you're looking for on the <b>Thesis</b> page first to aim it, or "
            "run <code>./scout-cli demo</code> for an offline sample.",
        )
    else:
        # Controls live in the left rail (sidebar) so the feed column is just
        # results — not a stack of segmented toggles stacked above every card.
        # The rail header + view switch are rendered by _page_startups
        # before this runs.
        rail = st.sidebar
        with rail:
            # THE product split: real launched startups first; people the
            # system expects to launch soon are the completeness track.
            # "Show", not "Track": TRACK is also a memo verdict.
            # Early and growth companies are scored by different rules
            # (scout/tracks.py), so they are never ranked in one list here.
            company_views = [t.title() for t in thesis.tracks]
            track = st.segmented_control(
                "Show", [*company_views, "Pre-launch watch", "Everything"],
                default=company_views[0], key="leads_track", persist_state="session",
                help="Early: pre-seed and seed. Growth: Series B and C, meaning the "
                     "last round was an A or later, or the company is scaling with "
                     "no round on file.",
            ) or company_views[0]
            scope = st.segmented_control(
                "Scope", ["Latest run", "All runs"], default="Latest run",
                key="leads_time_scope", persist_state="session",
            ) or "Latest run"
            # Thesis, not strategy. A strategy is one exact configuration, so
            # every weight tweak minted a new one and a single thesis
            # fragmented across several — the picker listed the same statement
            # three times. Grouping by thesis identity asks the question an
            # investor actually has ("what did Edge AI find?"); version is the
            # drill-down below, for when the tuning itself is the question.
            thesis_filter = None
            strategy_hash = None
            if scope == "All runs" and len(_THESIS_ROWS) >= 2:
                def _thesis_label(tid: str | None) -> str:
                    if tid is None:
                        return "All theses"
                    row = next(x for x in _THESIS_ROWS if x["id"] == tid)
                    name = row["name"] or tid.replace("-", " ").title()
                    return f"{name[:44]} · {row['lead_count']} startups"
                thesis_filter = st.selectbox(
                    "Thesis", [None] + [x["id"] for x in _THESIS_ROWS],
                    format_func=_thesis_label, key="leads_thesis", persist_state="session",
                    help="Every run of that thesis, across all its tuning.",
                )
                versions = (
                    store.thesis_version_history(thesis_filter) if thesis_filter else []
                )
                if len(versions) >= 2:
                    def _version_label(h: str | None) -> str:
                        if h is None:
                            return "All versions"
                        v = next(x for x in versions if x["version"] == h)
                        return f"v{v['n']} · {v['run_count']} run(s)"
                    strategy_hash = st.selectbox(
                        "Version", [None] + [v["version"] for v in versions],
                        format_func=_version_label, key="leads_version", persist_state="session",
                        help="One exact tuning of this thesis.",
                    )

        # (lead, ledger entry) pairs for the chosen time scope
        if scope == "Latest run":
            pairs = [(x, entry_by_handle.get(x.account.handle.lower())) for x in leads]
        elif strategy_hash or thesis_filter:
            filtered = _load_filtered_ledger(
                store.ledger_stamp(), latest_is_demo, strategy_hash,
                thesis_filter,
            )
            if not strategy_hash:  # one exact version shows what it scored then
                filtered = rescore_stale_entries(filtered, thesis, STALE_HANDLES)
            pairs = [(e.lead, e) for e in filtered]
        else:
            pairs = [(e.lead, e) for e in ledger]

        LAUNCHED = {"launched", "scaling"}
        PRELAUNCH = {"idea", "stealth"}
        WATCH_SIGNALS = {"departure_signal", "bio_change", "bio_intent"}

        def _in_track(lead: Lead) -> bool:
            verdict = lead.llm
            stage = verdict.stage if verdict else None
            if track in company_views:
                # A real, launched company — reached via its founder or its own account.
                return (stage in LAUNCHED
                        and (verdict.account_type or "other") != "other"
                        and track_of(lead, thesis) == track.lower())
            if track == "Pre-launch watch":
                if stage in PRELAUNCH:
                    return True
                # Unclassified but showing pre-launch tells (departure, fresh
                # stealth language) — that's exactly what this track watches.
                return stage is None and any(
                    s.name in WATCH_SIGNALS and s.value > 0 for s in lead.signals
                )
            return True  # Everything

        pairs = [(x, e) for x, e in pairs if _in_track(x)]
        # Reset must land BEFORE the filter widgets instantiate.
        FILTER_DEFAULTS: dict = {
            "f_type": ["founder", "startup"], "f_stage": list(STAGES),
            "f_round": list(FUNDING_STAGE_LABELS), "f_ctype": list(CUSTOMER_TYPES),
            "f_minscore": 0, "f_minfit": 0, "f_hidepassed": True,
        }
        if st.session_state.pop("filters_reset", False):
            for k, v in FILTER_DEFAULTS.items():
                st.session_state[k] = v
        n_active = sum([
            set(st.session_state.get("f_type", FILTER_DEFAULTS["f_type"])) != {"founder", "startup"},
            set(st.session_state.get("f_stage", FILTER_DEFAULTS["f_stage"])) != set(STAGES),
            (set(st.session_state.get("f_round", FILTER_DEFAULTS["f_round"]))
             != set(FUNDING_STAGE_LABELS)),
            set(st.session_state.get("f_ctype", FILTER_DEFAULTS["f_ctype"])) != set(CUSTOMER_TYPES),
            st.session_state.get("f_minscore", 0) > 0,
            st.session_state.get("f_minfit", 0) > 0,
            not st.session_state.get("f_hidepassed", True),
        ])

        with rail:
            query = st.text_input("Search", key="feed_q", persist_state="session",
                                  placeholder="name, bio, sector, tags…")
            lift_sort = f"{thesis.firm_name or 'Value-add'} lift"
            sort_by = st.selectbox("Sort by", ["Score", "Earliest", "Quality", "Score change", "Thesis fit",
                                               lift_sort, "Warm paths", "Followers"],
                                   key="feed_sort", persist_state="session")
            with st.popover(f"Filters · {n_active}" if n_active else "Filters",
                            width="stretch"):
                type_filter = st.multiselect("Type", ["founder", "startup", "other"],
                                             default=FILTER_DEFAULTS["f_type"], key="f_type", persist_state="session",
                                             format_func=lambda t: TYPE_LABEL[t])
                stage_filter = st.multiselect("Stage", list(STAGES),
                                              default=FILTER_DEFAULTS["f_stage"], key="f_stage", persist_state="session",
                                              format_func=lambda s: STAGE_LABEL[s])
                round_filter = st.multiselect(
                    "Funding round", list(FUNDING_STAGE_LABELS),
                    default=FILTER_DEFAULTS["f_round"], key="f_round", persist_state="session",
                    format_func=lambda r: FUNDING_STAGE_LABELS[r],
                    help="The announced round. Most companies never announce, so "
                         "pick 'Unknown' to include them — filtering to Seed alone "
                         "hides every unannounced seed company.")
                ctype_filter = st.multiselect("Customer type", list(CUSTOMER_TYPES),
                                              default=FILTER_DEFAULTS["f_ctype"], key="f_ctype", persist_state="session",
                                              format_func=lambda c: CUSTOMER_TYPE_LABEL[c],
                                              help="B2B vs B2C lens the classifier applied. "
                                                   "Unclassified startups are never hidden by this.")
                min_score = st.slider("Minimum score", 0, 100, 0, key="f_minscore", persist_state="session")
                min_fit = st.slider("Minimum thesis fit", 0, 100, 0, format="%d%%", key="f_minfit", persist_state="session")
                hide_passed = st.toggle("Hide passed", value=True, key="f_hidepassed", persist_state="session")
                if n_active and st.button("Reset filters"):
                    st.session_state["filters_reset"] = True
                    st.rerun()

        HIDE_LABELS = {"type": "type filter", "stage": "stage filter",
                       "round": "funding round", "ctype": "customer type",
                       "score": "min score", "fit": "min fit",
                       "passed": "passed", "search": "search"}

        def _hide_reason(lead: Lead) -> str | None:
            """None = visible; otherwise which filter hides this lead."""
            verdict = lead.llm
            stage = verdict.stage if verdict else None
            # Type filter applies only when the classifier explicitly typed the
            # account — unclassified/legacy leads are unknown, not "other"
            # (matters for the pre-launch watch, which is full of them).
            if verdict is not None and verdict.account_type is not None:
                if verdict.account_type not in type_filter:
                    return "type"
            if stage_filter and stage and stage not in stage_filter:
                return "stage"
            # An unset round is "unknown", not missing: a company that never
            # announced still has a cap-table answer, and hiding it silently
            # would drop most of the funnel.
            if round_filter:
                round_val = (getattr(verdict, "funding_stage", None)
                             if verdict else None) or "unknown"
                if round_val not in round_filter:
                    return "round"
            # Same unknown-is-never-hidden semantics for the B2B/B2C lens.
            if (verdict is not None and verdict.customer_type is not None
                    and verdict.customer_type not in ctype_filter):
                return "ctype"
            if lead.score < min_score:
                return "score"
            if min_fit and (not verdict or verdict.thesis_fit is None
                            or verdict.thesis_fit * 100 < min_fit):
                return "fit"
            if hide_passed and _status_of(lead) == "passed":
                return "passed"
            if query:
                haystack = " ".join(
                    [lead.account.name, lead.account.handle, lead.account.bio]
                    + ([verdict.sector or "", verdict.subsector or "",
                        verdict.one_line_summary, " ".join(verdict.tags)] if verdict else [])
                ).lower()
                if query.lower() not in haystack:
                    return "search"
            return None

        shown = []
        hidden_counts: dict[str, int] = {}
        for x, e in pairs:
            reason = _hide_reason(x)
            if reason is None:
                shown.append((x, e))
            else:
                hidden_counts[reason] = hidden_counts.get(reason, 0) + 1
        if sort_by == "Thesis fit":
            shown.sort(key=lambda p: -(p[0].llm.thesis_fit
                                       if p[0].llm and p[0].llm.thesis_fit is not None else -1))
        elif sort_by == "Earliest":
            # Early and changing first; people nobody has judged go last.
            shown.sort(key=lambda p: -(call.score if (call := early_call(p[0], thesis))
                                       else -1.0))
        elif sort_by == "Quality":
            shown.sort(key=lambda p: -(qs if (qs := company_quality(p[0].llm, thesis)) is not None
                                       else -1.0))
        elif sort_by == lift_sort:
            shown.sort(key=lambda p: -(p[0].llm.value_add_fit
                                       if p[0].llm and p[0].llm.value_add_fit is not None else -1))
        elif sort_by == "Warm paths":
            # Warmest route first, score breaking ties: who to reach this week.
            shown.sort(key=lambda p: (-intros_mod.warmth(_warm_paths_of(p[0])),
                                      -p[0].score))
        elif sort_by == "Followers":
            shown.sort(key=lambda p: -p[0].account.followers)
        elif sort_by == "Score change":
            shown.sort(key=lambda p: (p[1].score_delta
                                      if p[1] and p[1].score_delta is not None
                                      else float("-inf")), reverse=True)
        else:  # Score — explicit, so manual adjustments re-rank the view
            shown.sort(key=lambda p: -p[0].score)

        # Startup-first in EVERY track: fold accounts attributed to the same
        # startup into one card; unnamed founders are singleton stealth
        # startups (companies.startup_identity).
        display = group_by_company(shown)

        hidden_note = ""
        if hidden_counts:
            parts = [f"{count} by {HIDE_LABELS[reason]}"
                     for reason, count in sorted(hidden_counts.items(), key=lambda kv: -kv[1])]
            hidden_note = " · hidden: " + ", ".join(parts)
        if len(display) != len(shown):
            count_text = f"{len(display)} startups · {len(shown)} accounts of {len(pairs)}"
        elif track in company_views:
            count_text = f"{len(display)} startups of {len(pairs)} accounts"
        else:
            count_text = f"{len(shown)} of {len(pairs)} accounts"
        st.markdown(
            f'<div class="subtle" style="margin:4px 0 10px">{count_text}{hidden_note}</div>',
            unsafe_allow_html=True,
        )

        # Stale banner: the thesis has been retuned since these were scored.
        # Surfaced as an offer, never an automatic rescore — reclassifying is
        # a Claude call per startup, and that bill is the investor's to opt
        # into (two runs today died mid-pass on an exhausted balance).
        if STALE_HANDLES:
            visible_stale = sum(
                1 for x, _ in pairs if x.account.handle.lower() in STALE_HANDLES
            )
            if visible_stale:
                st.markdown(
                    f'<div class="notice"><b>{visible_stale} startup'
                    f'{"s" if visible_stale != 1 else ""}</b> judged under an '
                    f'older version of {_e(thesis.name or "this thesis")}. '
                    'Scores here use today\'s weights, but Claude\'s read of '
                    'each one predates the change.</div>',
                    unsafe_allow_html=True,
                )
                if st.button(f"Rescore {visible_stale} stale", key="rescore_stale"):
                    _launch_scan(["reclassify", "--stale-only"], "reclassify",
                                 job_kind=jobs_mod.KIND_RECLASSIFY,
                                 payload={"scope": "stale"})

        # Reset pagination whenever the view changes (track, scope, filters…)
        page_size = 25
        view_key = repr((track, scope, strategy_hash, thesis_filter,
                         tuple(type_filter), tuple(stage_filter), tuple(round_filter),
                         tuple(ctype_filter), min_score, min_fit, hide_passed, query, sort_by))
        if st.session_state.get("leads_view_key") != view_key:
            st.session_state["leads_view_key"] = view_key
            st.session_state["leads_limit"] = page_size
        limit = st.session_state.get("leads_limit", page_size)

        # A link to one startup (Slack, quick-find, "Show it") must open THAT
        # startup: page to it, and if the current view hides it, widen the
        # view once — every run, every track, no filters — and say so.
        if focus := st.session_state.get("feed_focus"):
            idx = next((i for i, (lead, _e, sec) in enumerate(display)
                        if focus in {lead.account.handle.lower(),
                                     *(s.account.handle.lower() for s in sec)}), None)
            if idx is not None:
                st.session_state.pop("feed_focus", None)
                st.session_state.pop("feed_focus_widened", None)
                primary = display[idx][0].account.handle.lower()
                st.session_state["feed_selected"] = primary
                st.session_state["feed_selected_explicit"] = primary
                if idx >= limit:
                    limit = (idx // page_size + 1) * page_size
                    st.session_state["leads_limit"] = limit
            elif not st.session_state.get("feed_focus_widened"):
                st.session_state["feed_focus_widened"] = True
                _focus_lead = lead_by_handle.get(focus)
                _route("Startups", "Feed", handle=focus, state={
                    "leads_time_scope": "All runs", "leads_track": "Everything",
                    "feed_q": "", "leads_thesis": None, "leads_version": None,
                    # Every filter wide open — passed included, which the
                    # defaults hide.
                    "f_type": ["founder", "startup", "other"], "f_stage": list(STAGES),
                    "f_round": list(FUNDING_STAGE_LABELS),
                    "f_ctype": list(CUSTOMER_TYPES), "f_minscore": 0, "f_minfit": 0,
                    "f_hidepassed": False,
                    "toast": (f"Showing every run and track to open "
                              f"{display_name(_focus_lead) if _focus_lead else '@' + focus}"),
                })
            else:
                st.session_state.pop("feed_focus", None)
                st.session_state.pop("feed_focus_widened", None)

        page = display[:limit]
        if not page:
            if track in company_views:
                st.markdown(f'<div class="subtle">No {track.lower()}-stage startups in view yet — try the '
                            '<b>Pre-launch watch</b> track, widen the filters, or run scout.</div>',
                            unsafe_allow_html=True)
            elif scope == "Latest run" and ledger:
                st.markdown('<div class="subtle">No leads in the latest run — switch the scope '
                            'to <b>All runs</b> to see everything scout is tracking.</div>',
                            unsafe_allow_html=True)
        else:
            page_leads = [lead for lead, _e, _s in page]
            more = None
            if len(display) > limit:
                def _show_more() -> None:
                    st.session_state["leads_limit"] = limit + page_size
                    st.rerun()
                more = (f"Show more ({len(display) - limit} remaining)", _show_more)
            _render_cockpit(page_leads, "feed_selected", more=more, secondaries={
                lead.account.handle.lower(): others for lead, _entry, others in page if others})
            # The view as you filtered it, built only when clicked. (This used
            # to list the newest files in the server's out/ folder — files a
            # deployed workspace's members never produced or asked for.)
            view_leads = [lead for lead, _e, _s in display]
            st.write("")
            st.download_button(
                f"Download this view as CSV ({len(view_leads)})",
                data=lambda: leads_csv_bytes(view_leads, thesis),
                file_name=f"startups_{datetime.now():%Y%m%d}.csv",
                mime="text/csv", on_click="ignore", key="feed_csv",
            )


# ============================================================ PIPELINE


def _pick_label(h: str) -> str:
    # The startup is the object — list it by its name, not the founder's X
    # handle. display_name resolves company → synthesized identity → person,
    # only falling back to the bare handle when there's no lead data at all.
    picked = lead_by_handle.get(h)
    return display_name(picked) if picked else f"@{h}"


def _ranked(handles: list[str]) -> list[str]:
    return sorted(handles,
                  key=lambda h: -(lead_by_handle[h].score if h in lead_by_handle else 0))


# Per Pipeline stage: (empty title, empty guidance, one-line purpose).
_PIPELINE_COPY = {
    "Longlist": ("Nothing longlisted yet",
                 "Review the <b>Startups</b> feed and longlist the promising ones — "
                 "they collect here for a closer look before the shortlist cut.",
                 "A closer look before the shortlist cut — promote the best, "
                 "remove the rest."),
    "Shortlist": ("Nothing shortlisted yet",
                  "Promote startups from the <b>Longlist</b> — they land here as "
                  "“Shortlisted”, ready to work toward allocation.",
                  "The decision queue — move each into a conversation, or pass."),
    "In talks": ("No conversations yet",
                 "Set a shortlisted startup's stage to Contacted, Meeting or "
                 "Diligence in its dossier and it is tracked here.",
                 "Contacted, meeting or in diligence — keep the stage and notes "
                 "current in the dossier."),
    "Allocated": ("No allocations yet",
                  "Startups you back land here. They are your portfolio, and they "
                  "turn every company they connect to into a warm path.",
                  "Your portfolio — and the far end of every warm-intro path."),
    "Passed": ("Nothing passed yet",
               "Startups you pass on collect here, so a pass can be revisited.",
               "Passed on — <b>Restore</b> puts one back in the feed."),
}


def _page_pipeline() -> None:
    """Pipeline: every startup the firm decided to look at, by stage — one
    cockpit with the stage in the rail. Replaces the Longlist and Shortlist
    pages, which were the same cockpit twice and hid the later stages."""
    by_stage = {
        stage: _ranked([h for h, p in pipeline.items()
                        if (p.get("status") or "") in statuses])
        for stage, statuses in nav_mod.PIPELINE_STAGES.items()
    }
    stage = _rail_view("Pipeline", format_func=lambda v: (
        f"{v} ({len(by_stage[v])})" if by_stage.get(v) else v))
    handles = by_stage[stage]
    empty_title, empty_body, purpose = _PIPELINE_COPY[stage]

    # Partner-meeting mode: the startups you disagree about, first — over
    # the whole funnel, not just this stage (a split on a longlisted startup
    # is as much a meeting item as one in diligence). A unanimous yes needs
    # no meeting; a 2-vs-2 split is the entire reason to have one.
    in_funnel = {h for h, p in pipeline.items()
                 if (p.get("status") or "") in FUNNEL_STAGES}
    contested = [(h, sentence) for h, sentence in
                 disagreements(VOTE_SUMMARIES, USER_NAMES) if h in in_funnel]
    if contested:
        with st.expander(f"Partner meeting — {len(contested)} contested", expanded=False):
            st.markdown(
                '<div class="subtle">Where you and your partners disagree, '
                'widest split first. Everything else is already settled.</div>',
                unsafe_allow_html=True,
            )
            for handle, sentence in contested:
                lead = lead_by_handle.get(handle)
                name = display_name(lead) if lead else f"@{handle}"
                status = (pipeline.get(handle) or {}).get("status") or ""
                c_l, c_r = st.columns([3, 1])
                c_l.markdown(
                    f'<div class="act-row"><div class="act-what">'
                    f'<b>{_e(name)}</b> — {_e(sentence)} '
                    f'<span class="subtle">({_e(STATUS_LABELS.get(status, status))})</span>'
                    '</div></div>',
                    unsafe_allow_html=True,
                )
                if c_r.button("Open", key=f"meet_open_{handle}", width="stretch"):
                    _route("Pipeline", handle=handle)

    if not handles:
        _empty_state(empty_title, empty_body)
        return
    st.markdown(f'<div class="section-sub" style="margin-top:8px">{purpose}</div>',
                unsafe_allow_html=True)
    stage_leads = [lead_by_handle[h] for h in handles if h in lead_by_handle]
    if len(stage_leads) < len(handles):
        st.markdown(f'<div class="subtle">{len(handles) - len(stage_leads)} startup(s) here '
                    'have no scored data (cleared or never scored) — find them in the '
                    '<b>Database</b>.</div>', unsafe_allow_html=True)
    sort_mode = st.sidebar.segmented_control(
        "Sort", ["Score", "Contested"], default="Score", key="pipe_sort",
        persist_state="session",
    ) or "Score"
    if sort_mode == "Contested":
        stage_leads = sorted(
            stage_leads,
            key=lambda lead: contested_sort_key(VOTE_SUMMARIES.get(lead.account.handle.lower())),
        )
    _render_cockpit(stage_leads, sel_key=nav_mod.SELECTION_KEYS["Pipeline"])

    st.write("")
    # Built on click — nothing is written to the server per render.
    st.download_button(
        "Download pipeline CSV",
        data=lambda: pipeline_csv_bytes(pipeline_rows(store, thesis)),
        file_name=f"pipeline_{datetime.now():%Y%m%d}.csv",
        mime="text/csv", on_click="ignore", key="pipeline_csv",
    )


# ============================================================ MEMO


def _slug(name: str) -> str:
    """Filesystem-safe filename fragment from a startup name."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_") or "memo"


@st.cache_data(show_spinner=False)
def _memo_pdf_cached(memo_md: str, title: str, subtitle: str) -> bytes:
    return memo_pdf_bytes(memo_md, title, subtitle)


# Depth tiers for memo generation: label → (agents depth key, what it adds,
# time estimate, cost estimate). Captions keep the spend decision informed.
MEMO_DEPTH_INFO = {
    "Quick": ("quick", "dossier only — funding figures stay *unverified*",
              "~30s", "~$0.02"),
    "Standard": ("standard", "+ website crawl — still no external verification",
                 "~1–2 min", "~$0.05"),
    "Deep research": ("deep", "+ founder background, verified funding, cited sources "
                      "— the only depth to send to a human",
                      "~4–8 min", "~$0.20–0.50"),
}
MEMO_DEPTH_LABEL = {v[0]: k for k, v in MEMO_DEPTH_INFO.items()}


def _memo_md(md: str) -> str:
    """Escape $ so Streamlit's markdown doesn't pair dollar amounts into
    LaTeX math spans ("$300M seed at $1.1B" would render as italic soup)."""
    return md.replace("$", "\\$")


def _memo_parts(md: str) -> tuple[str, str]:
    """Split a memo into (tldr_markdown, body_markdown) so the TL;DR renders
    as a callout. No TL;DR head → ("", whole memo)."""
    idx = md.find("\n## ")
    if idx <= 0:
        return "", md
    head = md[:idx]
    if "TL;DR" not in head:
        return "", md
    return head.replace("**TL;DR**", "").strip(), md[idx + 1:]


def _selected_depth() -> str:
    # Deep by default. Only deep verifies funding figures and researches
    # founders; the cheaper tiers must mark those *unverified*, which is
    # honest but not what you send to a partner. The 4x cost ($0.05 -> $0.20)
    # is trivial against one memo that gets spot-checked and fails.
    label = st.session_state.get("memo_depth") or "Deep research"
    return MEMO_DEPTH_INFO.get(label, MEMO_DEPTH_INFO["Deep research"])[0]


def _site_evidence(lead: Lead, depth: str) -> tuple[str, str]:
    """(labeled site bundle, provenance note) for the memo dossier.

    Crawls the key pages of every candidate URL on file (company_url + the
    bio website), cache-first, and says WHOSE pages these appear to be — a
    founder's personal domain must never masquerade as product evidence
    (the Walden Robotics failure)."""
    if depth == "quick":
        return "", ""
    verdict = lead.llm
    candidates = [u for u in [(verdict.company_url if verdict else None),
                              lead.account.website] if u]
    primary = next((u for u in candidates if normalize_site_url(u)), None)
    if primary is None:
        return "", "no website URL on file at all"
    try:
        pages = asyncio.run(fetch_site_bundle(
            primary, settings, store, extra_urls=tuple(candidates[1:])))
    except Exception:
        pages = []
    site_text = bundle_text(pages, 9000 if depth == "standard" else 6000)
    host = urlparse(normalize_site_url(primary) or "").netloc
    if not site_text:
        return "", f"the URL on file ({host}) yielded no readable pages"
    company = (verdict.company_name or "").strip() if verdict else ""
    company_slug = re.sub(r"[^a-z0-9]", "", company.lower())
    host_slug = re.sub(r"[^a-z0-9]", "", host.lower())
    if company_slug and company_slug not in host_slug:
        note = (f"captured from {host}, which does NOT look like "
                f"{company}'s own domain — likely the founder's personal "
                "site; treat product claims accordingly")
    else:
        note = f"captured from {host}"
    return site_text, note


def _generate_memo(handle: str) -> None:
    """Assemble the evidence dossier at the selected depth (site crawl,
    tweets, notes, focus), run the memo agent — narrating deep research
    live — store the result + meta, and rerun with a startup-named toast."""
    lead = lead_by_handle.get(handle)
    if lead is None:
        st.error("Scout has no scored data for this startup yet — run scout first.")
        return
    row = pipeline.get(handle, {})
    depth = _selected_depth()
    focus = (st.session_state.get("memo_focus") or "").strip()
    name = display_name(lead)
    # No key → the template renders regardless; don't crawl for nothing.
    site_text, site_note = (
        _site_evidence(lead, depth) if settings.anthropic_api_key else ("", "")
    )
    tweets = store.get_tweets(lead.account.id, limit=12)
    # The investor's hand-curated categorization is high-signal memo context.
    memo_attrs = {
        col["label"]: value for col in db_columns
        if (value := (attrs_by_handle.get(handle) or {}).get(col["key"]))
        not in (None, "", [], False)
    }
    kwargs = dict(site_text=site_text, site_note=site_note, tweets=tweets,
                  notes=row.get("notes") or "", depth=depth, focus=focus,
                  attrs=memo_attrs or None,
                  store=store)  # ledger tokens/searches against the daily envelope

    existing_brief = (row.get("brief") or "").strip()
    try:
        if depth == "deep":
            with st.status(f"Deep research — {name}", expanded=True) as status:
                def on_event(kind: str, detail: str) -> None:
                    icon = {"search": "🔎 Searching", "fetch": "📄 Reading",
                            "continue": "↻ Continuing",
                            "retry": "⚠ Retrying"}.get(kind, kind)
                    status.write(f"{icon}: {detail}" if detail else icon)

                status.write("Reading the dossier and site capture — live web "
                             "research takes a few minutes; keep this tab open.")
                memo, is_ai, meta = investment_memo(
                    lead, thesis, settings, on_event=on_event, **kwargs)
                if is_ai:
                    status.update(
                        label=(f"Research done — {meta['searches']} searches, "
                               f"{len(meta['sources'])} sources cited"),
                        state="complete", expanded=False,
                    )
                else:
                    status.update(label="Research failed — the API errored "
                                        "or returned nothing usable",
                                  state="error", expanded=False)
        else:
            with st.spinner(f"Writing the investment memo for {name}"
                            + (" — crawling the site and working through the "
                               "dossier…" if depth == "standard"
                               else " from the dossier…")):
                memo, is_ai, meta = investment_memo(lead, thesis, settings, **kwargs)
    except Exception as exc:  # a crashed run must never cost stored work
        st.session_state["toast"] = (
            f"Memo generation failed for {name} ({type(exc).__name__}) — "
            "nothing was overwritten. Try again."
        )
        st.rerun()

    if not is_ai and existing_brief:
        # Generation fell back to the data-only skeleton (no key, API error,
        # or unusable output) — never replace a real memo with a skeleton.
        st.session_state["toast"] = (
            f"Generation fell back to the data-only skeleton — kept {name}'s "
            "existing memo untouched."
            if settings.anthropic_api_key else
            f"No Anthropic key — kept {name}'s existing memo untouched."
        )
        st.rerun()

    # Through set_memo, not set_pipeline: every generation appends an
    # immutable version, so a regeneration can no longer destroy a human's
    # edits — the previous text stays restorable.
    # The author stays the agent (the words are its); who asked rides in
    # meta, so history reads "generated by Scout for Ada".
    meta = {**(meta or {}), "requested_by": ACTOR}
    store.set_memo(handle, memo, meta=meta, kind="generated", actor="agent:memo")
    depth_label = MEMO_DEPTH_LABEL.get(depth, depth)
    st.session_state["toast"] = (
        f"{depth_label} memo ready — {name}" if is_ai
        else f"Data-only memo skeleton saved for {name} — add an Anthropic key "
             "and regenerate for the full analysis."
    )
    st.rerun()


def _page_memos() -> None:
    # A Memo / Write memo click arrives with memo_generate_for set (see
    # _open_memo); a deep link only preselects (memo_pick, via _focus).
    # Nothing but that explicit click spends on a memo — a Slack link used
    # to queue a paid Deep memo for the next visit.
    gen_for = st.session_state.pop("memo_generate_for", None)
    if gen_for:
        st.session_state["memo_pick"] = gen_for
        st.session_state.pop("memo_editing", None)
    wanted = st.session_state.get("memo_pick")

    funnel_handles = [h for h, p in pipeline.items()
                      if (p.get("status") or "") in FUNNEL_STAGES]
    briefed = [h for h, p in pipeline.items() if p.get("brief")]
    memo_pool = _ranked(list(dict.fromkeys(funnel_handles + briefed)))
    if wanted and wanted not in memo_pool and wanted in lead_by_handle:
        memo_pool.insert(0, wanted)

    if not memo_pool:
        _empty_state(
            "No memos yet",
            "Longlist or shortlist startups first — or press <b>Write memo</b> in "
            "any startup's dossier — and the full investment memo (product, tech, "
            "competition, market, acquisition dynamics, recommendation) is written "
            "here.",
        )
    else:
        n_briefed = len(briefed)
        st.markdown(
            '<div class="section-title">Investment memos</div>'
            f'<div class="section-sub">{n_briefed or "No"} memo'
            f'{"s" if n_briefed != 1 else ""} on file across {len(memo_pool)} '
            'startups in the funnel. Generate, edit in place, export as PDF — '
            'the outreach draft lives below the memo.</div>',
            unsafe_allow_html=True,
        )
        if "memo_pick" in st.session_state and st.session_state["memo_pick"] not in memo_pool:
            st.session_state["memo_pick"] = memo_pool[0]
        pick = st.selectbox("Startup", memo_pool, format_func=_pick_label,
                            key="memo_pick", label_visibility="collapsed")
        picked_lead = lead_by_handle.get(pick)
        picked_row = pipeline.get(pick, {})
        picked_name = display_name(picked_lead) if picked_lead else f"@{pick}"

        brief_meta = picked_row.get("brief_meta") or {}
        bits = []
        if picked_lead is not None:
            v = picked_lead.llm
            bits.append(f"score {picked_lead.score:.0f}")
            if v and v.thesis_fit is not None:
                bits.append(f"thesis fit {v.thesis_fit:.0%}")
            bits.append(STATUS_LABELS.get(_status_of(picked_lead), ""))
        if brief_meta.get("depth"):
            meta_bit = MEMO_DEPTH_LABEL.get(brief_meta["depth"], brief_meta["depth"])
            if brief_meta.get("sources"):
                meta_bit += f" · {len(brief_meta['sources'])} sources"
            bits.append(meta_bit)
        if picked_row.get("brief_at"):
            bits.append(f"generated {_ago(picked_row['brief_at'])}")
        if picked_row.get("brief_edited_at"):
            bits.append(f"edited {_ago(picked_row['brief_edited_at'])}")
        if bits:
            st.markdown(f'<div class="subtle">{_e(" · ".join(b for b in bits if b))}</div>',
                        unsafe_allow_html=True)
        if (brief_meta.get("missing_sections") or brief_meta.get("truncated")
                or brief_meta.get("exhausted")):
            reason = ("was cut off mid-write" if brief_meta.get("truncated")
                      else "hit the research budget before finishing"
                      if brief_meta.get("exhausted")
                      else "is missing sections: "
                           + ", ".join(brief_meta["missing_sections"][:3]))
            st.markdown(
                f'<div class="subtle">⚠ This memo may be incomplete — it '
                f'{_e(reason)}. Consider regenerating.</div>',
                unsafe_allow_html=True,
            )

        # Depth + focus — how much research the next generation gets. The
        # caption keeps the spend decision informed; deep research costs
        # real API money.
        st.write("")
        dc1, dc2 = st.columns([2.15, 3.85])
        with dc1:
            st.session_state.setdefault("memo_depth", "Deep research")
            depth_pick = st.segmented_control(
                "Memo depth", list(MEMO_DEPTH_INFO), key="memo_depth", persist_state="session",
                label_visibility="collapsed",
            ) or "Deep research"
        with dc2:
            _key, d_desc, d_time, d_cost = MEMO_DEPTH_INFO.get(
                depth_pick, MEMO_DEPTH_INFO["Deep research"])
            st.markdown(
                f'<div class="subtle" style="margin-top:7px">{_e(d_desc)} · '
                f'{_e(d_time)} · {_e(d_cost)} per memo</div>',
                unsafe_allow_html=True,
            )
        st.text_input(
            "Focus", key="memo_focus", persist_state="session", label_visibility="collapsed",
            placeholder="Focus the memo on… (optional — e.g. competitive moat, "
                        "GTM motion, acquirer appetite)",
        )

        if gen_for == pick and not picked_row.get("brief") and picked_lead is not None:
            _worker_now = store.worker_status()
            if _worker_now and _worker_now.get("alive"):
                # A deep memo is minutes of live research: with a worker
                # deployed it belongs in the queue, not in a tab that must
                # stay open.
                job_id = store.enqueue_job(
                    jobs_mod.KIND_MEMO, {"handle": pick, "depth": _selected_depth()},
                    actor=ACTOR, dedupe=True)
                st.session_state["toast"] = (
                    f"Queued — the worker writes {picked_name}'s memo (job {job_id}). "
                    "You can close the tab." if job_id
                    else f"A memo for {picked_name} is already queued.")
                st.rerun()
            _generate_memo(pick)  # ends in st.rerun()

        existing_memo = picked_row.get("brief") or ""
        editing = st.session_state.get("memo_editing") == pick

        a1, a2, a3, a4, _asp = st.columns([1.5, 0.9, 1.3, 1.05, 1.25])
        regen_help = ("Writes a new version from the current evidence. Your "
                      "current version — edits included — stays in Version "
                      "history and can be restored." if existing_memo else None)
        if a1.button("Regenerate memo" if existing_memo else "Generate memo",
                     type="primary", disabled=picked_lead is None, help=regen_help,
                     key="memo_generate"):
            _generate_memo(pick)
        if existing_memo and not editing:
            if a2.button("Edit", key="memo_edit_btn"):
                st.session_state["memo_editing"] = pick
                st.rerun()
        if existing_memo:
            a3.download_button("Markdown", existing_memo.encode("utf-8"),
                               file_name=f"memo_{_slug(picked_name)}.md",
                               key="memo_dl_md")
            memo_date = (picked_row.get("brief_edited_at")
                         or picked_row.get("brief_at") or "")
            try:
                date_label = datetime.fromisoformat(memo_date).strftime("%B %d, %Y")
            except ValueError:
                date_label = datetime.now().strftime("%B %d, %Y")
            sub_bits = [f"{thesis.firm_name or 'Scout'} · {date_label}"]
            if picked_lead is not None:
                sub_bits.append(f"score {picked_lead.score:.0f}/100")
            if brief_meta.get("depth"):
                pdf_meta = MEMO_DEPTH_LABEL.get(brief_meta["depth"],
                                                brief_meta["depth"])
                if brief_meta.get("sources"):
                    pdf_meta += f", {len(brief_meta['sources'])} sources"
                sub_bits.append(pdf_meta)
            sub_bits.append(f"@{pick} · internal — confidential")
            try:
                a4.download_button(
                    "PDF",
                    _memo_pdf_cached(existing_memo,
                                     f"{picked_name} — Investment memo",
                                     " · ".join(sub_bits)),
                    file_name=f"memo_{_slug(picked_name)}.pdf",
                    mime="application/pdf", key="memo_dl_pdf",
                )
            except RuntimeError as exc:
                a4.caption(str(exc))

        if editing:
            draft_md = st.text_area("Memo markdown", value=existing_memo, height=560,
                                    key=f"memo_editor_{pick}",
                                    label_visibility="collapsed")
            e1, e2, _esp = st.columns([1, 0.9, 4.1])
            if e1.button("Save memo", type="primary", key="memo_save"):
                store.set_memo(pick, draft_md, kind="edited")
                st.session_state.pop("memo_editing", None)
                st.session_state["toast"] = f"Memo saved — {picked_name}"
                st.rerun()
            if e2.button("Cancel", key="memo_cancel"):
                st.session_state.pop("memo_editing", None)
                st.rerun()
        elif existing_memo:
            st.write("")
            # Verdict chip pulled from the Recommendation's VERDICT line.
            verdict_chip = ""
            verdict_hit = re.search(r"VERDICT:\s*(PURSUE|TRACK|PASS)", existing_memo)
            if verdict_hit:
                v_word = verdict_hit.group(1)
                v_cls = {"PURSUE": "accent", "TRACK": "", "PASS": "pass"}[v_word]
                verdict_chip = f'<span class="chip big {v_cls}">{v_word}</span>'
            with st.container(border=True, key="memodoc"):
                st.markdown(
                    f'<span class="memo-title">{_e(picked_name)}</span>{verdict_chip}',
                    unsafe_allow_html=True,
                )
                memo_tldr, memo_body = _memo_parts(memo_for_display(existing_memo))
                if memo_tldr:
                    with st.container(key="memotldr"):
                        st.markdown(_memo_md(memo_tldr))
                st.markdown(_memo_md(memo_body))
        else:
            st.markdown(
                '<div class="subtle" style="margin-top:8px">No memo yet for '
                f'<b>{_e(picked_name)}</b> — generate the full investment memo: '
                'overview, product &amp; differentiation, technology, competitive '
                'landscape, market sizing, acquisition dynamics, recommendation.</div>',
                unsafe_allow_html=True,
            )

        # With a worker deployed, deep research (minutes of live web work)
        # belongs in the queue rather than tying up a browser tab that must
        # stay open for it to finish.
        _worker = store.worker_status()
        if _worker and _worker["alive"] and not editing:
            if st.button(f"Queue a {_selected_depth()} memo for the worker",
                         key="memo_queue", width="stretch"):
                job_id = store.enqueue_job(
                    jobs_mod.KIND_MEMO,
                    {"handle": pick, "depth": _selected_depth(),
                     "focus": (st.session_state.get("memo_focus") or "").strip()},
                    actor=ACTOR, dedupe=True,
                )
                st.session_state["toast"] = (
                    f"Queued — the worker will write it (job {job_id}). "
                    "You can close the tab."
                    if job_id else "A memo for this startup is already queued."
                )
                st.rerun()

        # ---- Review & history. A memo is the artefact a partner acts on, so
        # it gets a named reviewer and a recoverable past.
        if existing_memo and not editing:
            versions = store.memo_versions(pick)
            review_status = picked_row.get("memo_review_status") or "none"
            approved_v = picked_row.get("memo_approved_version")
            drifted = (
                review_status == "approved"
                and approved_v is not None
                and versions and versions[0].version_no != approved_v
            )
            st.write("")
            r1, r2, r3 = st.columns([1.3, 1.3, 2.4])
            if review_status in ("none", "changes_requested"):
                if r1.button("Request review", key="memo_req_review",
                             width="stretch"):
                    store.set_memo_review(pick, "requested")
                    st.session_state["toast"] = "Review requested"
                    st.rerun()
                if review_status == "changes_requested":
                    r3.markdown(
                        f'<div class="subtle" style="padding-top:8px">Changes requested '
                        f'by <b>{_e(_who(picked_row.get("memo_reviewed_by") or ""))}</b> '
                        f'{_e(_ago(picked_row.get("memo_reviewed_at")))} — see the '
                        'discussion below.</div>', unsafe_allow_html=True)
            elif review_status == "requested":
                requester = picked_row.get("memo_review_requested_by") or ""
                # You can approve your own memo in a two-person firm — the
                # point is the record of who signed off, not a gate.
                if r1.button("Approve", key="memo_approve", type="primary",
                             width="stretch"):
                    store.set_memo_review(
                        pick, "approved",
                        version_no=versions[0].version_no if versions else None,
                    )
                    st.session_state["toast"] = f"Memo approved — {picked_name}"
                    st.rerun()
                if r2.button("Request changes", key="memo_changes",
                             width="stretch"):
                    store.set_memo_review(pick, "changes_requested")
                    st.session_state["toast"] = "Changes requested"
                    st.rerun()
                r3.markdown(
                    f'<div class="subtle" style="padding-top:8px">Review requested '
                    f'by {_e(_who(requester))}</div>', unsafe_allow_html=True)
            if review_status == "approved":
                reviewer = _who(picked_row.get("memo_reviewed_by") or "")
                when = _ago(picked_row.get("memo_reviewed_at"))
                note = (
                    f'<span class="stale-flag"> · edited since approval (v{approved_v} '
                    f'was signed off)</span>' if drifted else ""
                )
                st.markdown(
                    f'<div class="subtle">Approved by <b>{_e(reviewer)}</b> {_e(when)}'
                    f'{note}</div>', unsafe_allow_html=True)
                # An approval pins a version; once the memo moves on, the
                # sign-off is stale and needs a way back into review.
                if drifted and st.button("Request re-review", key="memo_rereview"):
                    store.set_memo_review(pick, "requested")
                    st.session_state["toast"] = "Re-review requested"
                    st.rerun()

            if len(versions) > 1:
                with st.expander(f"Version history ({len(versions)})"):
                    st.markdown(
                        '<div class="subtle">Every generation and edit is kept. '
                        'Restoring brings a version back as the current memo — '
                        'nothing is ever overwritten.</div>',
                        unsafe_allow_html=True,
                    )
                    for version in versions:
                        v1, v2 = st.columns([3.4, 1])
                        stamp = (version.created_at.isoformat()
                                 if version.created_at else "")
                        v1.markdown(
                            f'<div class="act-row"><div class="act-what">'
                            f'<b>v{version.version_no}</b> · {_e(version.kind)} by '
                            f'{_e(_who(version.author))}'
                            + (f' for {_e(_who(version.meta["requested_by"]))}'
                               if (version.meta or {}).get("requested_by")
                               and version.author != version.meta["requested_by"] else "")
                            + '</div>'
                            f'<div class="act-when">{_e(_ago(stamp))}</div></div>',
                            unsafe_allow_html=True,
                        )
                        if version.version_no != versions[0].version_no:
                            if v2.button("Restore", key=f"memo_restore_{version.version_no}",
                                         width="stretch"):
                                store.restore_memo_version(pick, version.version_no)
                                st.session_state["toast"] = (
                                    f"Restored v{version.version_no}")
                                st.rerun()

            with st.expander(f"Discussion ({comment_counts.get(pick, 0)})",
                             expanded=bool(comment_counts.get(pick))):
                if picked_lead is not None:
                    _render_comments(
                        picked_lead, "memo",
                        memo_version_id=versions[0].id if versions else None,
                    )

        st.write("")
        with st.expander("Outreach draft"):
            channels = list(CHANNELS)
            saved_channel = picked_row.get("channel") or ""
            channel = st.selectbox(
                "Channel", channels, key=f"outreach_ch_{pick}",
                index=channels.index(saved_channel) if saved_channel in channels else 0)
            msg_key = f"outreach_msg_{pick}"
            saved_msg = picked_row.get("outreach") or ""
            typed = st.session_state.get(msg_key, saved_msg)
            unsaved = typed.strip() and typed.strip() != saved_msg.strip()
            if st.button("Draft with AI", key=f"outreach_draft_{pick}",
                         disabled=picked_lead is None,
                         help=("Replaces your unsaved message — save it first to keep it."
                               if unsaved else "Drafts a first-touch message for this channel.")):
                with st.spinner("Drafting…"):
                    message, is_ai = draft_outreach(picked_lead, thesis, settings, channel)
                store.set_pipeline(pick, outreach=message, channel=channel)
                st.session_state[msg_key] = message
                st.session_state["toast"] = (
                    "Drafted with AI." if is_ai else
                    "No Anthropic key — drafted from the template.")
                st.rerun()
            if picked_row.get("outreach_at"):
                st.markdown(f'<div class="subtle">Drafted {_ago(picked_row["outreach_at"])}</div>',
                            unsafe_allow_html=True)
            draft = st.text_area("Message", value=saved_msg, key=msg_key,
                                 height=170, label_visibility="collapsed",
                                 placeholder="Draft with AI, or write your own…")
            if st.button("Save message", key=f"outreach_save_{pick}"):
                store.set_pipeline(pick, outreach=draft, channel=channel)
                st.session_state["toast"] = "Message saved."
                st.rerun()


def _render_run_controls() -> None:
    """The run bar at the top of Startups: when the last run was, "Run
    scout", and a Run options popover (source, size, the time estimate, the
    paid-run spend confirmation, Preview and Rescore). Runs go to the
    worker's queue when one is alive, otherwise launch from here. Then the
    live run panel. (It used to live on the Thesis page — the most frequent
    action, on the page visited least.)"""
    # Default to what will actually run: without X cookies the free X
    # scraper can't start, so "No X" is the honest default (it used to say
    # "twscrape (free)" and then explain it wouldn't use X).
    x_connected = bool(settings.tw_cookies and Path(settings.tw_cookies).exists())
    scan_active = ((store.current_scan() or {}).get("status") == "running")
    info_col, opts_col, run_col = st.columns([4.2, 1.25, 1.1], vertical_alignment="center")
    with opts_col.popover("Run options", width="stretch"):
        source = st.segmented_control(
            "Source", ["X (free scraper)", "No X", "X API (paid)"],
            default="X (free scraper)" if x_connected else "No X",
            required=True, key="run_source", persist_state="session",
            help="The free sources (GitHub, Hacker News, RSS, SEC Form D, YC, "
                 "arXiv) always run. X adds the query bank, bio search and the "
                 "investor follow graph.")
        o1, o2, o3 = st.columns(3)
        max_accounts = o1.number_input(
            "Max accounts", 10, 2000, settings.max_accounts, step=10, key="run_max",
            persist_state="session", help="Most accounts this run reads from discovery.")
        min_score_run = o2.number_input(
            "Min score", 0, 100, 0, step=5, key="run_minscore", persist_state="session",
            help="Startups scoring below this aren't saved from this run.")
        ttl = o3.number_input(
            "Skip if scored < N days", 0, 90, settings.ttl_days, key="run_ttl",
            persist_state="session",
            help="Startups scored more recently than this are not re-scored — "
                 "runs stay incremental.")
        paid_run = source == "X API (paid)"
        run_source = "xapi" if paid_run else ("free" if source == "No X" else "twscrape")
        if run_source == "twscrape" and not x_connected:
            st.markdown('<div class="subtle">X isn\'t connected (no <code>TW_COOKIES</code>) '
                        '— this run will use the free sources only.</div>',
                        unsafe_allow_html=True)
        # Time estimate up front — empirical after the first completed run,
        # settings-derived before that.
        est_lo, est_hi, _per, est_label = _estimate_scan("run", max_accounts=int(max_accounts))
        st.markdown(
            f'<div class="rp-est">Estimated <b>{_fmt_dur(est_lo)}–{_fmt_dur(est_hi)}</b> '
            f'· {_e(est_label)}. Runs happen in the background — keep browsing.</div>',
            unsafe_allow_html=True,
        )
        run_ready = not scan_active
        if paid_run:
            spent_now = store.xapi_spend_usd()
            remaining = max(settings.xapi_spend_cap_usd - spent_now, 0.0)
            est_profiles = int(max_accounts) * settings.xapi_cost_per_user_read
            est_tweets = (int(max_accounts) * settings.tweets_per_account
                          * settings.xapi_cost_per_post_read)
            est_total = est_profiles + est_tweets
            st.markdown(
                f'<div class="subtle">Worst case ≈ <b>${est_total:.2f}</b> '
                f'(${est_profiles:.2f} profiles + up to ${est_tweets:.2f} tweets; the '
                f'bio-signal gate usually cuts the tweet part sharply) · '
                f'<b>${remaining:.2f}</b> left of the ${settings.xapi_spend_cap_usd:.0f} '
                'cap.</div>',
                unsafe_allow_html=True,
            )
            run_ready = run_ready and st.checkbox(
                f"Spend up to ${est_total:.2f} of the X API budget",
                key="confirm_run_spend",
            )
        st.divider()
        if st.button("Preview discovery (free, no scoring)", key="run_preview",
                     disabled=scan_active, width="stretch"):
            _launch_scan(["source", "--max-accounts", str(int(max_accounts))], "source",
                         job_kind=jobs_mod.KIND_PREVIEW,
                         payload={"max_accounts": int(max_accounts)})
        if st.button(
            "Rescore latest run", key="run_rescore", width="stretch",
            disabled=scan_active or not (leads or ledger),
            help="Re-run Claude classification + the adversarial audit on the latest "
                 "run's startups — no discovery, cache-first, minutes not an hour. Use "
                 "after editing the thesis, prompt, or weights.",
        ):
            _launch_scan(["reclassify"], "reclassify",
                         job_kind=jobs_mod.KIND_RECLASSIFY, payload={"scope": "latest"})

    # When the last real run was — and, once it is a day old, why that
    # matters (follow-graph diffs and bio changes need regular runs).
    last_run = store.last_real_run_at()
    if last_run is None:
        info = ("No run yet" + (" — these are sample startups" if (leads or ledger) else "")
                + ". Press <b>Run scout</b>: the free sources need no keys.")
    elif (datetime.now(timezone.utc) - last_run).total_seconds() > 24 * 3600:
        info = (f"Last run {_ago(last_run.isoformat())} — daily runs keep the follow-graph "
                "and bio-change signals meaningful; schedule them under "
                "<b>Settings → Automation</b>.")
    else:
        info = f"Last run {_ago(last_run.isoformat())}."
    if paid_run and not run_ready and not scan_active:
        info += " Confirm the X API spend under <b>Run options</b> to start a paid run."
    info_col.markdown(f'<div class="subtle">{info}</div>', unsafe_allow_html=True)
    if run_col.button("Run scout", key="run_scout", type="primary",
                      disabled=not run_ready, width="stretch"):
        _launch_scan(["run", "--source", run_source,
                      "--max-accounts", str(int(max_accounts)),
                      "--min-score", str(int(min_score_run)), "--ttl-days", str(int(ttl))],
                     "run",
                     job_kind=jobs_mod.KIND_RUN,
                     payload={"source": run_source,
                              "max_accounts": int(max_accounts),
                              "min_score": int(min_score_run),
                              "ttl_days": int(ttl)})

    # The run cockpit — phase stepper, progress bars, ETA, log tail. Renders
    # only while a scan runs (or just finished) and polls on its own.
    _run_panel()


# ============================================================ THESIS


def _thesis_define() -> None:
    """Thesis → Define: the library (switch, firm default), then the
    statement and the AI strategy designer that turns it into a config."""
    # --- The library ----------------------------------------------------------
    # A thesis is a durable thing you return to, not a config file you
    # overwrite. Switching preserves the one you leave, so exploring a second
    # thesis never costs you the first.
    if _THESIS_ROWS:
        st.markdown('<div class="section-title">Your theses</div>'
                    '<div class="section-sub">What Scout sources and scores against. '
                    'Switching keeps every thesis and everything it found — '
                    'startups stay attributed to the thesis that surfaced them.</div>',
                    unsafe_allow_html=True)
        for row in _THESIS_ROWS:
            # Two different questions: "am I looking at this one" (per
            # member) versus "does unattended work use it" (firm-wide).
            is_active = row["id"] == ACTIVE_THESIS_ID
            is_workspace_default = row["id"] == store.active_thesis_id()
            versions = store.thesis_version_history(row["id"])
            n_stale = (
                len(STALE_HANDLES) if is_active
                else len(store.stale_handles(row["id"]))
            )
            c_name, c_stats, c_act = st.columns([3, 2, 1], vertical_alignment="center")
            with c_name:
                name = row["name"] or row["id"].replace("-", " ").title()
                st.markdown(
                    f'<div class="dpane-nm">{"● " if is_active else ""}{_e(name)}</div>'
                    f'<div class="subtle">{_e((row["statement"] or "")[:96])}</div>',
                    unsafe_allow_html=True,
                )
            with c_stats:
                last = (row["last_run_at"] or "")[:10] or "never run"
                st.markdown(
                    f'<div class="subtle">{row["lead_count"]} startups · '
                    f'{row["run_count"]} runs · v{len(versions) or 1} · {last}'
                    + (f' · <span class="stale-flag">{n_stale} stale</span>'
                       if n_stale else "")
                    + "</div>",
                    unsafe_allow_html=True,
                )
            with c_act:
                if is_active:
                    st.markdown('<div class="subtle">active</div>',
                                unsafe_allow_html=True)
                elif st.button("Switch", key=f"use_{row['id']}"):
                    try:
                        # Per-member: switching re-aims YOUR workspace only.
                        # Your partner keeps theirs, and — importantly — the
                        # scheduled run keeps sourcing against the workspace
                        # default until an admin changes it below.
                        if store.get_thesis_config(row["id"]) is None:
                            switch_thesis(row["id"], THESIS_PATH)
                            theses_mod.persist(
                                store, load_thesis(THESIS_PATH),
                                path=THESIS_PATH, write_active_file=False,
                            )
                        theses_mod.switch_for_user(store, ACTOR, row["id"])
                        st.session_state["toast"] = f"Now scoring against {name}"
                        st.rerun()
                    except FileNotFoundError:
                        # Backfilled from run history: the thesis is known but
                        # was never written to the library, so there is no file
                        # to restore. Saving the active one adopts it.
                        st.warning(
                            f"“{name}” came from run history and has no saved "
                            "configuration to switch to. Its startups are still "
                            "listed under it in Startups → All runs."
                        )
                # The workspace default is what UNATTENDED work uses — the
                # scheduled sourcing run belongs to the firm, not to whoever
                # last clicked Switch. Admin-only for that reason.
                if IS_ADMIN and not is_workspace_default:
                    if st.button("Make firm default", key=f"default_{row['id']}",
                                 help="Scheduled runs and digests will source "
                                      "against this thesis."):
                        theses_mod.set_workspace_default(store, row["id"])
                        st.session_state["toast"] = f"{name} is now the firm default"
                        st.rerun()
                elif is_workspace_default:
                    st.markdown('<div class="subtle">firm default</div>',
                                unsafe_allow_html=True)
        st.divider()

    # --- AI strategy designer -------------------------------------------------
    st.markdown('<div class="section-title">Define the thesis</div>'
                '<div class="section-sub">Describe your thesis in plain language. The agent writes '
                'the targeting, the X query bank, bio searches, GitHub topics, and a watchlist — '
                'you review before anything is saved.</div>',
                unsafe_allow_html=True)
    description = st.text_area("Thesis", value=thesis.thesis, height=90,
                               key=f"thesis_statement_{ACTIVE_THESIS_ID}",
                               label_visibility="collapsed",
                               placeholder="e.g. Technical founders leaving top AI labs to build vertical agents on proprietary data…")
    generate_col, save_col, _ = st.columns([1.6, 1.2, 2.8])
    # Saving the statement on its own: refining a sentence shouldn't require
    # an AI redesign of the whole config (edits used to be lost unless the
    # designer ran and its proposal was applied).
    statement_changed = description.strip() != (thesis.thesis or "").strip()
    if save_col.button("Save statement", key="thesis_statement_save",
                       disabled=not statement_changed or not description.strip()):
        _save_thesis(thesis.model_copy(update={"thesis": description.strip()}))
        st.session_state["toast"] = "Thesis statement saved."
        st.rerun()
    # No text required: an empty box designs a strategy from scratch (or from
    # the saved thesis, which the agent gets as context) — same as message
    # generation, which never needed the box filled either.
    if generate_col.button("Design strategy with AI", type="primary"):
        # Live status: the strategy agent streams a big JSON config in one
        # call (~30–60s), so narrate each section as Claude writes it instead
        # of a blank spinner. status.write/update flush to the frontend during
        # the run, exactly like the deep-research memo narration.
        status = st.status("Designing strategy with AI…", expanded=True)
        done: list[str] = []

        def on_progress(label: str) -> None:
            done.append(label)
            status.update(label=f"Designing strategy — {label}…")
            status.write(f"✍️ {label}")

        try:
            status.write("Claude is drafting your full sourcing config — "
                         "targeting, the X query bank, bio searches, GitHub "
                         "topics, and a watchlist.")
            proposal_new = generate_strategy(
                description, thesis, seeds, settings,
                on_progress=on_progress,
                # Measured yield + graph leads — the agent designs against
                # what the running system has already learned.
                performance=performance_block_for(store),
            )
            status.update(label="Validating watchlist handles on X…")
            status.write("🔎 Checking the watchlist resolves on X…")
            _, wl_invalid, wl_validated = validate_watchlist(
                proposal_new.watchlist, settings, store
            )
            status.update(label=f"Strategy ready — {len(done)} sections written. "
                                "Review below.",
                          state="complete", expanded=False)
            st.session_state["proposal"] = proposal_new
            st.session_state["watchlist_invalid"] = wl_invalid
            st.session_state["watchlist_validated"] = wl_validated
        except RuntimeError as exc:
            status.update(label="Strategy generation failed.", state="error")
            st.error(str(exc))

    proposal = st.session_state.get("proposal")
    if proposal is not None:
        with st.container(border=True):
            st.markdown(f'**{_e(proposal.thesis)}**')
            st.markdown(f'<div class="subtle">{_e(proposal.rationale)}</div>', unsafe_allow_html=True)
            st.write("")
            p1, p2 = st.columns(2, gap="large")
            with p1:
                st.markdown("**Targeting**")
                st.markdown(_chips([(STAGE_LABEL.get(s, s), "accent") for s in proposal.target_stages]
                                   + [(k, "") for k in proposal.keywords]),
                            unsafe_allow_html=True)
                st.markdown("**Departure markers**")
                st.markdown(_chips([(b, "") for b in proposal.target_bios]), unsafe_allow_html=True)
                st.markdown("**Watchlist**")
                wl_invalid = set(st.session_state.get("watchlist_invalid", []))
                st.markdown(
                    _chips([(f"@{w}", "invalid" if w in wl_invalid else "")
                            for w in proposal.watchlist]),
                    unsafe_allow_html=True,
                )
                if wl_invalid:
                    st.markdown(
                        f'<div class="subtle">{len(wl_invalid)} handle'
                        f'{"s" if len(wl_invalid) != 1 else ""} not found on X — '
                        'dropped automatically on apply.</div>',
                        unsafe_allow_html=True,
                    )
                elif not st.session_state.get("watchlist_validated", True):
                    st.markdown(
                        '<div class="subtle">Handles not validated — add twscrape '
                        'cookies to check they exist before applying.</div>',
                        unsafe_allow_html=True,
                    )
                st.markdown("**GitHub topics**")
                st.markdown(_chips([(t, "") for t in proposal.github_topics]), unsafe_allow_html=True)
            with p2:
                st.markdown("**X query bank**")
                for label, queries in [("Departures", proposal.searches_departure),
                                       ("Stealth intent", proposal.searches_stealth_intent),
                                       ("Hiring", proposal.searches_hiring),
                                       ("Launches", proposal.searches_launch),
                                       ("Growth", proposal.searches_growth)]:
                    if queries:
                        st.markdown(f'<div class="subtle" style="margin-top:6px">{label}</div>',
                                    unsafe_allow_html=True)
                        st.code("\n".join(queries), language=None)
            a1, a2, _sp = st.columns([1.2, 1, 4])
            if a1.button("Apply strategy", type="primary"):
                dropped = set(st.session_state.get("watchlist_invalid", []))
                to_apply = proposal
                if dropped:
                    to_apply = proposal.model_copy(update={
                        "watchlist": [w for w in proposal.watchlist if w not in dropped]
                    })
                new_thesis, new_seeds = apply_strategy(to_apply, thesis, seeds)
                _save_thesis(new_thesis)
                save_seeds(new_seeds, SEEDS_PATH)
                for k in ("proposal", "watchlist_invalid", "watchlist_validated"):
                    st.session_state.pop(k, None)
                msg = "Strategy applied to thesis.yaml + seeds.yaml."
                if dropped:
                    msg += f" Dropped {len(dropped)} unresolvable handles: " + ", ".join(sorted(dropped))
                st.session_state["toast"] = msg
                st.rerun()
            if a2.button("Discard"):
                for k in ("proposal", "watchlist_invalid", "watchlist_validated"):
                    st.session_state.pop(k, None)
                st.rerun()


def _thesis_tune() -> None:
    """Thesis → Tune: targeting, the query bank, the watchlist and the
    scoring, each by hand."""
    st.markdown('<div class="section-title">Tune the thesis</div>'
                '<div class="section-sub">Everything the strategy agent wrote, editable '
                'by hand — each editor beside the measured yield of what it '
                'controls.</div>',
                unsafe_allow_html=True)

    with st.expander("Targeting — stages, keywords, markers"):
        st.markdown('<div class="subtle">Stages steer the whole engine: which searches run, which '
                    'discovery sources fire, and how startups are scored for fit.</div>',
                    unsafe_allow_html=True)
        stage_cols = st.columns(len(STAGES))
        chosen_stages = []
        for col, stage_key in zip(stage_cols, STAGES):
            with col:
                if st.toggle(STAGE_LABEL[stage_key], value=stage_key in thesis.target_stages,
                             key=f"stage_{stage_key}"):
                    chosen_stages.append(stage_key)
        st.markdown('<div class="subtle">Rounds you invest in. Each ranks separately, by its '
                    'own rules; growth also turns on the scaling searches and sources.</div>',
                    unsafe_allow_html=True)
        chosen_tracks = []
        for col, track_key in zip(st.columns(len(TRACKS)), TRACKS):
            with col:
                if st.toggle(f"{TRACK_LABELS[track_key]} ({TRACK_ROUNDS[track_key]})",
                             value=track_key in thesis.tracks, key=f"track_{track_key}"):
                    chosen_tracks.append(track_key)
        with st.form("targeting_form"):
            c1, c2 = st.columns(2)
            with c1:
                keywords = st.text_area("Intent keywords → bio_intent", _to_lines(thesis.keywords), height=120)
                target_bios = st.text_area("Departure markers → departure_signal", _to_lines(thesis.target_bios), height=120)
                launch_phrases = st.text_area("Launch phrases → launch_traction", _to_lines(thesis.launch_phrases), height=110)
            with c2:
                sectors = st.text_area("Sectors (classifier context)", _to_lines(thesis.sectors), height=120)
                disqualifiers = st.text_area("Disqualifiers (drop account)", _to_lines(thesis.disqualifiers), height=120)
            if st.form_submit_button("Save targeting", type="primary"):
                _save_thesis(thesis.model_copy(update={
                    "target_stages": chosen_stages or list(STAGES),
                    "tracks": chosen_tracks or list(TRACKS),
                    "keywords": _from_lines(keywords), "target_bios": _from_lines(target_bios),
                    "launch_phrases": _from_lines(launch_phrases), "sectors": _from_lines(sectors),
                    "disqualifiers": _from_lines(disqualifiers)}))
                st.session_state["toast"] = "Targeting saved."
                st.rerun()

    with st.expander("Query bank — X searches and bio search"):
        # The report card first, the editors second: which of these queries
        # ever produced a company the firm triaged. Dead queries burn the
        # sourcing time budget every single run.
        _yields = query_yield(
            store.query_hits(),
            {e.lead.account.handle.lower() for e in ledger},
            pipeline,
        )
        if _yields:
            _earners = [y for y in _yields if y.triaged > 0]
            _dead = [y for y in _yields if y.dead]
            _lines = [
                f'<div class="subtle">✓ <b>{_e(y.query)}</b> '
                f'[{_e(y.category)}] — {y.surfaced} surfaced, '
                f'<b>{y.triaged} triaged</b></div>'
                for y in _earners[:8]
            ] + [
                f'<div class="subtle">✗ <b>{_e(y.query)}</b> '
                f'[{_e(y.category)}] — {y.surfaced} surfaced, none triaged '
                '— consider dropping</div>'
                for y in _dead[:8]
            ]
            if _lines:
                st.markdown("**Query yield** — measured over every run",
                            help="✓ produced triaged companies · ✗ surfaced "
                                 "10+ accounts, none triaged. The strategy "
                                 "agent sees this too.")
                st.markdown("".join(_lines), unsafe_allow_html=True)
        with st.form("seeds_form"):
            c1, c2 = st.columns(2)
            with c1:
                s_launch = st.text_area("Just-launched", _to_lines(seeds.searches_launch), height=110)
                s_departure = st.text_area("Departures", _to_lines(seeds.searches_departure), height=110)
                s_stealth = st.text_area("Stealth / intent", _to_lines(seeds.searches_stealth_intent), height=100)
            with c2:
                s_hiring = st.text_area("Founding-team hiring", _to_lines(seeds.searches_hiring), height=110)
                bio_searches = st.text_area("Bio / people search", _to_lines(seeds.bio_searches), height=100)
                s_growth = st.text_area("Growth stage", _to_lines(seeds.searches_growth), height=110)
                s_legacy = st.text_area("Other searches", _to_lines(seeds.searches), height=70)
            if st.form_submit_button("Save queries", type="primary"):
                save_seeds(seeds.model_copy(update={
                    "searches": _from_lines(s_legacy),
                    "searches_departure": _from_lines(s_departure),
                    "searches_stealth_intent": _from_lines(s_stealth),
                    "searches_hiring": _from_lines(s_hiring),
                    "searches_launch": _from_lines(s_launch),
                    "searches_growth": _from_lines(s_growth),
                    "bio_searches": _from_lines(bio_searches)}), SEEDS_PATH)
                st.session_state["toast"] = "Query bank saved."
                st.rerun()

    with st.expander("Watchlist & discovery — follow-graph, GitHub, lists"):
        # Source yield first: which channels have produced companies the
        # firm triaged, and which triaged companies ONLY that channel found —
        # the number that says whether switching a source off loses anything.
        _src = [y for y in source_yield(ledger, pipeline) if y.scored]
        if _src:
            _src_lines = []
            for _y in _src[:10]:
                _mark = "✗" if _y.dead else ("✓" if _y.triaged else "·")
                _note = (" — nothing triaged yet" if _y.dead else
                         " — all also found elsewhere" if _y.redundant else "")
                _src_lines.append(
                    f'<div class="subtle">{_mark} <b>{_e(_y.label)}</b> — '
                    f'{_y.scored} scored, <b>{_y.triaged} triaged</b> '
                    f'({_y.hit_rate:.0%}), {_y.unique_triaged} found only here'
                    f'{_note}</div>')
            st.markdown("**Source yield** — measured over every run",
                        help="Per discovery source: companies scored, triaged "
                             "(longlisted or further), and triaged companies no "
                             "other source found. `scout yield` in a terminal; "
                             "the strategy agent sees this too.")
            st.markdown("".join(_src_lines), unsafe_allow_html=True)
        # Graph-derived leads: connectors already touching 2+ tracked
        # companies. Names, not handles — the graph never guesses handles;
        # find the person's X account (or let the strategy agent propose
        # one, which gets existence-checked) before adding.
        from scout.graph import watchlist_candidates as _wl_candidates

        _suggested = _wl_candidates(GRAPH_EDGES, seeds.watchers)
        if _suggested:
            st.markdown("**Graph suggests watching** — connected to 2+ "
                        "tracked companies:")
            st.markdown("".join(
                f'<div class="subtle">· {_e(name)} ({n} companies)</div>'
                for name, n in _suggested
            ), unsafe_allow_html=True)
        with st.form("watchlist_form"):
            c3, c4 = st.columns(2)
            with c3:
                watchlist = st.text_area("Watchlist — investors to follow-diff",
                                         _to_lines(seeds.watchers), height=150,
                                         help="Their NEW follows become candidates; 2+ following the same account fires smart_money_convergence.")
            with c4:
                github_topics = st.text_area("GitHub topics", _to_lines(seeds.github_topics), height=70)
                lists = st.text_area("Public X List IDs", _to_lines(seeds.lists), height=60)
            rss_feeds = st.text_area(
                "RSS / Atom feeds", _to_lines(seeds.rss_feeds), height=90,
                help="Launch feeds (YC, Product Hunt), funding coverage, "
                     "portfolio announcements, company blogs. Free and "
                     "keyless. Entries linking to a company become scoreable "
                     "leads; entries linking to an ARTICLE about one are kept "
                     "as unlinked leads rather than filed under the publisher.",
            )
            sec_industries = st.text_area(
                "SEC Form D industries", _to_lines(seeds.sec_industries), height=90,
                help="Every US private raise files a Form D within 15 days. The "
                     "sec source keeps filings in these industry groups (the "
                     "form's own vocabulary: Other Technology, Computers, "
                     "Telecommunications, Business Services, Manufacturing, "
                     "Biotechnology…), attaches ones that match a tracked "
                     "company, and hands new issuers to `scout resolve`.",
            )
            if st.form_submit_button("Save watchlist", type="primary"):
                save_seeds(seeds.model_copy(update={
                    "watchlist": _from_lines(watchlist), "tastemakers": [],
                    "github_topics": _from_lines(github_topics),
                    "rss_feeds": _from_lines(rss_feeds),
                    "sec_industries": _from_lines(sec_industries),
                    "lists": _from_lines(lists)}), SEEDS_PATH)
                st.session_state["toast"] = "Watchlist & discovery saved."
                st.rerun()

    with st.expander("Signals & scoring — weights, parameters, classifier prompt"):
        stats = triage_stats(ledger, pipeline)
        if stats is None:
            st.markdown('<div class="subtle">Triage at least 5 leads (longlist, shortlist, or '
                        'pass) and insights appear here: how your decisions cluster by sector and '
                        'signal, plus AI-suggested weight adjustments.</div>', unsafe_allow_html=True)
        else:
            st.markdown("**Triage insights** — "
                        f"{stats.shortlisted} shortlisted · {stats.passed} passed")
            for line in stats.findings or ["No strong contrasts yet — keep triaging."]:
                st.markdown(f'<div class="subtle">• {_e(line)}</div>', unsafe_allow_html=True)
            st.write("")
            if st.button("Suggest weight adjustments with AI"):
                try:
                    with st.spinner("Analyzing your triage decisions…"):
                        st.session_state["weight_proposal"] = suggest_weights(
                            stats_prompt(stats), thesis, settings
                        )
                except RuntimeError as exc:
                    st.error(str(exc))
            weight_proposal = st.session_state.get("weight_proposal")
            if weight_proposal is not None:
                st.markdown(f'<div class="subtle">{_e(weight_proposal.rationale)}</div>',
                            unsafe_allow_html=True)
                st.dataframe(
                    [{"signal": name,
                      "current": thesis.weights.get(name, 0.0),
                      "proposed": value,
                      "change": round(value - thesis.weights.get(name, 0.0), 1)}
                     for name, value in sorted(weight_proposal.weights.items())],
                    hide_index=True, width="stretch",
                )
                w1, w2, _w3 = st.columns([1.1, 1, 3])
                if w1.button("Apply weights", type="primary"):
                    _save_thesis(
                        thesis.model_copy(update={"weights": weight_proposal.weights}))
                    st.session_state.pop("weight_proposal", None)
                    st.session_state["toast"] = "Weights updated — re-rank with a run or demo."
                    st.rerun()
                if w2.button("Discard", key="weights_discard"):
                    st.session_state.pop("weight_proposal", None)
                    st.rerun()
        st.markdown("---")
        _sp = thesis.signal_params
        _blend = [_sp.score_weight_quality, _sp.score_weight_fit, _sp.score_weight_signals]
        _shares = "/".join(f"{w / (sum(_blend) or 1):.0%}" for w in _blend)
        st.markdown('<div class="subtle">Score = blend of <b>company quality</b> (the readiness '
                    'scorecard — enterprise rubric for B2B, consumer for B2C, criteria scored '
                    '1–3 from evidence), <b>thesis fit</b>, and <b>signals</b> — weighted '
                    f'{_shares}, renormalized over what each startup '
                    'evidences — then × Claude confidence, × 0.2 if not a founder, × stage '
                    'multiplier, × value-add multiplier (off by default), × ungrounded '
                    'multiplier. All editable above.</div>',
                    unsafe_allow_html=True)
        with st.form("signals_form"):
            names = list(SIGNAL_HELP) + [n for n in thesis.weights if n not in SIGNAL_HELP]
            new_weights: dict[str, float] = {}
            for i in range(0, len(names), 2):
                row = st.columns(2)
                for col, name in zip(row, names[i:i + 2]):
                    with col:
                        new_weights[name] = float(st.slider(name, 0, 50, int(thesis.weights.get(name, 0)),
                                                             help=SIGNAL_HELP.get(name, "")))
            st.divider()
            st.markdown("**Final score blend** — quality / fit / signals, renormalized "
                        "over whatever a startup evidences")
            params = thesis.signal_params
            b1, b2, b3 = st.columns(3)
            with b1:
                wq = st.number_input("Company quality weight", 0.0, 1.0,
                                     float(params.score_weight_quality), 0.05,
                                     help="The readiness scorecard — enterprise (B2B) or "
                                          "consumer (B2C) rubric, evidence-backed criteria "
                                          "rolled up through weighted sections.")
            with b2:
                wf = st.number_input("Thesis fit weight", 0.0, 1.0,
                                     float(params.score_weight_fit), 0.05,
                                     help="How squarely the PRODUCT matches the thesis.")
            with b3:
                ws = st.number_input("X-signal weight", 0.0, 1.0,
                                     float(params.score_weight_signals), 0.05,
                                     help="Momentum: smart-money follows, launch traction, "
                                          "departures — the deterministic signal score.")
            st.markdown("**Scorecard section weights** — relative weights inside the "
                        "quality component, per rubric. Criterion sub-weights are "
                        "code-owned in `scout/rubric.py`; sections a lead can't "
                        "evidence are excluded and the rest renormalize.")
            new_scorecard_weights: dict[str, dict[str, float]] = {}
            for rb in rubric_mod.RUBRICS.values():
                st.markdown(f"*{rb.label} — applied to "
                            f"{'B2B / B2B2C / mixed' if rb.key == 'b2b' else 'B2C'} leads*")
                current = thesis.scorecard_weights.get(rb.key, {})
                rb_weights: dict[str, float] = {}
                scols = st.columns(3)
                for i, section in enumerate(rb.sections):
                    with scols[i % 3]:
                        rb_weights[section.key] = float(st.slider(
                            section.label, 0, 50,
                            int(current.get(section.key, section.weight)),
                            key=f"scw_{rb.key}_{section.key}",
                            help="Criteria: " + ", ".join(
                                c.label for c in section.criteria)))
                new_scorecard_weights[rb.key] = rb_weights
            st.divider()
            q1, q2, q3 = st.columns(3)
            with q1:
                tf = st.number_input("Traction floor (eng/followers)", 0.0, 1.0, float(params.traction_floor), 0.01)
                ts = st.number_input("Traction saturation", 0.01, 2.0, float(params.traction_saturation), 0.01)
            with q2:
                tw = st.number_input("Traction window (days)", 1, 180, int(params.traction_window_days))
                cf = st.number_input("Convergence full-credit follows", 1, 10, int(params.convergence_full_credit))
                sv = st.number_input("Star velocity: stars gained for full credit", 1, 5000,
                                     int(params.star_velocity_full),
                                     help="star_velocity reaches 1.0 when the discovery repo "
                                          "gains this many stars in the window below. The "
                                          "baseline comes from daily run snapshots.")
                svw = st.number_input("Star velocity window (days)", 1, 60,
                                      int(params.star_velocity_window_days))
            with q3:
                sm = st.number_input("Off-target stage multiplier", 0.0, 1.0, float(params.stage_mismatch_multiplier), 0.05)
                um = st.number_input("Ungrounded multiplier", 0.0, 1.0,
                                     float(params.ungrounded_multiplier), 0.05,
                                     help="Score × this when the product claim never traced "
                                          "to evidence (audit 'unverifiable', or unaudited "
                                          "with grounding none/bio).")
                vw = st.number_input(f"{thesis.firm_name or 'Firm'} value-add weight", 0.0, 1.0,
                                     float(params.value_add_weight), 0.05,
                                     help="How much value_add_fit (would the firm's value-add "
                                          "accelerate this startup?) sways the score. 0 = "
                                          "informational only — chips, sort, and exports still "
                                          "show it.")
            st.divider()
            st.markdown("**Classifier prompt** — placeholders `{thesis}` `{sectors}` `{stages}` "
                        "`{firm}` `{value_add}` `{scorecard}`")
            if thesis.llm_prompt.strip() and "{scorecard}" not in thesis.llm_prompt:
                st.warning(
                    "Your custom prompt predates the readiness scorecard — it will keep "
                    "emitting legacy flat-rubric verdicts. Reset it to the default (clear "
                    "the box and save) or add the `{scorecard}` placeholder.",
                    icon="⚠️",
                )
            llm_prompt = st.text_area("Prompt", thesis.llm_prompt or DEFAULT_PROMPT_TEMPLATE,
                                      height=260, label_visibility="collapsed")
            if st.form_submit_button("Save signals", type="primary"):
                new_prompt = "" if llm_prompt.strip() == DEFAULT_PROMPT_TEMPLATE.strip() else llm_prompt
                _save_thesis(thesis.model_copy(update={
                    "weights": {k: float(v) for k, v in new_weights.items()},
                    "scorecard_weights": new_scorecard_weights,
                    # Every param must be listed — a missing one silently
                    # resets to its default on save.
                    "signal_params": SignalParams(
                        traction_floor=tf, traction_saturation=ts,
                        traction_window_days=int(tw), convergence_full_credit=int(cf),
                        signal_full_points=params.signal_full_points,
                        round_multipliers=params.round_multipliers,
                        star_velocity_full=int(sv), star_velocity_window_days=int(svw),
                        stage_mismatch_multiplier=sm,
                        score_weight_quality=wq, score_weight_fit=wf,
                        score_weight_signals=ws,
                        value_add_weight=vw, ungrounded_multiplier=um),
                    "llm_prompt": new_prompt}))
                st.session_state["toast"] = "Signals & scoring saved."
                st.rerun()

        with st.expander(f"{thesis.firm_name or 'Firm'} value-add levers"):
            st.markdown(
                '<div class="subtle">The classifier scores every lead against these levers '
                '(the per-lever bars in each card\'s Details). Edit them under '
                '<code>firm_value_add</code> in <code>thesis.yaml</code>.</div>',
                unsafe_allow_html=True,
            )
            for lever in thesis.firm_value_add:
                st.markdown(f"**{lever.label}** (`{lever.key}`) — {lever.description}")


def _render_taste() -> None:
    """Activity → Your taste: the triage-contrast machinery run over YOUR
    votes. Firm triage is shared state; a vote is a named judgment, so this
    is the only honest answer to "what do I actually like, and where does
    the model disagree with me"."""
    st.markdown('<div class="section-title">Your taste</div>'
                '<div class="section-sub">What your votes say, and where you and '
                'the model saw it differently.</div>', unsafe_allow_html=True)
    mine = actor_stats(ledger, votes_by_handle, ACTOR)
    if mine is None:
        st.markdown(
            '<div class="subtle">Vote on at least 5 startups (yes / strong '
            'yes / pass) and your profile appears here: the sectors and '
            'stages you actually back, and the calls where you and the '
            'model saw it differently.</div>',
            unsafe_allow_html=True,
        )
    else:
        st.markdown(
            f"**{_who(ACTOR)}** — {mine.shortlisted} backed · {mine.passed} passed"
        )
        for line in mine.findings or ["No strong contrasts yet — keep voting."]:
            st.markdown(f'<div class="subtle">• {_e(line)}</div>',
                        unsafe_allow_html=True)
    gaps = model_disagreements(ledger, votes_by_handle, ACTOR)
    if gaps:
        st.write("")
        st.markdown("**Where you and the model disagreed**")
        for gap in gaps:
            lean = (
                "model liked it, you passed"
                if gap.kind == "model_liked_you_passed"
                else "model was cool, you backed it"
            )
            st.markdown(
                f'<div class="act-row"><div class="act-what">'
                f'<b>{_e(gap.name)}</b> — score {gap.score:.0f}, '
                f'you voted {_e(STANCE_LABELS.get(gap.stance, gap.stance).lower())} '
                f'<span class="subtle">({_e(lean)})</span>'
                + (f' — “{_e(gap.rationale)}”' if gap.rationale else "")
                + "</div></div>",
                unsafe_allow_html=True,
            )
        st.markdown(
            '<div class="subtle">The second kind is the interesting one: '
            'conviction the scoring missed is what should eventually move '
            'the weights.</div>',
            unsafe_allow_html=True,
        )


def _render_notifications() -> None:
    """Settings → Integrations → Slack. Firm-wide settings live in the DB
    (not .env) so both partners share one configuration and either can
    change it."""
    st.markdown('<div class="section-title">Slack</div>', unsafe_allow_html=True)
    st.markdown(
        '<div class="subtle">A digest is the handoff between timezones: '
        'what needs a decision, what is new, and what your partner did '
        'overnight. Mentions and assignments ping immediately.</div>',
        unsafe_allow_html=True,
    )
    # The webhook is a secret: never sent back to the browser. The field
    # starts empty; typing a URL replaces the saved one, leaving it blank
    # keeps it. (It used to be pre-filled — the whole secret sat in the
    # page as a password field's value.)
    saved_hook = store.get_setting("slack_webhook_url") or ""
    webhook = st.text_input(
        "Slack incoming webhook URL", value="",
        type="password", key="set_slack_hook",
        placeholder=(f"saved · …{saved_hook[-4:]} — paste a new URL to replace it"
                     if saved_hook else "https://hooks.slack.com/services/…"),
        help="Slack → Apps → Incoming Webhooks. Stored server-side; "
             "never shown again once saved.",
        disabled=not IS_ADMIN,
    )
    base_url = st.text_input(
        "App base URL",
        value=store.get_setting("app_base_url") or "",
        placeholder="https://scout.yourfund.com", key="set_base_url",
        help="Used to build deep links in Slack messages, so a digest "
             "line opens the right startup.",
        disabled=not IS_ADMIN,
    )
    threshold = st.slider(
        "Digest score threshold", 0, 100,
        int(float(store.get_setting("digest_score_threshold") or 60)),
        key="set_digest_threshold",
        help="Only startups scoring at least this much appear in the "
             "digest as new candidates.",
        disabled=not IS_ADMIN,
    )
    if not IS_ADMIN:
        st.markdown('<div class="subtle">Firm-wide — an admin changes these.</div>',
                    unsafe_allow_html=True)
    n1, n2, n3, _nsp = st.columns([1, 1.2, 1, 2])
    if n1.button("Save notifications", type="primary", key="save_notify",
                 disabled=not IS_ADMIN):
        if webhook.strip():
            store.set_setting("slack_webhook_url", webhook.strip())
        store.set_setting("app_base_url", base_url.strip())
        store.set_setting("digest_score_threshold", str(threshold))
        st.session_state["toast"] = "Notification settings saved"
        st.rerun()
    if n2.button("Send a test digest", key="test_digest", disabled=not saved_hook,
                 help="Posts the last 24 hours to the saved webhook."):
        since = datetime.now(timezone.utc) - timedelta(hours=24)
        data = notify.digest_data(store, since)
        ok = notify.post_slack(store, notify.digest_fallback_text(data),
                               notify.digest_blocks(data))
        st.session_state["toast"] = (
            "Test digest sent." if ok
            else "Slack rejected it — check the webhook URL."
        )
        st.rerun()
    if saved_hook and n3.button("Remove webhook", key="remove_slack_hook",
                                disabled=not IS_ADMIN):
        store.set_setting("slack_webhook_url", "")
        st.session_state["toast"] = "Slack webhook removed — digests stop posting."
        st.rerun()


def _render_phone_app() -> None:
    """Settings → Integrations → Phone app: where the read-only phone app
    publishes and when it last did. The hosts are configured on the server
    (DIGEST_REPO for GitHub Pages, a linked project or VERCEL_TOKEN for
    Vercel); this only reports and, with a worker, publishes now."""
    st.markdown('<div class="section-title">Phone app</div>'
                '<div class="section-sub">A read-only copy of the startups, the funnel, '
                'the graph and alerts, for your phone. Startups, verdicts, statuses and '
                'memos publish; notes, votes, comments, spend and settings never do.</div>',
                unsafe_allow_html=True)
    docs = PROJECT_ROOT / "docs"
    hosts = [name for name, on in (
        ("GitHub Pages", bool(settings.digest_repo)),
        ("Vercel", (docs / ".vercel" / "project.json").exists() or bool(settings.vercel_token)),
    ) if on]
    index = docs / "index.html"
    rendered = (_ago(datetime.fromtimestamp(index.stat().st_mtime, timezone.utc))
                if index.exists() else "")
    st.markdown(
        '<div class="subtle">'
        + (f"Publishes to <b>{_e(' + '.join(hosts))}</b>" if hosts else
           "No host configured — publishing only renders <code>docs/</code>. Set "
           "<code>DIGEST_REPO</code> (GitHub Pages) or <code>VERCEL_TOKEN</code> "
           "(Vercel) on the server")
        + (f" · last rendered {_e(rendered)}" if rendered else " · never rendered")
        + "</div>", unsafe_allow_html=True)
    worker = store.worker_status()
    if worker and worker.get("alive"):
        if st.button("Publish now", key="phone_publish"):
            job_id = store.enqueue_job(jobs_mod.KIND_PUBLISH, {}, actor=ACTOR, dedupe=True)
            st.session_state["toast"] = ("Publish queued for the worker." if job_id
                                         else "A publish is already queued.")
            st.rerun()
    else:
        st.markdown('<div class="subtle">Publishes each morning once the worker runs; '
                    'from a terminal: <code>scout publish --auto</code>.</div>',
                    unsafe_allow_html=True)


def _render_my_slack() -> None:
    """Settings → Workspace: your own Slack member id, so @mentions of you
    become real pings."""
    st.markdown('<div class="section-title">Your Slack handle</div>',
                unsafe_allow_html=True)
    st.markdown(
        '<div class="subtle">Set your Slack member ID and @mentions of '
        'you in Scout become real Slack pings rather than plain text. '
        'Slack profile → More → Copy member ID.</div>',
        unsafe_allow_html=True,
    )
    me = store.get_user(ACTOR) or {}
    member_id = st.text_input(
        "Slack member ID", value=me.get("slack_member_id") or "",
        placeholder="U01ABCDEFGH", key="set_slack_member",
        label_visibility="collapsed",
    )
    if st.button("Save my Slack ID", key="save_slack_member"):
        store.update_user(ACTOR, slack_member_id=member_id.strip())
        st.session_state["toast"] = "Saved"
        st.rerun()


# ============================================== STARTUPS · database sub-page


# Friendly presentation order + one-liners; unknown tables still appear after.
DB_TABLE_ORDER = [
    "leads", "accounts", "tweets", "llm_verdicts", "pipeline",
    "startup_columns", "startup_attrs", "score_overrides", "websites", "runs",
    "unlinked_leads", "sec_filings", "follow_edges", "follow_meta", "bio_snapshots",
    "searches", "xapi_usage", "scan", "scan_history",
]
DB_TABLE_HELP = {
    "leads": "Every scored lead — one row per handle per run.",
    "accounts": "The fetch cache: every X account scout has seen.",
    "tweets": "Cached tweets per account.",
    "llm_verdicts": "Claude classification cache, keyed by input fingerprint.",
    "pipeline": "Deal-flow state: status, notes, outreach, memos (+ memo meta).",
    "startup_columns": "Your database column schema — curated + custom fields.",
    "startup_attrs": "Your per-startup values for those columns.",
    "score_overrides": "Your manual scoring adjustments (dims, fit, pinned score).",
    "websites": "Company-site text cache (memo + classifier evidence).",
    "runs": "Run provenance — source, strategy hash, config snapshot.",
    "unlinked_leads": "GitHub/HN/RSS signals with no company key yet; "
                      "`scout resolve` works through them and stamps each "
                      "with what it became.",
    "sec_filings": "Startup-shaped SEC Form Ds: issuer, amount sold, first "
                    "sale, officers; matched_handle when it landed on a "
                    "tracked company.",
    "follow_edges": "Investor follow-graph snapshots (the smart-money signals).",
    "follow_meta": "Per-watcher snapshot baselines.",
    "bio_snapshots": "Bio history behind the bio_change signal.",
    "searches": "Per-query result cache with TTL.",
    "xapi_usage": "The paid X API budget ledger — every billed call.",
    "scan": "Live scan status (drives the banner + run cockpit).",
    "scan_history": "Completed scans with per-phase timings (powers time estimates).",
}


def _qi(name: str) -> str:
    """Quote an SQLite identifier."""
    return '"' + name.replace('"', '""') + '"'


def _db_filter_meta(db, table: str, text_cols: list[str],
                    num_cols: list[str]) -> tuple[list[tuple[str, list]], list[tuple[str, float, float]]]:
    """Auto-derive filters: low-cardinality text columns → value pickers,
    ranged numeric columns → min/max sliders."""
    value_filters: list[tuple[str, list]] = []
    for col in text_cols:
        if col.endswith("_json") or len(value_filters) >= 6:
            continue
        n = db.execute(f"SELECT COUNT(DISTINCT {_qi(col)}) FROM {_qi(table)}").fetchone()[0]
        if 2 <= n <= 30:
            values = [r[0] for r in db.execute(
                f"SELECT DISTINCT {_qi(col)} FROM {_qi(table)} "
                f"WHERE {_qi(col)} IS NOT NULL ORDER BY 1"
            ).fetchall()]
            value_filters.append((col, values))
    range_filters: list[tuple[str, float, float]] = []
    for col in num_cols:
        if len(range_filters) >= 3:
            break
        lo, hi = db.execute(
            f"SELECT MIN({_qi(col)}), MAX({_qi(col)}) FROM {_qi(table)}"
        ).fetchone()
        if lo is not None and hi is not None and float(lo) < float(hi):
            range_filters.append((col, float(lo), float(hi)))
    return value_filters, range_filters




def _render_column_manager() -> None:
    """Inside the Columns popover: list/delete columns, edit select-column
    option lists, add new columns (label collisions rejected)."""
    st.markdown(
        '<div class="subtle">Your fields on every startup. Deleting a column '
        'keeps its stored values — re-adding one with the same name restores '
        'them.</div>',
        unsafe_allow_html=True,
    )
    for col in db_columns:
        c1, c2 = st.columns([3.3, 1.0])
        tag = ATTR_TYPE_LABELS.get(col["type"], col["type"])
        if col["builtin"]:
            tag += " · built-in"
        if (col["type"] in ("select", "multiselect")
                and not col.get("ai_fill", True)):
            tag += " · manual-only"
        c1.markdown(f'**{_e(col["label"])}** <span class="subtle">· {_e(tag)}</span>',
                    unsafe_allow_html=True)
        if c2.button("Delete", key=f"sdb_coldel_{col['key']}"):
            store.delete_column(col["key"])
            st.session_state["toast"] = f"Deleted column “{col['label']}”."
            st.rerun()

    select_cols = [c for c in db_columns if c["type"] in ("select", "multiselect")]
    if select_cols:
        st.divider()
        edit_col = st.selectbox("Edit options for", select_cols,
                                format_func=lambda c: c["label"], key="sdb_optcol")
        options_text = st.text_area(
            "Options (one per line)", _to_lines(edit_col["options"]),
            height=130, key=f"sdb_opts_{edit_col['key']}")
        if st.button("Save options", key="sdb_optsave"):
            options = _from_lines(options_text)
            if not options:
                st.error("A select column needs at least one option.")
            else:
                store.save_column(edit_col["key"], edit_col["label"],
                                  edit_col["type"], options=options,
                                  builtin=edit_col["builtin"],
                                  position=edit_col["position"])
                st.session_state["toast"] = f"Options saved — “{edit_col['label']}”."
                st.rerun()

    st.divider()
    with st.form("sdb_addcol", clear_on_submit=True):
        st.markdown("**Add a column**")
        new_label = st.text_input("Name",
                                  placeholder="e.g. Warm intro, Round size, Owner")
        new_type = st.selectbox("Type", list(ATTR_TYPE_LABELS),
                                format_func=lambda t: ATTR_TYPE_LABELS[t])
        new_options = st.text_area("Options (one per line — select types only)",
                                   height=90)
        new_ai_fill = st.checkbox(
            "Categorize may auto-fill this column", value=True,
            help="Untick for judgment columns (like Priority) that only a "
                 "human should set.")
        if st.form_submit_button("Add column", type="primary"):
            label = new_label.strip()
            taken = ({c.lower() for c in _DB_COMPUTED_LABELS}
                     | {c["label"].lower() for c in db_columns})
            options = _from_lines(new_options)
            if not label:
                st.error("Give the column a name.")
            elif label.lower() in taken:
                st.error(f"“{label}” collides with an existing column name.")
            elif new_type in ("select", "multiselect") and not options:
                st.error("Select columns need options — one per line.")
            else:
                store.save_column(
                    _slugify_key(label, {c["key"] for c in db_columns}),
                    label, new_type, options=options, ai_fill=new_ai_fill)
                st.session_state["toast"] = f"Added column “{label}”."
                st.rerun()


def _render_db_editor(view_rows: list[dict]) -> None:
    """The Edit grid: Status, Notes, and every user column editable inline;
    computed columns locked. Diffs persist immediately (the Shortlist
    editor's read-diff-write pattern), then rerun."""
    ed_rows: list[dict] = []
    for r in view_rows:
        handle = r["handle"]
        values = attrs_by_handle.get(handle) or {}
        row: dict = {
            "handle": handle,
            "Startup": r["Startup"],
            "Score": r["Score"],
            "Status": r["Status"] or "New",
        }
        for col in db_columns:
            raw = values.get(col["key"])
            if col["type"] == "multiselect":
                raw = (list(raw) if isinstance(raw, (list, tuple))
                       else ([] if raw in (None, "") else [str(raw)]))
            elif col["type"] == "checkbox":
                raw = bool(raw)
            elif col["type"] == "number":
                raw = float(raw) if raw is not None else None
            row[col["label"]] = raw
        row["Notes"] = pipeline.get(handle, {}).get("notes") or ""
        row["What they do"] = r["What they do"]
        ed_rows.append(row)

    config: dict = {
        "handle": None,
        "Startup": st.column_config.TextColumn("Startup", width="medium",
                                               pinned=True),
        "Score": st.column_config.ProgressColumn(
            "Score", min_value=0, max_value=100, format="%d", width="small"),
        "Status": st.column_config.SelectboxColumn(
            "Status", options=list(STATUS_LABELS.values()), required=True,
            width="small"),
        "Notes": st.column_config.TextColumn("Notes", width="medium"),
        "What they do": st.column_config.TextColumn("What they do",
                                                    width="large"),
    }
    for col in db_columns:
        label = col["label"]
        if col["type"] == "select":
            config[label] = st.column_config.SelectboxColumn(
                label, options=col["options"], width="small")
        elif col["type"] == "multiselect":
            config[label] = st.column_config.MultiselectColumn(
                label, options=col["options"], width="medium")
        elif col["type"] == "number":
            config[label] = st.column_config.NumberColumn(label, width="small")
        elif col["type"] == "checkbox":
            config[label] = st.column_config.CheckboxColumn(label, width="small")
        else:
            config[label] = st.column_config.TextColumn(label, width="medium")

    edited = st.data_editor(
        ed_rows, hide_index=True, width="stretch", key="sdb_editor",
        height=min(560, 37 * (len(ed_rows) + 1) + 5),
        disabled=["Startup", "Score", "What they do"],
        column_config=config,
    )
    editable = ["Status", "Notes"] + [c["label"] for c in db_columns]
    changes = _editor_changes(ed_rows, edited, editable)
    if not changes:
        return
    label_to_col = {c["label"]: c for c in db_columns}
    for handle, label, value in changes:
        if label == "Status":
            _set_status(handle, status=LABEL_TO_STATUS.get(value, "new"))
        elif label == "Notes":
            store.set_pipeline(handle, notes=value if isinstance(value, str) else "")
        else:
            store.set_attrs(handle, {label_to_col[label]["key"]: value})
    st.session_state["toast"] = (
        f"Saved {len(changes)} change{'s' if len(changes) != 1 else ''}.")
    st.rerun()


def _render_categorizer(view_rows: list[dict],
                        summary_by_handle: dict[str, str]) -> None:
    """Inside the Categorize popover: fill EMPTY select/multiselect cells for
    the current filtered view with Claude — strictly on-list options only,
    hand-set values never touched, rerun is a no-op."""
    cat_cols = [c for c in db_columns
                if c["type"] in ("select", "multiselect") and c["options"]
                and c.get("ai_fill", True)]
    if not cat_cols:
        st.markdown(
            '<div class="subtle">No AI-fillable select columns to categorize '
            'into — add one in <b>Columns</b> first (judgment columns like '
            'Priority are manual-only by design).</div>',
            unsafe_allow_html=True)
        return
    todo = [r["handle"] for r in view_rows
            if summary_by_handle.get(r["handle"], "").strip()
            and any((attrs_by_handle.get(r["handle"]) or {}).get(c["key"])
                    in (None, "", []) for c in cat_cols)]
    names = " + ".join(c["label"] for c in cat_cols)
    st.markdown(
        f'<div class="subtle">Fills the <b>empty</b> {_e(names)} cells for '
        f'the <b>{len(todo)}</b> startups in the current view (of '
        f'{len(view_rows)} shown), using each startup\'s product summary. '
        'Values come strictly from your option lists; hand-set cells are '
        'never touched. ≈ $0.05–0.15 per 100 startups.</div>',
        unsafe_allow_html=True,
    )
    if not todo:
        st.markdown('<div class="subtle">Nothing to do — every startup in '
                    'view is already categorized.</div>',
                    unsafe_allow_html=True)
        return
    if st.button(f"Categorize {len(todo)} startups", type="primary",
                 key="sdb_cat_go"):
        payload = [{"handle": h, "summary": summary_by_handle[h]} for h in todo]
        progress = st.progress(0.0, text="Categorizing…")
        try:
            result = categorize_startups(
                payload, cat_cols, settings,
                on_progress=lambda done, total: progress.progress(
                    done / total, text=f"Categorizing… {done}/{total}"),
            )
        except Exception as exc:
            progress.empty()
            st.error(f"Auto-categorize failed: {exc}")
            return
        progress.empty()
        wrote = 0
        for handle, values in result.items():
            current = attrs_by_handle.get(handle) or {}
            changes = {k: v for k, v in values.items()
                       if current.get(k) in (None, "", [])}
            if changes:
                store.set_attrs(handle, changes)
                wrote += 1
        st.session_state["toast"] = (
            f"Categorized {wrote} of {len(todo)} startups"
            + ("." if wrote == len(todo)
               else " — the rest were too thin to classify.")
        )
        st.rerun()


def _render_database() -> None:
    """The startup database — a working CRM over every tracked startup:
    Browse (row-select → full dossier) and Edit (inline field editing) modes,
    user-owned columns (curated Vertical/Use case/Priority seeds + custom
    fields), per-field filters, and AI auto-categorization of the filtered
    view. The raw SQLite browser lives behind a toggle at the bottom."""
    st.markdown(
        '<div class="section-title">Startup database</div>'
        '<div class="section-sub">Every startup scout tracks, across all runs — browse with '
        'row-select dossiers, or switch to <b>Edit</b> to fill fields inline. Your own '
        'columns (Vertical, Use case, Priority + any you add) live on every startup; '
        '<b>Categorize</b> below the table fills the empty ones with AI.</div>',
        unsafe_allow_html=True,
    )
    if not ledger:
        _empty_state(
            "Nothing tracked yet",
            "Press <b>Run scout</b> above, or run <code>./scout-cli demo</code> for "
            "an offline sample.",
        )
    else:
        db_rows: list[dict] = []
        summary_by_handle: dict[str, str] = {}
        for e in ledger:
            lead = e.lead
            v = lead.llm
            handle = lead.account.handle.lower()
            comps = score_components(lead, thesis)
            status = pipeline.get(handle, {}).get("status") or "new"
            what = ((v.product_summary if v else "")
                    or (v.one_line_summary if v else "") or lead.account.bio or "")
            summary_by_handle[handle] = " ".join(what.split())
            row = {
                "handle": handle,
                "Startup": display_name(lead),
                "Score": round(lead.score),
                "Q": None if comps["quality"] is None else round(comps["quality"]),
                "F": None if comps["fit"] is None else round(comps["fit"]),
                "S": None if comps["signals"] is None else round(comps["signals"]),
                "Band": (BAND_LABELS[comps["scorecard"][0].band]
                         if comps["scorecard"] else ""),
                "What they do": summary_by_handle[handle],
                "Stage": (STAGE_LABEL.get(v.stage, v.stage) if v and v.stage else ""),
                "Round": _funding_label(v),
                "Sector": (" · ".join(x for x in [v.sector or "", v.subsector or ""] if x)
                           if v else ""),
                "Customers": (CUSTOMER_TYPE_LABEL.get(v.customer_type, "")
                              if v and v.customer_type else ""),
                "Status": (STATUS_LABELS.get(status, status) if status != "new" else ""),
                "Adjusted": "✎" if overrides.get(handle) else "",
                "Memo": "✓" if pipeline.get(handle, {}).get("brief") else "",
                "Followers": lead.account.followers,
                "First seen": (e.first_seen_at.date().isoformat()
                               if e.first_seen_at else ""),
                "Runs": e.times_seen,
                "Profile": lead.account.url,
            }
            for col in db_columns:  # read-only attr rendering for Browse
                row[col["label"]] = _attr_display(
                    (attrs_by_handle.get(handle) or {}).get(col["key"]))
            db_rows.append(row)

        # ---- toolbar: search · filters · mode · column manager
        t1, t2, t3, t4 = st.columns([2.6, 0.95, 1.5, 0.95])
        with t1:
            db_search = st.text_input(
                "Search startups", key="sdb_q", persist_state="session", label_visibility="collapsed",
                placeholder="Search startup, product, sector, status…")
        with t2:
            attr_filters: dict[str, tuple[str, set]] = {}
            n_field_filters = 0
            with st.popover("Filters"):
                stage_pick = st.multiselect(
                    "Stage", [STAGE_LABEL[s] for s in STAGES], key="sdb_stage", persist_state="session",
                    placeholder="All stages")
                status_pick = st.multiselect(
                    "Status", list(STATUS_LABELS.values()), key="sdb_status", persist_state="session",
                    placeholder="All statuses")
                sdb_min = st.slider("Minimum score", 0, 100, 0, key="sdb_min", persist_state="session")
                for col in db_columns:
                    if col["type"] in ("select", "multiselect") and col["options"]:
                        picks = st.multiselect(
                            col["label"], col["options"],
                            key=f"sdbf_{col['key']}", placeholder="Any",
                            persist_state="session")
                        if picks:
                            attr_filters[col["key"]] = (col["type"], set(picks))
                            n_field_filters += 1
        with t3:
            st.session_state.setdefault("sdb_mode", "Browse")
            sdb_mode = st.segmented_control(
                "Mode", ["Browse", "Edit"], key="sdb_mode", persist_state="session",
                label_visibility="collapsed") or "Browse"
        with t4:
            with st.popover("Columns"):
                _render_column_manager()

        def _sdb_keep(r: dict) -> bool:
            if stage_pick and r["Stage"] not in stage_pick:
                return False
            if status_pick and (r["Status"] or "New") not in status_pick:
                return False
            if r["Score"] < sdb_min:
                return False
            for key, (ctype, picks) in attr_filters.items():
                value = (attrs_by_handle.get(r["handle"]) or {}).get(key)
                if ctype == "select":
                    if value not in picks:
                        return False
                elif not (isinstance(value, list) and picks & set(value)):
                    return False
            if db_search.strip():
                hay = " ".join(str(x) for x in r.values()).lower()
                if db_search.strip().lower() not in hay:
                    return False
            return True

        view_rows = [r for r in db_rows if _sdb_keep(r)]
        attr_labels = [c["label"] for c in db_columns]
        filters_note = (f" · {n_field_filters} field filter"
                        f"{'s' if n_field_filters != 1 else ''} on"
                        if n_field_filters else "")
        hint = ("select a row for the full dossier" if sdb_mode == "Browse"
                else "edit Status, Notes, and your columns directly — changes save on the spot")
        st.markdown(
            f'<div class="subtle" style="margin:2px 0 8px">{len(view_rows)} of '
            f'{len(db_rows)} startups{filters_note} · {hint}</div>',
            unsafe_allow_html=True,
        )

        if sdb_mode == "Edit":
            _render_db_editor(view_rows)
        else:
            df = pd.DataFrame(view_rows)
            # Row selections are POSITIONS. Keying the table on its current
            # order means a re-sort, a filter or a pinned score starts a fresh
            # selection, instead of silently pointing the dossier and the bulk
            # buttons at whichever startups now sit in those rows.
            _order_sig = hashlib.sha1(
                "|".join(df["handle"].astype(str)).encode() if not df.empty else b""
            ).hexdigest()[:12]
            event = st.dataframe(
                df, width="stretch", hide_index=True,
                key=f"sdb_table_{_order_sig}",
                on_select="rerun", selection_mode="multi-row",
                height=min(560, 37 * (len(df) + 1) + 5),
                column_order=["Startup", "Score", "Q", "F", "S", "Band",
                              "What they do", "Stage", "Sector", "Customers",
                              "Status", *attr_labels, "Adjusted", "Memo",
                              "Followers", "First seen", "Runs", "Profile"],
                column_config={
                    "handle": None,
                    "Startup": st.column_config.TextColumn("Startup", width="medium",
                                                           pinned=True),
                    "Score": st.column_config.ProgressColumn(
                        "Score", min_value=0, max_value=100, format="%d", width="small",
                        help="Final score — quality/fit/signals blend × trust multipliers"),
                    # Spelled out: a header of "Q" / "F" / "S" is a code
                    # nobody outside this team can read.
                    "Q": st.column_config.NumberColumn(
                        "Quality", width="small",
                        help="Company quality 0–100 — the readiness scorecard "
                             "(B2B: enterprise · B2C: consumer), evidence-backed "
                             "criteria rolled up through weighted sections"),
                    "F": st.column_config.NumberColumn(
                        "Fit", width="small", help="Thesis fit 0–100"),
                    "S": st.column_config.NumberColumn(
                        "Signals", width="small",
                        help="Public momentum 0–100 — investor follows, launches, "
                             "GitHub, Hacker News, filings"),
                    "Band": st.column_config.TextColumn(
                        "Band", width="small", help=rubric_mod.BAND_HELP),
                    "What they do": st.column_config.TextColumn("What they do",
                                                                width="large"),
                    "Adjusted": st.column_config.TextColumn(
                        "✎", width="small", help="Manually adjusted scoring"),
                    "Memo": st.column_config.TextColumn(
                        "Memo", width="small", help="Investment memo on file"),
                    "Followers": st.column_config.NumberColumn("Followers",
                                                               format="localized"),
                    "Profile": st.column_config.LinkColumn(
                        "Profile", display_text=r"x\.com/(.+)", width="small"),
                },
            )
            picked_rows = (event.selection.rows or []) if event is not None else []
            picked_rows = [r for r in picked_rows if r < len(df)] if not df.empty else []

            # Bulk triage. Selecting twenty companies and pressing one button
            # is the difference between triaging a run and abandoning it —
            # one write pass and one rerun, instead of twenty of each.
            if len(picked_rows) > 1:
                picked_handles = [str(df.iloc[r]["handle"]) for r in picked_rows]
                st.markdown(
                    f'<div class="subtle">{len(picked_handles)} selected — '
                    'move them together:</div>', unsafe_allow_html=True)
                b1, b2, b3, _bsp = st.columns([1, 1, 1, 3])
                bulk = [(b1, "Longlist", "longlisted", "primary"),
                        (b2, "Shortlist", "shortlisted", "secondary"),
                        (b3, "Pass", "passed", "secondary")]
                for col, label, new_status, kind in bulk:
                    if col.button(label, key=f"bulk_{new_status}",
                                  type=kind, width="stretch"):
                        for handle in picked_handles:
                            _set_status(handle, status=new_status)
                        st.session_state["toast"] = (
                            f"{STATUS_LABELS[new_status]} {len(picked_handles)} "
                            "startups")
                        st.rerun()

            if picked_rows and not df.empty:
                sel_handle = str(df.iloc[picked_rows[0]]["handle"])
                sel_lead = lead_by_handle.get(sel_handle)
                if sel_lead is not None:
                    st.write("")
                    st.markdown('<div class="section-title" style="font-size:1.15rem">Dossier</div>',
                                unsafe_allow_html=True)
                    _detail_pane(sel_lead, key_ns="dbdet")

        fcsv, fcat, _fsp = st.columns([1.9, 1.05, 3.05])
        view_df = pd.DataFrame(view_rows)
        fcsv.download_button(
            f"Download view as CSV ({len(view_rows)} startups)",
            view_df.drop(columns=["handle"]).to_csv(index=False).encode("utf-8")
            if not view_df.empty else b"",
            file_name="startups_view.csv", key="sdb_csv",
        )
        with fcat.popover("Categorize"):
            _render_categorizer(view_rows, summary_by_handle)

    st.write("")
    # A toggle, not an expander — the raw browser has its own SQL expander
    # inside, and Streamlit forbids nesting expanders. Admin-only: the raw
    # store includes every memo and outreach draft, and the SQL console
    # (read-only as it is) is not something every member needs.
    if IS_ADMIN and st.toggle("Raw tables — the underlying SQLite store", key="sdb_raw"):
        _render_raw_tables()


def _render_raw_tables() -> None:
    """The raw store, browsable: any table, auto-generated filters, full-text
    search, CSV export of the view, and a read-only SQL console."""
    db = store.db
    known_tables = [t for t in DB_TABLE_ORDER if db[t].exists()]
    extra_tables = sorted(
        t for t in db.table_names()
        if t not in known_tables and not t.startswith("sqlite_")
    )
    db_tables = known_tables + extra_tables
    db_file = Path(store.db_path)

    st.markdown(
        f'<div class="subtle">Everything scout knows, raw — <code>{_e(str(db_file))}</code>. '
        'Browse any table, filter, search, export. Read-only.</div>',
        unsafe_allow_html=True,
    )

    if not db_tables:
        st.markdown(
            '<div class="subtle">The database is empty — run <code>./scout-cli demo</code> '
            'or a discovery run first.</div>',
            unsafe_allow_html=True,
        )
    else:
        row_counts = {t: db[t].count for t in db_tables}
        size_mb = db_file.stat().st_size / 1e6 if db_file.exists() else 0.0
        d1, d2, d3 = st.columns(3)
        d1.markdown(_tile("Tables", str(len(db_tables))), unsafe_allow_html=True)
        d2.markdown(_tile("Rows", f"{sum(row_counts.values()):,}", "across all tables"),
                    unsafe_allow_html=True)
        d3.markdown(_tile("On disk", f"{size_mb:.1f} MB", db_file.name), unsafe_allow_html=True)
        st.write("")

        table = st.selectbox(
            "Table", db_tables,
            format_func=lambda t: f"{t}  ·  {row_counts[t]:,} rows",
            key="db_table",
        )
        if DB_TABLE_HELP.get(table):
            st.markdown(f'<div class="subtle" style="margin:-4px 0 10px">{_e(DB_TABLE_HELP[table])}</div>',
                        unsafe_allow_html=True)

        cols_meta = db[table].columns
        col_names = [c.name for c in cols_meta]
        text_cols = [c.name for c in cols_meta
                     if "INT" not in (c.type or "").upper()
                     and "REAL" not in (c.type or "").upper()
                     and "FLOA" not in (c.type or "").upper()]
        num_cols = [c.name for c in cols_meta if c.name not in text_cols]
        value_filters, range_filters = _db_filter_meta(db, table, text_cols, num_cols)

        f1, f2, f3, f4, f5 = st.columns([2.5, 1.35, 0.8, 1.0, 0.95])
        with f1:
            db_query = st.text_input("Search", key=f"db_q_{table}",
                                     placeholder=f"Search {table} — any text column…",
                                     label_visibility="collapsed")
        with f2:
            default_sort = col_names.index("created_at") if "created_at" in col_names else 0
            sort_col = st.selectbox("Sort by", col_names, index=default_sort,
                                    key=f"db_sort_{table}", label_visibility="collapsed")
        with f3:
            sort_desc = (st.segmented_control("Order", ["↓", "↑"], default="↓",
                                              key=f"db_dir_{table}",
                                              label_visibility="collapsed") or "↓") == "↓"
        with f4:
            selected_values: dict[str, list] = {}
            selected_ranges: dict[str, tuple[float, float]] = {}
            n_active_db = 0
            with st.popover("Filters"):
                visible_cols = st.multiselect(
                    "Columns", col_names,
                    default=[c for c in col_names if not c.endswith("_json")],
                    key=f"db_cols_{table}",
                )
                for col, values in value_filters:
                    picked = st.multiselect(col, values, key=f"db_f_{table}_{col}")
                    if picked:
                        selected_values[col] = picked
                        n_active_db += 1
                for col, lo, hi in range_filters:
                    picked_lo, picked_hi = st.slider(col, lo, hi, (lo, hi),
                                                     key=f"db_r_{table}_{col}")
                    if (picked_lo, picked_hi) != (lo, hi):
                        selected_ranges[col] = (picked_lo, picked_hi)
                        n_active_db += 1
        with f5:
            db_limit = st.selectbox("Rows", [100, 500, 1000, 5000], index=1,
                                    key=f"db_limit_{table}", label_visibility="collapsed",
                                    format_func=lambda n: f"{n:,} rows")

        where: list[str] = []
        params: list = []
        if db_query.strip():
            like_cols = text_cols or col_names
            where.append("(" + " OR ".join(f"{_qi(c)} LIKE ?" for c in like_cols) + ")")
            params += [f"%{db_query.strip()}%"] * len(like_cols)
        for col, picked in selected_values.items():
            where.append(f"{_qi(col)} IN ({','.join('?' * len(picked))})")
            params += picked
        for col, (lo, hi) in selected_ranges.items():
            where.append(f"{_qi(col)} BETWEEN ? AND ?")
            params += [lo, hi]
        where_sql = (" WHERE " + " AND ".join(where)) if where else ""

        total = db.execute(f"SELECT COUNT(*) FROM {_qi(table)}{where_sql}", params).fetchone()[0]
        select_cols = ", ".join(_qi(c) for c in (visible_cols or col_names))
        order_sql = f" ORDER BY {_qi(sort_col)} {'DESC' if sort_desc else 'ASC'}"
        df = pd.read_sql_query(
            f"SELECT {select_cols} FROM {_qi(table)}{where_sql}{order_sql} LIMIT ?",
            db.conn, params=params + [int(db_limit)],
        )

        shown_note = f"{len(df):,} of {total:,} matching rows"
        if n_active_db or db_query.strip():
            shown_note += f" · {row_counts[table]:,} in table"
        st.markdown(f'<div class="subtle" style="margin:2px 0 8px">{shown_note}</div>',
                    unsafe_allow_html=True)
        # Height hugs the rows (35px each + header) instead of padding the
        # grid with empty rows; caps at ~12 rows then scrolls.
        st.dataframe(df, width="stretch", hide_index=True,
                     height=min(460, 37 * (len(df) + 1) + 5))

        st.download_button(
            f"Download view as CSV ({len(df):,} row{'s' if len(df) != 1 else ''})",
            df.to_csv(index=False).encode("utf-8"),
            file_name=f"{table}_view.csv",
        )

        with st.expander("SQL — read-only queries against the store"):
            sql_text = st.text_area(
                "Query", value=f"SELECT * FROM {table} LIMIT 50",
                height=90, label_visibility="collapsed", key="db_sql",
            )
            if st.button("Run query"):
                statement = sql_text.strip().rstrip(";")
                if not statement.lower().startswith(("select", "with")):
                    st.error("Read-only: only SELECT / WITH queries run here.")
                else:
                    try:
                        # sqlite3 executes a single statement — a piggybacked
                        # second statement raises rather than running.
                        sql_df = pd.read_sql_query(statement, db.conn)
                        st.dataframe(sql_df, width="stretch", hide_index=True)
                        st.markdown(f'<div class="subtle">{len(sql_df):,} rows</div>',
                                    unsafe_allow_html=True)
                    except Exception as exc:  # surface SQL errors inline
                        st.error(f"{type(exc).__name__}: {exc}")


# The Startups page: the sourcing feed + the startup database. A rail-level
# switch (not st.tabs) renders only ONE body per run — st.tabs renders both
# server-side, which leaked the feed's sidebar controls onto the Database view.
def _page_startups() -> None:
    """Startups: the run bar (every view — a run is how startups arrive),
    then the Feed, the Database or the Graph."""
    view = _rail_view("Startups")
    _render_run_controls()
    if view == "Database":
        _render_database()
    elif view == "Graph":
        _render_graph()
    else:
        _render_startup_feed()


# ============================================================ ACTIVITY


# What each verb reads as in the feed. Kept here (not in the store) because
# it is presentation: the store records what happened, this says it in
# English.
_VERB_TEXT = {
    "crm_pushed": lambda p: (
        f"sent to {'Attio' if p.get('provider') == 'attio' else 'Affinity'}"
        + (" (new record)" if p.get("created") else "")
        + (f" · {', '.join(p['notes'])}" if p.get("notes") else "")
    ),
    "status_changed": lambda p: f"moved to {STATUS_LABELS.get(p.get('new', ''), p.get('new', ''))}",
    "funding_round_detected": lambda p: (
        f"raised {FUNDING_STAGE_LABELS.get(p.get('round', ''), p.get('round', 'a round'))}"
        + (f" · {p['amount']}" if p.get("amount") else "")
        + (f" ({p['evidence']})" if p.get("evidence") else "")
    ),
    "company_status_changed": lambda p: (
        f"is now {COMPANY_STATUS_LABELS.get(p.get('new', ''), p.get('new', ''))}"
        + (f" — {p['note']}" if p.get("note") else "")
    ),
    "vote_cast": lambda p: (
        f"voted {STANCE_LABELS.get(p.get('stance', ''), p.get('stance', '')).lower()}"
        + (f" — “{p['rationale']}”" if p.get("rationale") else "")
    ),
    "vote_cleared": lambda p: "cleared their vote",
    "votes_imported": lambda p: f"imported {p.get('count', 0)} past triage decisions as votes",
    "comment_added": lambda p: f"commented: “{p.get('preview', '')}”",
    "assigned": lambda p: f"assigned this to {p.get('assignee', '')}",
    "unassigned": lambda p: "cleared the owner",
    "memo_generated": lambda p: f"generated memo v{p.get('version_no', '')}",
    "memo_edited": lambda p: (
        f"restored memo v{p['restored_from']}" if p.get("restored_from")
        else f"edited the memo (v{p.get('version_no', '')})"
    ),
    "memo_review_requested": lambda p: "requested a memo review",
    "memo_approved": lambda p: "approved the memo",
    "memo_changes_requested": lambda p: "requested changes to the memo",
    "memo_review_cleared": lambda p: "cleared the memo review",
    "override_set": lambda p: "adjusted the scoring",
    "attrs_changed": lambda p: f"updated {', '.join(p.get('keys', [])) or 'fields'}",
    "notes_edited": lambda p: "edited the notes",
    "role_changed": lambda p: (
        f"made {_who(p.get('member', ''))} "
        + ("an admin" if p.get("role") == "admin" else "a member")
    ),
    "handle_merged": lambda p: (
        f"merged @{p.get('from', '')} into this company"
        + (f" ({p['rows']} rows)" if p.get("rows") else "")
    ),
    "filing_matched": lambda p: (
        "filed an SEC Form D" + (" amendment" if p.get("amendment") else "")
        + (f" — ${p['amount_sold']:,} sold" if p.get("amount_sold") else
           (f" — ${p['amount_offered']:,} offered" if p.get("amount_offered") else ""))
        + (f", first sale {p['first_sale']}" if p.get("first_sale") else "")
    ),
    "lead_resolved": lambda p: (
        f"resolved from {p.get('source', 'a signal')}"
        + (f": “{p['headline']}”" if p.get("headline") else "")
        + (f" → scored {p['score']:.0f}" if isinstance(p.get("score"), (int, float)) else "")
    ),
}


def _event_text(event) -> str:
    fmt = _VERB_TEXT.get(event.verb)
    return fmt(event.payload) if fmt else event.verb.replace("_", " ")


def _render_activity_feed() -> None:
    st.markdown(
        '<div class="section-title">Activity</div>'
        '<div class="section-sub">Everything the firm has done, newest first — '
        'the shared memory that makes an eight-hour time difference workable.</div>',
        unsafe_allow_html=True,
    )
    a1, a2, a3 = st.columns([1.3, 1.3, 2.4])
    who_filter = a1.selectbox(
        "Member", ["Everyone"] + [u["id"] for u in USERS],
        format_func=lambda uid: "Everyone" if uid == "Everyone" else _who(uid),
        key="act_who", persist_state="session",
    )
    # Every verb the store emits belongs to exactly one group (the
    # "Company news" group existed but could never be picked).
    verb_groups = {
        "Votes & comments": ["vote_cast", "vote_cleared", "comment_added",
                             "votes_imported"],
        "Triage": ["status_changed", "assigned", "unassigned", "notes_edited",
                   "override_set", "attrs_changed", "crm_pushed"],
        "Memos": ["memo_generated", "memo_edited", "memo_review_requested",
                  "memo_approved", "memo_changes_requested", "memo_review_cleared"],
        "Company news": ["funding_round_detected", "company_status_changed",
                         "filing_matched", "lead_resolved", "handle_merged"],
        "Workspace": ["role_changed"],
    }
    kind_filter = a2.selectbox(
        "Kind", ["Everything", *verb_groups], key="act_kind", persist_state="session",
    )
    feed = store.events(
        limit=200,
        actor=None if who_filter == "Everyone" else who_filter,
        verbs=verb_groups.get(kind_filter),
    )
    # Everything above this id was new when this visit began (captured in
    # the masthead, before the cursor moved), so the highlight survives.
    seen_to = st.session_state.get("act_seen_to", store.read_cursor(ACTOR))
    new_here = sum(1 for e in feed if (e.id or 0) > seen_to and e.actor != ACTOR)
    if new_here:
        a3.markdown(
            f'<div class="subtle" style="padding-top:26px">'
            f'<b>{new_here}</b> new since you last looked</div>',
            unsafe_allow_html=True,
        )

    if not feed:
        filtered = who_filter != "Everyone" or kind_filter != "Everything"
        _empty_state(
            "Nothing matches these filters" if filtered else "No activity yet",
            "Set Member and Kind back to Everyone / Everything to see the rest."
            if filtered else
            "Votes, comments, triage moves and memo work all land here — open a "
            "startup's dossier and vote to start the record.",
        )
    for event in feed:
        is_new = (event.id or 0) > seen_to and event.actor != ACTOR
        name = _who(event.actor)
        target = ""
        if event.handle:
            lead = lead_by_handle.get(event.handle)
            target = f" · <b>{_e(display_name(lead) if lead else '@' + event.handle)}</b>"
        st.markdown(
            f'<div class="act-row{" act-unread" if is_new else ""}">'
            f'<div class="act-who">{_e(name)}</div>'
            f'<div class="act-what">{_e(_event_text(event))}{target}</div>'
            f'<div class="act-when">{_e(_ago(event.at))}</div></div>',
            unsafe_allow_html=True,
        )
    # Only an unfiltered view marks things read: a filter hides events, and
    # hidden events are not seen.
    if feed and who_filter == "Everyone" and kind_filter == "Everything":
        store.mark_read(ACTOR, up_to=feed[0].id)


def _page_activity() -> None:
    if _rail_view("Activity") == "Your taste":
        _render_taste()
    else:
        _render_activity_feed()


# ============================================================ EVIDENCE


def _evidence_empty_state() -> None:
    """What the page says before any backtest exists.

    This is the first thing a visitor sees, so it teaches rather than
    apologising: what the exercise is, what it needs, and the one command
    that produces it.
    """
    st.markdown(
        '<div class="dpane-readout">'
        '<div class="dpane-meta">No backtest yet</div>'
        '<div class="dpane-summary">A backtest scores companies using only '
        'evidence that was public on a chosen past date, then checks where '
        'the ones that went on to raise actually ranked. Until one has run, '
        'every claim this workspace makes about its own accuracy is an '
        'assertion.</div></div>',
        unsafe_allow_html=True,
    )
    st.write("")
    c1, c2 = st.columns(2)
    c1.markdown(
        '<div class="dpane-meta">1 · Build the outcomes file</div>'
        '<div class="dpane-p">List companies that raised after your cutoff, '
        'plus <b>controls</b> that did not. The controls are not optional: '
        'recall alone proves nothing, because a scorer that rates everyone '
        '90 recalls everything. See <code>outcomes.example.yaml</code>.</div>'
        '<div class="dpane-p">The most persuasive version is your own '
        'history — the ones you passed on, and a few you correctly '
        'skipped.</div>',
        unsafe_allow_html=True,
    )
    c2.markdown(
        '<div class="dpane-meta">2 · Run it</div>'
        '<div class="dpane-p">Minutes of network work against the Hacker '
        'News archive and GitHub starring history, so it runs on the command '
        'line or the worker rather than in a browser tab.</div>',
        unsafe_allow_html=True,
    )
    c2.code(
        "scout hindsight \\\n"
        "  --outcomes outcomes.yaml \\\n"
        "  --cutoff 2025-02-01 \\\n"
        "  --sweep 3 --suggest-weights --blinded",
        language="bash",
    )
    st.markdown(
        '<div class="subtle">A GitHub token raises the rate limit from 60 to '
        '5,000 requests an hour, which matters at roughly ten repository '
        'lookups per company.</div>',
        unsafe_allow_html=True,
    )


def _evidence_pick_run(runs: list[dict]):
    """(row, report) for the selected backtest — (None, None) if unreadable.

    The picker only appears once there is something to choose between; a
    single-run dropdown is furniture.
    """
    from scout.hindsight import BacktestReport

    if len(runs) == 1:
        row = runs[0]
    else:
        labels = {
            f"{r['cutoff'][:10]} · {r.get('n_outcomes', 0)} outcomes "
            f"· AUC {r.get('auc') if r.get('auc') is not None else '—'} "
            f"(run {r['id']})": r
            for r in runs
        }
        row = labels[st.selectbox("Backtest run", list(labels), key="ev_pick", persist_state="session",
                                  label_visibility="collapsed")]
    try:
        return row, BacktestReport.model_validate(row["report"])
    except Exception:  # noqa: BLE001 — a bad row must not take the page down
        st.warning("This backtest could not be read back.")
        return None, None


@st.cache_data(show_spinner=False, max_entries=8)
def _signal_evaluation(report_json: str, weights_key: tuple):
    """Per-signal statistics, cached against the stored report.

    Bootstrap and permutation testing cost roughly half a second per
    evaluation, and Streamlit re-executes this script on EVERY interaction
    — so without a cache, changing a rail switch would spend a second
    recomputing numbers that cannot have changed. A stored backtest is
    immutable, which makes its JSON a perfect cache key.
    """
    from scout.hindsight import BacktestReport

    report = BacktestReport.model_validate_json(report_json)
    return report.evaluate_signals(dict(weights_key))


def _weights_key() -> tuple:
    """Hashable form of the thesis weights, for the cache key."""
    return tuple(sorted(thesis.weights.items()))


def _separation_strip(report) -> str:
    """Every scored company as a dot on the 0–100 axis, in two rows.

    This is the picture AUC is a number for. A reader sees in one glance
    what a metric asks them to take on trust: whether the companies that
    raised actually sit to the right of the ones that did not, and how much
    the two groups overlap. The overlap is the honest part — a clean
    separation and a messy one can share a headline figure.
    """
    outcomes = report.outcomes
    controls = report.controls
    if not outcomes and not controls:
        return ""
    width, row_h, pad = 100.0, 26.0, 14.0
    height = pad * 2 + row_h * 2

    def dots(verdicts, y: float, css: str) -> str:
        return "".join(
            f'<circle cx="{max(0.6, min(99.4, v.score))}" cy="{y}" r="1.5" '
            f'class="{css}"><title>{_e(v.company)} — {v.score:.0f}</title>'
            "</circle>"
            for v in verdicts
        )

    threshold_x = max(0.0, min(100.0, report.threshold))
    return (
        f'<svg class="sep" viewBox="0 0 {width} {height}" '
        f'preserveAspectRatio="none" role="img" '
        f'aria-label="Score distribution: companies that raised versus '
        f'controls">'
        f'<line x1="{threshold_x}" y1="4" x2="{threshold_x}" y2="{height - 4}" '
        f'class="sep-th"/>'
        f'{dots(outcomes, pad, "sep-win")}'
        f'{dots(controls, pad + row_h, "sep-lose")}'
        "</svg>"
    )


def _evidence_trust_banner(report) -> None:
    if report.trustworthy:
        return
    st.markdown(
        f'<div class="notice bad"><b>These numbers are not usable.</b> '
        f'{len(report.unreachable)} company/companies could not be checked '
        '— the sources were unreachable, and an unchecked company scores '
        'zero, so this run understates the scorer. Re-run with working '
        'network access before showing it to anyone.</div>',
        unsafe_allow_html=True,
    )


def _render_evidence_results(report) -> None:
    """Did the composite score work? Headline metrics, then every company."""
    metrics = report.metrics()
    # The explanation under each number, not in a tooltip: these four are
    # read by people deciding whether to trust the tool.
    m1, m2, m3, m4 = st.columns(4)
    m1.markdown(_tile("Recall", f"{metrics.recall:.0%}",
                      f"of those that raised scored ≥ {report.threshold:.0f}"),
                unsafe_allow_html=True)
    m2.markdown(_tile("AUC", f"{metrics.auc:.2f}",
                      "0.5 is a coin flip · 1.0 is perfect"), unsafe_allow_html=True)
    m3.markdown(_tile("Median lead",
                      f"{metrics.median_lead_days / 30.44:.1f} mo"
                      if metrics.median_lead_days else "—",
                      "ahead of the announced round"), unsafe_allow_html=True)
    m4.markdown(_tile("Controls", str(metrics.n_controls),
                      "same window, did not raise"), unsafe_allow_html=True)
    st.markdown(
        f'<div class="subtle">Cutoff <b>{report.cutoff:%d %B %Y}</b> · '
        f'mean score <b>{metrics.mean_outcome_score}</b> for companies that '
        f'raised vs <b>{metrics.mean_control_score}</b> for those that did '
        f'not'
        + (f' · reviewing the top {metrics.n_outcomes} of all '
           f'{metrics.n_outcomes + metrics.n_controls} would have surfaced '
           f'{metrics.precision_at_n:.0%} real outcomes'
           if metrics.precision_at_n is not None else "")
        + '.</div>',
        unsafe_allow_html=True,
    )

    strip = _separation_strip(report)
    if strip:
        st.markdown(
            '<div class="sep-wrap">'
            '<div class="sep-lab"><span>score 0</span>'
            f'<span>threshold {report.threshold:.0f}</span><span>100</span></div>'
            f"{strip}"
            f'<div class="sep-key"><b class="win">■</b> '
            f'{len(report.outcomes)} raised afterwards &nbsp; '
            f'<b class="lose">■</b> {len(report.controls)} did not — '
            'the overlap between the two rows is what the AUC above '
            'measures.</div></div>',
            unsafe_allow_html=True,
        )

    # ---- What the measured rates mean at a realistic prevalence. The
    # single most dangerous misreading on this page is the precision figure
    # above: this sample is ~40% companies that raised, the real funnel is
    # one or two percent.
    from scout.hindsight import evidence_symmetry, realistic_performance

    if metrics.n_controls:
        with st.expander("What this means in production", expanded=True):
            st.markdown(
                f'<div class="subtle">At the {report.threshold:.0f}-point '
                f'threshold this run caught <b>{metrics.true_positive_rate:.0%}</b> '
                f'of the companies that raised and flagged '
                f'<b>{metrics.false_positive_rate:.0%}</b> of those that did '
                'not. Those two rates are what transfer to production — '
                'precision does not, because it depends on how many controls '
                'happened to be chosen.</div>',
                unsafe_allow_html=True,
            )
            st.dataframe(
                [{"if this share raise": f"{row.base_rate:.0%}",
                  "precision": f"{row.precision:.1%}",
                  "lift vs random": f"{row.lift:.1f}×",
                  "companies read per find": row.reviewed_per_find}
                 for row in realistic_performance(metrics)],
                hide_index=True, width="stretch",
            )
            st.markdown(
                '<div class="subtle">Lift is the honest headline. Precision '
                'of 14% sounds poor until you notice the base rate is 2%, '
                'making it a 7× improvement — which is what a sourcing tool '
                'is for.</div>',
                unsafe_allow_html=True,
            )

    fairness = evidence_symmetry(report)
    if fairness.unfair:
        st.markdown(f'<div class="notice bad"><b>The two groups are not '
                    f'comparable.</b> {_e(fairness.message)}</div>',
                    unsafe_allow_html=True)
    elif report.controls:
        st.markdown(f'<div class="subtle">{_e(fairness.message)}</div>',
                    unsafe_allow_html=True)

    if report.circular:
        from scout.hindsight import CIRCULARITY_WARNING

        st.markdown(f'<div class="notice">{_e(CIRCULARITY_WARNING)}</div>',
                    unsafe_allow_html=True)

    st.write("")
    for verdict in sorted(report.outcomes, key=lambda v: -v.score):
        tone = "good" if verdict.surfaced else "bad"
        lead = (f"{verdict.lead_time_months} months before the round"
                if verdict.lead_time_months is not None else "")
        blinded = (f" · blinded {verdict.blinded_score:.0f}"
                   if verdict.blinded_score is not None else "")
        st.markdown(
            f'<div class="act-row"><div class="act-what">'
            f'<b>{_e(verdict.company)}</b> '
            f'<span class="tone tone-{tone}">'
            f'{verdict.score:.0f}{_e(blinded)}</span>'
            f'<span class="subtle"> · rank {verdict.rank or "—"} of '
            f'{metrics.n_outcomes + metrics.n_controls}</span>'
            f'<br><span class="subtle">{_e(verdict.evidence)}</span></div>'
            f'<div class="act-when">{_e(lead)}</div></div>',
            unsafe_allow_html=True,
        )


def _render_evidence_signals(report, evaluation, row: dict) -> None:
    """Which individual signals carried the information — and what the
    evidence says the weights should be."""
    from scout.signal_eval import suggest_weights as suggest_signal_weights

    st.markdown(
        '<div class="section-sub">Each signal measured on its raw value, '
        "independent of the weight it currently carries — otherwise this "
        "would reflect our own assumptions back at us. AUC is the chance a "
        "company that raised scored higher on this signal than one that did "
        "not.</div>",
        unsafe_allow_html=True,
    )
    if evaluation.underpowered:
        st.markdown(f'<div class="notice">{_e(evaluation.notes[0])}</div>',
                    unsafe_allow_html=True)
        return
    st.dataframe(
        [
            {
                "signal": f.name,
                "AUC": f.auc,
                "95% CI": f"{f.ci_low:.2f}–{f.ci_high:.2f}",
                "coverage": f.coverage * 100,  # the column formats as a %
                "adds beyond rest": f.marginal_auc,
                "verdict": f.verdict,
            }
            for f in evaluation.ranked
        ],
        hide_index=True, width="stretch",
        column_config={
            # A bar makes the distance from 0.5 legible at a glance, which
            # a bare float does not.
            "AUC": st.column_config.ProgressColumn(
                "AUC", min_value=0.0, max_value=1.0, format="%.2f",
                help="Chance a company that raised scored higher on this "
                     "signal than one that did not. 0.5 is a coin flip.",
            ),
            "95% CI": st.column_config.TextColumn(
                "95% CI",
                help="An interval spanning 0.5 means the effect is not "
                     "distinguishable from chance at this sample size.",
            ),
            "coverage": st.column_config.NumberColumn(
                "coverage", format="%.0f%%",
                help="Share of companies where this signal fired at all. A "
                     "strong signal that rarely fires moves few decisions.",
            ),
            "adds beyond rest": st.column_config.NumberColumn(
                "adds beyond rest", format="%+.3f",
                help="Composite AUC lost by dropping this signal. Near zero "
                     "means it is redundant with the others.",
            ),
        },
    )
    for note in evaluation.notes:
        st.markdown(f'<div class="subtle">• {_e(note)}</div>',
                    unsafe_allow_html=True)

    if evaluation.redundant:
        st.write("")
        st.markdown('<div class="dpane-meta">Measuring the same thing</div>',
                    unsafe_allow_html=True)
        for first, second, correlation in evaluation.redundant:
            st.markdown(
                f'<div class="subtle">{_e(first)} and {_e(second)} correlate '
                f'at {correlation:.2f} — each carrying its own weight makes '
                'one signal count twice.</div>',
                unsafe_allow_html=True,
            )

    proposals = suggest_signal_weights(evaluation, thesis.weights)
    movers = [p for p in proposals if p.delta]
    if proposals:
        st.write("")
        with st.expander(
            f"Weights the evidence suggests ({len(movers)} would move)",
            expanded=bool(movers),
        ):
            st.markdown(
                '<div class="subtle">Shrunk halfway toward the evidence on '
                'purpose — one backtest on one window is evidence, not proof. '
                'Signals that duplicate another, or point the wrong way, are '
                'held back for a human rather than moved automatically.</div>',
                unsafe_allow_html=True,
            )
            st.dataframe(
                [{"signal": p.name, "current": p.current,
                  "suggested": p.suggested, "change": p.delta,
                  "why": p.reason} for p in proposals],
                hide_index=True, width="stretch",
            )
            # A backtest measures ONE thesis's weights; applying its
            # suggestions to a different thesis would tune the wrong one.
            measured = (getattr(report, "thesis_id", "") or "").strip()
            other_thesis = bool(measured) and measured != ACTIVE_THESIS_ID
            if movers and IS_ADMIN and other_thesis:
                st.markdown(
                    f'<div class="subtle">This backtest measured the '
                    f'<b>{_e(measured)}</b> thesis — switch to it to apply these '
                    'weights.</div>', unsafe_allow_html=True)
            elif movers and IS_ADMIN:
                if st.button("Apply these weights", key="ev_apply_w",
                             type="primary"):
                    updated = dict(thesis.weights)
                    for proposal in proposals:
                        updated[proposal.name] = proposal.suggested
                    _save_thesis(thesis.model_copy(update={"weights": updated}))
                    # Remember that these weights came from a backtest, so
                    # the NEXT backtest can say it is scoring an exam with
                    # its own answer key. Without this the circularity is
                    # invisible and the numbers quietly improve.
                    store.set_setting("weights_from_backtest", str(row["id"]))
                    st.session_state["toast"] = (
                        "Weights updated — the next backtest will flag that "
                        "they came from this one")
                    st.rerun()
            elif movers:
                st.markdown('<div class="subtle">An admin can apply these.</div>',
                            unsafe_allow_html=True)


def _render_evidence_trends(runs: list[dict], report) -> None:
    """The same signals measured at successive cutoffs — what is wearing out."""
    from scout.hindsight import BacktestReport, build_signal_trends

    st.markdown(
        '<div class="section-sub">The same signals measured at successive '
        'cutoffs. A falling number is only called a decay when the '
        'confidence intervals separate — at these sample sizes two results '
        'can look far apart and be entirely consistent with no change.</div>',
        unsafe_allow_html=True,
    )
    sweep = []
    for row in runs:
        if row.get("thesis_id") != report.thesis_id:
            continue
        try:
            sweep.append((datetime.fromisoformat(row["cutoff"]),
                          BacktestReport.model_validate(row["report"])))
        except Exception:  # noqa: BLE001
            continue
    trends = [t for t in build_signal_trends(sweep, thesis.weights)
              if len(t.points) > 1]
    if not trends:
        st.markdown(
            '<div class="subtle">A trend needs at least two backtests at '
            'different cutoffs against the same thesis. Produce them in one '
            'pass with <code>--sweep 3</code>, which runs three windows six '
            'months apart — closer windows share almost all their evidence, '
            'so their results are not independent observations.</div>',
            unsafe_allow_html=True,
        )
        return
    decayed = [t for t in trends if t.decayed]
    if decayed:
        st.markdown(
            '<div class="notice"><b>Losing power:</b> '
            + ", ".join(_e(t.name) for t in decayed)
            + ". A signal stops working once enough people use it — these "
              "are the ones the evidence says have crossed over.</div>",
            unsafe_allow_html=True,
        )
    st.dataframe(
        [{"signal": t.name,
          **{point[0]: point[1] for point in t.points},
          "reading": t.summary} for t in trends],
        hide_index=True, width="stretch",
    )



def _render_graph() -> None:
    from scout import graph_view
    from scout.graph import REL_LABELS, hubs, node_key

    st.markdown(
        '<div class="section-title">Graph</div>'
        '<div class="section-sub">The database sideways: who connects to whom. '
        'Every edge is derived from evidence the pipeline collected — cited '
        'rounds, researched founders and their labs, sourced acquisitions, '
        'watchlist follows. Click a node to trace its connections with their '
        'evidence.</div>',
        unsafe_allow_html=True,
    )
    if not GRAPH_EDGES:
        _empty_state(
            "No connections yet",
            "The graph is derived from evidence sourcing collects. Run a "
            "scan, add a company by domain (<code>scout add &lt;domain&gt;</code>), "
            "or rebuild from what is already stored with "
            "<code>scout graph --rebuild</code>.",
        )
    else:
        g1, g2, g3 = st.columns([2.2, 1.8, 1.4])
        # Focus options: every company node in the graph, best-known first.
        company_labels: dict[str, str] = {}
        for _gedge in GRAPH_EDGES:
            for end in ("src", "dst"):
                if _gedge[f"{end}_type"] == "company":
                    company_labels.setdefault(_gedge[f"{end}_key"],
                                              _gedge[f"{end}_label"])
        focus = g1.selectbox(
            "Focus", ["Whole database"] + sorted(company_labels,
                                                 key=lambda k: company_labels[k].lower()),
            format_func=lambda k: ("Whole database" if k == "Whole database"
                                   else company_labels[k]),
            key="graph_focus", persist_state="session",
            help="One company and everything within two hops of it.",
        )
        rels = g2.multiselect(
            "Relationships", list(REL_LABELS),
            default=[r for r in REL_LABELS if r != "follows"],
            format_func=lambda r: REL_LABELS.get(r, r), key="graph_rels", persist_state="session",
            help="Watchlist follows are the commonest edge — add them back "
                 "when you want the smart-money layer.",
        )
        cross_only = g3.toggle(
            "Cross-links only", value=True, key="graph_cross", persist_state="session",
            help="Hide investors/people/labs that touch a single company — "
                 "they restate that card's own chips.",
        )
        focus_key = None if focus == "Whole database" else focus
        nodes, links = graph_view.graph_data(
            GRAPH_EDGES, rels=set(rels) or None,
            cross_links_only=cross_only, focus_key=focus_key,
        )
        if not nodes:
            _empty_state(
                "Nothing matches these filters",
                "Turn <b>Cross-links only</b> off to include connectors that "
                "touch a single company, or add relationship types above.",
            )
        else:
            st.iframe(
                graph_view.graph_page_html(nodes, links, height=620,
                                           focus_key=focus_key),
                height=632,
            )
            st.markdown(
                f'<div class="subtle">{len(nodes)} nodes · {len(links)} edges '
                "shown. The same graph answers from the terminal: "
                "<code>scout graph &lt;name&gt;</code>.</div>",
                unsafe_allow_html=True,
            )

        # The sideways questions, answered as tables under the map.
        sections = [
            ("Top backers", "invested_in", "src",
             "portfolio companies in this database"),
            ("Founder alumni of", "alum_of", "dst", "founders here"),
            ("Acquirers", "acquired_by", "dst", "companies bought"),
            ("Most active watchers", "follows", "src", "companies followed"),
        ]
        cols = st.columns(len(sections))
        for col, (title, rel, end, unit) in zip(cols, sections):
            ranked = [x for x in hubs(GRAPH_EDGES, rel, end=end, limit=6)
                      if x[1] > 0]
            with col:
                st.markdown(f"**{title}**", help=f"count = {unit}")
                if not ranked:
                    st.markdown('<div class="subtle">none yet</div>',
                                unsafe_allow_html=True)
                for label, n in ranked:
                    st.markdown(
                        f'<div class="subtle">{_e(label)} — <b>{n}</b></div>',
                        unsafe_allow_html=True,
                    )


# Forward first: it is the one measurement made with the thesis as it
# actually was. The backtest's three views follow.
EVIDENCE_VIEWS = ["Forward", "Backtest", "Signals", "Over time"]
_FORWARD_HORIZONS = {"90 days": 90, "180 days": 180, "1 year": 365}


@st.cache_data(show_spinner=False, max_entries=16)
def _forward_report(db_path: str, stamp: tuple, raises: tuple, day: str,
                    horizon: int, threshold: float, all_sources: bool):
    """The forward scorecard, built once per (database, ledger content,
    recorded raises, day, settings). Parsing every first sighting's lead is
    the cost; the day is in the key because maturity moves with the clock."""
    sightings, events = forward_mod.inputs_from_store(store)
    return forward_mod.build_forward(
        sightings, events, horizon_days=horizon, threshold=threshold,
        sources=("form_d", "detected") if all_sources else ("form_d",),
    )


def _version_label(thesis_id: str, version: str) -> str:
    if not version:
        return "—"
    if thesis_id:
        return f"v{_version_number(thesis_id, version)}"
    return version[:8]


def _render_evidence_forward() -> None:
    """Thesis → Evidence → Forward: each startup frozen at the first score
    Scout gave it, against the raises recorded since (scout/forward.py)."""
    st.session_state.setdefault("fwd_horizon", "180 days")
    st.session_state.setdefault("fwd_sources", "Form D")
    c1, c2, _c3 = st.columns([1.5, 1.7, 1.3])
    horizon_label = c1.segmented_control(
        "Horizon", list(_FORWARD_HORIZONS), key="fwd_horizon", persist_state="session",
        required=True,
        help="How soon after Scout first saw a startup a raise must land to "
             "count as a catch.") or "180 days"
    sources_label = c2.segmented_control(
        "Raises", ["Form D", "Form D + detected"], key="fwd_sources",
        persist_state="session", required=True,
        help="Form D first-sale dates cover every company Scout knows. Rounds the "
             "refresh detects come only from startups you already triaged, so "
             "adding them inflates the hit rate of high scorers.") or "Form D"
    horizon = _FORWARD_HORIZONS.get(horizon_label, forward_mod.DEFAULT_HORIZON)
    threshold = forward_mod.DEFAULT_THRESHOLD
    report = _forward_report(
        str(store.db_path), store.ledger_stamp(), store.raises_stamp(),
        datetime.now(timezone.utc).date().isoformat(), horizon, threshold,
        sources_label != "Form D")
    if not report.n_sighted:
        _empty_state(
            "Nothing to measure yet",
            "The forward scorecard freezes each startup at the first score Scout "
            "gave it, then checks it against the raises that follow. Press "
            "<b>Run scout</b> on the Startups page to start the record.")
        return

    n_neg = report.n_evaluable - report.n_raised
    t1, t2, t3, t4 = st.columns(4)
    t1.markdown(_tile("Evaluable", str(report.n_evaluable),
                      f"first seen ≥ {horizon} days ago · {report.n_watching} too soon"),
                unsafe_allow_html=True)
    t2.markdown(_tile("Raised", str(report.n_raised),
                      f"{report.base_rate:.0%} of evaluable" if report.base_rate is not None
                      else "nothing evaluable yet"), unsafe_allow_html=True)
    t3.markdown(_tile("AUC", "withheld" if report.auc is None else f"{report.auc:.2f}",
                      "too few outcomes" if report.auc is None else
                      "interval clears a coin flip" if report.beats_chance else
                      "interval still includes a coin flip"), unsafe_allow_html=True)
    t4.markdown(_tile("Days ahead", "—" if report.median_days_ahead is None
                      else f"{report.median_days_ahead:.0f}",
                      "median, first sight → raise"), unsafe_allow_html=True)
    st.write("")
    if report.underpowered:
        st.markdown(
            f'<div class="notice"><b>Rates withheld — too few outcomes.</b> '
            f'{_e(report.needs)} With {report.n_raised} raise'
            f'{"s" if report.n_raised != 1 else ""} and {n_neg} startup'
            f'{"s" if n_neg != 1 else ""} that didn\'t, no AUC below '
            f'{report.min_detectable_auc:.2f} could be told apart from chance — '
            'the answer is more time, not a different thesis.</div>',
            unsafe_allow_html=True)
    else:
        top = (f"{report.top_hits} of {report.top_n} raised — "
               f"{report.top_hit_rate:.0%} against {report.base_rate:.0%} overall"
               + (f", {report.lift:.1f}× the base rate" if report.lift is not None else ""))
        if report.top_hit_rate_bound is not None:
            top += (f" (none raised; with {report.top_n} startups the true rate could "
                    f"still be up to {report.top_hit_rate_bound:.0%})")
        st.markdown(
            f'<div class="subtle">• <b>Top fifth by first score:</b> {_e(top)}.</div>'
            f'<div class="subtle">• <b>At score ≥ {threshold:.0f}:</b> '
            f'{report.at_threshold_hits} of {report.at_threshold} raised'
            + (f" ({report.precision_at_threshold:.0%})"
               if report.precision_at_threshold is not None else "")
            + f', catching {report.recall_at_threshold:.0%} of the raises.</div>'
            f'<div class="subtle">• <b>AUC {report.auc:.2f}</b> (95% CI '
            f'{report.auc_low:.2f}–{report.auc_high:.2f})'
            + ("" if report.beats_chance else
               " — the interval includes 0.5, so this is not yet distinguishable "
               "from a coin flip. More matured startups narrow it.")
            + "</div>",
            unsafe_allow_html=True)

    def _table(rows: list) -> None:
        st.dataframe(
            [{"Startup": r.name, "First seen": r.first_seen.date(),
              "Score then": round(r.score), "Raise": r.raise_detail or r.raise_source,
              "Raise date": r.raise_date.date() if r.raise_date else None,
              "Days ahead": r.days_ahead,
              "Status": forward_mod.STATUS_LABELS.get(r.status, r.status)}
             for r in rows],
            hide_index=True, width="stretch")

    hits = report.hits()
    st.write("")
    st.markdown('<div class="section-title" style="font-size:1.15rem">Caught before '
                'the raise</div>', unsafe_allow_html=True)
    if hits:
        _table(hits)
    else:
        st.markdown('<div class="subtle">No raise recorded after a first sighting yet. '
                    'Form Ds are matched daily by the SEC source; detected rounds come '
                    'from the tracked refresh.</div>', unsafe_allow_html=True)
    misses = report.underrated()
    if misses:
        st.markdown(f'<div class="section-title" style="font-size:1.15rem">Raised, but '
                    f'scored below {threshold:.0f}</div><div class="subtle">The misses '
                    'worth reading when you tune the thesis.</div>', unsafe_allow_html=True)
        _table(misses)
    if len(report.by_version) > 1:
        st.markdown('<div class="section-title" style="font-size:1.15rem">By thesis '
                    'version</div>', unsafe_allow_html=True)
        st.dataframe(
            [{"Version": _version_label(v.thesis_id, v.thesis_version),
              "Since": v.first_seen.date(), "Sighted": v.sighted,
              "Evaluable": v.evaluable, "Raised": v.raised} for v in report.by_version],
            hide_index=True, width="stretch")
    if report.n_already:
        st.markdown(f'<div class="subtle">{report.n_already} startup'
                    f'{"s" if report.n_already != 1 else ""} had already raised when '
                    'Scout first saw them — left out rather than counted as catches.</div>',
                    unsafe_allow_html=True)
    with st.expander("What this does and does not show"):
        for line in report.limitations:
            st.markdown(f'<div class="subtle">• {_e(line)}</div>', unsafe_allow_html=True)
    st.download_button(
        "Download the scorecard (Markdown)",
        data=lambda: forward_mod.render_markdown(report).encode("utf-8"),
        file_name=f"forward_{report.generated_at:%Y%m%d}.md", mime="text/markdown",
        on_click="ignore", key="fwd_download")


def _render_evidence() -> None:
    st.markdown(
        '<div class="section-title">Evidence</div>'
        '<div class="section-sub">Whether the scoring actually works. <b>Forward</b> '
        'checks the score Scout gave each startup the first time it saw it against '
        'the raises that followed; the <b>backtest</b> replays today\'s thesis on '
        'evidence as it stood on a past date. Measured against companies that went '
        'on to raise — the only claim this workspace makes that is not an '
        'assertion.</div>',
        unsafe_allow_html=True,
    )
    # Seeded rather than defaulted (persist_state), and reset when a stored
    # view no longer exists ("Results" became "Backtest").
    if st.session_state.get("evidence_view") not in EVIDENCE_VIEWS:
        st.session_state["evidence_view"] = EVIDENCE_VIEWS[0]
    # Under the Thesis page's own view switch in the rail. The backtest's
    # three questions follow Forward, in the order they should be asked: did
    # it work, what made it work, and is that still true.
    _evidence_view = st.sidebar.segmented_control(
        "Evidence", EVIDENCE_VIEWS, key="evidence_view", persist_state="session",
        required=True,
    ) or EVIDENCE_VIEWS[0]
    if _evidence_view == "Forward":
        _render_evidence_forward()
        return
    _evidence_runs = store.backtests(limit=20)
    if not _evidence_runs:
        _evidence_empty_state()
        return
    _evidence_row, _evidence_report = _evidence_pick_run(_evidence_runs)
    if _evidence_report is None:
        return
    _evidence_trust_banner(_evidence_report)
    # Computed once per (run, weights) and cached: the bootstrap and
    # permutation passes cost half a second, and Streamlit re-runs this
    # script on every interaction.
    _evaluation = _signal_evaluation(_evidence_row["report_json"], _weights_key())
    if _evidence_view == "Backtest":
        _render_evidence_results(_evidence_report)
    elif _evidence_view == "Signals":
        _render_evidence_signals(_evidence_report, _evaluation, _evidence_row)
    else:
        _render_evidence_trends(_evidence_runs, _evidence_report)

    with st.expander("What this does and does not show"):
        for _limitation in (_evidence_report.limitations or hindsight_limitations()):
            st.markdown(f'<div class="subtle">• {_e(_limitation)}</div>',
                        unsafe_allow_html=True)
    st.write("")
    st.download_button(
        "Download the report (Markdown)",
        hindsight_report_markdown(
            _evidence_report, signal_evaluation=_evaluation,
        ).encode("utf-8"),
        file_name=f"hindsight_{_evidence_report.cutoff:%Y%m%d}.md",
        help="The shareable version, limitations included.",
    )


# ============================================================ AUTOMATION


# Job status → SEMANTIC tone, not a colour. The palette lives in CSS; this
# only decides what each state means.
_JOB_STATUS_TONE = {
    "done": "good", "failed": "bad", "running": "good",
    "queued": "warn", "cancelled": "muted",
}

_TIMEZONES = [
    "UTC", "Europe/London", "America/New_York", "America/Los_Angeles",
    "Europe/Berlin", "Asia/Singapore",
]


def _render_schedule_editor(row: dict | None, key: str) -> None:
    """Add or edit one schedule. Deliberately two shapes (interval or a
    daily wall-clock time) rather than a cron box — cron is a foot-gun for
    the one thing anyone wants here."""
    spec = row["spec"] if row and row["spec"] else jobs_mod.ScheduleSpec(
        daily_at="06:00", weekdays=[0, 1, 2, 3, 4], tz="UTC")
    # Every kind a schedule can fire — the editor used to offer three, so
    # editing a Resolve/Refresh/Publish schedule silently turned it into a
    # sourcing run.
    kinds = list(jobs_mod.SCHEDULABLE_KINDS)
    if row and row["kind"] not in kinds:
        kinds.append(row["kind"])
    c1, c2 = st.columns(2)
    kind = c1.selectbox(
        "What runs", kinds,
        index=kinds.index(row["kind"]) if row and row["kind"] in kinds else 0,
        format_func=lambda k: jobs_mod.JOB_LABELS.get(k, k), key=f"{key}_kind",
    )
    name = c2.text_input("Name", value=(row["name"] if row else ""),
                         placeholder=jobs_mod.JOB_LABELS.get(kind, kind),
                         key=f"{key}_name")
    mode = st.radio(
        "When", ["Daily at a time", "Every N minutes"],
        index=1 if spec.every_minutes else 0,
        horizontal=True, key=f"{key}_mode", label_visibility="collapsed",
    )
    if mode == "Every N minutes":
        minutes = st.number_input("Every (minutes)", min_value=5, max_value=1440,
                                  value=spec.every_minutes or 60, step=5,
                                  key=f"{key}_mins")
        new_spec = jobs_mod.ScheduleSpec(every_minutes=int(minutes))
    else:
        t1, t2, t3 = st.columns([1, 1.4, 1.2])
        at = t1.text_input("Time (HH:MM)", value=spec.daily_at or "06:00",
                           key=f"{key}_at")
        tz = t2.selectbox(
            "Timezone", _TIMEZONES,
            index=_TIMEZONES.index(spec.tz) if spec.tz in _TIMEZONES else 0,
            key=f"{key}_tz",
            help="The time is a wall-clock time in this zone, so it stays put "
                 "across daylight saving changes.",
        )
        weekdays_only = t3.checkbox("Weekdays only",
                                    value=bool(spec.weekdays), key=f"{key}_wd")
        new_spec = jobs_mod.ScheduleSpec(
            daily_at=at, tz=tz,
            weekdays=[0, 1, 2, 3, 4] if weekdays_only else [],
        )
    try:
        new_spec.validate_spec()
        st.markdown(f'<div class="subtle">Runs {_e(new_spec.describe())}.</div>',
                    unsafe_allow_html=True)
        valid = True
    except ValueError as exc:
        st.markdown(f'<div class="stale-flag">{_e(str(exc))}</div>',
                    unsafe_allow_html=True)
        valid = False

    b1, b2, b3, _sp = st.columns([1, 0.8, 0.8, 2.4])
    if b1.button("Save schedule", key=f"{key}_save", type="primary",
                 disabled=not valid):
        # Same kind keeps its payload (a digest's window, a run's source);
        # a changed kind starts from that kind's defaults.
        payload = (row["payload"] if row and row["kind"] == kind
                   else jobs_mod.default_payload(kind))
        store.upsert_schedule(
            name or jobs_mod.JOB_LABELS.get(kind, kind), kind, new_spec, payload,
            schedule_id=row["id"] if row else None,
            enabled=row["enabled"] if row else True,
            actor=ACTOR,
        )
        st.session_state["toast"] = "Schedule saved"
        st.session_state.pop(f"{key}_open", None)
        st.rerun()
    if row and b2.button("Cancel", key=f"{key}_cancel"):
        st.session_state.pop(f"{key}_open", None)
        st.rerun()
    if row and b3.button("Delete", key=f"{key}_del"):
        store.delete_schedule(row["id"])
        st.session_state["toast"] = "Schedule deleted"
        st.rerun()


def _render_automation() -> None:
    st.markdown(
        '<div class="section-title">Automation</div>'
        '<div class="section-sub">Scout sourcing on its own schedule. '
        'Momentum signals — hiring, launches, departures — are only worth '
        'anything while they are fresh, so the run that matters is the one '
        'nobody had to remember.</div>',
        unsafe_allow_html=True,
    )

    worker_state = store.worker_status()
    depth = store.job_queue_depth()
    w1, w2, w3 = st.columns(3)
    if worker_state is None:
        w1.markdown(_tile("Worker", "never run", "schedules don't fire without it"),
                    unsafe_allow_html=True)
    else:
        w1.markdown(_tile("Worker", "running" if worker_state["alive"] else "offline",
                          f"last seen {_ago(worker_state['last_seen'])}"),
                    unsafe_allow_html=True)
    w2.markdown(_tile("Queued or running", str(depth)), unsafe_allow_html=True)
    next_up = [s for s in store.schedules() if s["enabled"] and s.get("next_run_at")]
    w3.markdown(_tile("Next scheduled",
                      _ago(min(s["next_run_at"] for s in next_up)) if next_up else "—"),
                unsafe_allow_html=True)

    if worker_state is None or not worker_state["alive"]:
        st.markdown(
            '<div class="notice">No worker is running, so schedules '
            'will not fire and queued jobs will sit. Start one with '
            '<code>scout worker --bootstrap</code>, or install the systemd '
            'unit in <code>deploy/</code>. Runs you start by hand still work '
            '— the UI launches those itself.</div>',
            unsafe_allow_html=True,
        )

    st.write("")
    st.markdown('<div class="section-title">Schedules</div>', unsafe_allow_html=True)
    schedules = store.schedules()
    if not schedules:
        st.markdown(
            '<div class="subtle">Nothing scheduled yet. The usual setup is a '
            'sourcing run early each weekday and a digest shortly after, so '
            'the summary describes a run that has finished.</div>',
            unsafe_allow_html=True,
        )
        if st.button("Add the recommended schedules", type="primary"):
            from scout.worker import bootstrap_schedules

            created = bootstrap_schedules(store, actor=ACTOR)
            st.session_state["toast"] = f"Created {len(created)} schedules"
            st.rerun()
    for row in schedules:
        s1, s2, s3, s4 = st.columns([2.6, 2, 1, 1])
        s1.markdown(
            f'<div class="act-row"><div class="act-what"><b>{_e(row["name"])}</b>'
            f'<br><span class="subtle">'
            f'{_e(row["spec"].describe()) if row["spec"] else "invalid spec"}'
            "</span></div></div>",
            unsafe_allow_html=True,
        )
        s2.markdown(
            f'<div class="act-row"><div class="act-when">next '
            f'{_e(_ago(row["next_run_at"]) if row["enabled"] else "—")}</div></div>',
            unsafe_allow_html=True,
        )
        # Keyed on the stored state, so a partner's change remounts the
        # toggle instead of being flipped back by a stale widget value.
        if s3.toggle("On", value=row["enabled"],
                     key=f"sched_on_{row['id']}_{int(row['enabled'])}") != row["enabled"]:
            store.set_schedule_enabled(row["id"], not row["enabled"])
            st.rerun()
        if s4.button("Edit", key=f"sched_edit_{row['id']}", width="stretch"):
            st.session_state[f"sched_{row['id']}_open"] = True
        if st.session_state.get(f"sched_{row['id']}_open"):
            with st.container(border=True):
                _render_schedule_editor(row, f"sched_{row['id']}")

    with st.expander("Add a schedule"):
        _render_schedule_editor(None, "sched_new")

    st.write("")
    st.markdown('<div class="section-title">Run something now</div>',
                unsafe_allow_html=True)
    _now_worker = store.worker_status()
    worker_alive = bool(_now_worker and _now_worker.get("alive"))
    st.markdown(
        '<div class="subtle">' + (
            "Queued for the worker, which picks them up within seconds."
            if worker_alive else
            "No worker is running, so these run right here, now — they don't "
            "sit in a queue nobody reads.") + '</div>',
        unsafe_allow_html=True)
    # Verification hydrates the latest run through the PAID X API — it asks
    # first, the same way a paid run does.
    verify_n = len(leads)
    verify_est = verify_n * (settings.xapi_cost_per_user_read
                             + settings.tweets_per_account * settings.xapi_cost_per_post_read)
    verify_ok = bool(settings.x_bearer_token) and st.checkbox(
        f"Verification may spend up to ${verify_est:.2f} of the X API budget "
        f"({verify_n} startups)", key="confirm_queue_verify",
        disabled=not settings.x_bearer_token,
        help=None if settings.x_bearer_token else "Needs X_BEARER_TOKEN on the server.")
    q1, q2, q3 = st.columns(3)
    for col, kind, label, enabled in (
        (q1, jobs_mod.KIND_RUN, "Start a sourcing run", True),
        (q2, jobs_mod.KIND_DIGEST, "Send a digest", True),
        (q3, jobs_mod.KIND_VERIFY, "Verify the latest run", verify_ok),
    ):
        if not col.button(label, key=f"queue_{kind}", width="stretch",
                          disabled=not enabled):
            continue
        payload = jobs_mod.default_payload(kind)
        if worker_alive:
            job_id = store.enqueue_job(kind, payload, actor=ACTOR, dedupe=True)
            st.session_state["toast"] = (
                f"Queued job {job_id}" if job_id else "Already queued or running")
            st.rerun()
        elif kind == jobs_mod.KIND_DIGEST:
            data = notify.digest_data(
                store, datetime.now(timezone.utc) - timedelta(hours=24))
            sent = notify.post_slack(store, notify.digest_fallback_text(data),
                                     notify.digest_blocks(data))
            st.session_state["toast"] = (
                "Digest sent to Slack." if sent else
                "Not sent — set a Slack webhook under Integrations.")
            st.rerun()
        elif kind == jobs_mod.KIND_RUN:
            x_on = bool(settings.tw_cookies and Path(settings.tw_cookies).exists())
            _launch_scan(["run", "--source", "twscrape" if x_on else "free"], "run")
        else:
            _launch_scan(["verify"], "verify")

    st.write("")
    st.markdown('<div class="section-title">Recent jobs</div>', unsafe_allow_html=True)
    job_rows = store.jobs(limit=25)
    if not job_rows:
        st.markdown('<div class="subtle">Nothing has run yet.</div>',
                    unsafe_allow_html=True)
    for job in job_rows:
        tone = _JOB_STATUS_TONE.get(job["status"], "muted")
        detail = job.get("error") or ", ".join(
            f"{k} {v}" for k, v in (job.get("result") or {}).items()
            if k != "log_path" and v not in (None, "")
        )
        j1, j2 = st.columns([4, 1])
        j1.markdown(
            f'<div class="act-row"><div class="act-what">'
            f'<b>{_e(jobs_mod.job_label(job["kind"], job.get("payload")))}</b> '
            f'<span class="tone tone-{tone}">{_e(job["status"])}</span>'
            f'<br><span class="subtle">{_e(detail[:160] or "—")}</span></div>'
            f'<div class="act-when">{_e(_ago(job.get("created_at")))}</div></div>',
            unsafe_allow_html=True,
        )
        if job["status"] == "queued" and j2.button(
            "Cancel", key=f"job_cancel_{job['id']}", width="stretch"
        ):
            store.cancel_job(job["id"], actor=ACTOR)
            st.rerun()

    # A running job means live progress worth watching — reuse the existing
    # run cockpit rather than inventing a second progress display.
    if depth:
        st.write("")
        _run_panel()


# ============================================================ SETTINGS


def _settings_general() -> None:
    """Settings → General: today's spend against the cap, the worker,
    readiness (the same checks as `scout doctor`), and the shared defaults."""
    spent = store.xapi_spend_usd()
    cap = settings.xapi_spend_cap_usd
    # The numbers that matter to a firm: what today cost against the daily
    # envelope (what bounds unattended spend), whether the worker is alive,
    # and — only when the paid X API is configured — its lifetime ledger.
    _today = store.spend_today_usd()
    _daily = settings.daily_spend_cap_usd
    _wk = store.worker_status()
    s1, s2, s3 = st.columns(3)
    s1.markdown(_tile("Spent today", f"${_today:.2f}",
                      f"of ${_daily:.2f} daily cap" if _daily > 0 else "no daily cap"),
                unsafe_allow_html=True)
    s2.markdown(_tile("Worker",
                      "alive" if (_wk and _wk.get("alive")) else
                      ("stopped" if _wk else "never run"),
                      f"last seen {_ago(_wk['last_seen'])}" if _wk else
                      "schedules don't fire without it"),
                unsafe_allow_html=True)
    if settings.x_bearer_token:
        s3.markdown(_tile("X API spend", f"${spent:.2f}", f"of ${cap:.0f} lifetime cap"),
                    unsafe_allow_html=True)
    st.write("")

    # Readiness — the same checks as `scout doctor`, graded against one
    # outcome: will the daily scan produce classified leads. Config checks
    # are cheap and run every render; the network probes (a few seconds)
    # only on request, and their result is kept for the session.
    from scout import doctor as doctor_mod

    _checks = doctor_mod.config_checks(settings, thesis, seeds, store)
    _checks += st.session_state.get("doctor_network", [])
    _ready, _summary = doctor_mod.verdict(_checks)
    _marks = {"ok": "✓", "warn": "!", "fail": "✗", "info": "·"}
    with st.expander(("✓ " if _ready else "✗ ") + "Readiness — " + _summary,
                     expanded=not _ready):
        _rows = []
        for _c in _checks:
            _rows.append(
                f'<div class="subtle"><b>{_marks[_c.status]} {_e(_c.name)}</b> — '
                f'{_e(_c.detail)}'
                + (f'<br>&nbsp;&nbsp;→ {_e(_c.fix)}'
                   if _c.fix and _c.status != "ok" else "")
                + "</div>")
        st.markdown("".join(_rows), unsafe_allow_html=True)
        if st.button("Check network access to every source", key="doctor_net_btn"):
            with st.spinner("Probing the hosts this config would use…"):
                st.session_state["doctor_network"] = doctor_mod.network_checks(
                    settings, thesis, seeds)
            st.rerun()
        st.caption("Same checks from a terminal: `scout doctor`.")
    st.markdown('<div class="subtle">Secrets are configured on the server '
                '(<code>/etc/scout/scout.env</code>, or <code>.env</code> for local '
                'use) and are never editable here. The shared defaults below apply '
                'to every member and scheduled run.</div>', unsafe_allow_html=True)
    st.write("")

    with st.form("settings_form"):
        c1, c2 = st.columns(2)
        with c1:
            daily_in = st.number_input(
                "Daily spend cap (USD)", 0.0, 100.0, float(settings.daily_spend_cap_usd), 0.5,
                help="Total Claude + X spend per UTC day across every run, memo and "
                     "refresh. Paid calls stop when it is spent and resume tomorrow. "
                     "0 = uncapped.")
            cap_in = st.number_input("X API lifetime cap (USD)", 0.0, 25.0, float(cap), 1.0,
                                     help="Hard stop for the paid X API across all runs.")
            model_in = st.text_input("Claude model", settings.claude_model)
            llm_cap_in = st.number_input("Max accounts sent to Claude per run", 10, 2000,
                                         settings.llm_max_candidates)
        with c2:
            max_in = st.number_input("Default max accounts / run", 10, 5000, settings.max_accounts)
            ttl_in = st.number_input("Default TTL days", 0, 90, settings.ttl_days)
            verdict_ttl_in = st.number_input("Verdict cache TTL (days)", 0, 90,
                                             settings.verdict_ttl_days)
        if st.form_submit_button("Save settings", type="primary",
                                 disabled=not IS_ADMIN,
                                 help=None if IS_ADMIN else "Admins only"):
            store.set_setting("daily_spend_cap_usd", f"{daily_in:.2f}")
            store.set_setting("xapi_spend_cap_usd", f"{cap_in:.2f}")
            store.set_setting("claude_model", model_in.strip())
            store.set_setting("max_accounts", str(int(max_in)))
            store.set_setting("ttl_days", str(int(ttl_in)))
            store.set_setting("llm_max_candidates", str(int(llm_cap_in)))
            store.set_setting("verdict_ttl_days", str(int(verdict_ttl_in)))
            st.session_state["toast"] = "Shared settings saved — applies to everyone."
            st.rerun()


def _settings_integrations() -> None:
    """Settings → Integrations: what Scout talks to — Slack, the CRM, and
    the phone app."""
    _render_notifications()
    st.write("")
    # ---- CRM write-back: pursued startups land in the firm's CRM. The rule is
    # admin-only — it decides what Scout writes into another system — while
    # status and "sync now" are for everyone.
    st.markdown('<div class="section-title">CRM write-back</div>'
                '<div class="section-sub">Startups at or past the threshold are '
                'written to your CRM: the company (matched by domain — existing '
                'records are linked, never overwritten), the list, a "Sourced by '
                'Scout" note, and the memo whenever it changes. Votes and comments '
                'are never sent.</div>', unsafe_allow_html=True)
    if not CRM_LABELS:
        st.markdown('<div class="subtle">Not connected. Set <code>ATTIO_API_KEY</code> '
                    '(+ <code>ATTIO_LIST</code>) or <code>AFFINITY_API_KEY</code> '
                    '(+ <code>AFFINITY_LIST_ID</code>) in the server environment.</div>',
                    unsafe_allow_html=True)
    else:
        _crm_threshold = store.get_setting("crm_push_threshold") or crm_mod.DEFAULT_THRESHOLD
        _crm_auto = (store.get_setting("crm_auto_push") or "1") != "0"
        _crm_errors = [r for rows in CRM_LINKS.values() for r in rows if r.get("last_error")]
        _crm_pending = crm_mod.pending(store, settings)
        st.markdown(
            f'<div class="subtle">Connected: <b>{_e(" + ".join(CRM_LABELS))}</b> · '
            f'{sum(1 for v in CRM_LINKS.values() for r in v if r.get("remote_id"))} linked · '
            f'{len(_crm_pending)} waiting · {len(_crm_errors)} failed</div>'
            + "".join(f'<div class="subtle">⚠ @{_e(r["handle"])} → {_e(r["provider"])}: '
                      f'{_e((r["last_error"] or "")[:160])}</div>' for r in _crm_errors[:5]),
            unsafe_allow_html=True)
        if IS_ADMIN:
            with st.form("crm_form"):
                c1, c2 = st.columns(2)
                labels = [STATUS_LABELS[x] for x in crm_mod.THRESHOLDS]
                pick = c1.selectbox(
                    "Push at", labels,
                    index=crm_mod.THRESHOLDS.index(_crm_threshold)
                    if _crm_threshold in crm_mod.THRESHOLDS else 1,
                    help="This status or later. Allocated (portfolio) companies are "
                         "never pushed automatically — they are already in your CRM.")
                auto_in = c2.checkbox("Push the moment a status crosses it", _crm_auto,
                                      help="Queues a push for the worker on each triage "
                                           "move. Off: only syncs push.")
                if st.form_submit_button("Save CRM rule", type="primary"):
                    store.set_setting("crm_push_threshold", LABEL_TO_STATUS[pick])
                    store.set_setting("crm_auto_push", "1" if auto_in else "0")
                    st.session_state["toast"] = "CRM rule saved."
                    st.rerun()
        if _crm_pending and st.button(f"Sync {len(_crm_pending)} now", key="crm_sync_now"):
            _worker = store.worker_status()
            if _worker and _worker.get("alive"):
                store.enqueue_job(jobs_mod.KIND_CRM, {}, actor=ACTOR, dedupe=True)
                st.session_state["toast"] = "CRM sync queued for the worker."
            else:
                with st.spinner("Syncing…"):
                    _results = crm_mod.sync(store, settings, thesis_name=thesis.name or "")
                st.session_state["toast"] = f"CRM sync: {crm_mod.summarize(_results)}."
            st.rerun()
    st.write("")
    _render_phone_app()


def _role_changed(member_id: str, key: str) -> None:
    """Role select callback (admins only). The store refuses to demote the
    last admin; say so rather than leave the select showing a lie."""
    try:
        store.set_user_role(member_id, st.session_state[key])
        st.session_state["toast"] = (
            f"{_who(member_id)} is now {'an admin' if st.session_state[key] == 'admin' else 'a member'}.")
    except ValueError as exc:
        st.session_state["toast"] = str(exc).capitalize() + "."


def _settings_workspace() -> None:
    """Settings → Workspace: who's signed in, the members and their roles,
    who's allowed in, the firm's network, and your own Slack id."""
    st.markdown('<div class="section-title">Members</div>', unsafe_allow_html=True)
    st.markdown(
        f'<div class="subtle">Signed in as <b>{_e(CURRENT_USER.get("name") or ACTOR)}</b> '
        f'({_e(ACTOR)}) · role: {_e(CURRENT_USER.get("role") or "member")}</div>',
        unsafe_allow_html=True,
    )
    try:
        _auth_live = "auth" in st.secrets
    except Exception:
        _auth_live = False
    if _auth_live and st.button("Sign out", key="ws_signout"):
        st.logout()
    members = store.list_users()
    for member in members:
        m1, m2 = st.columns([4, 1.2], vertical_alignment="center")
        m1.markdown(
            f'<div class="act-row"><div class="act-what"><b>{_e(member["name"])}</b> '
            f'<span class="subtle">{_e(member["id"])}</span></div>'
            f'<div class="act-when">seen {_e(_ago(member.get("last_seen_at")) or "never")}'
            '</div></div>', unsafe_allow_html=True)
        if IS_ADMIN:
            # Keyed on the stored role, so a change made elsewhere remounts
            # the select instead of being overwritten by a stale value.
            role_key = f"ws_role_{member['id']}_{member['role']}"
            m2.selectbox("Role", ["admin", "member"],
                         index=0 if member["role"] == "admin" else 1,
                         format_func=str.capitalize, key=role_key,
                         label_visibility="collapsed",
                         on_change=_role_changed, args=(member["id"], role_key))
        else:
            m2.markdown(f'<div class="subtle">{_e(member["role"].capitalize())}</div>',
                        unsafe_allow_html=True)
    if IS_ADMIN:
        with st.form("workspace_form"):
            domain_in = st.text_input(
                "Allowed email domain",
                store.get_setting("allowed_email_domain") or "",
                help="Anyone signing in with this Google Workspace domain gets access.",
            )
            emails_in = st.text_input(
                "Allowed emails (comma-separated)",
                store.get_setting("allowed_emails") or "",
                help="Extra addresses outside the domain. Leave both empty to allow anyone who can sign in (bootstrap only).",
            )
            if st.form_submit_button("Save workspace access"):
                # Who the new rule would shut out, before it does. Admins are
                # never shut out (collab.email_allowed), so this lists members.
                shut_out = [
                    m["id"] for m in members
                    if not email_allowed(m["id"], domain_in, emails_in,
                                         is_admin=m.get("role") == "admin")
                ]
                if shut_out:
                    st.session_state["ws_pending"] = (domain_in.strip(),
                                                      emails_in.strip(), shut_out)
                else:
                    store.set_setting("allowed_email_domain", domain_in.strip())
                    store.set_setting("allowed_emails", emails_in.strip())
                    st.session_state["toast"] = "Workspace access updated."
                st.rerun()
        if pending := st.session_state.get("ws_pending"):
            new_domain, new_emails, shut_out = pending
            st.warning(
                f"This would remove access for {len(shut_out)} member"
                f"{'s' if len(shut_out) != 1 else ''}: "
                + ", ".join(_who(m) for m in shut_out) + ".")
            c1, c2, _c3 = st.columns([1.2, 1, 3])
            if c1.button("Save anyway", key="ws_confirm", type="primary"):
                store.set_setting("allowed_email_domain", new_domain)
                store.set_setting("allowed_emails", new_emails)
                st.session_state.pop("ws_pending", None)
                st.session_state["toast"] = "Workspace access updated."
                st.rerun()
            if c2.button("Cancel", key="ws_cancel"):
                st.session_state.pop("ws_pending", None)
                st.rerun()
    st.write("")
    # ---- your network: the other end of every warm-intro path. Editable by
    # any member — relationship knowledge belongs to whoever has it, and
    # (unlike the knobs above) nothing here can move spend.
    st.markdown('<div class="section-title">Your network</div>'
                '<div class="section-sub">Who you would ask for an intro. Portfolio '
                'companies (Allocated), companies you are talking to, and their '
                'co-investors come from the pipeline automatically; add what Scout '
                'cannot see. Firm-private — never published.</div>',
                unsafe_allow_html=True)
    st.markdown(
        f'<div class="subtle">Derived: <b>{len(NETWORK.portfolio)}</b> portfolio '
        f'companies · <b>{len(NETWORK.met)}</b> in conversation · '
        f'<b>{sum(1 for v in WARM.values() if intros_mod.warmth(v) >= 2)}</b> '
        'companies with a strong warm path.</div>', unsafe_allow_html=True)
    with st.form("network_form"):
        n1, n2 = st.columns(2)
        with n1:
            net_investors = st.text_area(
                "Funds & angels you know", store.get_setting("network_investors") or "",
                height=120, help="One per line. Matched against the investors research "
                                 "cites on each company's round.")
        with n2:
            net_people = st.text_area(
                "People who'd make an intro", store.get_setting("network_people") or "",
                height=120, help="One per line: 'Name', '@handle', or 'Name (@handle)'. "
                                 "Names match founders and lab alumni; handles match "
                                 "the watchlist's follow data.")
        if st.form_submit_button("Save network", type="primary"):
            store.set_setting("network_investors",
                              "\n".join(intros_mod.parse_list(net_investors)))
            store.set_setting("network_people",
                              "\n".join(intros_mod.parse_list(net_people)))
            st.session_state["toast"] = "Network saved — warm paths updated."
            st.rerun()
    st.write("")
    _render_my_slack()


def _page_settings() -> None:
    view = _rail_view("Settings")
    if view == "Integrations":
        _settings_integrations()
    elif view == "Automation":
        _render_automation()
    elif view == "Workspace":
        _settings_workspace()
    else:
        _settings_general()


def _page_thesis() -> None:
    view = _rail_view("Thesis")
    if view == "Tune":
        _thesis_tune()
    elif view == "Evidence":
        _render_evidence()
    else:
        _thesis_define()


# ============================================================ DISPATCH
# Every page is a function defined above; this is the one place a page is
# chosen (scout/nav.py is the map). A page added to nav.PAGES without a
# renderer fails here, loudly, rather than rendering a blank body.
_PAGE_RENDERERS = {
    "Startups": _page_startups,
    "Pipeline": _page_pipeline,
    "Memos": _page_memos,
    "Activity": _page_activity,
    "Thesis": _page_thesis,
    "Settings": _page_settings,
}
_PAGE_RENDERERS[nav]()

if _CACHE_GUARD and _ws_fingerprint != _workspace_fingerprint(*(_WORKSPACE[i] for i in (0, 2, 3, 4))):
    raise RuntimeError("The shared workspace cache was mutated during this run — "
                       "copy a cached lead before changing it (see _load_workspace).")
