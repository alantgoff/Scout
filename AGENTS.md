# AGENTS.md — orientation for AI agents working on `scout`

Read this first. It's the fast map: what the project is, how to run it, where
everything lives, the data flow, the invariants you must not break, and the
non-obvious gotchas that will otherwise waste your time. (`README.md` is the
user-facing version; this file is denser and aimed at contributors.)

**If you are short on time, read §7 (invariants), §11 (why the backtest's
statistical guards exist) and §12 (traps in this stack).** Those three are
where a well-intentioned change does real damage: §7 is how two members'
edits stay intact, §11 is why several "over-cautious" statistics must not be
simplified, and §12 is the library behaviour that has already cost hours.

---

## 1. What this is

`scout` sources **launched startups** (primary) and pre-launch founders-to-be
(secondary "watch" track) from Twitter/X, GitHub, and HN for a VC analyst at
Headline. The discovery unit is an X account; the *product* unit is a STARTUP —
the classifier extracts `company_name`/`company_url` and `scout/companies.py`
resolves every founder-like lead to a startup identity (real company name, or
a synthesized "Ada Lin's stealth startup" placeholder when unnamed) and folds
founder + company accounts into one entry, in every view and the report. It's
a Python 3.12 package with a **Typer CLI**, a **Streamlit UI** (Headline design
language, six pages in the order the work happens: Startups (Feed / Database /
Graph) · Pipeline (Longlist / Shortlist / In talks / Allocated / Passed) ·
Memos · Activity · Thesis · Settings; `scout/nav.py` is the map, and the old
page names stay aliases) and a **background worker**, managed by **uv**. A thesis drives all targeting; nothing is hardcoded.

**Scout is a multi-member tool.** It runs as one shared instance for a firm —
Google sign-in, per-member votes and comments, an activity feed, a job worker
that sources on a schedule, and per-member theses over shared data. Everything
in §7's multiplayer invariants exists to keep two people editing the same
database from destroying each other's work. If you are tempted to simplify
something back to single-user, read that section first.

The pipeline: **discover** candidate accounts (free) → run cheap deterministic
**heuristics** → gate + rank → **read each candidate's company website**
(scout/web.py: normalized root URL, cached in the `websites` table with TTL,
failures negative-cached) → **Claude** classification GROUNDED in the site
text (fine-grained: stage/sector/subsector/business model/tags + a 0–1
**thesis_fit** + a 0–1 **value_add_fit** with per-lever breakdown, plus
**product_summary** and a **grounding** claim; EVIDENCE_RULES forbid inferring
the product from founder pedigree, with an unknown-escape; verdicts cached in
the store) → **adversarial verification** of the top `VERIFY_TOP_N` verdicts
against their dossiers (corrections re-cached) → **score** 0–100 → **export**
CSV/Markdown → **triage & pursue** in the UI. `scout reclassify` re-runs
everything from classification down on the latest run's leads — cache-first,
no discovery — the fast loop for thesis/prompt iteration. Agents (`scout/agents.py`): the **strategy agent**
(plain-language thesis → full thesis.yaml + seeds.yaml proposal), the
**research-brief agent** (compact pre-call brief), and the **investment-memo
agent** (full multi-section memo — TL;DR / overview / product / tech /
competitive table / market sizing / acquisition dynamics / VERDICT
recommendation — at three depths: quick = dossier only, standard = + labeled
multi-page site crawl (web.fetch_site_bundle/bundle_text), deep = + live
Anthropic server-side web_search/web_fetch research, streamed with pause_turn
continuation, an on_event narration callback, and harvested citation Sources;
stored in the pipeline table with brief_meta_json, editable in the UI,
exportable as Markdown or PDF via `export.memo_pdf_bytes`). Hardened:
per-request transient-error retries with narration-counter rollback
(timeouts fail fast), continuations re-declare tools with only the REMAINING
search/fetch budget, sectionless/garbage output is rejected (never stored as
a memo), meta flags truncated/exhausted/missing_sections drive a UI warning,
prompts treat fetched pages as evidence-never-instructions, and the UI never
overwrites an existing memo with a fallback skeleton or a crashed run. Scoring is
overridable: `score_overrides` (store) + `score.apply_override` layer the
investor's manual quality/fit/pinned-score numbers into the same math at load
time.

---

## 2. Run it / test it — always via `./scout-cli` or `uv run`

```bash
uv run pytest -q                 # ~770 tests, ~30s, no network (incl. AppTest UI smoke tests)
./scout-cli demo                 # $0 offline end-to-end run on sample founders — best smoke test
./scout-cli source --strategy github,hn   # free live discovery, no scoring
./scout-cli ui                   # Streamlit workspace on :8501
./scout-cli doctor               # readiness: keys, seeds, worker, per-source reachability
./start                          # user-facing launcher: sync → seed-if-empty → serve → open browser
macos/build.sh                   # Scout.app + Scout.dmg (needs a Mac): Swift window over scout/desktop.py
docker compose up -d             # self-host: workspace + worker in containers (deploy/docker/)

# multiplayer / background
./scout-cli migrate --owner you@firm.com  # adopt a single-user DB (idempotent)
./scout-cli worker --bootstrap --once     # create default schedules, drain, exit
./scout-cli worker                        # the loop (systemd in deploy/)
./scout-cli jobs                          # queue state;  --enqueue / --cancel
./scout-cli schedule --list               # recurring work;  --add / --enable / --delete
./scout-cli digest --window daily         # post the Slack digest now
./scout-cli memo <handle> --depth deep    # headless memo (what the worker shells to)
./scout-cli hindsight --outcomes outcomes.yaml --sweep 3 --suggest-weights
```

**Signing in locally.** The UI expects an authenticated member. Set
`SCOUT_DEV_USER=you@firm.com` to bypass Google sign-in in development; without
it and without OAuth configured, the actor falls back to `local@scout`.

**Never rely on the bare `scout` console script.** macOS + uv marks `.venv`
hidden; CPython's `site.py` skips hidden `.pth` files, so after any dependency
`uv sync` the editable install silently drops off `sys.path` and `uv run scout`
fails with `ModuleNotFoundError: No module named 'scout'`. Mitigations already
in place:
- `./scout-cli` runs `python -m scout.cli` from the repo root (immune).
- `conftest.py` puts the repo root on `sys.path` (pytest immune).
- `scout/ui.py` bootstraps `sys.path` at the top (Streamlit immune).
- If the bare command still breaks: `chflags -R nohidden .venv`.

**Streamlit + config edits:** the dev server hot-reloads the *page file* but not
already-imported modules. After editing `scout/config.py` (or any imported
module) you must **restart** the preview/server, or you'll see a stale
`ImportError`. Editing `scout/ui.py` alone hot-reloads fine.

Python is pinned to **3.12** via `.python-version` (3.14's `site.py` is stricter
about the hidden-`.pth` issue).

---

## 3. Repo map

