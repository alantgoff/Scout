# Scout

A thesis-driven sourcing engine for early-stage VC. Describe an investment
thesis in plain English; Scout searches X, GitHub, Hacker News and arXiv for
companies that match it, scores them against the thesis, and drafts the
investment memo.

Every figure it reports traces to something it actually read. Where it has no
evidence it says so rather than estimating — that constraint is enforced in
code, not just asked for in a prompt.

| | |
|---|---|
| Startups in the database | **942** across 13 runs |
| Classified with a thesis-fit score | **643** |
| Strong fit (≥ 70%) | **28** |
| Adversarially audited | 43 — every one returned corrections |
| Funding rounds tagged | 17, all evidence-cited |
| Theses tracked in parallel | 4, with version history |
| X API spend | **$3.21** of a $25 grant |

```bash
git clone https://github.com/alantgoff/Scout.git scout && cd scout
./start
```

No API keys needed to look around — `./start` seeds a sample dataset and opens
the workspace at `localhost:8501`. On macOS, double-click **`Scout.command`**
in Finder instead.

### The Mac app

**[Download Scout.dmg](https://github.com/alantgoff/Scout/releases/latest/download/Scout.dmg)**
(Apple silicon, macOS 12+). It has its own window and Dock icon, and needs no
terminal, Python or uv. Drag it to Applications and open it. macOS can't verify
the app because it isn't notarized, so the first time go to **System Settings →
Privacy & Security → Open Anyway**.

Everyone who installs it gets their own private workspace; nothing is shared
between people. Keys go in **Scout → API Keys**. The database is
`~/.scout/scout.db`, the same one `./start` uses, and it is backed up to
`~/.scout/backups` before a new version first opens it. Your thesis and `.env`
live in `~/Library/Application Support/Scout` and survive updates. Runs you
start keep going if you quit; schedules need `./scout-cli worker`.

Build it yourself with `macos/build.sh`, or `macos/build.sh --install`. Every
merge to `main` publishes a new release.

---

## The six pages

In the order the work happens. Each page's views are the switch at the top of
the left rail; links from Slack open the startup they name, on the page it's
on now.

**Startups** — where you land, and where runs start. **Run scout** sources from
the free channels (GitHub, Hacker News, RSS, SEC Form D, YC, arXiv) plus X when
it's connected; **Run options** holds the source, run size, a time estimate,
an explicit spend confirmation before any paid run, and Preview / Rescore.
Progress shows live above the list, and a run goes to the worker when one is
running, so closing the tab doesn't stop it. Three views:

- **Feed** — a triage cockpit: a dense scannable list on the left, the full
  dossier on the right. Each row shows thesis fit, score, funding round,
  B2B/B2C and your partners' votes at a glance. The dossier gives you the
  product summary, an ⚠ warning first if the company was acquired or shut
  down, warm-intro paths, your vote, one-click Longlist / Pass, "How it scored"
  with every point attributed, connections, and the evidence. Filter by round,
  stage, customer type, fit or score — your filters stay put when you leave.
- **Database** — every tracked startup as a table, with editable CRM columns
  (vertical, use case, priority, your own custom fields), AI
  auto-categorisation, bulk triage, and the same dossier for the selected row.
- **Graph** — the database sideways. A live force-directed map of who
  connects to whom: companies, their backers, founders and the labs they left,
  acquirers, and the smart money watching — every edge derived from cited
  evidence, never from vibes. Click a node to trace its connections; focus on
  one company to see its two-hop neighborhood; hub tables underneath answer
  the standing questions (which backer keeps showing up, which lab the
  founders come from). The same graph answers in the terminal via
  `scout graph`.

**Pipeline** — the startups the firm decided to look at, by stage:
**Longlist** (worth a closer look) · **Shortlist** (the decision queue) ·
**In talks** (contacted, meeting, diligence) · **Allocated** (your portfolio)
· **Passed**. Same cockpit, with stage and notes in the dossier. On top, the
**partner meeting**: every startup where partners' votes split, widest split
first.

**Memos** — a 12-section first-draft investment memo per company: *Overview ·
Why now · Team · Product & differentiation · Technology & architecture ·
Traction & metrics · Competitive landscape · Market sizing · Strategic capital
& acquisition dynamics · Deal terms & ownership · Risks · Recommendation*,
opening with a TL;DR and closing with a **VERDICT: PURSUE / TRACK / PASS**,
tripwires, and first-call questions. Deep research is the default: it finds the
real company site, researches founders by name, verifies funding, and cites its
sources. A memo is only ever written when you press **Write memo** (a link
never starts one); with a worker running, it's queued so you can close the
tab. Memos are editable in place, reviewed and approved by name, versioned
(regenerating never loses an edit), and export as Markdown or styled PDF.
AI-drafted outreach sits below each one.

**Activity** — the firm's shared memory. **Feed**: every vote, comment, triage
move and memo edit, newest first, filterable by member and kind, with an
unread count in the nav. With partners in different timezones this is the
first thing you open: what happened while you were asleep. **Your taste**:
what your own votes say — the sectors and stages you actually back — and the
calls where you and the model disagreed.

**Thesis** — what Scout looks for. **Define**: write your thesis in plain
language and the strategy agent generates the whole sourcing configuration: X
query bank, bio searches, GitHub topics, an investor watchlist (handles are
existence-checked; fabrications are dropped), and scoring weights. You review
before anything saves. The thesis library lets you switch between theses
without losing either. **Tune**: every part of that configuration by hand,
each beside the measured yield of what it controls (which queries and sources
ever produced a startup you triaged). **Evidence**: whether any of this
actually works. **Forward** (the default) takes the score Scout gave each
startup the first time it saw it — under the thesis as it was that day — and
checks it against the raises recorded since (SEC Form D first-sale dates):
which startups Scout caught, how many days ahead, which raisers it
underrated, and, once enough startups have had time to raise, whether the
high scorers raised more often. Until then the rates are withheld, not
guessed. The **Backtest** scores companies using only evidence that was
public on a past date, then checks where the ones that went on to raise
actually ranked — with **Signals** (which individual signals carried the
information, with confidence intervals and a check for two signals measuring
the same thing) and **Over time** (whether a signal is wearing out). Every
report carries its own limitations — including the ones that undercut it.

**Settings** — **General**: today's spend against the daily cap, whether the
worker is alive, the readiness checks (`scout doctor`), and firm-wide
defaults. **Integrations**: Slack digests and mentions, CRM write-back, and
the phone app. **Automation**: schedules, the job queue, and the worker.
Momentum signals decay in days, so the run that matters is the one nobody had
to remember. `scout worker --bootstrap` sets up the daily rhythm: a sourcing
run at 06:00, an unlinked-lead resolve at 06:30 (turns the headlines and
launches the run could not key to a company into scored startups), a
tracked-company refresh at 06:45 (re-researches the longlisted+ companies
whose facts are oldest — raises, acquisitions, shutdowns land in the feed),
the digest at 07:30 and the phone app at 07:45. The whole day is bounded by
one spend envelope (`DAILY_SPEND_CAP_USD`, default $1): heuristics, caches and
free scraping always run; paid Claude/X calls stop when the envelope is spent
and resume tomorrow. **Workspace**: members and their roles, who may sign in,
your firm's network for warm intros, and your own Slack ID.

## How it works

```
DISCOVER            SCORE                      DECIDE
X search queries    11 deterministic signals    Longlist / Shortlist / Pass
bio search       →  + Claude classification  → Memo
GitHub topics       + adversarial audit        Outreach
Hacker News         + thesis fit
arXiv papers
RSS / Atom feeds
SEC Form D filings
YC directory
investor follows
```

A run sources candidate accounts, folds a founder and their company account
into one entry — and lands every source's sighting of one company on one row,
whatever key it arrived under (an X handle from search, a domain from a feed
or a Show HN, a GitHub org), so a company seen three ways is one lead with
three corroborating sources, not three leads. Signals with no company key at
all — a funding headline on a publisher's site — are resolved into leads the
same morning (`scout resolve`). And every US private raise files an SEC Form
D within 15 days — issuer, amount sold, first-sale date, named officers — so
the `sec` source reads new filings daily: one that names a company already
tracked attaches to it (feed, digest, card, and a real round date for the
backtest); a startup-shaped one nobody has heard of goes to the resolver.
YC's directory (a public static mirror, rebuilt daily) supplies every
new-batch company with its domain and one-liner — launched and seed-funded
by definition, on-thesis ones become leads the day the batch starts.
Each lead is then scored on three components:

- **Quality** — a readiness scorecard (B2B or B2C rubric), criteria scored 1–3
  from cited evidence only, rolled up 0–100
- **Fit** — how squarely the *product* matches your thesis, 0–1
- **Signal** — momentum: investor follow-graph convergence, bio changes,
  departure language, launch traction, GitHub star velocity (stars the
  discovery repo gained this week — the launch that landed), and a change of
  published affiliation
  — a researcher whose next paper carries a different lab has usually left
  months before any bio says so

These blend (currently 35 / 50 / 15 — fit outweighs quality deliberately, so a
well-built off-thesis company can't outrank an on-thesis one), then pass
through multipliers for classifier confidence, evidence grounding, and stage
match, and by the **entry window**: a company that already announced a Series A
or later, was acquired, or has a widely followed company account ranks lower.
That is the **early track** (pre-seed and seed). The **growth track** (Series B
and C) has its own rules: being known or already funded costs nothing, founder
signals barely count, and quality counts for more. A company ranks lower there
if it is past Series C or raised in the last six months. A company is in growth
when its last announced round is a Series A or later, or when it is scaling with
no round on file. The two are listed separately everywhere: `scout early`,
`scout growth`, and the feed's Early and Growth views. Choose which to run with
`tracks` in `thesis.yaml` or under Thesis → Tune → Targeting.

Before the ranking is final, Scout searches for rounds the top leads have
already announced (up to 8 per run, within the daily cap). An unknown round is
never penalised. A second adversarial pass audits the top verdicts against their own
evidence and corrects what the first pass overstated.

Runs are incremental: everything fetched is cached, and accounts scored within
the last 7 days are skipped, so re-running while you tune a thesis is fast and
mostly free.

## Why it's built this way

**Evidence or nothing.** An LLM asked for a competitor's funding round will
produce one — plausible, specific, often a year stale, and indistinguishable
from a real one. A live run tagged Perplexity "Series C+" off a bio reading
*"Everything is Computer."* Rounds without a cited source are now discarded by
a model validator, and the memo prompt bans recalled figures and
citation-shaped phrases (*"per analyst estimates"*) at every research depth.

**A thesis is an object, not a config file.** Identity is kept separate from
version, so editing weights bumps the version while the thesis stays itself.
Scores name their origin ("Scored against Novel Architectures · v3"), changing
a thesis marks old scores stale rather than silently reinterpreting them, and
previous verdicts are archived — so "0.20 under Edge AI, 0.75 under Novel
Architectures" stays answerable.

**Cost is a correctness problem.** The X API is pay-per-use against a fixed
grant. The guard pre-checks worst-case cost before each request, never retries
anything that may already have been billed, and buys breadth through many
narrow queries rather than one deep page — worst case per run fell from $30 to
$3.60, measured actual $1.55.

## Configuration

Two files, both editable in the UI:

- **`thesis.yaml`** — the thesis statement, target stages, keywords, sectors,
  disqualifiers, signal weights, scorecard weights, and scoring parameters
- **`seeds.yaml`** — the X query bank (departure / stealth-intent / hiring /
  launch), bio searches, investor watchlist, GitHub topics

Optional keys in `.env`: `ANTHROPIC_API_KEY` (classification and memos —
without it, heuristics-only), `TW_COOKIES` (free X scraping),
`X_BEARER_TOKEN` + `XAPI_SPEND_CAP_USD` (paid X API), `GITHUB_TOKEN`
(raises GitHub's rate limit from 60/hr to 5,000).

## CLI

```
run          Full pipeline → out/leads_*.csv + report_*.md
  --source twscrape|xapi|free
                           X scraping (default), the paid X API, or no X at
                           all. Without TW_COOKIES (or if X fails mid-run) the
                           default falls back to the free sources — GitHub,
                           HN, RSS, SEC, YC, arXiv — so the daily run still
                           sources. Only an explicit --source xapi fails hard.
  --max-accounts N · --min-score N · --ttl-days N

reclassify   Re-score without discovery — no X spend, cache-first
  --all                    every startup in the ledger
  --stale-only             only those scored under an older thesis version

refresh      Re-research the tracked companies whose facts are oldest —
             the daily watch on longlisted+ companies for raises,
             acquisitions and shutdowns. A newly-cited round is captured as
             a backtest OUTCOME automatically (see hindsight) and alerted
             in the digest. Rotating and budget-gated: a fixed
             daily allowance (SCAN_REFRESH_PER_DAY) sweeps the whole
             tracked list on a cycle, and the pass stops mid-list when
             today's spend envelope (DAILY_SPEND_CAP_USD) runs out.
  --limit N · --handle <one company now>

add <domain>   Add ONE company by domain; the system fills in the rest.
             Crawls the site, then researches the company live — name, X
             handle, GitHub org, founders, HQ, founding year, funding, and
             whether it is still independent — and runs the SAME classifier
             and scorer every discovered lead goes through.
  --status longlisted      where to track it (default: longlisted)
  --url · --name · --bio · --note
  --no-research            skip the live research
  --no-classify            record only what you typed, grounded "manual"
  --force                  add it even if no company is found at the domain

resolve      Turn the signals discovery could not key to a company — a
             funding headline on a publisher's site, a Show HN linking to a
             demo video, an SEC Form D issuer — into scored leads. Free move first (the article's
             own outbound links, matched against the name), then one small
             web-search call; then the SAME path `add <domain>` takes. A
             headline about a company already tracked lands on that row and
             its cited round is captured as an outcome. Each unlinked lead
             is attempted once and stamped with what it became. Budget-gated
             (SCAN_RESOLVE_PER_DAY, DAILY_SPEND_CAP_USD); runs daily at 06:30.
  --limit N

merge <dup> <keep>   Fold one company's records into another's — the manual
             fix for a duplicate (the same company keyed by its X handle and
             by a slug from its domain). Every table follows; where both hold
             one unique thing (a status, a person's vote) the kept row wins.

thesis       list · show <id> · new <name> · use <id> · clone <id> <name> · archive <id>
source       Discovery preview — raw accounts per strategy, no scoring or cost
inspect <handle>   Score one account, print the per-signal breakdown
verify       Hydrate the shortlist with fresh paid X data and re-score
graph        The knowledge graph: cross-links derived from evidence the
             pipeline already collected. Summary view (top investors by
             portfolio-in-database, labs by founder alumni, acquirers,
             watchers) or `scout graph <name>` for one node's connections
             and the companies it shares a backer with.
publish      Render docs/ as a read-only phone app — Startups (search/sort/
             filters), Funnel, Graph, Alerts, offline via a service worker.
             Lead data only; never notes, votes, spend, secrets or config.
             The worker runs it every morning at 07:45 (--auto).
  --push                   commit docs/ and push to DIGEST_REPO (GitHub Pages)
  --vercel                 deploy docs/ to Vercel — password-protected via
                           the bundled middleware (DIGEST_PASSWORD)
  --auto                   push and/or deploy wherever configured
early        Who to meet before anyone else: startups ranked by how early they
             are and how much has just changed around them (a bio that stopped
             naming OpenAI, new investor follows), not by how proven they
             look. Reads stored data, costs nothing. Also a feed sort.
  --limit N
budget       Today's spend envelope + Claude and X API ledgers
intros [company]   Warm-intro paths: who in your network connects to a
             company. Graded by who you'd ask — ●●● your firm already backs
             it, or its founder is someone you backed or know; ●●○ its
             investor co-invested with you or is a fund you know, or you've
             met its founder on another deal; ●○○ a founder shares a lab
             with someone you know. Every path is two cited facts meeting
             in the knowledge graph. No argument: every company, warmest
             first. Also on each startup's detail pane and card, and as a
             feed sort.
network      Who the firm knows. Derived from the pipeline (portfolio =
             Allocated, companies in conversation, and every co-investor on
             a portfolio company) plus two lists for what Scout can't see.
             Firm-private — never published.
  --investors "Accel, Index"   funds and angels you know
  --people "Jane Doe (@jane)"  people who'd make an intro
yield        Which discovery sources and X queries produce companies you
             triage: per source, companies scored, triaged, and triaged
             companies NO other source found — what switching it off would
             lose. Also on Thesis → Tune; the strategy agent reads it.
doctor       Is this installation ready to source? Keys, X cookies, thesis
             and seeds, database, worker and schedules, then a probe of every
             host the config would use — from this machine, with the real
             SEC User-Agent and GitHub token. Every problem comes with its
             fix; exits 1 when something blocks the daily scan. Spends
             nothing. Also under Settings → General.
  --offline                skip the network probes
demo         $0 offline end-to-end test
ui           Launch the workspace

migrate      Adopt a single-user database into the multi-member schema
  --owner you@firm.com     attribute existing judgments, snapshot memos,
                           import past triage as votes. Idempotent.

worker       Run the background worker: schedules fire, queued jobs execute
  --bootstrap              create the default daily schedules: sourcing run
                           (06:00), unlinked-lead resolve (06:30), tracked
                           refresh (06:45), digest (07:30), phone app
                           publish (07:45)
  --once                   drain the queue and exit (for cron)
jobs         Queue state · --enqueue <kind> · --cancel <id>
schedule     --list · --add <kind> --at 06:00 --weekdays --tz Europe/London
digest       Post the Slack digest now (the scheduled one runs via the worker)
memo <handle>  Write one memo headlessly · --depth quick|standard|deep

forward      Did Scout catch them at the time? Each startup at its FIRST
             score, against the raises recorded since (Form D first-sale
             dates): catches, days ahead, underrated raisers, and — once
             enough startups have matured — AUC and lift, withheld until
             then. --horizon (180) --all-sources --json
hindsight    Backtest the scorer against companies that went on to raise.
             Auto-captured rounds from `scout refresh` merge in by
             themselves (curated YAML wins collisions); controls stay
             hand-curated — automation can't prove a negative.
  --outcomes outcomes.yaml   companies that raised, plus controls that did not
  --cutoff 2025-02-01        score only evidence public on that date
  --sweep 3                  three cutoffs six months apart, for signal decay
  --suggest-weights          propose weights from the measured predictive power
  --blinded                  re-score with names redacted, to measure how much
                             the model is recognising rather than judging
```

Use `./scout-cli <cmd>`. On macOS, uv marks `.venv` hidden and CPython then
skips the editable-install `.pth`, which breaks the bare `scout` command;
`./scout-cli` runs `python -m scout.cli` and is immune.

## Running it for a firm

Scout is one shared instance, not a copy per person: partners sign in with
Google, vote and comment on the same startups, and a worker sources on a
schedule so momentum signals get caught while they are still fresh.

```bash
scout doctor                            # is it ready? what to fix, in order
scout migrate --owner you@firm.com      # adopt an existing single-user database
scout worker --bootstrap --once         # create the default schedules
scout worker                            # run them (systemd unit in deploy/)
```

[`deploy/`](deploy/) has the whole kit — systemd units, Caddy for TLS, and
litestream for continuous backup to object storage. One small VM is enough;
SQLite in WAL mode handles a firm's concurrency comfortably, and the database
is a single file you can copy.

### Self-hosting with Docker

For a firm that won't put deal flow on someone else's server, the same stack
ships as one Docker Compose project — workspace, worker, and optional TLS and
backup — on any machine you control:

```bash
cp deploy/docker/scout.env.example scout.env   # add ANTHROPIC_API_KEY, SEC_USER_AGENT
docker compose up -d                           # http://localhost:8501
docker compose exec worker scout doctor
docker compose --profile tls --profile backup up -d   # HTTPS + continuous backup
```

Everything the firm owns — database, thesis, seeds, logs — lives in one
volume, so upgrades (`git pull && docker compose up -d --build`) never touch
it. The workspace binds to localhost, and refuses to start anywhere wider
without Google sign-in configured. Guide:
[`deploy/docker/README.md`](deploy/docker/README.md).

### CRM write-back

The startups you pursue land in your CRM — **Attio** or **Affinity**, either
or both — so sourcing doesn't end in a second system nobody opens:

```bash
# in .env / scout.env
ATTIO_API_KEY=...        ATTIO_LIST=dealflow          # list id or API slug
AFFINITY_API_KEY=...     AFFINITY_LIST_ID=12345       # an organization list

scout doctor             # checks the key and that the list holds companies
scout crm status         # what's connected, linked, waiting, failed
scout crm sync           # push everything at or past the threshold
scout crm push acme_ai   # one company, now, whatever its status
```

A startup reaching the threshold (Shortlisted by default; Settings → Integrations or
`scout crm config --threshold`) is written as: the company record **matched
by domain** — an existing record is linked, never overwritten, and only
empty fields are filled — an entry on your list, a *Sourced by Scout* note
(what it is, why it surfaced, the score, the evidenced facts, a link back),
and the investment memo as a note whenever it changes. Triage moves queue
the push for the worker, so a click never waits on the CRM; a sync over an
unchanged pipeline makes no API calls. Votes and comments are never sent,
nothing is ever deleted, and Allocated (portfolio) companies are never
pushed automatically — they are already in your CRM. A startup without a
company domain is skipped and says why: a record keyed by a guessed name is
a duplicate waiting to happen.

### The phone app on Vercel

The workspace (Streamlit, the worker, SQLite) is a long-running process and
belongs on that VM. The **phone app** `scout publish` renders is static, and
Vercel is the better host for it than GitHub Pages: a custom domain, and —
the part that matters for a deal-flow digest — a password. `scout publish`
writes the Vercel files into `docs/` alongside the app (`vercel.json`,
`middleware.js`, `robots.txt`; inert on Pages), so:

```bash
npm i -g vercel
scout publish                 # render docs/
cd docs && vercel link        # once: create/attach the Vercel project
cd .. && scout publish --vercel
```

Then in the Vercel project → Settings → Environment Variables set
`DIGEST_PASSWORD`. Until it is set the app is open; once set, every request
except the manifest and icon needs the password (HTTP Basic auth, in the
Edge Middleware — the files are never served without it). For the worker
to deploy every morning, set `VERCEL_TOKEN` in `scout.env`; `publish --auto`
deploys to whatever is configured and only renders when nothing is.
Alternatively connect the `DIGEST_REPO` checkout to Vercel's Git integration
(framework: Other, no build command) and `--push` deploys by itself.

To run the backtest, describe the companies you want to test against in an
outcomes file — see [`outcomes.example.yaml`](outcomes.example.yaml). It needs
both companies that raised **and** controls that did not: recall on its own
proves nothing, because a scorer that rates everyone 90 recalls everything.
The most persuasive version is a firm's own history — the ones you passed on,
and a few you correctly skipped.

## Known limitations

- **ToS risk:** scraping X via twscrape violates X's Terms of Service. Use a
  burner account.
- **arXiv affiliation coverage is partial.** `lab_departure` reads an
  author's stated affiliation across papers, but arXiv makes that field
  optional and it is often absent. A gap is treated as unknown, so the
  signal under-fires: real departures are missed, but the ones it reports
  are evidenced.
- **Paper authors are matched by name**, the only identifier arXiv gives.
  The key deliberately under-merges, so a researcher who changes how their
  name is written splits into two records rather than two people fusing into
  one. The signal quotes its evidence so either case is visible.
- **The follow-graph signal is twscrape-only** — via the official API it always
  scores 0, as engagement operators (`min_faves:`) are also unsupported there
  and get stripped.
- **Stealth companies are less legible, and the score is built for it.**
  Classifier confidence averages 0.57 on stealth companies against 0.83–0.93
  on launched ones, despite the highest thesis fit. Confidence therefore
  discounts only the model's own judgments and what an account says about
  itself — not independent evidence such as an investor following or a
  researcher's affiliation changing. A stealth company that makes no product
  claim is spared the ungrounded penalty only when something independent has
  changed around it; pedigree plus a bio keyword never qualifies. Thin
  evidence still ranks low — it just isn't penalised twice.
- **X API cost constants are unverified.** Spend figures derive from hardcoded
  per-read prices, never reconciled against X's actual rate card.
- **Without `ANTHROPIC_API_KEY`** you get heuristics-only ranking: no
  stage/sector/summary enrichment, and memos fall back to a data-only skeleton.
- **The backtest cannot prove what people will read it as proving.** Evidence
  is rewound to the cutoff, but the thesis and weights applied are today's —
  written by people who already know which companies raised. So it supports
  "would today's thesis have ranked these highly given only past evidence",
  not "would Scout have caught them at the time". Only running a frozen thesis
  forward settles the second — the forward scorecard does that, but it needs
  months of runs and recorded raises before it can show a rate. Outcomes and controls are also chosen by hand,
  and X history cannot be reconstructed at all, so every figure is a floor
  with a selection bias on top. Each report states all of this itself; the
  Thesis → Evidence will not show a number without them.

---

> **Working on the code?** [`AGENTS.md`](AGENTS.md) is the map — architecture,
> data flow, invariants, and the gotchas that will bite you.