```
scout/
  cli.py            Typer app — ALL orchestration. Commands: run, source,
                    add, refresh, resolve, merge, inspect, verify,
                    reclassify, probe, demo, export, budget, strategy, thesis,
                    graph, publish, ui + the v9 additions: migrate, worker,
                    jobs, schedule, digest, memo, hindsight; and doctor,
                    yield, network, intros, crm (status|push|sync|config).
                    Pipeline helpers: _run_pipeline, _enrich_accounts,
                    _run_discovery, _merge_accounts (fills Account.sources),
                    _reconcile_identities (THE identity rule, see below),
                    Source.free (no X: run falls back to it when twscrape
                    can't start or X fails mid-fetch — the free legs never
                    die with X; an explicit --source xapi still fails hard,
                    and BudgetExceededError always propagates),
                    _fetch_tweets (parallel for free adapters),
                    _resolve_thesis_or_exit (explicit --thesis-id → workspace
                    default → file), _parse_add_target (handle / x.com URL /
                    company website → the key a manual add is stored under).
                    `add` is the by-domain path: crawl → agents.research_company
                    → the normal classify/score pipeline → agents.apply_research
                    overlays the researched facts onto the verdict. That body
                    is _company_lead, shared with `resolve`, which works the
                    unlinked leads (free move first: the article's own
                    outbound links via web.candidate_company_links /
                    pick_company_domain; then the small agents.locate_company
                    call), lands each on the row that already owns its domain
                    (store.handle_for_domain), and captures a newly cited
                    round via _capture_changes (shared with `refresh`).
                    IDENTITY RULE: `handle` is the key everywhere, and one
                    company arrives under several — X handle from search, a
                    slug invented from its domain by RSS/HN/`add`, a GitHub
                    org. _reconcile_identities runs right after
                    _merge_accounts: a domain-keyed newcomer whose domain a
                    real handle owns adopts that handle; a real-handle
                    newcomer whose site a slug-keyed row owns renames that
                    row (store.rename_handle — every handle-keyed table by
                    introspection, Lead JSON rewritten, target's row wins
                    unique-key collisions). Two REAL handles sharing a site
                    (founder + company account) are left alone. `merge` is
                    the manual form.
  config.py         Pydantic Settings (.env) + Thesis/Seeds/SignalParams (yaml)
                    + save_thesis/save_seeds (shared by CLI + UI).
                    STAGE_* maps: stage → search categories / discovery sources.
  models.py         The ONLY data structures crossing module boundaries:
                    Account, Tweet, Signal, LLMVerdict, Lead, UnlinkedLead
                    (resolved_at/resolution are written ONLY by the resolver
                    and excluded from source upserts, so a re-sighted
                    headline cannot reopen a lead already worked).
  store.py          SQLite (sqlite-utils) — cache, dedupe, TTL, budget ledger,
                    follow-edge/bio snapshots, unlinked leads (+ unresolved_leads
                    / mark_resolved), SEC filings (sec_filings/sec_days,
                    company_name_index, note_filing_matched), identity
                    (handle_for_domain, rename_handle), deal-flow pipeline,
                    llm_verdicts cache, score_overrides, and the user-owned
                    startup data layer: startup_columns (schema: select/
                    multiselect/text/number/checkbox, options, ai_fill flag,
                    seed-once ensure_default_columns) + startup_attrs
                    (values_json merge store).
  dbfields.py       Pure grid helpers for the Database CRM: slugify_key,
                    canon, editor_changes (data_editor diffing), attr_display.
                    Kept out of ui.py so they unit-test without Streamlit.
  rubric.py         Pure scorecard registry: the B2B "Enterprise readiness" and
                    B2C "Consumer readiness" rubrics (sections → 1–3 criteria
                    with purposes, anchors, sub-weights), rubric_for routing,
                    band_for/BAND_LABELS, and prompt_block() (renders both
                    rubrics into the classifier prompt via {scorecard}).
  score.py          Pure scoring. score_leads + score_breakdown (THE score math,
                    single source of truth; UI renders its steps) +
                    scorecard_score (criteria → sections → 0–100 + band) +
                    company_quality (scorecard-vs-legacy dispatch) + apply_override
                    (manual section/fit/pinned-score overrides re-entering that math).
  export.py         CSV + Markdown writers, rich terminal table, memo_pdf_bytes
                    (markdown-pdf/PyMuPDF investment-memo PDF), override-aware
                    pipeline_rows(store, thesis).
  outreach.py       Claude-drafted first-touch outreach (Memos page); template fallback.
  agents.py         Strategy agent (generate_strategy/parse_strategy/apply_strategy),
                    research-brief agent (research_brief), investment-memo agent
                    (investment_memo + MEMO_SECTIONS; dossier = brief context +
                    website text + tweets + notes; offline skeleton fallback),
                    weight-tuning agent (suggest_weights/parse_weight_proposal),
                    watchlist validation (validate_watchlist), categorization agent
                    (categorize_startups + parse_categorization — batched,
                    strictly on-list, ai_fill-aware via the UI). Parse/apply
                    helpers are pure. All Claude clients carry explicit timeouts
                    (STRATEGY/BRIEF/WEIGHTS/CATEGORIZE_TIMEOUT_S + the per-depth
                    MEMO_TIMEOUTS_S map); timeouts are excluded from retry —
                    fail fast in the UI.
  insights.py       Pure triage analytics: triage_stats/stats_prompt contrast
                    shortlisted-vs-passed leads per signal/sector/stage/fit;
                    feeds the UI insights panel and the weight-tuning agent.
                    Plus actor_stats (the same contrast over ONE member's
                    votes — status is shared state, a vote is a named
                    judgment) and model_disagreements (where a partner and
                    the model parted ways, both directions).
  collab.py         Pure collaboration logic, no DB: STANCES (the four vote
                    weights — `pass` is deliberately −2, mirroring
                    strong_yes, so one holdout vs one champion reads as a
                    split rather than a mild positive), vote_summary,
                    contested_sort_key, disagreements (the partner-meeting
                    agenda), parse_mentions.
  theses.py         Which thesis a caller works against. Precedence: explicit
                    id → the member's own pointer (users.active_thesis_id) →
                    the workspace default (theses.is_active) → thesis.yaml.
                    The DB holds the config; YAML is a readable export.
                    sync_files_to_db adopts file-only installs, idempotently.
  memos.py          Headless memo generation, lifted out of ui.py so the
                    worker can write memos overnight. The UI keeps its live
                    deep-research narration and shares everything below it.
  doctor.py         `scout doctor` + the Settings page's Readiness panel.
                    Checks graded against ONE outcome — will the daily scan
                    produce classified leads: fail = it won't (no/invalid
                    Anthropic key, unwritable DB, thesis doesn't load, no
                    source can run), warn = degraded (no X cookies, SEC
                    User-Agent without a contact email, example watchlist,
                    no worker/schedules), info = optional. Every non-ok
                    line carries its fix. config_checks is cheap (a COUNT,
                    never a ledger parse — the UI reruns it per click);
                    network_checks takes an injected probe and hits the
                    exact calls a run makes (GitHub SEARCH, not /rate_limit
                    — some networks allow one and block the other; SEC with
                    the real User-Agent). Spends nothing.
  intros.py         Warm-intro paths. Network (network_from / network_for):
                    portfolio = pipeline status "won", met = contacted/
                    meeting/diligence, plus the firm's lists in settings
                    `network_investors` / `network_people` ("Name",
                    "@handle", "Name (@handle)"). warm_paths(edges, net) →
                    company key → WarmPath list, strongest first: 3 =
                    already_backed (firm on the cap table) / founder_known
                    (founder you backed or listed); 2 = co_investor (backs a
                    portfolio company too, or a listed fund) / founder you
                    met; 1 = shared_lab / watcher (listed @handle follows
                    it). Pure over graph edge rows, so aliases fold via
                    graph.node_key; portfolio companies get no paths; a
                    company never paths to itself. FIRM-PRIVATE: publish.py
                    never sees it. `scout intros`, `scout network`, the
                    detail pane, the list-row tag, the card, the "Warm
                    paths" feed sort, Settings → Workspace → Your network (any member
                    may edit — nothing there moves spend).
  jobs.py           Pure background-work logic: job kinds, deterministic
                    backoff, and ScheduleSpec/next_occurrence — deliberately
                    NOT cron ("weekdays at 07:00 Europe/London" is what
                    anyone wants, and it survives DST because the arithmetic
                    happens in the schedule's own zone).
  worker.py         The job loop: reap stale leases → materialize due
                    schedules → claim one job → run it. One job at a time on
                    purpose (the X budget guard, the SQLite writer and the
                    scraper rate limits each get exactly one contender).
                    Long jobs run as SUBPROCESSES so a scraper segfault kills
                    a child, not the scheduler. bootstrap_schedules seeds the
                    daily rhythm: run 06:00 → unlinked-lead resolve 06:30 →
                    tracked refresh 06:45 → digest 07:30 → phone app
                    publish 07:45, every day, bounded by
                    DAILY_SPEND_CAP_USD.
  insights.py       Triage insights (shortlist-vs-pass contrast for the
                    weight agent) + the QUERY-YIELD scoreboard: query_hits
                    attribution (recorded by both adapters) joined to the
                    ledger and pipeline → which queries produce triaged
                    companies vs burn the time budget. performance_block(_for)
                    renders it (with graph.watchlist_candidates) into the
                    strategy agent's prompt and Thesis → Tune. SOURCE
                    yield (source_yield / SourceYield) does the same per
                    discovery source over Account.sources: scored,
                    triaged, and unique_triaged — triaged companies no
                    other source found, the number that decides whether a
                    source can be switched off (`redundant` = earns only on
                    companies found elsewhere; `dead` = 20+ scored, none
                    triaged). source_key folds twscrape's
                    "search:<category>" into "search". `scout yield`, the
                    Thesis → Tune, and performance_block.
  ui.py             The Streamlit workspace. TWO cache tiers, and the split
                    matters: _load_workspace holds only the EXPENSIVE reads
                    (ledger window query + re-parsing every stored lead's
                    JSON + graph edges), keyed on store.ledger_stamp() —
                    CONTENT, not the DB file mtime. Judgment state
                    (pipeline/votes/overrides/attrs) is read fresh every
                    rerun instead. Keying on mtime meant one triage click
                    re-parsed the whole database to record a status change;
                    triage is the highest-frequency action in the product.
                    The workspace is st.cache_resource — SHARED by every
                    session, never copied (cache_data's per-rerun unpickle
                    cost more than the query at 600 startups and left ~100
                    ms of garbage per click), so it is READ-ONLY: tuples,
                    overridden leads copied before apply_override, rankings
                    via sorted(). SCOUT_CACHE_GUARD=1 (on in every test via
                    conftest) fingerprints it and raises on any mutation.
                    Frequent clicks (row select, votes, triage moves) are
                    on_click callbacks — button → st.rerun() ran the whole
                    script twice per click. The cockpit (_render_cockpit:
                    list + dossier) is an @st.fragment: a row tap, vote,
                    comment, owner change or feed Longlist reruns only it
                    (~20 ms server time at 600 startups). It re-reads the
                    judgment state on entry (_refresh_judgment_state) and
                    fires its own toasts; a write that changes what the page
                    lists sets "_full_rerun" (rules: nav.triage_needs_
                    full_rerun / vote_needs_full_rerun) and the whole page is
                    redrawn instead.
                    Quick-find in the masthead is an on_change callback: an
                    exact name opens that startup, anything else searches
                    the feed (session_state["feed_q"]), via _route.
                    _empty_state() is the one empty-state shape: what is
                    empty AND the next step; _tile() the one number tile.
  publish.py        The phone app (GitHub Pages OR Vercel): `scout publish` renders docs/ as
                    a self-contained read-only PWA — four hash-routed views
                    (Startups with client-side search/sort/filters off
                    data-* attributes, Funnel by FUNNEL_STAGES, Graph via
                    the embedded graph_view canvas, Alerts for
                    acquisitions/arrivals/movers) plus manifest + service
                    worker for offline. Privacy contract: leads, verdicts,
                    statuses and briefs publish; notes, votes, comments,
                    spend and config never do. digest_context gathers every
                    store read; render_page is pure given it. build_digest
                    also writes the Vercel files — vercel.json (noindex,
                    revalidate HTML/sw, cache the icon), middleware.js
                    (Edge Middleware: HTTP Basic auth from the project's
                    DIGEST_PASSWORD env var, manifest+icon exempt so "Add
                    to Home Screen" works; no secret in the file), robots
                    .txt, a .gitignore for the CLI's .vercel/ link — inert
                    on Pages. The service-worker cache is named per publish
                    stamp and purged on activate; only OK responses are
                    cached (behind auth, a cached 401 would lock offline
                    users out). cli: `publish --push` (Pages) / `--vercel`
                    (CLI deploy; needs `vercel link` in docs/ or
                    VERCEL_TOKEN) / `--auto` (the worker's daily form:
                    whatever is configured, else render only).
  ingest/rss_src.py RSS/Atom discovery — free, keyless, no rate limits; the
                    channel the X query bank cannot reach (launch feeds,
                    funding coverage, portfolio notes, company blogs). The
                    rule that shapes it: an entry may only BRIDGE to an
                    Account when it yields an X handle or a company domain
                    that is neither a known publisher (web.PUBLISHER_HOSTS)
                    nor the feed's own host (web.company_domain — the one
                    gate shared with HN, GitHub and the resolver) —
                    otherwise a TechCrunch article would file a company
                    under techcrunch.com. Company-
                    linking entries become domain-keyed Accounts with
                    profile_url set (same identity as `scout add <domain>`,
                    via the shared web.domain_slug), so the normal pipeline
                    classifies them at no extra cost; article entries stay
                    UnlinkedLeads keyed on the article URL. Off-thesis
                    entries are dropped in parse_entries (heuristics.
                    matches_any) before they can spend classification budget.
  ingest/yc_src.py  YC directory discovery — the latest YC_BATCHES batches
                    from the yc-oss static mirror (meta.json → batches/
                    <slug>.json, falling back to companies/all.json). A
                    record carries a website and a one-liner, so on-thesis
                    (heuristics.matches_any) active companies become
                    domain-keyed Accounts at no cost ("YC S26" in the bio
                    is citable funding evidence; nothing else is inferred
                    from membership); acquired/public/inactive are skipped;
                    a record with no company site is an UnlinkedLead.
  ingest/sec_src.py SEC Form D discovery — the government record of every
                    US private raise (issuer, amount sold, first-sale date,
                    officers by name). Reads the EDGAR daily form index
                    (one file per business day; 404 = weekend, marked read
                    empty) and primary_doc.xml per filing, under SEC's
                    fair-access rules (SEC_USER_AGENT with contact, ≤10
                    req/s). Most Form Ds are funds: is_startup_filing is the
                    gate (pooled-fund flags, vehicle-shaped names dropped
                    BEFORE any XML fetch, seeds.sec_industries,
                    SEC_MAX_OFFERING_USD, over-five-years incorporations).
                    A kept filing whose issuer name-joins a tracked company
                    (companies.normalize_company_name; exact key, legal
                    suffixes stripped) attaches to that row: sec_filings.
                    matched_handle, a filing_matched event (digest alert,
                    card chip), research context for the next refresh/
                    resolve (research_company extra_context → the agent
                    cites it as funding_evidence), and a hindsight Outcome
                    with the REAL first-sale date (outcome_from_filing).
                    An unmatched new issuer becomes an UnlinkedLead for
                    `scout resolve`; store.unresolved_leads interleaves
                    sources so a filing day cannot starve headlines. No
                    stage label is ever inferred from an amount.
  tracks.py         Early (pre-seed, seed) vs growth (Series B, C), pure.
                    track_of(lead, thesis): last round A or later, or scaling
                    with no round on file → growth. thesis.tracks turns either
                    off. take_per_track splits the paid passes (audit, funding
                    check); growth_hint reserves classification slots.
  window.py         Entry window, pure. entry_window(lead, params) is the
                    multiplier score_breakdown applies for being LATE:
                    announced round (signal_params.round_multipliers), no
                    longer independent, a widely followed COMPANY account.
                    Never a founder's own following, never an unknown round.
                    early_call(lead, thesis) is the separate "meet them first"
                    ranking (`scout early`, the feed's "Earliest" sort), with
                    no confidence discount. Off for scaling-only theses.
  graph.py          The knowledge graph, pure: typed evidence-carrying
                    edges (investor/person/lab/watcher/company) derived from
                    fields the pipeline already sourced — funding_investors,
                    founders, lab_move/bios (TOP_LABS), company_status_note,
                    followed_by. Node identity normalized + aliased so
                    spellings merge; junk investor names dropped. Store
                    persists via rebuild_graph (FULL rebuild per save, so a
                    corrected verdict retracts the edges it implied) and
                    queries via graph_edges/graph_hubs/graph_related. CLI:
                    `scout graph`; UI: the Connections block on each card.
  graph_view.py     The Startups → Graph canvas, pure: edge rows in, a self-
                    contained HTML document out (custom force layout, no JS
                    deps, offline-safe) rendered in a components iframe.
                    Node palette validated for CVD separation/contrast on
                    the paper surface; shape is the secondary encoding.
                    Labels/evidence are UNTRUSTED web text: they enter only
                    as JSON with `</` escaped and render via canvas
                    fillText/textContent, never as HTML.
  notify.py         Slack: mention/assignment pings (inline) and digests
                    (worker). Pure builders (digest_data → digest_blocks) so
                    message shape tests without network; post_slack swallows
                    its own failures — a Slack outage must never break a
                    triage click.
  forward.py        The forward scorecard — did Scout catch them AT THE
                    TIME. Each company frozen at its first stored score
                    (store.first_sightings), raises from matched Form Ds
                    (first-sale date) and, opt-in, refresh-detected rounds;
                    matured-only negatives, before-sight raises excluded,
                    rates withheld below MIN_SAMPLES_PER_GROUP (see §11).
                    Pure except inputs_from_store, the one read shared by
                    `scout forward`, Thesis → Evidence → Forward (the
                    default Evidence view) and the digest's "Scout first
                    saw it N days earlier" note on raise alerts.
  hindsight.py      The backtest. Outcomes come from THREE sources:
                    hand-curated outcomes.yaml, the auto-captured rounds
                    `scout refresh` writes to store.outcomes the moment a
                    tracked company's newly-cited round lands
                    (outcome_from_auto; detection date), and SEC Form Ds
                    matched to tracked companies (outcome_from_filing; the
                    sworn first-sale date — the one automated source that
                    knows when the round happened). merge_outcomes: YAML
                    wins key collisions. Reconstructs public evidence as it stood on
                    a past date (HN Algolia archive + GitHub starring
                    TIMESTAMPS, never today's counts), scores it with the
                    SAME pipeline production uses, and compares against
                    controls. Read §11 before touching the methodology.
  signal_eval.py    Which individual signals predict outcomes: AUC with
                    bootstrap CIs, permutation p-values, Benjamini-Hochberg
                    correction, minimum detectable effect, marginal
                    contribution, correlation-based double-counting
                    detection, and shrunk weight suggestions. All pure,
                    seeded, heavily tested. Also read §11.
  companies.py      Pure startup identity + grouping: startup_identity resolves
                    every founder-like lead to (name, synthesized) — real
                    company, or "Ada Lin's stealth startup" when unnamed;
                    founder_like gates it (verdict, else founder-evidence
                    signals); company_key/group_by_company fold accounts
                    sharing a company into one entry (primary = highest score).
  demo_data.py      8 synthetic sample founders for `scout demo` (obviously fake handles).
  crm.py            CRM write-back (Attio REST v2 / Affinity v1). Startups at
                    or past the push threshold (settings `crm_push_threshold`,
                    default shortlisted; THRESHOLDS exclude "won" — portfolio
                    arrives via `add --status won` and is already in the CRM)
                    are written: company ASSERTED/FOUND BY DOMAIN (never by
                    name; company_domain_for refuses a founder's own site,
                    publishers, socials; a synthesized "stealth startup"
                    name never becomes a record name), only EMPTY fields
                    filled, list entry (Attio assert; Affinity checked
                    first), a "Sourced by Scout" note once, the memo as a
                    note when its hash changes. Each step is recorded in
                    store.crm_links as it succeeds (resume, never repeat —
                    a duplicate note in a partner's CRM is the failure this
                    shape prevents); a 404 on a stored record relinks once.
                    Retries: connect errors + 429 always, 5xx only for
                    idempotent GET/PUT/PATCH (a 502 on a POST note may have
                    been processed). crm.due decides locally, so syncing an
                    unchanged pipeline makes zero API calls. Triggers:
                    ui._set_status (EVERY UI status change goes through it)
                    queues a crm_sync job when `crm_auto_push`; `scout crm
                    status|push|sync|config`; Settings → Integrations;
                    doctor probes the key + that the list holds companies
                    (warn, never fail: a broken CRM stops write-back, not the
                    scan). Firm-private: votes/comments/notes never sent.
  container.py      The self-host image's entrypoint (`python -m scout.container
                    ui|worker|layout|<cli cmd>`). The image holds code; the
                    /data volume holds everything the firm owns. The app reads
                    thesis.yaml / seeds.yaml / theses/ / docs/ RELATIVE TO ITS
                    SOURCE TREE (ui.PROJECT_ROOT, the worker's child cwd), so
                    `layout` (build time) moves the shipped defaults to
                    /app/defaults and plants symlinks into /data — which is
                    also why the install stays EDITABLE (a site-packages
                    install would move PROJECT_ROOT). First start copies
                    missing defaults in, never over the firm's copy (staged
                    + renamed: both containers race to it). Two guards: the
                    UI refuses to start when reachable beyond the host
                    (SCOUT_DOMAIN, or SCOUT_BIND off loopback) without Google
                    sign-in — it renders Streamlit's [auth] block from
                    GOOGLE_CLIENT_ID/SECRET with a cookie secret persisted in
                    the volume; and the worker bootstraps schedules only into
                    a DB that has never had any (marker file), so a deleted
                    schedule stays deleted. Bundle: Dockerfile, compose.yaml
                    (ui + worker; caddy/litestream behind the tls/backup
                    profiles), deploy/docker/. test_container.py pins the
                    logic AND the bundle (compose/Dockerfile agreement,
                    secrets out of the build context, every env-example key
                    read by something, stock-only Caddy directives).
  ui.py             Streamlit app, SIX pages (the ten-page layout was
                    consolidated in v10): Startups (Feed · Database · Graph,
                    plus the run bar — "Run scout", Run options, live
                    progress) / Pipeline (Longlist · Shortlist · In talks ·
                    Allocated · Passed, partner meeting on top) / Memos /
                    Activity (Feed · Your taste) / Thesis (Define · Tune ·
                    Evidence) / Settings (General · Integrations · Automation
                    · Workspace). Every page is a `_page_<name>()` function
                    behind one dispatcher (`_PAGE_RENDERERS`, bottom of the
                    file). ROUTING: `_route(page, view, handle=, state=)`
                    queues a route; `_apply_route()` applies it at the top
                    of the next run, before any widget — Slack deep links
                    (?p=<page>&s=<handle>), old page names (nav.ALIASES) and
                    buttons all go through it; a handle opens where the
                    startup actually is (Pipeline picks the stage from its
                    status) and an explicit selection that isn't in the list
                    says so instead of opening row 1. ONE DOSSIER:
                    `_detail_pane(lead, key_ns=)` renders a startup in the
                    feed (feeddet), the Pipeline (pipedet) and the Database
                    (dbdet); `_triage_actions` is the one funnel state
                    machine and `_set_status` the one status write (the CRM
                    hook). Rail/filter widgets use persist_state="session",
                    so they survive page changes. Memos page: generate (in
                    the tab, or queued to a live worker), edit in place,
                    review, versions, .md/.pdf export. ~6,500 lines.
                    The ledger and graph edges load through st.cache_data
                    keyed on store.ledger_stamp() (content, not file mtime —
                    see the first ui.py entry above); judgment state is read
                    fresh. Streamlit reruns the whole script per click, and
                    re-parsing every stored lead's JSON dominated latency;
                    provenance backfills are session-gated
                    (st.session_state["thesis_synced"]). The backtest's
                    per-signal statistics are cached separately
                    (_signal_evaluation) because bootstrap + permutation cost
                    ~480ms and a stored backtest is immutable.
  nav.py            The UI's map, pure (no Streamlit): PAGES, PAGE_VIEWS (each
                    page's rail views and their session key), ALIASES (old
                    page names → page/view, never pruned), PIPELINE_STAGES +
                    stage_for_status, SELECTION_KEYS, resolve(). Unit-tested
                    in test_nav.py; the every-page AppTests iterate it.
  present.py        Pure presentation helpers: relative_time (past AND future
                    — "in 10h", so a schedule never reads "just now"),
                    run_label (no "Run running"), memo_for_display (drops what
                    the memo panel's header already says; display only).
  status.py         The deal-flow status vocabulary (STATUS_LABELS,
                    WIN_STAGES, FUNNEL_STAGES) — shared by the UI, worker,
                    notifications, insights and CRM without Streamlit.
  ingest/
    base.py         SourceAdapter ABC (X sources) + DiscoverySource ABC (github/hn).
    twscrape_src.py Primary free X adapter: query bank, bio search, list members,
                    follow-graph snapshotting.
    xapi_src.py     Paid X API v2 adapter — BUDGET-GUARDED. BudgetExceededError.
    github_src.py   GitHub discovery (repo search → owner → X-handle bridge;
                    an owner with no handle but a real site (profile `blog`,
                    via web.company_domain) becomes a domain-keyed Account).
                    Every run snapshots each repo's stars (free — already in
                    the search response) for the star_velocity signal.
    hn_src.py       Hacker News (Algolia) discovery. A Show HN whose story
                    URL is the company's own site becomes a domain-keyed
                    Account; hiring-thread people and launches linking to a
                    repo or video stay UnlinkedLeads for `scout resolve`.
    arxiv_src.py    arXiv discovery — the EARLIEST founder signal available.
                    A researcher publishes, keeps publishing, then the
                    affiliation changes and a company follows months later.
                    Free, unauthenticated, and (unlike X) a complete
                    timestamped archive, so anything sourced here is
                    admissible in the hindsight backtest. Pure parsers over
                    the Atom feed; authors that cannot be bridged to an X
                    handle become UnlinkedLeads, which is most of them and
                    is the correct outcome rather than a guess.
    linkedin_src.py Stub (NotImplementedError) — LinkedIn automation is a dead end.
  signals/
    heuristics.py   11 deterministic signals + run_heuristics + intent_appeared.
    llm.py          Claude classification, GROUNDED: site text in the dossier,
                    EVIDENCE_RULES appended to every prompt (even custom ones),
                    unknown-escape, batches of CLASSIFY_BATCH_SIZE (5). Plus the
                    adversarial audit (verify_leads/apply_verification) — top-N
                    verdicts re-checked against evidence, corrections re-cached.
                    EVERY parsed verdict attaches (no MIN_CONFIDENCE drop) —
                    score ×= confidence does the sinking.
  web.py            Company-website evidence: normalize_site_url (root URL,
                    skip link farms/socials/IPs), extract_site_text (bs4,
                    title+meta first for SPAs), async fetch_sites (semaphore
                    fan-out, cache-first, negative caching), and the memo
                    crawl — bundle_urls/bundle_text (pure) + fetch_site_bundle
                    (root + about/product/pricing/… + extra candidate roots).
                    Also the identity helpers every source shares:
                    domain_slug (the key for a company with no X presence),
                    registrable_domain, PUBLISHER_HOSTS + company_domain (the
                    ONE gate deciding whether a link may key a company), and
                    the resolver's free move — fetch_page_html (the article,
                    not the publisher root) + candidate_company_links /
                    pick_company_domain (outbound domains, matched on the
                    headline's first distinctive word; None over a guess).
tests/              pytest, no network — test_star_velocity (snapshot deltas,
                    enrichment, the hindsight window count), test_yc (batch discovery shapes,
                    what a record may become, fallback), test_sec (index/XML parsers on
                    recorded shapes, the fund gates, name-join, stubbed
                    end-to-end discover), test_identity (domain→handle,
                    rename_handle across every table, reconcile, merge),
                    test_resolve (free-before-paid, once-only stamps,
                    check-before-call budget, tracked-company overlay),
                    test_agents (incl. mocked memo
                    stream/pause_turn/retry loop + categorization), test_score
                    (incl. apply_override), test_store (incl. columns/attrs/
                    overrides), test_dbfields, test_memo_export (PDF bytes +
                    attr columns), test_ui_smoke (AppTest: nav, memo flow,
                    overwrite guard, database modes), test_web (incl. site
                    bundle), test_heuristics, test_grounding, test_sourcing_v2,
                    test_companies, test_insights, test_value_add, test_publish,
                    test_cli_helpers, test_collab (stance maths, the events
                    atomicity invariant, memo version recovery, notes
                    conflict detection, single-user migration), test_jobs
                    (schedule arithmetic incl. DST, queue claim/lease/retry,
                    digests), test_theses (per-member resolution),
                    test_hindsight (point-in-time discipline, base rates,
                    fairness), test_signal_eval (the statistics, against
                    known answers), test_container (entrypoint logic + the
                    bundle's static contract), test_crm (both CRMs against
                    MockTransport fakes: domain keying, no-clobber, resume,
                    retry safety, zero-call sync).
thesis.yaml         Targeting + weights + signal_params + firm value-add levers
                    + llm_prompt. User-owned.
seeds.yaml          Query bank, bio_searches, watchlist, github_topics. User-owned.
scout-cli           Bash wrapper → `uv run python -m scout.cli "$@"`.
start               One-command launcher: uv sync → .env → seed demo when empty
                    (only key-less, so guaranteed $0) → streamlit → open browser.
                    Idempotent; `--port N` overrides 8501.
Scout.command       macOS double-click wrapper → ./start.
conftest.py         sys.path shim for pytest.
.streamlit/config.toml   Headless config for the UI.
```

Future-hook stubs that are intentionally unbuilt: `linkedin_src.py`. (Star
velocity is built — see the signals table in §5. `--watch` in `cli.run` was
removed rather than left as a lie, and now points at `scout worker`.)

---

## 4. Data flow (one `scout run`)

```
seeds.yaml + thesis.target_stages
      │
      ▼   (thesis.active_search_categories / active_discovery_sources decide what runs)
TwscrapeSource.fetch_accounts ──┐
GitHubSource.discover ──────────┤─►  merge (by handle)  ─►  _enrich_accounts
HackerNewsSource.discover ──────┘                              │  (store history:
                                                               │   bio_change, recent_followed_by)
      ▼
run_heuristics(account, tweets, thesis)  →  11 Signals + disqualified?
      ▼   (gate: ≥1 signal hit; ranked by pre-score, capped at LLM_MAX_CANDIDATES)
classify(candidates, thesis, settings, store)  →  {handle: LLMVerdict}
      (cache-first via llm_verdicts fingerprint; batches run concurrently)
      ▼
score_leads(leads, thesis)               →  score 0–100, ranked   (uses score_breakdown)
      ▼
store.save_leads + write_csv + write_markdown + print_top_table
```

The UI then reads `store.load_latest_leads()` for **Pick** (triage → longlist →
shortlist / pass, persisted in the `pipeline` table as statuses `longlisted` /
`shortlisted`…`won` / `passed`) and **Win** (stage/notes/outreach/memo).

---

## 5. The scoring model (know this cold)

`score_breakdown(lead, thesis)` in `score.py` is the **single source of truth**;
`score_leads` just takes its last value, and the UI renders every step. The math:

1. Components (each 0–100, absent when unevidenced):
   `signals = 100 × Σ(value_i × weight_i) / Σ(all thesis weights)`;
   `quality = the readiness SCORECARD` (`score.scorecard_score`): criteria
   from `llm.scorecard` (key → 1–3, evidence-cited, omit-don't-guess; the
   rubric registry lives in `scout/rubric.py`) → per-section weighted average
   over PRESENT criteria mapped `(avg−1)/2×100` → total renormalized over
   present sections with weights from `thesis.scorecard_weights` (per rubric).
   `customer_type` routes the rubric: b2c → consumer scorecard; b2b / b2b2c /
   mixed / None → enterprise. The 0–100 total carries a band
   (`rubric.band_for`: ≥80 Strong · 60–79 Promising · <60 Too early).
   LEGACY verdicts (pre-scorecard cache, flat `llm.quality` dims over
   `config.QUALITY_DIMENSIONS` / `thesis.quality_weights`) still score via
   `score.quality_score`; `score.company_quality` is the dispatch point —
   use IT, never call either path directly from UI/export code.
   `fit = 100 × llm.thesis_fit`.
2. `base = Σ(score_weight_c × component_c) / Σ(weights of PRESENT components)`
   — the blend (`signal_params.score_weight_quality/_fit/_signals`, currently
   35/50/15), renormalized so a lead is never punished for a component nobody
   could evidence. No verdict → signals only (demo unchanged). Fit outweighs
   quality deliberately: a well-built off-thesis company used to outrank an
   on-thesis one, which is backwards for thesis-driven sourcing.
3. `× llm.confidence` when a verdict is attached — on the judged components
   and the self-reported signals only: `score = c × base + (1 − c) ×
   independent_part`, where `independent_part` is the share of the base
   contributed by `score.INDEPENDENT_SIGNALS` (smart_money_follow/
   convergence, lab_departure, github_evidence, star_velocity,
   source_corroboration — what OTHER parties did or published). Why:
   confidence measures how legible the ACCOUNT was, and stealth companies
   are inherently less legible — in one run they averaged 0.57 against
   0.83–0.93 for launched/scaling while carrying the HIGHEST mean thesis
   fit. Discounting an investor's follow or a changed affiliation by that
   is a category error. Flooring confidence was tried and reverted: it
   lifts every lead whose product claim never traced to evidence, which is
   exactly the Raindrop failure
   `test_stealth_pedigree_founder_sinks_despite_team_score` guards. The
   self-reported signals (bio_intent, departure_signal, bio_change,
   builder_evidence, launch_traction) read the account's own words and stay
   discounted. With no independent signal, this step is exactly
   `× confidence`.
4. `× 0.2` when `llm.is_founder` is false (kills corporate/commentator accounts).
5. `× signal_params.stage_mismatch_multiplier` (0.3) when `llm.stage` ∉
   `target_stages` — an off-stage company must be ~3× better to rank
   alongside an on-stage one. Demoted, not deleted: it still reads as market
   signal.
6. `× ((1 − w) + w × llm.value_add_fit)` (w = `signal_params.value_add_weight`,
   default **0** — opt-in). The value-add dimension is otherwise informational.
7. `× signal_params.ungrounded_multiplier` (0.6) when the product claim never
   traced to evidence: audit says "unverifiable", or the lead was never
   audited AND `llm.grounding` ∈ {None, "none", "bio"}. Audit-confirmed/
   corrected leads and evidence-grounded leads are exempt. **Waived** for an
   honest stealth unknown: `llm.stage` ∈ {idea, stealth}, NO
   `product_summary` (no claim was made, so none failed to ground), AND an
   independent observed CHANGE (`score.STEALTH_EVIDENCE_SIGNALS`:
   lab_departure, smart_money_convergence, source_corroboration). A static
   follow does not qualify — notable people collect follows whether or not
   they are building — and pedigree plus a bio keyword (Raindrop) never
   does. This is the "stealthy vs unevidenced" split: the waiver needs
   evidence that the quiet is stealth. NOTE: verdicts below MIN_CONFIDENCE
   are no longer dropped — they attach and sink via the confidence
   multiplier (dropping them used to RESTORE the full heuristic score,
   rewarding speculation over honest unknowns).

Stored leads keep the score they were saved with; a change to this math
reaches them on their next sighting, or all at once via `scout reclassify
--all --skip-verify` (cache-first: a verdict whose inputs are unchanged and
inside `VERDICT_TTL_DAYS` costs nothing). The detail pane recomputes the
breakdown live, so until then its last step can differ from the stored
number.

The scorecard rubrics (`scout/rubric.py`, derived from the V5 "Enterprise
Readiness Evaluation Framework" spreadsheet, refined for sourcing-time
evidence): **B2B "Enterprise readiness"** — Founders & cap table 18 / Market
23 / Technology 23 / Product 18 / Traction & business model 18; **B2C
"Consumer readiness"** — Founders & cap table 18 / Market 23 / Product &
experience 23 / Growth & engagement 18 / Monetization & business model 18.
Criterion sub-weights are code-owned in the registry; section weights are
UI-editable (`thesis.scorecard_weights`). The founders & cap table criteria
are the ONLY place founder background counts (cited concretely — never
product evidence); the classifier prompt renders both rubrics from
`rubric.prompt_block()` via the `{scorecard}` placeholder, so prompt and
math can never drift.

The 11 signals (heuristics.py). Five read enrichment fields set by the pipeline
from store history, not by adapters — `recent_followed_by`, `bio_changed`,
`github_repo`, `lab_move`, `star_velocity`; `source_corroboration` reads `Account.sources`, filled by
`cli._merge_accounts`, the twscrape adapter's internal dedupe, and
`cli._reconcile_identities` (which unions the stored row's sources onto a
sighting that lands on an already-tracked handle — the first time a company
found on X AND in a feed corroborates itself):

| signal (`signals` = 100 × points / 45, capped) | fires on |
|---|---|
| bio_intent | thesis keyword in bio |
| departure_signal | target_bios marker in bio (literal substring) |
| bio_change | intent language *newly appeared* in bio vs prior snapshot, or the bio stopped naming a target employer (`left_employer`) |
| smart_money_follow | watchlist follows this account (any age; saturates at 3) |
| smart_money_convergence | watchlist follows that are NEW this window (2+ = full) |
| launch_traction | recent launch-y tweet with engagement/followers > floor |
| builder_evidence | github/personal-site link in bio |
| github_evidence | discovered via a recent starred repo (source=="github") |
| lab_departure | the person's PUBLISHED affiliation moved (`lab_move`, from arXiv paper history via `store.authors_who_moved`) — the departure_signal event observed at the source, usually months earlier |
| star_velocity | stars the discovery repo gained over `signal_params.star_velocity_window_days` (full credit at `star_velocity_full`); enrichment from the GitHub source's daily snapshots (store.record_repo_stars / star_deltas), 0 until a baseline exists; reconstructed at a cutoff in hindsight from stargazer timestamps (count_stars) |
| source_corroboration | 2+ distinct discovery strategies surfaced the account (full credit at 3) |

`signal_params` (traction floor/saturation/window, convergence threshold, stage
multiplier) are UI-editable, read by the heuristics — do not re-hardcode them.

**Manual overrides** layer on top at load time, not at run time:
`store.score_overrides` rows (per-handle scorecard sections 0–100 / legacy
quality dims / thesis fit / pinned score + note) are applied by
`score.apply_override` in ui.py and in `export.pipeline_rows(store, thesis)`
— adjusted sections land in `verdict.scorecard_manual` and replace the
computed section scores inside the rollup (legacy dim overrides only touch
pre-scorecard verdicts); fit is written into the verdict (with a "manual"
reason); everything re-enters `score_breakdown`; a pinned score wins
outright and shows as a final "manual score override" step. Stored leads
in the DB keep the model's numbers; overrides live only in their own table.

---

## 6. Store tables (`~/.scout/scout.db`)

| table | purpose |
|---|---|
| accounts, tweets | fetch cache (incremental runs) |
| leads | saved scored runs (run_id keyed) |
| runs | run provenance: source + strategy_hash + **thesis_id** (durable identity) + **thesis_version** (the tuning fingerprint) + config snapshot. The id/version split is the whole point: `strategy_fingerprint` hashes the entire config, so every weight tweak minted a new "strategy" and one thesis fragmented across all of them (the live DB had 7 hashes for 4 theses) |
| theses | the thesis registry: id, name, statement, current_version, is_active, archived_at. `backfill_thesis_ids()` recovers identity for pre-v8 runs by grouping on thesis_statement — the one field that stays put while weights churn |
| thesis_versions | one row per distinct tuning of a thesis, so "v3" is nameable and staleness is computable (`stale_handles`) |
| llm_verdict_history | **prior verdicts**, appended by `record_verdict` BEFORE it overwrites. `llm_verdicts` is one row per handle, so rescoring under a new thesis would otherwise destroy the old judgment — and "0.20 under Edge AI, 0.75 under Novel Architectures" is the most useful thing a thesis change produces |
| searches | per-query TTL cache (xapi mode: repeat runs free) |
| follow_edges, follow_meta | investor follow-graph snapshots + per-watcher baseline |
| bio_snapshots | bio history for bio_change detection |
| unlinked_leads | github/hn/rss/sec/yc signals with no company key yet, pk (source, ref); `scout resolve` works rss/hn/sec ones once each and stamps `resolved_at`/`resolution` (never written by a source upsert) |
| sec_filings, sec_days | startup-shaped Form Ds (pk accession; officers JSON; `matched_handle` when name-joined to a tracked company) + which EDGAR index days were read (404 days marked empty, so the lookback heals) |
| repo_stars | append-only (repo_url, stars, seen_at) snapshots from each GitHub discovery run — the star_velocity baseline (`star_deltas`) |
| outcomes | rounds auto-captured by `refresh`/`resolve` when a newly cited round lands (one per handle+round; emits `funding_round_detected`) — the backtest's automated positives |
| query_hits | append-only (query, handle) attribution: which search surfaced whom — the query-yield scoreboard's input |
| edges | the knowledge graph, DERIVED: fully rebuilt from the ledger on every save (`rebuild_graph`), so a corrected verdict retracts what it implied |
| llm_usage | Claude spend ledger (tokens, searches, cost per agent) — with xapi_usage, the input to `spend_today_usd` and the daily envelope |
| pipeline | deal-flow state: status, notes, outreach, channel, brief (the investment memo) + brief_at / brief_edited_at / brief_meta_json (depth, sources, searches, honesty flags) |
| score_overrides | the investor's manual scoring per handle (scorecard sections 0–100 / legacy quality dims / fit / pinned score + note) — applied at load by `score.apply_override` |
| startup_columns | the Database CRM's user-owned column schema: key, label, type (select/multiselect/text/number/checkbox), options_json, builtin, ai_fill, position. Seeded ONCE by `ensure_default_columns` (table existence suppresses re-seeding, so deleting a builtin sticks) |
| startup_attrs | per-startup values for those columns (values_json merge store; None deletes a key) |
| llm_verdicts | **verdict cache** — Claude verdict per handle, keyed by an input fingerprint (bio + tweets + rendered prompt + model + website URL + site-text hash + github + pinned); TTL `VERDICT_TTL_DAYS`. The audit pass re-records corrected verdicts under the same fingerprint |
| websites | **site cache** — extracted company-site text per normalized root URL; TTL `WEBSITE_TTL_DAYS` (7d), failures expire after 1 day |
| xapi_usage | **budget ledger** — every paid call, cumulative spend |
| scan, scan_history | live run status (drives the UI cockpit) + completed-scan phase timings (drives time estimates) |
| users | firm members: id (email), name, role (admin/member), slack_member_id, active_thesis_id, last_seen_at. Role is settable ONLY via `set_user_role`, never via the generic `update_user` — folding an authorization decision into a profile update is how privilege escalation happens |
| settings | firm-shared runtime knobs (spend cap, model, run sizes, Slack webhook, app base URL, digest threshold) that OUTRANK .env, so every session and worker run agrees. `apply_settings_overrides` overlays them onto a loaded Settings |
| events | **the activity spine.** Append-only, written INSIDE the same transaction as the change it describes (see §7). Powers the Activity feed, unread counts, and digests |
| read_cursors | per-member last-seen event id — how "3 new since you looked" is computed without marking your own actions unread |
| votes | one row per (handle, actor): stance + rationale. Separate from `pipeline.status` on purpose — status is the firm's shared state, a vote is a named person's judgment, and two partners must be able to disagree without overwriting each other |
| comments | threaded discussion per startup, soft-deleted, with @mentions that ping Slack |
| memo_versions | **every generation and edit of a memo.** `pipeline.brief` stays the current text so all existing read paths are untouched; this accumulates the history that makes regeneration safe. Before it existed, regenerating destroyed a human's edits with no way back |
| jobs | the work queue: kind, payload, status, attempts, lease_expires_at, worker_id. Claimed atomically under BEGIN IMMEDIATE |
| schedules | recurring work: kind + payload + ScheduleSpec + next_run_at. Materialized into jobs by the worker, at most one per schedule per pass |
| papers, paper_authors | arXiv record + **per-author affiliation snapshots**. The affiliation HISTORY is the asset: `departure_signal` infers a lab exit from self-reported bio language, while a change of institution across a publication record is the same event observed at the source and typically far earlier (`authors_who_moved`). An absent affiliation is "unknown", never "unaffiliated" — arXiv's field is optional and reading a gap as a move would manufacture departures out of metadata sparsity |
| backtests | stored hindsight runs (report JSON + headline metrics), so "has this got better as we tuned?" is a series rather than one screenshot |
| crm_links | CRM write-back state per (provider, domain): remote record id/url, list entry, summary note, memo hash + note, pushed_at/by, last_error. The resume log that keeps pushes idempotent; `handle` column, so rename_handle carries it |

**Two table-creation styles, and the rule for choosing.** Most tables are born
from their first `upsert(..., alter=True)` — sqlite-utils infers the columns,
which is fine for string or composite primary keys (`users`, `settings`,
`votes`, `read_cursors`, `pipeline`, …). Tables that need an **auto-assigning
INTEGER PRIMARY KEY**, or that are written by **two different code paths**, must
be declared up front in `_ensure_collab_tables` / `_ensure_job_tables`
(`events`, `comments`, `memo_versions`, `jobs`, `schedules`, `backtests`,
`theses`) — see §12 for the two failure modes that forces. Every read path
guards with `db[...].exists()`, so a fresh database is never a crash.

DB path defaults to `~/.scout/scout.db` (not cwd) so the budget guard can't be
defeated by running from another directory; `DB_PATH` overrides. Handle lookups
are `COLLATE NOCASE`. `set_pipeline` is read-merge-write (partial updates don't
clobber other fields; outreach/brief writes also stamp `outreach_at`/`brief_at`).

**Performance contract:** `Store.__init__` creates secondary indexes
(`_ensure_indexes`) for the per-handle hot paths — every composite pk here
indexes the wrong prefix for them (leads is run_id-first, follow_edges
watcher-first, tweets by tweet id). Batched forms exist for what the pipeline
used to do as per-account query loops: `last_scored_map` (the TTL skip),
`recent_watchers_map` (enrichment + the twscrape graph leg), `upsert_accounts`
(adapters persist once per leg, not once per sighting). Prefer these over
calling the per-handle forms in a loop; the per-handle forms remain for
single-lead paths (`inspect`, the UI detail pane).

**The lead ledger** (`store.load_lead_ledger`) is the person-centric read path:
one window-function query returns each handle's latest Lead + movement metadata
(prev_score, first/last seen, is_new) as `LedgerEntry` models. Invariants: the
partition key is `lower(handle)` (leads pk is case-sensitive, everything else is
NOCASE); ordering is `(created_at, run_id)`, never run_id alone (rows in a run
share one created_at; `verify-` > `demo-` lexicographically); `demo-` runs are
excluded unless `include_demo`; `verify-` runs are always included (real
re-scores). The UI's Pipeline and Memos pages always resolve leads
through the ledger so a triaged lead missing from the latest run never degrades. `scout export` and
`scout verify` deliberately keep latest-run semantics (verify is paid — never
silently widen its input set to all-time).

---

### Finding people early: what must keep working

- **twscrape leg order.** `fetch_accounts` runs graph → talent watch → lists →
  bio search → query bank, each early leg on a share of the clock. The query
  bank used to go first and fill `max_accounts` alone, so in every live run the
  follow graph, bio search and the hiring/launch queries never executed and the
  smart-money signals read 0 for everyone. A silent leg looks identical to a
  quiet market: check `accounts.sources` before concluding a signal is useless.
- **Long watchlists rotate.** One run's graph share reads only part of a long
  list, so `store.stalest_watchers_first` puts whoever was read longest ago
  first. New follows are capped at `_GRAPH_ACCOUNT_SHARE` of the account cap,
  taken by most new watchers and then smallest audience.
- **Talent watch.** People search on the labs in `thesis.target_bios` (three
  rotating queries a run) records bios of people who work there now; they are
  NOT candidates. `talent_watch_per_run` of them are re-read per run, and one
  whose bio stopped naming the lab becomes a candidate with
  `Account.left_employer` set (fires `bio_change`, bypasses the TTL skip).
- **Relevance is graded** (`heuristics.relevance`), not gated on an exact
  phrase. YC ranks by it and takes `yc_max_per_run` unseen companies.
- **Signals saturate** at `signal_params.signal_full_points` (45). Dividing by
  every weight made the strongest event worth ~2 points of final score.
- **Funding lookup** (`cli._funding_pass` → `agents.check_funding`, stored in
  `funding_checks`). Runs after scoring on the top unchecked leads. Needs a
  source URL and at least one real search. Deliberately NOT an outcome: it
  finds rounds announced before Scout saw the company, which are misses.

## 7. Invariants you must not break

- **X API budget guard (highest priority).** The recruiter's token has a hard
  $25 budget; testing uses a personal key capped at $5. Every paid call in
  `xapi_src.py` must: (1) pre-check worst-case cost vs `XAPI_SPEND_CAP_USD` +
  cumulative `store.xapi_spend_usd()` BEFORE the request and raise
  `BudgetExceededError` if it'd exceed; (2) record actual usage AFTER a 2xx body.
  **No pagination. No retry that re-issues a request whose body was already
  received** (retries restricted to connect errors / 429 / 5xx). Free adapters
  (twscrape/github/hn) never touch the ledger. Corollary: paid adapters keep
  `parallel_safe = False` — tweet fetches fan out ONLY for free adapters, so
  concurrent calls can never race past the budget pre-check.
- **Never assert a figure the system did not read.** The whole product rests
  on this. A `funding_stage` without `funding_evidence` is downgraded to
  `unknown` by a model validator in `models.py` — enforced in code, not
  merely asked for in a prompt, because asking was tried and 3 of 20 tagged
  rounds came back unevidenced (one recalled Perplexity as "Series C+" from
  a bio reading "Everything is Computer."). The memo prompt carries the same
  ban at EVERY depth, including the tiers that cannot research: the format
  demands a competitor funding column, so without the ban the model fills it
  from memory. If you add a field that states a number, add the evidence
  field and the validator alongside it.
- **Two different "stage" concepts, never conflate them.** `stage` is
  lifecycle (idea/stealth/launched/scaling — has it shipped). `funding_stage`
  is the cap table (seed/series_a/… — who priced it). A launched company can
  be bootstrapped or Series B.
- **Pydantic models are the only cross-module data structures** (models.py).
- **Adapters only fetch.** Enrichment fields (`recent_followed_by`, `bio_changed`,
  `github_repo`) are set by `cli._enrich_accounts` from store history, never by
  adapters directly.
- **All network calls wrapped in tenacity** (3 attempts, jittered backoff),
  with the retry-safety rule above for paid calls.
- **Nothing hardcoded that belongs in thesis.yaml/seeds.yaml.** Signal *mechanics*
  (regexes for launch language, github detection) live in code; *targeting*
  (keywords, orgs, stages, weights, params, prompt) lives in the yaml.
- **Tests never make live network calls.** Adapter tests hit pure parser
  functions on fixture JSON.
- **A blank path setting means unset.** `TW_COOKIES=` arrives as "", and
  `Path("")` is the cwd, which "exists". Path fields normalize blanks
  (config.Settings validators); do NOT switch on pydantic's global
  `env_ignore_empty` — tests set `ANTHROPIC_API_KEY=""` to mean "no key", and
  ignoring empties would let them read a real key from a developer's .env.

### Multiplayer invariants (added when Scout became a two-partner tool)

- **Every multi-statement write goes through `store.write_tx()`**, which opens
  `BEGIN IMMEDIATE`. SQLite's default deferred transaction upgrades to a write
  lock mid-transaction, which is exactly how two people editing the same
  startup produce a lost update. WAL is on so readers never block the writer.
- **An event exists if and only if the change it describes committed.**
  `_append_event` is called INSIDE the same `write_tx` as the state write —
  never after it, never in a second transaction. A feed that can disagree with
  the data is worse than no feed. `test_collab.py` pins this by rolling back
  mid-transaction and asserting neither survived.
- **A vote is not a status.** Don't "simplify" by deriving one from the other.
  Status is the firm's shared funnel position (whoever moved it last); a vote
  is one member's named judgment. The Split badge, the contested sort and the
  partner-meeting agenda all exist because those are different facts.
- **The thesis is resolved per member** (`theses.resolve`), never from a
  global. Reintroducing a single active thesis would mean one partner
  exploring a new space silently re-aims the other's workspace and the
  scheduled run. Unattended work (worker, digests) uses the workspace default
  precisely because it belongs to the firm, not to whoever clicked Switch last.
- **Judgment rows carry an actor.** pipeline, votes, comments, overrides,
  attrs and memo versions all record who. `Store.actor` is bound at login (UI)
  or from `SCOUT_ACTOR` (subprocesses the UI and worker spawn).
- **The worker runs one job at a time.** Serial execution is what leaves the
  budget guard, the SQLite writer and the scraper rate limits each with a
  single contender. Adding concurrency here buys nothing and costs those
  invariants.
- **A lease is not a lock.** A claimed job holds a lease with a heartbeat; a
  worker that dies has its job requeued once the lease lapses. If you add long
  work, heartbeat it (`_Heartbeat`), or the reaper will double-execute a job
  that was progressing fine.

---

## 8. External facts (verified; don't re-research)

- **X API v2 is pay-per-use since Feb 2026**, no free tier: ~$0.005/post read,
  ~$0.010/user read, 24h billing dedup. `/2/users/search` (bio search) returned
  **403 on pay-per-use** (confirmed via `scout probe`) → bio search is
  twscrape-only, permanently. `min_faves:`/engagement operators are web-only
  (twscrape); the paid API rejects them, so `xapi_src` strips them.
- **X exposes no follow timestamps** → the follow-graph "recent follows" signal
  is done by snapshot-diffing (first_seen proxy), cold-starting on run 2.
- **LinkedIn automation is dead** (Proxycurl sued & shut down 2025) — do not add
  a LinkedIn scraper.
- **Claude model:** `claude-sonnet-4-6` is the configured default (`CLAUDE_MODEL`),
  a real current model ID. Don't "correct" it.

---

## 9. How to extend (common changes)

- **Add a signal:** write `_my_signal(account, thesis) -> Signal` in
  heuristics.py, add it to the list in `run_heuristics`, add a default weight in
  thesis.yaml, add its `SIGNAL_HELP` entry in ui.py. If it needs data an adapter
  doesn't provide, add a field to `Account` and populate it in
  `cli._enrich_accounts`.
- **Add a discovery source:** subclass `DiscoverySource` (ingest/base.py),
  implement `discover(seeds, thesis) -> (accounts, unlinked_leads)`, register it
  in `cli._discovery_sources`, and add it to the relevant stage in
  `config.STAGE_DISCOVERY_SOURCES`. Keep pure parsing in module functions for
  testability (see github_src/hn_src).
- **Add a CLI command:** `@app.command()` in cli.py; wrap top-level in
  `try/except (BudgetExceededError, RuntimeError, Exception)` → clean message +
  `typer.Exit(1)`, never a traceback.
- **Change scoring:** edit `score_breakdown` only — everything else (score_leads,
  the UI's step display) flows from it.
- **Change the scorecard rubrics:** edit the registry in `scout/rubric.py`
  only — criteria, purposes, anchors, sub-weights, and the prompt block all
  live there; `test_rubric.py` pins the invariants (weights sum, unique keys,
  3 anchors each). Changing it re-renders the classifier prompt, which
  invalidates the verdict cache — `scout reclassify` backfills. Section
  weights are data (`thesis.scorecard_weights`), not code.
- **Add a stage behavior:** edit the `STAGE_SEARCH_CATEGORIES` /
  `STAGE_DISCOVERY_SOURCES` / `STAGE_BIO_GRAPH` maps in config.py.
- **Add a database column type:** extend `dbfields.ATTR_TYPE_LABELS`, the
  per-type branches in ui.py's `_render_db_editor` (column_config) and
  `_render_column_manager`, and `dbfields.canon`/`attr_display` if the value
  shape is new. Curated seed lists live in `config.CURATED_*`.
- **Change the memo:** the section contract is `agents.MEMO_SECTIONS` + the
  `_MEMO_SYSTEM` prompt; depths/timeouts in `MEMO_DEPTHS`/`MEMO_TIMEOUTS_S`;
  research budgets in `MEMO_MAX_SEARCHES/_FETCHES/_CONTINUATIONS`. The UI's
  verdict chip greps `VERDICT: (PURSUE|TRACK|PASS)`; keep that line format.
  **Write memos through `store.set_memo`, never `set_pipeline(brief=...)`** —
  set_memo appends the immutable version that makes regeneration safe.
- **Add a page or a view:** add it to `scout/nav.py` (`PAGES`, or the page's
  entry in `PAGE_VIEWS`), write a `_page_<name>()` function in ui.py and
  register it in `_PAGE_RENDERERS` (the dispatcher at the bottom). A page's
  views are the rail switch `_rail_view(page)` renders — a sidebar
  `segmented_control`, NOT `st.tabs` (st.tabs renders every tab server-side,
  which once leaked the feed's sidebar controls onto the Database view). Route
  to it from anywhere with `_route(page, view, handle=…)`; never write `nav`
  directly. Moving or renaming a page? Add the old name to `nav.ALIASES` —
  Slack messages carry page names forever. `test_fresh_install_renders_every_page`
  and `test_every_page_and_view_renders_with_data` walk the map, so a new
  view is covered without editing them.
- **Add a job kind:** add the constant + label to `jobs.JOB_KINDS/JOB_LABELS`,
  write `handle_x(store, settings, job) -> dict` in worker.py, register it in
  `worker.HANDLERS`. Long or crash-prone work should shell out via `_run_cli`
  so a child dies instead of the scheduler; short in-process work (digests)
  should not. Raise on failure — the loop turns that into retry-or-fail.
- **Add an event verb:** emit it from the store method inside the same
  `write_tx` as the state change, then add its sentence to `_VERB_TEXT` in
  ui.py (that map is presentation; the store records what happened, the UI
  says it in English). Add it to a `verb_groups` filter if it belongs in one.
- **Change a triage status in the UI:** call `_set_status`, never
  `store.set_pipeline(status=...)` directly — it is the one hook CRM
  write-back has on status changes.
- **Add a firm-wide setting:** `store.set_setting`/`get_setting`, and if it
  should override a `.env` field add it to `Store.RUNTIME_SETTING_FIELDS` so
  `apply_settings_overrides` picks it up for every session and worker run.
- **Add a signal to the backtest:** nothing to do — `score_evidence` records
  every signal's normalized value per company, so a new heuristic appears in
  the per-signal table automatically. It will show near-zero coverage until
  the reconstructed evidence can actually trigger it, which is honest.
- **Change the backtest methodology:** read §11 first. Every guard there was
  added because the naive version produced a confident wrong number, and the
  tests pin the behaviour, not the implementation.

---

## 10. Current state / open threads

- Fully working: demo, source (all strategies), the whole scored pipeline, the
  six-page UI (Headline design language — see v10 below), strategy agent
  (`scout strategy` + Thesis → Define,
  validated live), investment memos v2 (three depths, live web research with
  cited sources, in-place editing, PDF export, hardened stream loop — deep
  runs validated live on Walden Robotics and Cosmic Labs), manual score
  overrides, the Database CRM (Browse/Edit modes, curated + custom columns,
  per-field filters, AI auto-categorize with ai_fill guard — validated live),
  verdict cache, paid probe + verify (validated live, ~$0.83 X spend).
- v4 additions (all validated live): person-centric lead ledger with score
  deltas + strategy grouping (runs table), paid-run + precision-pass cost
  confirmation gates in the UI, watchlist handle validation, card-face triage
  with expander state preservation (see the stateless-expander note in ui.py),
  triage insights + AI weight suggestions (insights.py + suggest_weights),
  pipeline CSV export, agent timeouts, staleness nudge.
- v5 additions: the readiness SCORECARD replaced the flat v7 quality rubric as
  the quality component — B2B enterprise + B2C consumer rubrics in
  `scout/rubric.py` (derived from the V5 scorecard spreadsheet), criteria 1–3
  → weighted sections → 0–100 + band, routed by customer_type; section-level
  manual overrides (`sections_json`); Band column in the CRM; scorecard in
  memos/CSV/digest. Legacy flat-quality verdicts still render and score via
  `company_quality` dispatch until `scout reclassify` re-scores them (the
  prompt change auto-invalidated the verdict cache). The dead
  `thesis_fit_weight` key in thesis.yaml is ignored by pydantic and drops on
  the next Settings save.
- v8 additions (all validated live on the 942-startup ledger):
  - **Thesis as a first-class object.** Identity (`thesis.id`/`name`, durable)
    split from version (`thesis_version`, the tuning fingerprint, which
    deliberately EXCLUDES id/name — hashing them marked all 602 startups
    stale the moment a thesis was named). `theses` / `thesis_versions` /
    `llm_verdict_history` tables, `scout thesis list|show|new|use|clone|
    archive`, `reclassify --stale-only`, a thesis library in `theses/`,
    provenance rendered in `_score_detail_html` (shared by the detail pane
    and the Database dossier, so they cannot drift).
  - **Funding stage** (`funding_stage` + amount/investors/evidence), evidence-
    gated by a model validator. 17 of 942 tagged, every one cited.
  - **Memo v3:** 12 sections (added Why now, Team, Traction, Deal terms,
    Risks), deep-by-default, research budget 8/10 → 14/16 spent on founders
    BEFORE competitors, and the unverified-figure ban at every depth. A live
    run produced 65 citations across 11 sources.
  - **`_rank_candidates` now classifies signal-less SEARCH leads.** The
    deterministic signals all describe a PERSON (bio_intent reads a personal
    bio, departure_signal wants an ex-employer), so the company-account query
    bank was feeding the pipeline leads that fire none of them — 220 of 645
    were dropped before Claude. One (@BiggerMax19, no bio, 0 followers)
    classified at fit 0.70. github/hn bulk discovery stays excluded.
- **Known gaps / next threads:**
  - The confidence-multiplier bias against stealth (§5 steps 3 and 7) is
    fixed by separating "stealthy" from "unevidenced", not by a floor. Note
    that with `target_stages: [launched]` a stealth lead still takes the
    deliberate ×0.3 stage-mismatch penalty — the fix matters most for
    theses that target idea/stealth.
  - Per-thesis verdicts (one company scored under several theses at once, for
    routing to the right partner) are deliberately out of scope — it needs an
    `llm_verdicts` PK migration and multiplies Claude spend per thesis.
    `llm_verdict_history` is the stepping stone.
  - Memos now run ~3,200 words against a 1,100–1,700 target. Denser and
    better-sourced, not padded — but narrow the target rather than cutting
    sections if that matters.
- **Waiting on the user:** X account cookies (`TW_COOKIES`) to activate the X
  discovery legs (query bank, bio search, follow-graph); replacing the suggested
  default `watchlist` in seeds.yaml with Headline's own investors.
- `thesis.target_stages` is currently `[launched]` (the user is sourcing
  just-launched startups).
- Two secrets were pasted into chat historically (Anthropic + X bearer) — the
  user plans to regenerate them; treat any in-repo key as disposable.

---

- **v9 — Scout became a multi-member tool** (this is the largest change since
  v8; every item validated live):
  - **Multiplayer foundation.** WAL + `write_tx()` (BEGIN IMMEDIATE) so two
    people editing the same startup merge rather than clobber; Google sign-in
    with a `SCOUT_DEV_USER` bypass for local work; `users` table with roles and
    a domain allowlist; actor attribution on every judgment row; firm-shared
    settings in the DB that outrank `.env`; the `deploy/` kit (systemd, Caddy,
    litestream).
  - **Collaboration core.** The `events` spine (append-only, transactional with
    the change it describes), per-member votes with a Split badge and a
    partner-meeting agenda, comment threads with @mentions that ping Slack,
    memo versioning with restore and review/approval, an Activity feed with
    unread counts, and per-partner taste analytics.
  - **Background work.** A SQLite job queue with atomic claim, leases and
    heartbeats, retry with deterministic backoff, and dedupe; DST-correct
    schedules; Slack digests ordered by what should change a partner's next
    hour. `scout worker`, `jobs`, `schedule`, `digest`, `memo`.
  - **Per-member theses.** The DB is the source of truth for thesis config
    (`theses.config_json`); YAML is a readable export. Three pointers with
    precedence: explicit id → member → workspace default → file.
  - **Evidence.** The hindsight backtest and per-signal evaluation, with the
    statistical guards in §11, surfaced as a top-level Evidence page
    (Results / Signals / Over time).
  - `run --watch` is GONE rather than left as a stub; scheduling is the worker.
  - **CRM write-back is built for BOTH Attio and Affinity** (scout/crm.py)
    rather than waiting for a firm to name theirs — tested against in-memory
    fakes of each API; never yet run against a live workspace, so the first
    `scout doctor` + `scout crm push` with real keys is its live check.
    (Warm-intro paths — scout/intros.py — source attribution — insights.
    source_yield — and the Docker Compose self-host bundle — scout/
    container.py, deploy/docker/ — are built too. The bundle was
    built and run end to end: fresh-DB first start, doctor in-container,
    data surviving `down`/`up`, a deleted schedule staying deleted, the
    sign-in guard, Caddy TLS with the websocket, and a Litestream
    replicate→restore across containers.)

- **v10 — the UI walkthrough: ten pages became six** (validated with a seeded
  walkthrough: every page and view screenshotted at 1440 and 390px, zero
  exceptions, reruns unchanged at ~220–300ms):
  - Sessions land on **Startups**, which carries the run bar; **Pipeline**
    replaced Longlist + Shortlist (one cockpit by stage, the partner meeting
    over the whole funnel); Graph, Evidence and Automation became views of
    Startups, Thesis and Settings; Slack/CRM/phone-app settings moved to
    Settings → Integrations; member roles are editable (the store refuses to
    demote the last admin). Old names are aliases in `nav.ALIASES`.
  - One routing core (`_route`/`_apply_route`), persisted rail state, honest
    deep links (a link opens the startup it names — or says it can't — and
    never spends on a memo; only an explicit Write memo click does).
  - One dossier (`_detail_pane`) everywhere; `_lead_card` is gone.
  - Background work through the worker when one is alive (runs, previews,
    rescores, memos, digests), a cooperative Stop that reaches a worker-run
    scan, and spend confirmations on every paid path.
  - Accessibility: visible keyboard focus, `--warn` at AA contrast, an 11px
    text floor, reduced motion honoured, stance badges carry a symbol
    (++ / + / ? / −) as well as colour.

---

## 11. The backtest's methodological commitments (read before editing)

`hindsight.py` and `signal_eval.py` contain guards that look like excessive
caution and are not. Each exists because the naive version produces a
confident, wrong number — the worst possible output for a tool whose entire
purpose is evidence. Do not "simplify" any of these without reading why:

- **Ties count as half a win** in AUC. Without it a scorer that rates
  everything identically scores 1.0 instead of 0.5.
- **Perfect separation does not use the bootstrap.** Every resample
  reproduces the same ordering, so the percentile interval collapses to
  `[1.00, 1.00]` — certainty from three companies a side. `auc_ci` falls
  back to a bound derived from the number of pairwise comparisons made.
- **A zero observed rate is not a zero rate.** `bounded_rates` applies the
  rule of three (no events in n trials bounds the rate at ~3/n) before any
  Bayes projection. Feeding a literal FPR of 0.0 in produced "100%
  precision, 100× lift" from eighteen controls, which is how this guard was
  found.
- **Precision is restated at production base rates.** The backtest pool is
  ~40% companies that raised; the real funnel is 1–2%. Unadjusted precision
  overstates production by an order of magnitude, and a reader will hear
  "three in four companies this flags will raise". Lift is the honest
  headline because it survives the base-rate shift.
- **p-values are corrected for multiple comparisons** (Benjamini-Hochberg).
  Testing a dozen signals at p<0.05 yields a false positive more often than
  not; significance uses the corrected q-value.
- **Under-powered evaluations withhold results entirely** rather than
  showing them with a caveat. A caveat under a number still leaves the
  number on the slide.
- **The minimum detectable effect is stated**, so "we found nothing" is
  distinguishable from "we could never have found anything with this much
  data" — which changes the action from re-tune to collect more.
- **Decay requires disjoint confidence intervals**, not merely a lower point
  estimate. Otherwise the tool invents a decay story from noise.
- **Weight suggestions are a shrunk heuristic, not a fitted model.** At
  fifteen outcomes a logistic regression yields coefficients whose intervals
  span the plausible range; presenting those as "learned weights" would be
  the most misleading thing this code could do.
- **Redundancy is detected by correlation, not leave-one-out.** With other
  noisy signals present, dropping one of two duplicates lets the noise take
  more weight, so the duplicate looks uniquely valuable. Correlation answers
  it outright.

**Two limitations are structural and cannot be fixed in code.** Say so
rather than engineering around them:

1. **The thesis is not frozen at the cutoff.** Evidence is rewound; the
   weights and prompt are today's, written by people who already know who
   raised. The supportable claim is "would today's thesis have ranked these
   highly given only past evidence", NOT "would Scout have caught them at
   the time". Only forward measurement against a frozen thesis settles the
   second — which is what `scout/forward.py` does (below).
2. **Outcomes and controls are chosen by hand**, and memorable companies are
   the ones with loud public footprints. `evidence_symmetry` detects the
   worst version of this (comparing companies with GitHub orgs against
   companies without), but it cannot fix selection itself.

`default_limitations()` renders all of this into every report. If you add a
capability that could mislead, add its limitation there in the same commit.

**The forward scorecard (`scout/forward.py`) has its own commitments**, for
the same reason — a young, sparse outcome record is where confident wrong
numbers come from:

- **The frozen unit is the company at FIRST sight** (`store.first_sightings`),
  not a run. A run is not a full ranking (TTL skips, `--min-score`), and a
  rescore must never move what Scout "said at the time". demo- and manual-
  runs are excluded: samples and hand-added companies are not catches.
- **Only matured companies count as negatives** (first seen ≥ horizon ago).
  A quiet company first seen last month is undecided, not a miss; its
  fast-raising peers are listed as early hits but kept out of every rate.
- **A raise dated at or before first sight is excluded**, never a hit.
- **Form D is the primary source.** The refresh only re-researches triaged
  companies and triage follows the score, so refresh-detected rounds inflate
  the hit rate of high scorers (and carry detection, not round, dates). They
  are opt-in (`--all-sources`), with that limitation attached.
- **Raises join on handle**, never on `Outcome.key` name slugs ("Acme" and
  "Acme Inc" are one company). Form D amendments are not new rounds.
- **Withhold, don't caveat**: below `MIN_SAMPLES_PER_GROUP` raises or
  non-raises the AUC, lift, precision/recall and median lead time are not
  computed; the report says how many more are needed and the smallest AUC
  the sample could detect. A zero top-fifth hit rate carries its rule-of-
  three bound. Every rate is a floor — a raise counts only if recorded.

---

## 12. Traps in this stack (each cost real debugging time)

**sqlite-utils**

- `db["table"]` builds a **new `Table` object on every access**. So
  `db["t"].insert(row)` followed by `db["t"].last_pk` reads a different
  object and returns `None`. Chain it: `db["t"].insert(row).last_pk`.
- `db.execute(...)` returns **raw tuples**, not dicts — `dict(row)` raises
  "cannot convert dictionary update sequence element #0". Use
  `table.rows_where(...)` when you need dicts; keep `db.execute` for
  aggregates read by index.
- A table whose rows are ordered by an **autoincrement `id` must be created
  explicitly** (`table.create({...}, pk="id", if_not_exists=True)`).
  sqlite-utils infers columns from the first inserted row, which never
  carries an id, so `order_by="id desc"` then fails with "no such column:
  id". This bit events, comments, memo_versions, jobs, schedules and
  backtests — all of them are created up front in `_ensure_*_tables`.
- A table written by **two different paths** needs its full shape declared
  up front too, or whichever writes first leaves the other's columns
  missing (`theses` is written by per-run metadata AND per-save config;
  `is_active` was read before either had run).

**Streamlit**

- The whole script re-executes on **every interaction**. Anything expensive
  must go through `st.cache_data` keyed on something that actually changes
  (`store.ledger_stamp()` — content, never the DB file mtime, which every
  triage click bumps — for store reads; the immutable report JSON for
  backtest statistics). A 480ms computation called twice per render is a full second
  of latency per click.
- `st.column_config.NumberColumn(format="%.0f%%")` expects the value
  **already scaled to 0–100**, not a 0–1 fraction.
- Widget keys must be unique across the whole app; in a 5,000-line module
  prefix them by surface (`feeddet_`, `ev_`, `sched_`).
- **Name collisions are silent.** `_initials(name, handle)` (startup avatar)
  and a new `_initials(actor)` (stance badge) simply shadowed each other at
  import. Grep before naming a helper here.
- **Widget state can only be written before the widget renders this run**
  (or in a callback). That is why routing is `_route` → applied by
  `_apply_route` at the top of the NEXT run, and why quick-find and the
  comment box are `on_change`/`on_click` callbacks.
- **`persist_state="session"` keeps a widget's value across pages** (the rail
  filters, sort, views). Seed its key in session_state rather than passing
  `default=` as well (both together warns), and reset a stored value that is
  no longer an option (`_rail_view` does) — or the widget raises.
- **A button with `help=` renders inside a tooltip wrapper**, so a
  `.stButton>button` child selector silently stops styling it. The button CSS
  uses descendant selectors (`.stButton button`) for that reason.
- **`st.cache_resource` is shared, not copied.** The workspace lives there
  for speed, so any code that changes a cached `Lead`/`LedgerEntry`/edge
  changes it for EVERY session. Copy first (`model_copy(deep=True)`), build
  new lists (`sorted()`), and let `SCOUT_CACHE_GUARD` catch what you missed.
  Key such caches on `store.db_path` too: tests run many databases in one
  process.
- **A click that writes should be a callback** (`on_click=`), not `if
  st.button(...): write; st.rerun()` — the latter runs the script twice.
  Callbacks run before the rerun with every widget's value already in
  session state (read the stage/notes/reason widgets from there), and the
  toast queue still works. A callback cannot call `st.rerun()` (it is a
  no-op there).
- **A fragment rerun runs with the GLOBALS OF THE FULL RUN that registered
  it.** Module code does not re-execute, so `pipeline`, `votes_by_handle`
  and friends still hold the state from before the click — and so does
  every helper reading them. Re-read what the fragment draws on entry
  (`global` assignments update that shared namespace) and fire queued
  toasts there (the module-level toast pop doesn't run either).
- **A fragment can't tell the page it's stale from a callback** (`st.rerun`
  is a no-op in callbacks). Set a session flag in the callback; the
  fragment body pops it and calls `st.rerun(scope="app")`, and module code
  pops it on every full run so it never leaks. Never use
  `st.rerun(scope="fragment")`: it raises in a full run — which is every
  run AppTest makes.
- **AppTest cannot exercise fragment reruns** — every `at.run()` is a full
  run. Fragment consistency is verified in a browser (Playwright on a
  seeded 600-startup DB: which clicks rerun only the cockpit, which escalate,
  and that chips, tags, counts and toasts agree afterwards).
- **`use_container_width` is deprecated** — use `width="stretch"` (buttons,
  popovers, dataframes, editors all take `width` in 1.59).
- **Turning a page block into a function changes scope:** names it assigned
  stop being module globals. Pass what another function reads as an argument
  (`_render_evidence_signals(report, evaluation, row)`), then run
  `ruff --select F821,F823` and the every-page AppTests.

**AppTest (tests/test_ui_smoke.py)**

- `at.markdown` contains expander **contents but not expander labels**.
  Assert on text inside the expander, not its title.
- Buttons are found by `.label` or `.key`; a page that renders behind a rail
  switch needs its `session_state` view key set before `at.run()`.
- Setting `at.session_state["nav"]` to a CURRENT page name routes there. An
  old name (an alias such as "Shortlist") does NOT: AppTest drops a widget
  value that isn't one of the widget's options before the script sees it.
  Route the way links do — `at.session_state["_route"] = {"page": "Shortlist"}`
  — or set the page and its view key (`"pipeline_stage"`, `"settings_view"`…).
- AppTest builds a fresh `ScriptCache` per run (re-rewriting and
  recompiling ui.py, ~260 ms each); conftest.py shares one, the way a server
  does — that halved the suite. Timings from AppTest are only meaningful with
  that patch.
- AppTest can't select dataframe rows. The Database dossier test wraps
  `streamlit.dataframe` to report a selection — copy that, don't add
  test-only plumbing to the page.
