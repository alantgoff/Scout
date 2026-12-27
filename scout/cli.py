"""Typer CLI entrypoint — orchestration only; all logic lives in the modules."""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Annotated
from urllib.parse import urlparse

import typer
import yaml
from pydantic import ValidationError
from rich import box
from rich.console import Console
from rich.progress import Progress
from rich.table import Table
from rich.progress_bar import ProgressBar
from rich.table import Table

from scout.config import (
    Seeds,
    Settings,
    Thesis,
    ensure_thesis_id,
    load_seeds,
    load_thesis,
    save_thesis,
    slugify,
    switch_thesis,
    thesis_version,
)
# `thesis_path` is a local variable name throughout this module (the --thesis
# option); alias the library-path helper so the two can never shadow.
from scout.config import thesis_path as thesis_library_path
import anthropic

from scout import agents, web
from scout.agents import check_funding
from scout.companies import display_name
from scout.export import print_top_table, write_csv, write_markdown
from scout.ingest.base import DiscoverySource, SourceAdapter
from scout.ingest.arxiv_src import normalize_author
from scout.ingest.xapi_src import BudgetExceededError
from scout.models import (
    COMPANY_STATUS_LABELS,
    FUNDING_STAGE_LABELS,
    Account,
    Lead,
    LLMVerdict,
    Signal,
    SitePage,
    Tweet,
    UnlinkedLead,
)
from scout.score import score_breakdown, score_leads
from scout.tracks import growth_hint, take_per_track
from scout.signals.heuristics import (
    employer_left,
    intent_appeared,
    relevance,
    run_heuristics,
    target_orgs,
    verdict_disqualified,
)
from scout.signals.llm import classify, verify_leads
from scout.status import STATUS_LABELS
from scout.store import Store

app = typer.Typer(
    help="scout — lightweight Twitter/X founder-sourcing engine.",
    no_args_is_help=True,
    add_completion=False,
)
console = Console()


def _open_store(settings: Settings, actor: str = "system:cli") -> Store:
    """The CLI's Store: bound to a machine actor and with the firm's DB-held
    runtime knobs overlaid onto settings (spend cap, model, run sizes — the
    knobs the UI's Settings page edits for everyone).

    SCOUT_ACTOR (set by the UI when it launches a run on a member's behalf)
    wins over the default, so subprocess runs stay attributed to the human
    who asked for them."""
    store = Store(settings.db_path, actor=os.environ.get("SCOUT_ACTOR") or actor)
    store.apply_settings_overrides(settings)
    return store


class Source(str, Enum):
    twscrape = "twscrape"
    xapi = "xapi"
    # No X at all: the free discovery sources (GitHub, HN, RSS, SEC, YC,
    # arXiv) and the classifier. What `run` falls back to when X cookies are
    # missing, so a machine without them still sources every morning.
    free = "free"


class ExportFormat(str, Enum):
    md = "md"
    csv = "csv"
    both = "both"


# --------------------------------------------------------------------- helpers


def _build_adapter(source: Source, settings: Settings, store: Store) -> SourceAdapter:
    # Imported lazily so one adapter's missing extras never break the other path.
    if source is Source.free:
        raise RuntimeError("the free sources cannot fetch X accounts — use "
                           "--source twscrape (cookies) or xapi (paid).")
    if source is Source.xapi:
        from scout.ingest.xapi_src import XApiSource

        return XApiSource(settings, store)
    from scout.ingest.twscrape_src import TwscrapeSource

    return TwscrapeSource(settings, store)


def _load_thesis_or_exit(path: Path) -> Thesis:
    try:
        return load_thesis(path)
    except FileNotFoundError:
        console.print(f"[red]Thesis file not found:[/red] {path}")
        raise typer.Exit(1) from None
    except (yaml.YAMLError, ValidationError) as exc:
        console.print(f"[red]Could not parse {path}:[/red] {exc}")
        raise typer.Exit(1) from None


def _resolve_seeds(store: Store, path: Path, thesis_id: str = "") -> Seeds:
    """Sourcing config for the resolved thesis, falling back to seeds.yaml.

    Kept next to the thesis resolver because they answer one question: a
    thesis says what to look for, its seeds say where. Resolving them
    separately is how a run ends up sourcing the previous thesis's queries.
    """
    from scout import theses as theses_mod

    try:
        return theses_mod.resolve_seeds(
            store, thesis_id=thesis_id or None, seeds_path=path)
    except (yaml.YAMLError, ValidationError) as exc:
        console.print(f"[red]Could not parse the seeds:[/] {exc}")
        raise typer.Exit(1) from None


def _resolve_thesis_or_exit(
    store: Store, path: Path, thesis_id: str = ""
) -> Thesis:
    """The thesis this invocation should use.

    An explicit --thesis-id wins; otherwise the firm's workspace default
    from the database; otherwise the file. That order is what makes a
    scheduled run correct: unattended work must source against the thesis
    the firm chose, not against whichever one a partner happened to leave in
    thesis.yaml.
    """
    from scout import theses as theses_mod

    try:
        thesis = theses_mod.resolve(store, thesis_id=thesis_id or None, path=path)
    except FileNotFoundError:
        console.print(f"[red]Thesis file not found:[/red] {path}")
        raise typer.Exit(1) from None
    except (yaml.YAMLError, ValidationError) as exc:
        console.print(f"[red]Could not parse the thesis:[/red] {exc}")
        raise typer.Exit(1) from None
    if thesis_id and ensure_thesis_id(thesis) != slugify(thesis_id):
        console.print(f"[red]No thesis {thesis_id!r}[/] — list them with "
                      "`scout thesis --list`.")
        raise typer.Exit(1)
    return thesis


def _load_seeds_or_exit(path: Path) -> Seeds:
    try:
        return load_seeds(path)
    except FileNotFoundError:
        console.print(f"[red]Seeds file not found:[/red] {path}")
        raise typer.Exit(1) from None
    except (yaml.YAMLError, ValidationError) as exc:
        console.print(f"[red]Could not parse {path}:[/red] {exc}")
        raise typer.Exit(1) from None


def _load_seeds_or_default(path: Path = Path("seeds.yaml")) -> Seeds:
    """Best-effort seeds load for run provenance (verify/demo don't need seeds
    to work, but the strategy fingerprint wants the full config)."""
    try:
        return load_seeds(path)
    except Exception:
        return Seeds()


def _record_run(
    store: Store, run_id: str, source_name: str, thesis: Thesis, seeds: Seeds
) -> None:
    """Stamp run provenance: which thesis, at which version, produced this run.

    Registering the thesis here (rather than in a separate bookkeeping step)
    keeps the registry correct for free — every run declares the identity and
    version it ran under, which is what later makes staleness computable.
    """
    thesis_id = ensure_thesis_id(thesis)
    version = thesis_version(thesis, seeds)
    store.adopt_history(thesis_id, thesis.thesis)
    store.upsert_thesis(
        thesis_id,
        name=thesis.name or thesis_id,
        statement=thesis.thesis,
        version=version,
        make_active=True,
    )
    store.record_run(
        run_id,
        source=source_name,
        strategy_hash=version,
        thesis_statement=thesis.thesis,
        thesis_id=thesis_id,
        thesis_version=version,
        config_json=json.dumps(
            {
                "thesis": thesis.model_dump(mode="json"),
                "seeds": seeds.model_dump(mode="json"),
            },
            sort_keys=True,
        ),
    )


def _thesis_banner(thesis: Thesis, seeds: Seeds, store: Store) -> str:
    """`Novel Architectures · v3` — the header line for run/reclassify."""
    thesis_id = ensure_thesis_id(thesis)
    version = thesis_version(thesis, seeds)
    history = store.thesis_version_history(thesis_id)
    n = next((h["n"] for h in history if h["version"] == version), len(history) + 1)
    return f"{thesis.name or thesis_id} · v{n}"


async def _fetch_tweets(
    adapter: SourceAdapter,
    accounts: list[Account],
    limit: int,
    concurrency: int = 1,
    time_budget_s: float | None = None,
    store: Store | None = None,
) -> dict[str, list[Tweet]]:
    """Fetch recent tweets per account.

    Free adapters (parallel_safe) fan out under a semaphore — the single
    biggest wall-clock win on large runs — under an optional wall-clock
    budget: X rate-limits user timelines to ~50 reads per 15-minute window
    per account, and twscrape sleeps through the window. When the budget
    expires (or a call is cut short), remaining accounts fall back to the
    store's cached tweets from earlier runs instead of waiting. Callers
    should pass accounts strongest-first so the budget goes to the leads
    that matter. Paid adapters stay strictly sequential (and unbudgeted —
    the $ guard governs them) so the spend pre-check cannot be raced.
    """
    tweets_by_handle: dict[str, list[Tweet]] = {}
    fetched_n = 0
    last_scan_tick = 0.0

    def _scan_tick() -> None:
        # Store heartbeat for the UI progress bar — throttled to ~1 write/s.
        nonlocal fetched_n, last_scan_tick
        fetched_n += 1
        if store is None:
            return
        now = time.monotonic()
        if now - last_scan_tick >= 1.0 or fetched_n == len(accounts):
            last_scan_tick = now
            store.scan_update("fetching timelines",
                              f"{fetched_n}/{len(accounts)} timelines fetched",
                              done=fetched_n, total=len(accounts), unit="items")

    with Progress(console=console, transient=True) as progress:
        task = progress.add_task("Fetching tweets...", total=len(accounts))

        if adapter.parallel_safe and concurrency > 1 and len(accounts) > 1:
            semaphore = asyncio.Semaphore(concurrency)
            deadline = (
                time.monotonic() + time_budget_s if time_budget_s is not None else None
            )
            budget_announced = False

            def cached(account: Account) -> list[Tweet]:
                return store.get_tweets(account.id, limit) if store is not None else []

            def announce_budget() -> None:
                nonlocal budget_announced
                if not budget_announced:
                    budget_announced = True
                    console.print(
                        "[yellow]tweet-fetch time budget reached — using cached "
                        "tweets for the remaining accounts.[/yellow]"
                    )

            async def fetch_one(account: Account) -> None:
                async with semaphore:
                    remaining = (
                        deadline - time.monotonic() if deadline is not None else None
                    )
                    if remaining is not None and remaining <= 0:
                        announce_budget()
                        tweets_by_handle[account.handle] = cached(account)
                        progress.advance(task)
                        _scan_tick()
                        return
                    try:
                        coro = adapter.fetch_tweets(account, limit=limit)
                        tweets_by_handle[account.handle] = (
                            await asyncio.wait_for(coro, timeout=remaining)
                            if remaining is not None
                            else await coro
                        )
                    except (TimeoutError, asyncio.TimeoutError):
                        announce_budget()
                        tweets_by_handle[account.handle] = cached(account)
                    except Exception as exc:
                        console.print(
                            f"[yellow]tweet fetch failed for @{account.handle} "
                            f"({exc}) — using cached/bio signals only.[/yellow]"
                        )
                        tweets_by_handle[account.handle] = cached(account)
                    progress.advance(task)
                    _scan_tick()

            await asyncio.gather(*(fetch_one(a) for a in accounts))
            return tweets_by_handle

        for account in accounts:
            try:
                tweets_by_handle[account.handle] = await adapter.fetch_tweets(
                    account, limit=limit
                )
            except BudgetExceededError:
                console.print(
                    "[yellow]X API budget reached — scoring what we have "
                    "(skipping remaining tweet fetches).[/yellow]"
                )
                break
            except Exception as exc:
                console.print(
                    f"[yellow]tweet fetch failed for @{account.handle} "
                    f"({exc}) — scoring on bio signals only.[/yellow]"
                )
                tweets_by_handle[account.handle] = []
            progress.advance(task)
            _scan_tick()
    return tweets_by_handle


def _print_budget_line(store: Store, settings: Settings) -> None:
    console.print(
        f"X API spend: [bold]${store.xapi_spend_usd():.2f}[/bold] of "
        f"${settings.xapi_spend_cap_usd:.2f} cap"
    )


def _enrich_accounts(
    accounts: list[Account], store: Store, thesis: Thesis, settings: Settings
) -> None:
    """Fill enrichment fields from store history (in place):
    bio_changed (bio snapshot diff) and recent_followed_by (follow-edge diff)."""
    # One batched recency query for every account, instead of a follow-edge
    # scan per account (recent_watchers_map keys are lowercased followees).
    recent_map = store.recent_watchers_map(settings.recent_follow_days)
    # One batched query for published-affiliation changes, same shape as the
    # follow-edge map above — arXiv history is per-author, and scanning it
    # per account would be O(accounts x papers).
    moved_map = {m["author_key"]: m for m in store.authors_who_moved()}
    for account in accounts:
        previous_bio = store.record_bio(account.handle, account.bio)
        account.bio_changed = intent_appeared(previous_bio, account.bio, thesis)
        account.left_employer = employer_left(previous_bio, account.bio, thesis)
        account.recent_followed_by = recent_map.get(
            account.handle.lstrip("@").lower(), []
        )
        # Matching a lead to a paper author is by name — the only identifier
        # arXiv gives. `normalize_author` under-merges on purpose, so this
        # misses more than it invents.
        if account.name:
            move = moved_map.get(normalize_author(account.name))
            if move:
                account.lab_move = f"{move['from']} → {move['to']}"
    # Star velocity: the discovery repo's growth over the signal window,
    # from the snapshots the GitHub source records each run. One batched
    # query; a repo seen once has no baseline and stays 0.
    deltas = store.star_deltas(thesis.signal_params.star_velocity_window_days)
    if deltas:
        for account in accounts:
            if account.github_repo:
                account.star_velocity = max(deltas.get(account.github_repo.rstrip("/"), 0), 0)


def _discovery_sources(
    names: set[str], settings: Settings, store: Store
) -> list[DiscoverySource]:
    sources: list[DiscoverySource] = []
    if "github" in names:
        from scout.ingest.github_src import GitHubSource

        sources.append(GitHubSource(settings, store))
    if "hn" in names:
        from scout.ingest.hn_src import HackerNewsSource

        sources.append(HackerNewsSource(settings, store))
    if "arxiv" in names:
        from scout.ingest.arxiv_src import ArxivSource

        sources.append(ArxivSource(settings, store))
    if "rss" in names:
        from scout.ingest.rss_src import RSSSource

        sources.append(RSSSource(settings, store))
    if "sec" in names:
        from scout.ingest.sec_src import SECSource

        sources.append(SECSource(settings, store))
    if "yc" in names:
        from scout.ingest.yc_src import YCSource

        sources.append(YCSource(settings, store))
    return sources


def _run_discovery(
    names: set[str],
    seeds: Seeds,
    thesis: Thesis,
    settings: Settings,
    store: Store,
) -> tuple[list[Account], list[UnlinkedLead]]:
    """Run free supplementary discovery sources; failures never abort a run."""
    accounts: list[Account] = []
    unlinked: list[UnlinkedLead] = []
    for src in _discovery_sources(names, settings, store):
        try:
            with console.status(f"Discovering via {src.name}..."):
                found, missing = asyncio.run(src.discover(seeds, thesis))
            accounts.extend(found)
            unlinked.extend(missing)
        except Exception as exc:
            console.print(f"[yellow]{src.name} discovery failed ({exc}) — skipped.[/]")
    return accounts, unlinked


def _drop_product_disqualified(leads: list[Lead], thesis: Thesis) -> list[Lead]:
    """Drop leads the classified product disqualifies (thesis.
    product_disqualifiers), reporting what went and why.

    Belongs everywhere a verdict is produced — `run` and `reclassify` both —
    or reclassifying would quietly resurrect the crypto companies the run had
    already dropped. Call it BEFORE the audit so a dropped lead never costs an
    audit call.
    """
    hits = [(x, term) for x in leads if (term := verdict_disqualified(x.llm, thesis))]
    if not hits:
        return leads
    shown = ", ".join(f"@{x.account.handle} ({term})" for x, term in hits[:4])
    console.print(
        f"Dropped [bold]{len(hits)}[/bold] disqualified on the classified "
        f"product: {shown}{'…' if len(hits) > 4 else ''}."
    )
    dropped = {x.account.handle for x, _ in hits}
    return [x for x in leads if x.account.handle not in dropped]


def _rank_candidates(
    leads: list[Lead], thesis: Thesis, cap: int
) -> tuple[list[Lead], int]:
    """Leads worth Claude tokens, ranked by deterministic pre-score and
    capped. Returns (candidates, skipped_count). Pure — unit-tested.

    Signal-bearing leads rank first. Search-sourced leads with NO signal
    follow, because the deterministic signals describe a FOUNDER account —
    bio_intent reads a personal bio, departure_signal wants an ex-employer,
    smart_money_follow wants investors following a person — and the query
    bank now hunts COMPANY accounts, which fire none of them. A company
    posting "we're hiring ML engineers" from a bio-less account scores zero
    signals and is not thereby uninteresting: @BiggerMax19 (no bio, 0
    followers) classified at thesis fit 0.70 once it finally reached Claude.

    They are also already paid for. A search-sourced account cost a post
    read plus a user read to discover, and the query that surfaced it
    already encoded the thesis; dropping it before classification spends
    that money for nothing. Discovery-sourced (github/hn) leads without a
    signal stay excluded — those arrive in bulk and cost nothing to skip.
    (Domain-keyed companies from RSS/YC/HN/GitHub are never in that group:
    any company website fires builder_evidence, so they rank as
    signal-bearing.)
    """
    # Most candidates carry one minor signal and tie, so what the bio is
    # about decides who gets the limited classification slots.
    def pre_score(lead: Lead) -> tuple[float, float]:
        about = f"{lead.account.name} {lead.account.bio}"
        return -score_breakdown(lead, thesis)[0][1], -relevance(about, thesis)

    with_signals = sorted((x for x in leads if x.signals_hit), key=pre_score)
    # The paid adapter tags "search"; twscrape tags "search:<category>".
    # Matching only the former silently dropped the free query bank's
    # signal-less company accounts — the exact case this tier exists for.
    search_signalless = sorted(
        (x for x in leads
         if not x.signals_hit and x.account.source.split(":", 1)[0] == "search"),
        key=pre_score,
    )
    ordered = with_signals + search_signalless
    if "growth" in thesis.tracks:
        # Every signal above describes a founder starting out, so a company
        # found by a growth query always lost its place. A quarter of the
        # slots is theirs, when there are enough of them.
        reserved = [x for x in ordered if growth_hint(x.account)][: cap // 4]
        held = {id(x) for x in reserved}
        rest = [x for x in ordered if id(x) not in held][: max(cap - len(reserved), 0)]
        kept = held | {id(x) for x in rest}
        return [x for x in ordered if id(x) in kept], max(len(ordered) - cap, 0)
    return ordered[:cap], max(len(ordered) - cap, 0)


def _fetch_candidate_sites(
    candidates: list[tuple[Account, list[Tweet]]],
    settings: Settings,
    store: Store,
) -> dict[str, SitePage]:
    """Lowercased handle → the candidate's company website, fetched — so the
    classifier grounds "what do they build" in real product copy instead of
    the founder's bio. Cache-first (websites table, TTL); failures are
    negative-cached AND returned so the prompt can say 'unreachable'."""
    targets: dict[str, str] = {}  # normalized root URL -> original URL
    by_handle: dict[str, str] = {}
    for account, _tweets in candidates:
        normalized = web.normalize_site_url(account.website)
        if normalized is None:
            continue
        targets.setdefault(normalized, account.website or "")
        by_handle[account.handle.lower()] = normalized
    if not targets:
        return {}
    urls = list(targets)
    console.print(f"Reading [bold]{len(urls)}[/bold] company websites...")
    store.scan_update("reading websites", f"0/{len(urls)} sites",
                      done=0, total=len(urls), unit="items")
    last_tick = 0.0

    def progress(done: int, total: int) -> None:
        # Throttled store heartbeat for the UI progress bar (~1 write/s).
        nonlocal last_tick
        now = time.monotonic()
        if done == total or now - last_tick >= 1.0:
            last_tick = now
            store.scan_update("reading websites", f"{done}/{total} sites read",
                              done=done, total=total, unit="items")

    pages = asyncio.run(web.fetch_sites(
        urls, settings, store=store, progress=progress,
        fallbacks={norm: orig for norm, orig in targets.items() if orig},
    ))
    return {handle: pages[url] for handle, url in by_handle.items() if url in pages}


def _verification_pass(
    leads: list[Lead],
    tweets_by_handle: dict[str, list[Tweet]],
    sites: dict[str, SitePage],
    thesis: Thesis,
    settings: Settings,
    store: Store,
) -> None:
    """Adversarial audit of the TOP leads' verdicts before final scoring —
    a second Claude pass that catches product claims sourced from founder
    pedigree instead of evidence. Mutates lead.llm in place; corrected
    verdicts are re-cached under the same fingerprint (llm.verify_leads)."""
    if settings.verify_top_n <= 0:
        return
    ranked = [x for x in score_leads(list(leads), thesis) if x.llm is not None]
    top = take_per_track(ranked, settings.verify_top_n, thesis)
    if not top:
        return
    tweets_lower = {h.lower(): t for h, t in tweets_by_handle.items()}
    # The classifier may have surfaced a company_url the account row lacked —
    # fetch those sites (cache-first) so the audit sees the best evidence.
    extra: dict[str, str] = {}
    for lead in top:
        key = lead.account.handle.lower()
        if key in sites or lead.llm is None:
            continue
        url = web.normalize_site_url(lead.llm.company_url or lead.account.website)
        if url is not None:
            extra[key] = url
    if extra:
        pages = asyncio.run(web.fetch_sites(
            list(dict.fromkeys(extra.values())), settings, store=store))
        for key, url in extra.items():
            page = pages.get(url)
            if page is not None and page.usable:
                sites[key] = page
    console.print(f"Auditing [bold]{len(top)}[/bold] top verdicts against their evidence...")
    store.scan_update("verifying", f"0/{len(top)} verdicts audited",
                      done=0, total=len(top), unit="items")
    verify_leads(
        top, tweets_lower, sites, thesis, settings, store=store,
        progress=lambda done, total: store.scan_update(
            "verifying", f"{done}/{total} verdicts audited",
            done=done, total=total, unit="items"),
    )


def _apply_funding(lead: Lead, check: dict) -> None:
    """Lay one funding lookup over a verdict. Only ever fills an unknown: a
    round the company states itself outranks what a search turned up."""
    if lead.llm is None or lead.llm.funding_stage not in (None, "unknown"):
        return
    update: dict = {"funding_checked_at": check.get("checked_at")}
    if check.get("stage"):
        update |= {
            "funding_stage": check["stage"], "funding_amount": check.get("amount"),
            "funding_investors": check.get("investors") or [],
            "funding_date": check.get("date"), "funding_evidence": check.get("source_url"),
        }
    # Through the validators, which model_copy would skip.
    lead.llm = LLMVerdict.model_validate({**lead.llm.model_dump(), **update})


def _funding_pass(
    leads: list[Lead], thesis: Thesis, settings: Settings, store: Store,
) -> list[Lead]:
    """Score, look up the announced round of the top leads nobody has checked,
    and score again. Returns the final ranking.

    Not recorded as a backtest outcome: the lookup finds rounds announced
    before Scout ever saw the company, which are misses, not catches.
    """
    known = store.funding_checks(settings.funding_check_ttl_days)
    for lead in leads:
        if check := known.get(lead.account.handle.lower()):
            _apply_funding(lead, check)
    leads = score_leads(leads, thesis)
    if not settings.anthropic_api_key or settings.funding_check_top_n <= 0:
        return leads
    todo = take_per_track([
        x for x in leads
        if x.llm and x.llm.is_founder and x.llm.company_name
        and x.llm.funding_stage in (None, "unknown") and not x.llm.funding_checked_at
    ], settings.funding_check_top_n, thesis)
    if not todo:
        return leads
    console.print(f"Checking [bold]{len(todo)}[/bold] top leads for rounds already announced...")
    found = 0
    for lead in todo:
        if (settings.daily_spend_cap_usd > 0
                and store.daily_budget_left_usd(settings.daily_spend_cap_usd) <= 0):
            console.print("[yellow]Daily spend cap reached — remaining leads keep "
                          "funding unchecked.[/yellow]")
            break
        verdict = lead.llm
        domain = web.registrable_domain(verdict.company_url or lead.account.website) or ""
        try:
            result = check_funding(
                verdict.company_name, domain,
                verdict.product_summary or verdict.one_line_summary, settings, store=store)
        except Exception as exc:  # noqa: BLE001 — a lookup must never sink the run
            console.print(f"[yellow]Funding check failed for @{lead.account.handle} "
                          f"({type(exc).__name__}) — left unchecked.[/yellow]")
            continue
        if result is None:
            continue
        store.record_funding_check(lead.account.handle, result)
        _apply_funding(lead, {**result, "checked_at": datetime.now(timezone.utc).isoformat()})
        found += bool(result.get("stage"))
    console.print(f"[dim]{found} already announced a round.[/dim]")
    return score_leads(leads, thesis)


def _merge_accounts(*groups: list[Account]) -> list[Account]:
    """Dedupe by handle; earlier groups win, followed_by / sources merge.

    `sources` accumulates every strategy that independently surfaced the
    account — the input to the source_corroboration signal.
    """
    merged: dict[str, Account] = {}
    for group in groups:
        for account in group:
            key = account.handle.lower()
            existing = merged.get(key)
            if existing is None:
                merged[key] = account
                if account.source and account.source not in account.sources:
                    account.sources.append(account.source)
            else:
                for src in [account.source, *account.sources]:
                    if src and src not in existing.sources:
                        existing.sources.append(src)
                for watcher in account.followed_by:
                    if watcher not in existing.followed_by:
                        existing.followed_by.append(watcher)
                existing.github_repo = existing.github_repo or account.github_repo
    return list(merged.values())


def _absorb(into: Account, other: Account) -> None:
    """Fold one sighting of a company into another's Account: provenance
    and watchers union, facts fill gaps. `into` keeps its own identity."""
    for src in [other.source, *other.sources]:
        if src and src not in into.sources:
            into.sources.append(src)
    for watcher in other.followed_by:
        if watcher not in into.followed_by:
            into.followed_by.append(watcher)
    into.website = into.website or other.website
    into.github_repo = into.github_repo or other.github_repo
    into.bio = into.bio or other.bio


def _reconcile_identities(accounts: list[Account], store: Store) -> list[Account]:
    """Land every account on the handle that already owns its company.

    `_merge_accounts` dedupes by handle — the key everywhere — but one
    company reaches this list under different keys from different sources:
    its X handle from search, a slug invented from its domain by RSS, HN or
    `scout add`, a GitHub org. Two keys is two leads: split evidence, split
    votes, and a source_corroboration signal that never fires for exactly
    the multi-source hits it exists to reward. Two moves, both by domain:

    - a domain-keyed newcomer (a slug carrying profile_url) whose domain a
      real handle owns → folded onto that handle, before scoring, so its
      sighting counts as corroboration of the existing row;
    - a real-handle newcomer whose site a SLUG-keyed row owns → that row is
      renamed to the handle (it was provisional; the handle carries tweets
      and followers).

    Ownership comes from ONE store pass (store.domain_owners) and is
    updated as the run proceeds, so two sightings of a brand-new company in
    the same run merge too. Either way the loser's stored rows follow
    (store.rename_handle). Two REAL handles sharing a site are left alone:
    a founder's personal account and the company account both list the
    company's domain, and they are not the same row.
    """
    owners = store.domain_owners()
    in_run: dict[str, Account] = {}  # handle.lower() → this run's object
    out: list[Account] = []

    def keep(account: Account) -> None:
        out.append(account)
        in_run[account.handle.lower()] = account

    for account in accounts:
        domain = web.registrable_domain(account.website)
        claim = owners.get(domain) if domain else None
        if claim is None or claim[0].lower() == account.handle.lower():
            if domain and claim is None:
                owners[domain] = (account.handle, bool(account.profile_url))
            keep(account)
            continue
        owner, owner_is_slug = claim
        if account.profile_url:
            loser, winner = account.handle, owner
        elif owner_is_slug:
            loser, winner = owner, account.handle
        else:
            keep(account)  # two real accounts, one site: not the same row
            continue
        moved = store.rename_handle(loser, winner)
        console.print(
            f"[dim]identity: @{loser} is @{winner} "
            f"({sum(moved.values())} stored rows re-keyed).[/dim]"
        )
        if winner == owner:
            # Newcomer adopts the owner — into this run's copy when the owner
            # is here too, else re-keyed onto the stored row.
            target = in_run.get(owner.lower())
            if target is not None:
                _absorb(target, account)
            else:
                account.handle = owner
                keep(account)
        else:
            prior = in_run.pop(loser.lower(), None)
            if prior is not None:
                out.remove(prior)
                _absorb(account, prior)
            keep(account)
        owners[domain] = (winner, owner_is_slug if winner == owner else False)
        merged = store.get_account(winner)
        landed = in_run.get(winner.lower())
        if merged is not None and landed is not None:
            # The stored row carries every earlier sighting; this run's copy
            # must too, or source_corroboration scores today's alone.
            landed.id = merged.id
            landed.profile_url = merged.profile_url
            for src in merged.sources:
                if src and src not in landed.sources:
                    landed.sources.append(src)
            for watcher in merged.followed_by:
                if watcher not in landed.followed_by:
                    landed.followed_by.append(watcher)
    return _merge_accounts(out)


# ------------------------------------------------------------------------- run


def _run_pipeline(
    adapter: SourceAdapter | None,
    source: Source,
    settings: Settings,
    thesis: Thesis,
    seeds: Seeds,
    store: Store,
    max_accounts: int,
    min_score: float,
    ttl_days: int,
) -> None:
    console.print(f"Thesis: [bold]{_thesis_banner(thesis, seeds, store)}[/bold]")
    console.print(
        f"Targeting stages: [bold]{', '.join(thesis.hunted_stages)}[/bold] (tracks: {', '.join(thesis.tracks)}) → "
        f"queries: {', '.join(sorted(thesis.active_search_categories))}"
        + (
            f" · discovery: {', '.join(sorted(thesis.active_discovery_sources))}"
            if thesis.active_discovery_sources
            else ""
        )
    )
    # One wall-clock budget spans the whole network phase (discovery legs
    # first, then tweet fetching gets whatever remains).
    network_deadline = time.monotonic() + settings.sourcing_time_budget_s
    store.scan_update("discovering",
                      "free sources only (no X)" if source is Source.free
                      else f"X {source.value} + free discovery legs",
                      total=settings.sourcing_time_budget_s, unit="s")
    accounts: list[Account] = []
    with console.status(f"Fetching accounts via {source.value}..."):
        try:
            if source is Source.twscrape:
                strategies = {"lists", "searches"} | (
                    {"bio", "graph"} if thesis.bio_graph_active else set()
                )
                accounts = asyncio.run(
                    adapter.fetch_accounts(
                        seeds,
                        max_accounts=max_accounts,
                        strategies=strategies,
                        search_categories=thesis.active_search_categories,
                        recent_follow_days=settings.recent_follow_days,
                        time_budget_s=settings.sourcing_time_budget_s,
                        talent_orgs=target_orgs(thesis),
                        talent_limit=settings.talent_watch_per_run,
                    )
                )
            elif source is Source.xapi:
                accounts = asyncio.run(
                    adapter.fetch_accounts(
                        seeds,
                        max_accounts=max_accounts,
                        search_categories=thesis.active_search_categories,
                    )
                )
        except BudgetExceededError:
            raise  # the spend cap is a stop, not a degraded run
        except Exception as exc:  # noqa: BLE001
            # Expired cookies, a locked account, an X outage: the free legs
            # below do not depend on X and must not die with it (the same
            # posture `scout source` has always had).
            console.print(f"[yellow]X discovery failed ({type(exc).__name__}: "
                          f"{exc}) — continuing with the free sources.[/yellow]")
            accounts = []

    # Free supplementary discovery, filtered by target stages — it costs
    # nothing; tweet fetching stays subject to the xapi bio gate below.
    discovered, unlinked = _run_discovery(
        thesis.active_discovery_sources, seeds, thesis, settings, store
    )
    accounts = _merge_accounts(accounts, discovered)
    accounts = _reconcile_identities(accounts, store)
    console.print(f"Fetched [bold]{len(accounts)}[/bold] candidate accounts.")
    if unlinked:
        console.print(
            f"[dim]{len(unlinked)} unlinked leads (no X handle) recorded — "
            "see `scout source` output or the report appendix.[/dim]"
        )

    _enrich_accounts(accounts, store, thesis, settings)

    # One grouped query for the TTL skip, not one leads-table query per account.
    scored_at = store.last_scored_map()
    ttl_cutoff = datetime.now(timezone.utc) - timedelta(days=ttl_days)
    fresh = [
        a for a in accounts
        if (last := scored_at.get(a.handle.lower())) is None or last <= ttl_cutoff
        # Someone who just changed their bio is news today, whatever the TTL
        # says: skipping them for a week is how a lead goes cold.
        or a.bio_changed or a.left_employer
    ]
    skipped = len(accounts) - len(fresh)
    if skipped:
        console.print(
            f"Skipped [bold]{skipped}[/bold] accounts already scored within "
            f"{ttl_days} days (incremental run)."
        )

    # Cheap bio-only pass: disqualify before spending anything on tweets.
    bio_signals: dict[str, list[Signal]] = {}
    kept: list[Account] = []
    for account in fresh:
        signals, disqualified = run_heuristics(account, [], thesis)
        if disqualified:
            continue
        bio_signals[account.handle] = signals
        kept.append(account)
    dropped = len(fresh) - len(kept)
    if dropped:
        console.print(f"Dropped [bold]{dropped}[/bold] disqualified accounts (bio pass).")

    if source is Source.xapi:
        # Frugality tradeoff: every tweet read bills against the $25 grant, so
        # only accounts that already show >=1 bio-level signal earn a timeline
        # fetch; the rest are scored on bio signals alone (launch_traction=0).
        # The adapter is cache-first, so repeat runs cost nothing.
        to_fetch = [a for a in kept if any(s.value > 0 for s in bio_signals[a.handle])]
    else:
        to_fetch = kept

    tweets_by_handle: dict[str, list[Tweet]] = {}
    if source is Source.free:
        # No X client: whatever an earlier run cached is all there is.
        tweets_by_handle = {
            a.handle: store.get_tweets(a.id, settings.tweets_per_account) for a in kept
        }
        to_fetch = []
    if to_fetch:
        # Strongest bio signals first — if the time budget cuts the phase
        # short, the timelines that matter most are already in.
        def _bio_pre_score(account: Account) -> float:
            probe = Lead(account=account, signals=bio_signals[account.handle])
            return score_breakdown(probe, thesis)[0][1]

        to_fetch.sort(key=_bio_pre_score, reverse=True)
        remaining_budget = max(network_deadline - time.monotonic(), 0.0)
        store.scan_update("fetching timelines",
                          f"{len(to_fetch)} accounts · {remaining_budget:.0f}s budget left",
                          done=0, total=len(to_fetch), unit="items")
        if source is Source.twscrape:
            # Belt AND suspenders: the per-call budget inside _fetch_tweets is
            # the mechanism; this outer cap is the guarantee. If anything in
            # the adapter stack ever swallows a cancellation again, the whole
            # phase is still severed here and the rest comes from cache.
            async def _capped_fetch() -> dict[str, list[Tweet]]:
                try:
                    return await asyncio.wait_for(
                        _fetch_tweets(
                            adapter, to_fetch, settings.tweets_per_account,
                            concurrency=settings.tweet_fetch_concurrency,
                            time_budget_s=remaining_budget, store=store,
                        ),
                        timeout=remaining_budget + 60,
                    )
                except (TimeoutError, asyncio.TimeoutError):
                    console.print(
                        "[yellow]tweet phase hit the hard cap — continuing "
                        "with cached tweets.[/yellow]"
                    )
                    return {}

            tweets_by_handle = asyncio.run(_capped_fetch())
            for account in to_fetch:  # cache fallback for anything unfetched
                if account.handle not in tweets_by_handle:
                    tweets_by_handle[account.handle] = store.get_tweets(
                        account.id, settings.tweets_per_account
                    )
        else:
            tweets_by_handle = asyncio.run(
                _fetch_tweets(
                    adapter, to_fetch, settings.tweets_per_account,
                    concurrency=settings.tweet_fetch_concurrency,
                    store=store,
                )
            )

    leads: list[Lead] = []
    for account in kept:
        tweets = tweets_by_handle.get(account.handle, [])
        signals, disqualified = run_heuristics(account, tweets, thesis)
        if disqualified:
            continue
        leads.append(Lead(account=account, signals=signals))

    # Spend Claude tokens on the most promising accounts first: rank by the
    # deterministic pre-score and cap (cache hits inside classify are free).
    ranked, skipped_llm = _rank_candidates(leads, thesis, settings.llm_max_candidates)
    if skipped_llm:
        console.print(
            f"[dim]Capping Claude classification to the top "
            f"{settings.llm_max_candidates} candidates by heuristic score "
            f"({skipped_llm} skipped — raise LLM_MAX_CANDIDATES to widen).[/dim]"
        )
    candidates = [
        (lead.account, tweets_by_handle.get(lead.account.handle, []))
        for lead in ranked
    ]
    sites: dict[str, SitePage] = {}
    if candidates:
        sites = _fetch_candidate_sites(candidates, settings, store)
        console.print(f"Classifying [bold]{len(candidates)}[/bold] candidates with Claude...")
        store.scan_update("classifying", f"{len(candidates)} candidates",
                          done=0, total=len(candidates), unit="items")
        verdicts = classify(
            candidates, thesis, settings, store=store,
            progress=lambda done, total: store.scan_update(
                "classifying", f"{done}/{total} classified by Claude",
                done=done, total=total, unit="items"),
            sites=sites,
        )
        for lead in leads:
            lead.llm = verdicts.get(lead.account.handle.lower())
        leads = _drop_product_disqualified(leads, thesis)

    _verification_pass(leads, tweets_by_handle, sites, thesis, settings, store)

    store.scan_update("scoring & saving")
    leads = _funding_pass(leads, thesis, settings, store)
    if min_score > 0:
        before = len(leads)
        leads = [lead for lead in leads if lead.score >= min_score]
        if len(leads) < before:
            console.print(
                f"Filtered [bold]{before - len(leads)}[/bold] leads below "
                f"--min-score {min_score:g}."
            )
        for i, lead in enumerate(leads, start=1):  # re-rank after the cut
            lead.rank = i
    if not leads:
        console.print("[yellow]No leads survived scoring — nothing to export.[/yellow]")
        return

    # Microseconds keep back-to-back runs (cheap with a warm cache) from
    # sharing a run_id and upsert-merging into each other's lead set.
    run_id = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    store.save_leads(run_id, leads)
    _record_run(store, run_id, source.value, thesis, seeds)
    _rebuild_graph(store)
    csv_path = write_csv(leads, settings.out_dir, thesis)
    md_path = write_markdown(leads, thesis, settings.out_dir)

    print_top_table(leads, thesis=thesis)
    console.print(f"Saved [bold]{len(leads)}[/bold] leads (run {run_id}).")
    console.print(f"CSV:    [bold]{csv_path}[/bold]")
    console.print(f"Report: [bold]{md_path}[/bold]")
    if source is Source.xapi:
        _print_budget_line(store, settings)


@app.command()
def run(
    source: Annotated[
        Source, typer.Option(help="X source: twscrape (free scraping; falls back "
                             "to `free` without cookies), xapi (paid), or free "
                             "(no X — GitHub, HN, RSS, SEC, YC, arXiv only).")
    ] = Source.twscrape,
    max_accounts: Annotated[
        int | None, typer.Option(help="Cap accounts ingested per run (default: settings).")
    ] = None,
    min_score: Annotated[
        float, typer.Option(help="Drop leads scoring below this (0-100).")
    ] = 0.0,
    ttl_days: Annotated[
        int | None,
        typer.Option(help="Skip accounts scored within N days (default: settings)."),
    ] = None,
    thesis_path: Annotated[
        Path, typer.Option("--thesis", help="Path to thesis.yaml.")
    ] = Path("thesis.yaml"),
    seeds_path: Annotated[
        Path, typer.Option("--seeds", help="Path to seeds.yaml.")
    ] = Path("seeds.yaml"),
    thesis_id: Annotated[
        str,
        typer.Option("--thesis-id", help="Source against a specific thesis "
                                         "(default: the firm's)."),
    ] = "",
    watch: Annotated[
        bool,
        typer.Option("--watch", help="Deprecated — use `scout worker` for "
                                     "scheduled runs."),
    ] = False,
) -> None:
    """Run the full sourcing pipeline: ingest -> signals -> LLM -> score -> export."""
    if watch:
        console.print(
            "[yellow]--watch is gone[/] — scheduling now lives in the worker:\n"
            "  scout worker --bootstrap --once   # create the default schedules\n"
            "  scout worker                      # run them"
        )
        raise typer.Exit()

    settings = Settings()
    store = _open_store(settings)
    thesis = _resolve_thesis_or_exit(store, thesis_path, thesis_id)
    seeds = _resolve_seeds(store, seeds_path, thesis_id)
    effective_max = max_accounts if max_accounts is not None else settings.max_accounts
    effective_ttl = ttl_days if ttl_days is not None else settings.ttl_days

    run_phases = ["discovering", "fetching timelines", "reading websites",
                  "classifying"]
    if settings.verify_top_n > 0:
        run_phases.append("verifying")
    run_phases.append("scoring & saving")
    store.scan_start("run", os.getpid(), phases=run_phases)
    ok = False
    try:
        adapter: SourceAdapter | None = None
        if source is Source.twscrape:
            try:
                adapter = _build_adapter(source, settings, store)
            except RuntimeError as exc:
                # No (usable) cookies. Failing here used to take every free
                # source down with X — the scheduled 06:00 run sourced
                # nothing, every day, on any machine without cookies.
                console.print(
                    f"[bold yellow]X is not connected[/] ({exc})\n"
                    "[yellow]Running the free sources only — GitHub, HN, RSS, "
                    "SEC, YC, arXiv. Set TW_COOKIES to add X discovery; "
                    "`scout doctor` checks the whole setup.[/yellow]"
                )
                source = Source.free
        elif source is Source.xapi:
            # Explicitly asked for the paid API: a missing token is an error,
            # never a quiet downgrade.
            adapter = _build_adapter(source, settings, store)
        _run_pipeline(
            adapter,
            source,
            settings,
            thesis,
            seeds,
            store,
            effective_max,
            min_score,
            effective_ttl,
        )
        ok = True
    except typer.Exit:
        raise
    except BudgetExceededError as exc:
        console.print(f"[red]X API spend cap reached:[/red] {exc}")
        _print_budget_line(store, settings)
        console.print("Raise XAPI_SPEND_CAP_USD in .env or switch to --source twscrape.")
        raise typer.Exit(1) from None
    except RuntimeError as exc:
        console.print(f"[red]Cannot run:[/red] {exc}")
        raise typer.Exit(1) from None
    except Exception as exc:
        console.print(f"[red]{type(exc).__name__}:[/red] {exc}")
        raise typer.Exit(1) from None
    finally:
        store.scan_finish("done" if ok else "failed")


# ------------------------------------------------------------------ reclassify


@app.command()
def reclassify(
    top: Annotated[
        int | None,
        typer.Option(help="Only reclassify the top N leads (of the latest run, "
                          "or of the whole ledger with --all)."),
    ] = None,
    all_runs: Annotated[
        bool,
        typer.Option("--all", help="Reclassify EVERY startup across ALL runs (the "
                     "whole ledger), not just the latest run. Slower and costs more "
                     "(one Claude call per distinct startup), but corrects the entire "
                     "database in a single pass — use after a thesis or prompt change."),
    ] = False,
    skip_verify: Annotated[
        bool, typer.Option("--skip-verify", help="Skip the adversarial audit pass.")
    ] = False,
    stale_only: Annotated[
        bool,
        typer.Option("--stale-only", help="Only startups scored under an older "
                     "version of this thesis — the cheap way to bring the "
                     "database current after a tuning change."),
    ] = False,
    thesis_path: Annotated[
        Path, typer.Option("--thesis", help="Path to thesis.yaml.")
    ] = Path("thesis.yaml"),
) -> None:
    """Re-run classification + audit + scoring — no discovery, no timeline
    fetching. Cache-first everywhere (tweets, websites, unchanged verdicts),
    so this is the fast loop for iterating on the thesis or prompt: minutes
    and cents, not an hour. Defaults to the LATEST run's leads; --all covers
    every distinct startup across the whole ledger; --stale-only covers just
    what the current thesis has outgrown."""
    settings = Settings()
    thesis = _load_thesis_or_exit(thesis_path)
    store = _open_store(settings)
    seeds = _load_seeds_or_default()
    console.print(f"Thesis: [bold]{_thesis_banner(thesis, seeds, store)}[/bold]")
    scope_label = "the whole ledger" if all_runs else "the latest run"
    if stale_only:
        all_runs, scope_label = True, "the stale set"
    prior = (
        [e.lead for e in store.load_lead_ledger(include_demo=False)]
        if all_runs else store.load_latest_leads()
    )
    if stale_only:
        stale = set(store.stale_handles(ensure_thesis_id(thesis)))
        if not stale:
            console.print("[green]Nothing stale[/green] — every startup is scored "
                          "under the current version of this thesis.")
            return
        prior = [x for x in prior if x.account.handle.lower() in stale]
        console.print(f"[bold]{len(prior)}[/bold] startup(s) scored under an older version.")
    if not prior:
        console.print("[red]No leads yet[/red] — run `scout run` first.")
        raise typer.Exit(1)
    if all(x.account.source == "demo" for x in prior):
        console.print(
            "[yellow]Only offline-demo leads found — reclassify works on real runs.[/yellow]"
        )
        raise typer.Exit(1)

    phases = ["preparing", "reading websites", "classifying"]
    if settings.verify_top_n > 0 and not skip_verify:
        phases.append("verifying")
    phases.append("scoring & saving")
    store.scan_start("reclassify", os.getpid(), phases=phases)
    ok = False
    try:
        store.scan_update("preparing", f"{len(prior)} leads from {scope_label}")
        console.print(
            f"Reclassifying [bold]{len(prior)}[/bold] leads from {scope_label} "
            "(no discovery — cached tweets and sites)."
        )
        # The store row may be fresher than the lead snapshot (a later run
        # can refresh bio/website) — prefer it.
        accounts = [store.get_account(x.account.handle) or x.account for x in prior]
        _enrich_accounts(accounts, store, thesis, settings)
        tweets_by_handle = {
            account.handle: store.get_tweets(account.id, settings.tweets_per_account)
            for account in accounts
        }
        leads: list[Lead] = []
        for account in accounts:
            signals, disqualified = run_heuristics(
                account, tweets_by_handle.get(account.handle, []), thesis
            )
            if not disqualified:
                leads.append(Lead(account=account, signals=signals))

        # --all means "correct everything": don't throttle to
        # llm_max_candidates the way a fresh run does. An explicit --top still
        # caps either scope.
        if top is not None:
            cap = top
        elif all_runs:
            cap = len(leads)
        else:
            cap = settings.llm_max_candidates
        ranked, _skipped = _rank_candidates(leads, thesis, cap)
        candidates = [
            (lead.account, tweets_by_handle.get(lead.account.handle, []))
            for lead in ranked
        ]
        sites: dict[str, SitePage] = {}
        if candidates:
            sites = _fetch_candidate_sites(candidates, settings, store)
            console.print(
                f"Classifying [bold]{len(candidates)}[/bold] candidates with Claude..."
            )
            store.scan_update("classifying", f"{len(candidates)} candidates",
                              done=0, total=len(candidates), unit="items")
            verdicts = classify(
                candidates, thesis, settings, store=store,
                progress=lambda done, total: store.scan_update(
                    "classifying", f"{done}/{total} classified by Claude",
                    done=done, total=total, unit="items"),
                sites=sites,
            )
            for lead in leads:
                lead.llm = verdicts.get(lead.account.handle.lower())
            leads = _drop_product_disqualified(leads, thesis)

        if not skip_verify:
            _verification_pass(leads, tweets_by_handle, sites, thesis, settings, store)

        store.scan_update("scoring & saving")
        leads = _funding_pass(leads, thesis, settings, store)
        if not leads:
            console.print("[yellow]No leads survived — check disqualifiers.[/yellow]")
            ok = True
            return
        run_id = datetime.now(timezone.utc).strftime("reclass-%Y%m%d-%H%M%S-%f")
        store.save_leads(run_id, leads)
        _record_run(store, run_id, "reclassify", thesis, _load_seeds_or_default())
        _rebuild_graph(store)
        csv_path = write_csv(leads, settings.out_dir, thesis)
        md_path = write_markdown(leads, thesis, settings.out_dir)
        print_top_table(leads, thesis=thesis)
        console.print(f"Saved [bold]{len(leads)}[/bold] reclassified leads (run {run_id}).")
        console.print(f"CSV:    [bold]{csv_path}[/bold]")
        console.print(f"Report: [bold]{md_path}[/bold]")
        ok = True
    except typer.Exit:
        raise
    except Exception as exc:
        console.print(f"[red]{type(exc).__name__}:[/red] {exc}")
        raise typer.Exit(1) from None
    finally:
        store.scan_finish("done" if ok else "failed")


# ------------------------------------------------------------------- add


def _parse_add_target(target: str) -> tuple[str, str | None, str | None]:
    """(handle, website, profile_url) for a hand-added company.

    Three shapes, because "add this company" arrives as whatever was in
    someone's clipboard:

      @pollenrobotics                → an X handle, site unknown
      https://x.com/pollenrobotics   → the same, pasted from the browser
      https://pollen-robotics.com/   → a company with no X handle to hand.
                                       Keyed by its domain slug, with
                                       profile_url set to the site so nothing
                                       downstream links to an x.com/<slug>
                                       profile that was never real.
    """
    raw = target.strip()
    if not raw:
        raise ValueError("nothing to add — pass a handle or a website")
    bare = raw.lstrip("@")
    parts = urlparse(raw if "//" in raw else "https://" + raw)
    host = (parts.hostname or "").lower().removeprefix("www.")
    if host in ("x.com", "twitter.com", "mobile.twitter.com"):
        handle = parts.path.strip("/").split("/")[0]
        if not handle:
            raise ValueError(f"no handle in {target!r}")
        return handle.lstrip("@"), None, None
    if "." not in bare:  # a bare handle, no dot to mistake for a domain
        return bare, None, None
    website = web.normalize_site_url(raw)
    if website is None:
        raise ValueError(f"{target!r} is neither an X handle nor a usable website")
    slug = web.domain_slug(website)
    if not slug:
        raise ValueError(f"could not derive a name from {target!r}")
    return slug, website, website


def _filing_context(store: Store, handle: str) -> str:
    """SEC Form Ds matched to this company, as research context lines."""
    rows = store.filings_for(handle)
    if not rows:
        return ""
    from scout.ingest.sec_src import filing_lines

    return "SEC Form D filings on file:\n" + filing_lines(rows[:3])


class _NoCompany(Exception):
    """Research established there is no company behind the domain."""


def _company_lead(
    handle: str,
    website: str | None,
    profile_url: str | None,
    *,
    store: Store,
    settings: Settings,
    thesis: Thesis,
    name: str | None = None,
    bio: str = "",
    note: str = "",
    source: str = "manual",
    do_research: bool = True,
    do_classify: bool = True,
    force: bool = False,
    rekey_to_found_handle: bool = True,
    extra_context: str = "",
) -> tuple[Lead, Account, agents.CompanyProfile, dict]:
    """A domain (or handle) → a Lead judged by the same code as a discovered one.

    The shared body of `scout add` and `scout resolve`: crawl the site,
    research the company live (budget-gated against DAILY_SPEND_CAP_USD),
    key the entry to the X handle research found (moving any rows filed
    under the invented slug), merge onto an existing account row rather than
    replacing it, run the heuristics and the classifier, and layer the
    research facts on LAST — facts fill gaps, judgments stay the
    classifier's. `source` is the discovery strategy that surfaced the
    company ("manual" for a person, "rss"/"hn" for the resolver) and names
    the account id and its first sources entry.

    Raises _NoCompany when the research says nothing is there and `force`
    is off. Saving, pipeline status and reporting stay with the caller.
    """
    pages: list[SitePage] = []
    if website and (do_research or do_classify):
        console.print(f"Crawling [bold]{website}[/bold]...")
        pages = asyncio.run(web.fetch_site_bundle(website, settings, store=store))
        usable = [x for x in pages if x.usable]
        console.print(
            f"Read [bold]{len(usable)}[/bold] of {len(pages)} pages."
            if usable else
            f"[yellow]Nothing readable at {website} "
            f"({pages[0].status if pages else 'unreachable'}).[/yellow]"
        )

    profile = agents.CompanyProfile()
    research_meta: dict = {"researched": False, "searches": 0, "fetches": 0}
    if (do_research and website
            and store.daily_budget_left_usd(settings.daily_spend_cap_usd) <= 0):
        console.print(
            f"[yellow]Daily spend cap reached (${settings.daily_spend_cap_usd:.2f}"
            "/day, DAILY_SPEND_CAP_USD) — skipping the live research. "
            "Classification still runs on the crawled site.[/yellow]"
        )
        do_research = False
    if do_research and website:
        console.print("Researching the company...")
        try:
            # Filings already matched to this handle ride along as context:
            # the agent cites a government record over a press line.
            on_file = "\n".join(bit for bit in (
                extra_context, _filing_context(store, handle)) if bit)
            profile, research_meta = agents.research_company(
                website, settings, store=store,
                site_text=web.bundle_text(pages, settings.web_text_max_chars),
                extra_context=on_file,
                on_event=lambda kind, detail: console.print(
                    f"  [dim]{kind}: {detail[:90]}[/dim]"),
            )
        except (RuntimeError, anthropic.APIError) as exc:
            console.print(f"[yellow]Research failed ({exc}) — continuing without it.[/yellow]")
    elif do_research and not website:
        console.print(
            "[dim]No website to research — pass --url to enable it. Add by "
            "domain (`scout add pollen-robotics.com`) to skip the handle.[/dim]"
        )

    if research_meta.get("researched") and not profile.is_company and not force:
        raise _NoCompany(profile.not_company_reason or "The research established nothing.")

    # A researched X handle re-keys the entry, so a later sourcing run merges
    # onto this row instead of creating a second one for the same company.
    # Only when the handle we have is a slug WE invented from the domain — an
    # explicitly typed handle is the person's answer and stands.
    if rekey_to_found_handle and profile.x_handle:
        console.print(f"[dim]Found @{profile.x_handle} — keying the entry to it.[/dim]")
        if store.get_account(handle) is not None or store.latest_lead(handle) is not None:
            # Rows a source already filed under the slug (RSS, HN, an earlier
            # add) follow the company to its real handle.
            moved = store.rename_handle(handle, profile.x_handle)
            if moved:
                console.print(f"[dim]@{handle} → @{profile.x_handle}: "
                              f"{sum(moved.values())} stored rows re-keyed.[/dim]")
        handle, profile_url = profile.x_handle, None

    # Merge onto the existing row rather than replacing it: a company sourcing
    # already found keeps its followers, watchers and discovery provenance.
    # `source`/`sources` are NOT touched for a known account — a person typing
    # a name is not an independent discovery strategy, and letting it count as
    # one would hand the account free source_corroboration credit.
    existing = store.get_account(handle)
    if existing is not None:
        console.print(f"[dim]@{existing.handle} is already in the database — updating it.[/dim]")
    researched_site = web.normalize_site_url(profile.website)
    github_repo = (
        f"https://github.com/{profile.github_org.strip('/').rsplit('/', 1)[-1]}"
        if profile.github_org else None
    )
    account = Account(
        id=existing.id if existing else f"{source}:{handle.lower()}",
        handle=existing.handle if existing else handle,
        name=name or profile.company_name or (existing.name if existing else "") or handle,
        # The bio drives the heuristics. Prefer a real X bio; fall back to the
        # researched one-liner, which is at least a sourced description of the
        # company rather than nothing.
        bio=bio or (existing.bio if existing else "") or profile.one_line_summary,
        website=website or researched_site or (existing.website if existing else None),
        profile_url=profile_url or (existing.profile_url if existing else None),
        followers=existing.followers if existing else 0,
        following=existing.following if existing else 0,
        pinned_tweet_id=existing.pinned_tweet_id if existing else None,
        followed_by=list(existing.followed_by) if existing else [],
        github_repo=(existing.github_repo if existing else None) or github_repo,
        source=existing.source if existing else source,
        sources=list(existing.sources) if existing else [source],
        fetched_at=datetime.now(timezone.utc),
    )
    store.upsert_account(account)

    accounts = [account]
    _enrich_accounts(accounts, store, thesis, settings)
    account = accounts[0]
    tweets = store.get_tweets(account.id, settings.tweets_per_account)
    signals, disqualified = run_heuristics(account, tweets, thesis)
    if disqualified:
        console.print(
            "[yellow]The bio matches a thesis disqualifier — a sourcing run "
            "would have dropped this. Keeping it: you named it.[/yellow]"
        )
    lead = Lead(account=account, signals=signals, disqualified=disqualified)

    sites: dict[str, SitePage] = {}
    if do_classify:
        # Reuse the crawl above when it happened; fall back to the root fetch
        # so --no-research still grounds the classifier in the site.
        root = next((x for x in pages if x.usable), None)
        if root is not None:
            sites = {account.handle.lower(): root}
        elif not pages:  # no crawl happened — don't re-fetch a site we just failed on
            sites = _fetch_candidate_sites([(account, tweets)], settings, store)
        page = sites.get(account.handle.lower())
        if page is not None and not page.usable:
            console.print(
                f"[yellow]Could not read {account.website} ({page.status}) — "
                "classifying on the bio alone.[/yellow]"
            )
        console.print("Classifying with Claude...")
        verdicts = classify([(account, tweets)], thesis, settings, store=store, sites=sites)
        lead.llm = verdicts.get(account.handle.lower())
        if lead.llm is not None:
            term = verdict_disqualified(lead.llm, thesis)
            if term:
                console.print(
                    f"[yellow]The classified product hits a product "
                    f"disqualifier ({term}) — a run would have dropped this. "
                    "Keeping it: you named it.[/yellow]"
                )
    if lead.llm is None:
        # No classifier ran (--no-classify, or no API key). An earlier verdict
        # for this handle is real evidence and outranks anything typed here —
        # re-adding a company must never downgrade a classified one to a stub.
        prior = store.latest_lead(account.handle)
        if prior is not None and prior.llm is not None:
            lead.llm = prior.llm
            console.print(
                "[dim]Kept the existing classification (nothing re-read).[/dim]"
            )
    if lead.llm is None:
        # Nothing has ever been read about this company. Record what the
        # person asserted, marked as such: account_type makes it a STARTUP so
        # it groups and shows like one, grounding "manual" keeps it outside
        # GROUNDED_SOURCES so scoring applies the unverified multiplier, and
        # confidence stays 0 because nothing here was read.
        lead.llm = LLMVerdict(
            handle=account.handle,
            account_type="startup",
            company_name=name or account.name or account.handle,
            company_url=account.website,
            one_line_summary=note,
            grounding="manual",
            confidence=0.0,
        )
        console.print(
            "[dim]Recorded unclassified — grounding \"manual\", confidence 0. "
            "Run `scout reclassify` once a key is set to score it on evidence.[/dim]"
        )

    # The research layers onto the verdict LAST: it owns the facts the
    # classifier cannot reach (founders, HQ, whether the company still exists)
    # and fills gaps, but never overwrites a judgment. See agents.apply_research.
    if research_meta.get("researched"):
        lead.llm = agents.apply_research(lead.llm, profile)

    lead = score_leads([lead], thesis)[0]
    return lead, account, profile, research_meta


@app.command("add")
def add(
    target: Annotated[
        str,
        typer.Argument(
            help="An X handle (@pollenrobotics), an x.com profile URL, or the "
                 "company's website (https://pollen-robotics.com/)."
        ),
    ],
    url: Annotated[
        str | None,
        typer.Option("--url", help="Company website, when TARGET is an X handle."),
    ] = None,
    name: Annotated[
        str | None, typer.Option("--name", help="Company name, if the site won't say it.")
    ] = None,
    bio: Annotated[
        str,
        typer.Option("--bio", help="Bio/description text to run the heuristics "
                     "against. Only what you can point at — it is stored as "
                     "evidence, not as a summary."),
    ] = "",
    note: Annotated[
        str, typer.Option("--note", help="Why you added it. Stored on the pipeline row.")
    ] = "",
    status: Annotated[
        str,
        typer.Option("--status", help="Deal-flow status to track it under: "
                     + ", ".join(STATUS_LABELS) + "."),
    ] = "longlisted",
    thesis_path: Annotated[
        Path, typer.Option("--thesis", help="Path to thesis.yaml.")
    ] = Path("thesis.yaml"),
    do_research: Annotated[
        bool,
        typer.Option("--research/--no-research", help="Crawl the site and research "
                     "the company live (name, X handle, founders, HQ, funding, and "
                     "whether it still exists) before classifying."),
    ] = True,
    do_classify: Annotated[
        bool,
        typer.Option("--classify/--no-classify", help="Read the company's website "
                     "and classify it with Claude (default), or record only what "
                     "you typed."),
    ] = True,
    force: Annotated[
        bool,
        typer.Option("--force", help="Add it even when the research finds no "
                     "company at this domain."),
    ] = False,
) -> None:
    """Add ONE company by domain and let the system fill in the rest.

    Sourcing finds companies; this is for the ones that reach you some other
    way — a founder's email, a portfolio intro, a link someone sent. Give it a
    domain and it crawls the site, researches the company live (name, X handle,
    GitHub org, founders, HQ, founding year, funding, and whether the company
    is still independent), then runs the SAME classifier and scorer every
    discovered lead goes through. A hand-added company ends up comparable to a
    sourced one instead of a row of unscorable free text.

    The research answers one question a website cannot: whether the company
    still exists as itself. An acquired or wound-down company keeps its site,
    its X account and its press coverage, and reads as a thriving independent
    startup to every other input this system has.

    Three things it deliberately does NOT do. It does not drop the company on
    the disqualifiers — you asked for it by name, so it names what fired and
    keeps it. It does not let research overwrite a judgment: the classifier
    still owns thesis fit and the scorecard. And with --no-research
    --no-classify it records only what you typed, grounded "manual", which the
    scoring treats as unverified.
    """
    settings = Settings()
    thesis = _load_thesis_or_exit(thesis_path)
    if status not in STATUS_LABELS:
        console.print(
            f"[red]Unknown status {status!r}.[/red] One of: "
            f"{', '.join(STATUS_LABELS)}."
        )
        raise typer.Exit(1)
    try:
        handle, derived_site, profile_url = _parse_add_target(target)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from None
    website = derived_site
    if url:
        normalized = web.normalize_site_url(url)
        if normalized is None:
            console.print(f"[yellow]--url {url!r} isn't a usable website — ignoring it.[/yellow]")
        else:
            website = normalized

    store = _open_store(settings)
    seeds = _load_seeds_or_default()
    console.print(f"Thesis: [bold]{_thesis_banner(thesis, seeds, store)}[/bold]")

    # Identity before anything is spent: a domain the database already
    # tracks under its X handle IS that row, not a second one keyed by slug.
    adopted = False
    if derived_site:
        owner = store.handle_for_domain(website)
        if owner and owner.lower() != handle.lower():
            owner_account = store.get_account(owner)
            console.print(f"[dim]{website} is already tracked as @{owner} — "
                          "updating that entry.[/dim]")
            handle = owner
            profile_url = owner_account.profile_url if owner_account else None
            adopted = True

    # --- crawl + research: everything the person did not have to type --------
    # One warning, not three: without a key nothing here can read anything, so
    # skip the crawl too rather than spending fetches on text no one will see.
    if not settings.anthropic_api_key and (do_research or do_classify):
        console.print(
            "[yellow]ANTHROPIC_API_KEY not set — no research, no "
            "classification. Recording what you typed.[/yellow]"
        )
        do_research = do_classify = False

    try:
        lead, account, profile, research_meta = _company_lead(
            handle, website, profile_url, store=store, settings=settings,
            thesis=thesis, name=name, bio=bio, note=note,
            do_research=do_research, do_classify=do_classify, force=force,
            rekey_to_found_handle=bool(derived_site) and not adopted,
        )
    except _NoCompany as exc:
        console.print(
            f"[red]No company found at {website}.[/red] {exc}\n"
            "[dim]Add it anyway with --force, or --no-research to skip the check.[/dim]"
        )
        raise typer.Exit(1) from None
    run_id = datetime.now(timezone.utc).strftime("manual-%Y%m%d-%H%M%S-%f")
    store.save_leads(run_id, [lead])
    _record_run(store, run_id, "manual", thesis, seeds)
    _rebuild_graph(store)
    store.set_pipeline(
        account.handle,
        status=status,
        notes=note or None,
        sourced_thesis_id=ensure_thesis_id(thesis),
    )

    verdict = lead.llm
    table = Table(box=box.SIMPLE)
    table.add_column("field")
    table.add_column("value", overflow="fold")
    table.add_row("startup", display_name(lead))
    table.add_row("profile", account.url)
    table.add_row("website", account.website or "-")
    table.add_row("score", f"{lead.score:.1f}")
    table.add_row("thesis fit", f"{verdict.thesis_fit:.2f}" if verdict.thesis_fit is not None else "-")
    round_line = FUNDING_STAGE_LABELS.get(verdict.funding_stage or "unknown", "Unknown")
    if verdict.funding_amount:
        round_line += f" · {verdict.funding_amount}"
    if verdict.funding_investors:
        round_line += f" · {', '.join(verdict.funding_investors[:4])}"
    table.add_row("round", round_line)
    table.add_row("sector", " · ".join(x for x in (verdict.sector, verdict.subsector) if x) or "-")
    table.add_row("HQ", verdict.hq or "-")
    table.add_row("founded", str(verdict.founded_year) if verdict.founded_year else "-")
    table.add_row("founders", "\n".join(verdict.founders) if verdict.founders else "-")
    table.add_row("grounding", verdict.grounding or "-")
    table.add_row("summary", verdict.product_summary or verdict.one_line_summary or "-")
    table.add_row("status", STATUS_LABELS[status])
    if verdict.research_sources:
        table.add_row("sources", "\n".join(verdict.research_sources[:5]))
    console.print(table)
    # The one finding that changes what this company IS. Loud, not a table row:
    # everything downstream — the score, the memo, the outreach draft — assumes
    # a company you can still invest in.
    if verdict.company_status in ("acquired", "merged", "shut_down"):
        console.print(
            f"[bold yellow]⚠ {COMPANY_STATUS_LABELS[verdict.company_status]}[/bold yellow] — "
            f"{verdict.company_status_note or 'no detail'} "
            f"[dim](source: {verdict.company_status_evidence or 'unstated'})[/dim]"
        )
    console.print(
        f"Added [bold]{display_name(lead)}[/bold] as "
        f"[bold]{STATUS_LABELS[status]}[/bold] (run {run_id})."
    )


# ----------------------------------------------------------------- refresh


def _capture_changes(store: Store, handle: str, lead: Lead,
                     old_status: str, old_round: str) -> list[tuple[str, str, str]]:
    """What live research found that changes what this company IS — a
    status change (acquired, shut down) or a newly cited round — recorded
    where humans and the backtest will see it. Returns the alerts to print:
    (name, label, note). Shared by `scout refresh` and `scout resolve`."""
    alerts: list[tuple[str, str, str]] = []
    new_status = lead.llm.company_status or "independent"
    if new_status != old_status and new_status != "unknown":
        store.flag_company_status(
            handle, old_status, new_status, lead.llm.company_status_note
        )
        alerts.append((display_name(lead),
                       COMPANY_STATUS_LABELS.get(new_status, new_status),
                       lead.llm.company_status_note))
    # A newly-cited round is a captured OUTCOME: this company raised
    # after we scored it — exactly the row the hindsight backtest needs
    # and nobody remembers to write down. apply_research only lets a
    # cited round land when it fills an unknown or progresses past the
    # old one, so "it changed" here already means "a raise, with a
    # source". detected_at is the detection, not the announcement — the
    # weekly refresh cadence keeps the two close for tracked companies.
    new_round = lead.llm.funding_stage or "unknown"
    if new_round != old_round and new_round != "unknown":
        recorded = store.record_outcome(
            handle,
            company=display_name(lead),
            round_stage=new_round,
            amount=lead.llm.funding_amount or "",
            investors=lead.llm.funding_investors,
            evidence=lead.llm.funding_evidence or "",
            domain=(urlparse(lead.llm.company_url
                             or lead.account.website or "").hostname
                    or "").removeprefix("www."),
            github_repo=lead.account.github_repo or "",
        )
        if recorded:
            alerts.append((display_name(lead),
                           "raised — " + FUNDING_STAGE_LABELS.get(
                               new_round, new_round)
                           + (f" · {lead.llm.funding_amount}"
                              if lead.llm.funding_amount else ""),
                           lead.llm.funding_evidence or ""))
    return alerts


@app.command()
def refresh(
    limit: Annotated[
        int | None,
        typer.Option("--limit", help="Companies to re-research this pass "
                     "(default: SCAN_REFRESH_PER_DAY)."),
    ] = None,
    handle_arg: Annotated[
        str | None,
        typer.Option("--handle", help="Refresh ONE specific company now, "
                     "ignoring the rotation and the age floor."),
    ] = None,
    thesis_path: Annotated[
        Path, typer.Option("--thesis", help="Path to thesis.yaml.")
    ] = Path("thesis.yaml"),
) -> None:
    """Re-research the tracked companies whose facts are oldest.

    Discovery watches for NEW companies; this watches the ones already in
    the pipeline (longlisted or further) for the things that change out
    from under a database: a raise, an acquisition, a shutdown. Each pass
    takes the few companies whose last research is oldest, runs the same
    live research `scout add` uses, layers the findings onto the stored
    verdict (facts fill in; judgments stay the classifier's), re-scores,
    and stamps the rotation — so a fixed daily allowance sweeps the whole
    tracked list on a cycle instead of the spend growing with it.

    Budget-gated per company against DAILY_SPEND_CAP_USD: the pass stops
    mid-list when today's envelope runs out and the skipped companies stay
    at the front of tomorrow's queue. A status change (acquired / merged /
    shut down) lands in the activity feed and the next digest.
    """
    settings = Settings()
    thesis = _load_thesis_or_exit(thesis_path)
    store = _open_store(settings, actor="agent:refresh")
    seeds = _load_seeds_or_default()
    if not settings.anthropic_api_key:
        console.print("[yellow]ANTHROPIC_API_KEY not set — refresh needs the "
                      "research agent. Nothing to do.[/yellow]")
        return

    if handle_arg:
        handles = [handle_arg.lstrip("@").lower()]
    else:
        handles = store.refresh_queue(
            min_age_days=settings.refresh_min_age_days,
            limit=limit if limit is not None else settings.scan_refresh_per_day,
        )
    if not handles:
        console.print("[green]Nothing due[/green] — every tracked company was "
                      f"researched within {settings.refresh_min_age_days} days.")
        return
    console.print(f"Thesis: [bold]{_thesis_banner(thesis, seeds, store)}[/bold]")
    console.print(f"Refreshing [bold]{len(handles)}[/bold] tracked compan"
                  f"{'y' if len(handles) == 1 else 'ies'}: "
                  + ", ".join(f"@{h}" for h in handles))

    refreshed: list[Lead] = []
    alerts: list[tuple[str, str, str]] = []  # (name, status, note)
    for handle in handles:
        left = store.daily_budget_left_usd(settings.daily_spend_cap_usd)
        if left <= 0:
            console.print(
                f"[yellow]Daily spend cap reached "
                f"(${settings.daily_spend_cap_usd:.2f}/day) — stopping. "
                f"{len(handles) - len(refreshed)} compan"
                f"{'y' if len(handles) - len(refreshed) == 1 else 'ies'} "
                "stay at the front of tomorrow's queue.[/yellow]"
            )
            break
        lead = store.latest_lead(handle)
        if lead is None or lead.llm is None:
            # In the pipeline but never classified (pre-verdict imports) —
            # research can't overlay onto nothing; stamp it so the queue
            # doesn't serve the same unresearchable row every day.
            console.print(f"[dim]@{handle}: no stored verdict — skipping.[/dim]")
            store.mark_refreshed(handle)
            continue
        domain = web.normalize_site_url(
            lead.llm.company_url or lead.account.website
        )
        if domain is None:
            console.print(f"[dim]@{handle}: no website on file — skipping.[/dim]")
            store.mark_refreshed(handle)
            continue

        console.print(f"Researching [bold]{display_name(lead)}[/bold] ({domain})...")
        try:
            profile, meta = agents.research_company(
                domain, settings, store=store,
                extra_context=_filing_context(store, handle),
                on_event=lambda kind, detail: console.print(
                    f"  [dim]{kind}: {detail[:90]}[/dim]"),
            )
        except (RuntimeError, anthropic.APIError) as exc:
            console.print(f"[yellow]@{handle}: research failed ({exc}) — "
                          "kept as-is; retried next cycle.[/yellow]")
            store.mark_refreshed(handle)
            continue
        if not meta.get("researched"):
            store.mark_refreshed(handle)
            continue

        old_status = lead.llm.company_status or "independent"
        old_round = lead.llm.funding_stage or "unknown"
        lead.llm = agents.apply_research(lead.llm, profile)
        alerts.extend(_capture_changes(store, handle, lead, old_status, old_round))
        refreshed.append(lead)
        store.mark_refreshed(handle)
        console.print(f"  [dim]~${meta.get('cost_usd', 0):.3f} · "
                      f"today ${store.spend_today_usd():.2f}"
                      + (f" of ${settings.daily_spend_cap_usd:.2f}"
                         if settings.daily_spend_cap_usd > 0 else "")
                      + "[/dim]")

    if refreshed:
        refreshed = score_leads(refreshed, thesis)
        run_id = datetime.now(timezone.utc).strftime("refresh-%Y%m%d-%H%M%S-%f")
        store.save_leads(run_id, refreshed)
        _record_run(store, run_id, "refresh", thesis, seeds)
        _rebuild_graph(store)
        console.print(f"Refreshed [bold]{len(refreshed)}[/bold] "
                      f"(run {run_id}).")
    for name, label, note in alerts:
        console.print(f"[bold yellow]⚠ {name}: {label}[/bold yellow]"
                      + (f" — {note}" if note else ""))
    if not refreshed and not alerts:
        console.print("[dim]No verdicts updated this pass.[/dim]")


# ----------------------------------------------------------------- resolve


def _is_person_signal(item: UnlinkedLead) -> bool:
    """An HN 'who wants to be hired' comment, or any HN post that links only
    to its own thread and is not a Show HN launch: a person, not a company.
    Paying to research a person by username is the wrong spend."""
    if item.source != "hn":
        return False
    host = web.registrable_domain(item.url)
    if host not in (None, "news.ycombinator.com"):
        return False
    return not item.bio.lower().startswith("show hn")


def _attach_filing(store: Store, filing_url: str, handle: str) -> None:
    """The Form D an unlinked lead came from now belongs to a real row."""
    if not store.db["sec_filings"].exists():
        return
    for row in store.db["sec_filings"].rows_where("url = ?", [filing_url], limit=1):
        store.set_filing_match(row["accession"], handle)
        matched = [f for f in store.filings_for(handle) if f["accession"] == row["accession"]]
        if matched:
            store.note_filing_matched(handle, matched[0])


@app.command()
def resolve(
    limit: Annotated[
        int | None,
        typer.Option("--limit", help="Unlinked leads to work this pass "
                     "(default: SCAN_RESOLVE_PER_DAY)."),
    ] = None,
    thesis_path: Annotated[
        Path, typer.Option("--thesis", help="Path to thesis.yaml.")
    ] = Path("thesis.yaml"),
) -> None:
    """Turn the signals discovery could not key to a company into scored leads.

    A funding headline on a publisher's site, a Show HN whose link is a demo
    video, an announcement with no X handle: discovery records these as
    unlinked leads because keying them to the publisher would be a lie.
    This pass works through them, newest first. The free move comes first —
    the article's own outbound links, matched against the company's name;
    only when that fails does a small web-search call ask which company the
    headline is about. The company then goes through the SAME path `scout
    add <domain>` uses: site crawl, live research, classifier, scorer.

    Identity is checked before anything is created: a headline about a
    company already in the database lands on that row, and a round it cites
    is captured as an outcome — "Acme raised" attaches to Acme instead of
    opening a second Acme.

    Every unlinked lead is attempted ONCE and stamped with what it became
    (bridged, no company, failed), so the same headline never spends
    tomorrow's budget. Budget-gated per lead against DAILY_SPEND_CAP_USD.
    """
    settings = Settings()
    thesis = _load_thesis_or_exit(thesis_path)
    store = _open_store(settings, actor="agent:resolve")
    seeds = _load_seeds_or_default()
    if not settings.anthropic_api_key:
        console.print("[yellow]ANTHROPIC_API_KEY not set — resolving needs the "
                      "research agent. Nothing to do.[/yellow]")
        return
    todo = store.unresolved_leads(
        limit=limit if limit is not None else settings.scan_resolve_per_day
    )
    if not todo:
        console.print("[green]Nothing to resolve[/green] — every unlinked lead "
                      "from the last 30 days has been worked.")
        return
    console.print(f"Thesis: [bold]{_thesis_banner(thesis, seeds, store)}[/bold]")
    console.print(f"Resolving [bold]{len(todo)}[/bold] unlinked lead"
                  f"{'' if len(todo) == 1 else 's'}...")

    created: list[Lead] = []
    alerts: list[tuple[str, str, str]] = []
    narrate = lambda kind, detail: console.print(f"  [dim]{kind}: {detail[:90]}[/dim]")  # noqa: E731
    for item in todo:
        headline = " ".join((item.name or item.bio).split())
        if _is_person_signal(item):
            store.mark_resolved(item.source, item.ref, "skipped:person")
            continue
        left = store.daily_budget_left_usd(settings.daily_spend_cap_usd)
        if left <= 0:
            console.print(
                f"[yellow]Daily spend cap reached "
                f"(${settings.daily_spend_cap_usd:.2f}/day) — stopping. The rest "
                "stay at the front of tomorrow's pass.[/yellow]"
            )
            break
        console.print(f"[bold]{headline[:100]}[/bold] [dim]({item.source} · {item.url})[/dim]")

        # 1) Free: the article's own links, matched against the name.
        domain: str | None = None
        x_handle: str | None = None
        html = web.fetch_page_html(item.url, settings.web_fetch_timeout_s)
        if html:
            domain = web.pick_company_domain(
                web.candidate_company_links(html, item.url), headline)
            if domain:
                console.print(f"  [dim]site: {domain} (linked from the article)[/dim]")
        # 2) Paid, small: which company is this about?
        if domain is None:
            try:
                domain, x_handle, meta = agents.locate_company(
                    headline, f"{item.bio}\n{item.url}", settings,
                    store=store, on_event=narrate,
                )
            except (RuntimeError, anthropic.APIError) as exc:
                console.print(f"  [yellow]lookup failed ({exc}) — marked failed.[/yellow]")
                store.mark_resolved(item.source, item.ref, "failed")
                continue
            if domain is None:
                console.print(f"  [dim]no single company behind it"
                              f"{' — ' + meta['note'] if meta.get('note') else ''}.[/dim]")
                store.mark_resolved(item.source, item.ref, "no_company")
                continue
            console.print(f"  [dim]site: {domain}"
                          + (f" · @{x_handle}" if x_handle else "") + "[/dim]")

        website = web.normalize_site_url(domain)
        # 3) Identity: a company already tracked IS that row.
        owner = store.handle_for_domain(website)
        prior = store.latest_lead(owner) if owner else None
        if owner:
            owner_account = store.get_account(owner)
            handle, profile_url, rekey = owner, (
                owner_account.profile_url if owner_account else None), False
            console.print(f"  [dim]already tracked as @{owner} — updating that entry.[/dim]")
        elif x_handle:
            handle, profile_url, rekey = x_handle, None, False
        else:
            handle, profile_url, rekey = web.domain_slug(website or domain), website, True
        try:
            lead, account, profile, meta = _company_lead(
                handle, website, profile_url, store=store, settings=settings,
                thesis=thesis, note=f"{headline} — via {item.source}",
                source=item.source, rekey_to_found_handle=rekey,
                extra_context=(f"{item.bio} — {item.url}" if item.source == "sec" else ""),
            )
        except _NoCompany as exc:
            console.print(f"  [dim]no company at {domain}: {exc}[/dim]")
            store.mark_resolved(item.source, item.ref, "no_company")
            continue
        except (RuntimeError, anthropic.APIError) as exc:
            console.print(f"  [yellow]research failed ({exc}) — marked failed.[/yellow]")
            store.mark_resolved(item.source, item.ref, "failed")
            continue
        if prior is not None and prior.llm is not None and lead.llm is not None:
            alerts.extend(_capture_changes(
                store, account.handle, lead,
                prior.llm.company_status or "independent",
                prior.llm.funding_stage or "unknown",
            ))
        created.append(lead)
        if item.source == "sec":
            _attach_filing(store, item.ref, account.handle)
        store.mark_resolved(item.source, item.ref, f"bridged:@{account.handle}")
        store.note_lead_resolved(account.handle, source=item.source, headline=headline,
                                 url=item.url, score=lead.score)
        console.print(f"  → [bold]{display_name(lead)}[/bold] @{account.handle} · "
                      f"score {lead.score:.1f} · today ${store.spend_today_usd():.2f}"
                      + (f" of ${settings.daily_spend_cap_usd:.2f}"
                         if settings.daily_spend_cap_usd > 0 else ""))

    if created:
        run_id = datetime.now(timezone.utc).strftime("resolve-%Y%m%d-%H%M%S-%f")
        store.save_leads(run_id, created)
        _record_run(store, run_id, "resolve", thesis, seeds)
        _rebuild_graph(store)
        console.print(f"Resolved [bold]{len(created)}[/bold] into scored leads "
                      f"(run {run_id}).")
    for name, label, note in alerts:
        console.print(f"[bold yellow]⚠ {name}: {label}[/bold yellow]"
                      + (f" — {note}" if note else ""))
    if not created:
        console.print("[dim]No new leads this pass.[/dim]")


# ------------------------------------------------------------------- graph


def _rebuild_graph(store: Store) -> None:
    """Refresh the derived edge table after a save. Best-effort: the graph
    is a VIEW of the ledger, so a failure here must never sink the run that
    produced the data — the next save rebuilds it anyway."""
    try:
        n = store.rebuild_graph(store.load_lead_ledger(include_demo=False))
        console.print(f"[dim]Knowledge graph: {n} edges.[/dim]")
    except Exception as exc:  # noqa: BLE001
        console.print(f"[yellow]Graph rebuild failed ({exc}) — "
                      "run `scout graph --rebuild` to retry.[/yellow]")


@app.command("merge")
def merge_cmd(
    source: Annotated[
        str, typer.Argument(help="The duplicate — its rows move (handle or slug).")
    ],
    target: Annotated[str, typer.Argument(help="The company that stays.")],
) -> None:
    """Fold one company's records into another's.

    The manual fix for a duplicate the identity rules did not catch, or one
    that predates them: the same company keyed once by its X handle and
    once by a slug from its domain. Every table follows — leads, pipeline
    status, votes, notes, comments, memos, refresh stamps, outcomes — and
    where both rows hold the same unique thing (a status, one person's
    vote) the TARGET's stands. Logged to the activity feed; the graph is
    rebuilt from the merged ledger.
    """
    settings = Settings()
    store = _open_store(settings)
    src = source.strip().lstrip("@")
    dst = target.strip().lstrip("@")
    if not src or not dst or src.lower() == dst.lower():
        console.print("[red]Give two different handles: the duplicate, then "
                      "the one that stays.[/red]")
        raise typer.Exit(1)
    if store.get_account(src) is None and store.latest_lead(src) is None:
        console.print(f"[red]Nothing is recorded under @{src}.[/red]")
        raise typer.Exit(1)
    moved = store.rename_handle(src, dst)
    if not moved:
        console.print(f"[yellow]Nothing to move from @{src}.[/yellow]")
        return
    table = Table(box=box.SIMPLE, title=f"@{src} → @{dst}")
    table.add_column("table")
    table.add_column("rows", justify="right")
    for name, n in sorted(moved.items()):
        table.add_row(name, str(n))
    console.print(table)
    _rebuild_graph(store)
    console.print(f"Merged [bold]@{src}[/bold] into [bold]@{dst}[/bold] "
                  f"({sum(moved.values())} rows).")


@app.command("graph")
def graph_cmd(
    name: Annotated[
        str | None,
        typer.Argument(help="A company, investor, lab, or person to look up. "
                            "Omit for the database-wide summary."),
    ] = None,
    rebuild: Annotated[
        bool, typer.Option("--rebuild", help="Re-derive all edges from the "
                           "ledger first."),
    ] = False,
) -> None:
    """The knowledge graph: who connects to whom across the whole database.

    Every edge is derived from evidence the pipeline already collected —
    investors from cited rounds, founders and their labs from research and
    bios, acquirers from sourced status changes, smart-money follows from
    the watchlist. The graph adds no new facts; it turns per-company facts
    sideways, into the questions a fund asks across companies: which backer
    keeps showing up, which lab the founders come from, what else an
    acquirer bought, which companies share an investor.
    """
    settings = Settings()
    store = _open_store(settings)
    if rebuild or not store.all_graph_edges():
        _rebuild_graph(store)

    if name:
        from scout.graph import REL_LABELS, node_key

        key = node_key(name)
        edges = store.graph_edges(key)
        if not edges:
            console.print(f"[yellow]No edges for {name!r}.[/yellow] "
                          "It may not be in the database, or nothing links to it yet.")
            raise typer.Exit(1)
        label = next((e["src_label"] for e in edges if e["src_key"] == key),
                     next((e["dst_label"] for e in edges if e["dst_key"] == key), name))
        table = Table(title=f"Connections — {label}", box=box.SIMPLE)
        table.add_column("relationship")
        table.add_column("node", overflow="fold")
        table.add_column("evidence", overflow="fold", style="dim")
        for edge in edges:
            outbound = edge["src_key"] == key
            other = edge["dst_label"] if outbound else edge["src_label"]
            rel = REL_LABELS.get(edge["rel"], edge["rel"])
            arrow = f"→ {rel}" if outbound else f"← {rel}"
            table.add_row(arrow, other, edge.get("evidence") or "")
        console.print(table)
        related = store.graph_related(key)
        if related:
            console.print("[bold]Also connected through shared backers/watchers:[/bold]")
            for row in related[:10]:
                console.print(f"  {row['company_label']} [dim](via "
                              f"{row['via_label']})[/dim]")
        return

    edges = store.all_graph_edges()
    if not edges:
        console.print("[yellow]No edges yet[/yellow] — run `scout run`, "
                      "`scout add` or `scout refresh` to populate the database.")
        return
    n_nodes = len({e["src_key"] for e in edges} | {e["dst_key"] for e in edges})
    console.print(f"[bold]{n_nodes}[/bold] nodes · [bold]{len(edges)}[/bold] edges\n")

    sections = [
        ("Top investors (portfolio companies in this database)",
         store.graph_hubs("invested_in", end="src")),
        ("Top labs (founder alumni here)", store.graph_hubs("alum_of", end="dst")),
        ("Acquirers", store.graph_hubs("acquired_by", end="dst")),
        ("Most active watchers", store.graph_hubs("follows", end="src")),
    ]
    for title, hubs in sections:
        hubs = [h for h in hubs if h[2] > 0]
        if not hubs:
            continue
        table = Table(title=title, box=box.SIMPLE)
        table.add_column("node")
        table.add_column("connections", justify="right")
        for _key, label, n in hubs:
            table.add_row(label, str(n))
        console.print(table)
    from scout.graph import watchlist_candidates

    seeds = _load_seeds_or_default()
    suggested = watchlist_candidates(edges, seeds.watchers)
    if suggested:
        console.print("[bold]Graph suggests watching[/bold] (connected to 2+ "
                      "tracked companies — find their X handle, then add to "
                      "the watchlist):")
        for name, n in suggested:
            console.print(f"  {name} [dim]({n} companies)[/dim]")
    console.print("[dim]`scout graph <name>` shows one node's connections.[/dim]")


# --------------------------------------------------------------------- inspect


@app.command()
def inspect(
    handle: Annotated[str, typer.Argument(help="Account handle, with or without @.")],
    source: Annotated[
        Source, typer.Option(help="Data source: twscrape (free) or xapi (paid).")
    ] = Source.twscrape,
) -> None:
    """Score a single account and explain every signal (cache-first)."""
    handle = handle.lstrip("@").lower()
    settings = Settings()
    thesis = _load_thesis_or_exit(Path("thesis.yaml"))
    store = _open_store(settings)

    try:
        account = store.get_account(handle)
        adapter: SourceAdapter | None = None
        if account is None:
            adapter = _build_adapter(source, settings, store)
            with console.status(f"Looking up @{handle} via {source.value}..."):
                account = asyncio.run(adapter.fetch_account(handle))
        if account is None:
            console.print(f"[red]@{handle} not found.[/red]")
            raise typer.Exit(1)

        tweets = store.get_tweets(account.id, settings.tweets_per_account)
        if not tweets:
            if adapter is None:
                adapter = _build_adapter(source, settings, store)
            with console.status(f"Fetching tweets for @{handle}..."):
                tweets = asyncio.run(
                    adapter.fetch_tweets(account, limit=settings.tweets_per_account)
                )

        signals, disqualified = run_heuristics(account, tweets, thesis)
        lead = Lead(account=account, signals=signals, disqualified=disqualified)
        if not disqualified:
            sites = _fetch_candidate_sites([(account, tweets)], settings, store)
            if sites:
                site = sites[account.handle.lower()]
                console.print(f"[dim]website: {site.url} → {site.status} "
                              f"({len(site.text)} chars extracted)[/dim]")
            verdicts = classify([(account, tweets)], thesis, settings,
                                store=store, sites=sites)
            lead.llm = verdicts.get(account.handle.lower())
        lead = score_leads([lead], thesis)[0]

        console.print(
            f"\n[bold]@{account.handle}[/bold] — {account.name} "
            f"({account.followers:,} followers, {len(tweets)} cached tweets)"
        )
        if account.bio:
            console.print(f"[dim]{account.bio}[/dim]")
        console.print(account.url)

        table = Table(title="Signal breakdown")
        table.add_column("signal")
        table.add_column("value", justify="right")
        table.add_column("weight", justify="right")
        table.add_column("contribution", justify="right")
        table.add_column("detail", overflow="fold")
        for s in lead.signals:
            table.add_row(
                s.name, f"{s.value:.2f}", f"{s.weight:g}", f"{s.contribution:.1f}", s.detail
            )
        console.print(table)

        if disqualified:
            console.print(
                "[red bold]DISQUALIFIED[/red bold] — would be dropped in a full run."
            )
        if lead.llm is not None:
            v = lead.llm
            verdict_table = Table(title="LLM verdict")
            verdict_table.add_column("field")
            verdict_table.add_column("value", overflow="fold")
            verdict_table.add_row("is_founder", str(v.is_founder))
            verdict_table.add_row("stage", v.stage or "-")
            verdict_table.add_row("sector", v.sector or "-")
            verdict_table.add_row("subsector", v.subsector or "-")
            verdict_table.add_row("business_model", v.business_model or "-")
            verdict_table.add_row("product_summary", v.product_summary or "-")
            verdict_table.add_row("grounding", v.grounding or "-")
            verdict_table.add_row("thesis_fit",
                                  f"{v.thesis_fit:.2f}" if v.thesis_fit is not None else "-")
            verdict_table.add_row("fit_reason", v.fit_reason or "-")
            verdict_table.add_row("one_line_summary", v.one_line_summary)
            verdict_table.add_row("why_interesting", v.why_interesting)
            verdict_table.add_row("confidence", f"{v.confidence:.2f}")
            console.print(verdict_table)
        elif not disqualified:
            console.print("[dim]No LLM verdict (missing API key).[/dim]")

        console.print(f"Final score: [bold]{lead.score:.1f}[/bold] / 100")
    except typer.Exit:
        raise
    except BudgetExceededError as exc:
        console.print(f"[red]X API spend cap reached:[/red] {exc}")
        _print_budget_line(store, settings)
        raise typer.Exit(1) from None
    except RuntimeError as exc:
        console.print(f"[red]Cannot inspect:[/red] {exc}")
        raise typer.Exit(1) from None
    except Exception as exc:
        console.print(f"[red]{type(exc).__name__}:[/red] {exc}")
        raise typer.Exit(1) from None


# ---------------------------------------------------------------------- export


@app.command()
def export(
    fmt: Annotated[
        ExportFormat,
        typer.Option("--format", help="Export format: md, csv, or both."),
    ] = ExportFormat.md,
    pipeline: Annotated[
        bool,
        typer.Option(
            "--pipeline",
            help="Export the deal-flow pipeline (status, notes, outreach, briefs) "
            "instead of the last run.",
        ),
    ] = False,
) -> None:
    """Re-export the most recent run (or, with --pipeline, the deal flow)."""
    settings = Settings()
    store = _open_store(settings)

    if pipeline:
        from scout.export import pipeline_rows, write_pipeline_csv

        try:
            thesis = load_thesis(Path("thesis.yaml"))
        except OSError:
            thesis = None
        rows = pipeline_rows(store, thesis)
        if not rows:
            console.print("[yellow]Pipeline is empty — shortlist leads first.[/yellow]")
            raise typer.Exit()
        path = write_pipeline_csv(rows, settings.out_dir)
        console.print(f"Exported [bold]{len(rows)}[/bold] pipeline rows: [bold]{path}[/bold]")
        return

    leads = store.load_latest_leads()
    if not leads:
        console.print("[yellow]No previous runs found — try `scout run` first.[/yellow]")
        raise typer.Exit()

    paths: list[Path] = []
    thesis = _load_thesis_or_exit(Path("thesis.yaml"))
    if fmt in (ExportFormat.csv, ExportFormat.both):
        paths.append(write_csv(leads, settings.out_dir, thesis))
    if fmt in (ExportFormat.md, ExportFormat.both):
        paths.append(write_markdown(leads, thesis, settings.out_dir))
    rendered = ", ".join(f"[bold]{p}[/bold]" for p in paths)
    console.print(f"Re-exported [bold]{len(leads)}[/bold] leads: {rendered}")


# ---------------------------------------------------------------------- budget


@app.command()
def memo(
    handle: Annotated[str, typer.Argument(help="Startup handle to write a memo for.")],
    depth: Annotated[
        str, typer.Option(help="quick | standard | deep (deep does live web research).")
    ] = "standard",
    focus: Annotated[
        str, typer.Option(help="Optional question to steer the memo.")
    ] = "",
    thesis_path: Annotated[
        Path, typer.Option("--thesis", help="Path to thesis.yaml.")
    ] = Path("thesis.yaml"),
) -> None:
    """Write one investment memo, headlessly.

    Same generation path the UI uses; this is what the worker shells out to
    so memos can be produced on a schedule instead of only by a human at a
    browser."""
    if depth not in ("quick", "standard", "deep"):
        console.print(f"[red]Unknown depth:[/] {depth} (quick | standard | deep)")
        raise typer.Exit(1)
    settings = Settings()
    store = _open_store(settings)
    # Resolves the firm's thesis, so a worker-written memo is judged against
    # the same thesis the scheduled run sourced under.
    thesis = _resolve_thesis_or_exit(store, thesis_path)
    key = handle.lstrip("@").lower()
    lead = next(
        (entry.lead for entry in store.load_lead_ledger(include_demo=True)
         if entry.lead.account.handle.lower() == key),
        None,
    )
    if lead is None:
        console.print(f"[red]No lead data for[/] @{key} — run discovery first.")
        raise typer.Exit(1)

    from scout.memos import generate_memo as _generate

    console.print(f"Writing a [bold]{depth}[/bold] memo for [bold]@{key}[/bold]…")
    def _narrate(kind: str, detail: str) -> None:
        console.print(f"  [dim]{kind}: {detail}[/dim]" if detail else f"  [dim]{kind}[/dim]")

    result = _generate(store, settings, thesis, lead, depth=depth, focus=focus,
                       on_event=_narrate if depth == "deep" else None)
    if not result["written"]:
        console.print(f"[yellow]No memo written:[/] {result['reason']}")
        raise typer.Exit(1)
    console.print(
        f"[green]Memo saved[/] — {result['sources']} sources, "
        f"{result['searches']} searches."
        if result.get("is_ai") else
        "[yellow]Saved the data-only skeleton[/] — add an Anthropic key for the "
        "full analysis."
    )


# ------------------------------------------------------------ worker & jobs


@app.command()
def worker(
    once: Annotated[
        bool, typer.Option("--once", help="Drain the queue and exit (for cron).")
    ] = False,
    poll: Annotated[int, typer.Option(help="Seconds between empty-queue polls.")] = 5,
    max_jobs: Annotated[
        int | None, typer.Option(help="Stop after this many jobs.")
    ] = None,
    bootstrap: Annotated[
        bool,
        typer.Option("--bootstrap", help="Create the default schedules if none exist."),
    ] = False,
) -> None:
    """Run the background worker: schedules fire, queued jobs execute.

    Run this under systemd (see deploy/) for a firm that wants Scout
    sourcing every weekday without anyone pressing a button."""
    from scout.worker import bootstrap_schedules, run_worker

    settings = Settings()
    store = _open_store(settings)
    if bootstrap:
        created = bootstrap_schedules(store)
        console.print(
            f"Created {len(created)} default schedule(s)." if created
            else "Schedules already configured — nothing to bootstrap."
        )
    executed = run_worker(store, settings, once=once, poll_seconds=poll,
                          max_jobs=max_jobs)
    if once:
        console.print(f"Executed [bold]{executed}[/bold] job(s).")


@app.command("jobs")
def jobs_cmd(
    status: Annotated[
        str, typer.Option(help="Filter: queued | running | done | failed | cancelled.")
    ] = "",
    limit: Annotated[int, typer.Option(help="How many to show.")] = 20,
    enqueue: Annotated[
        str, typer.Option("--enqueue", help="Queue a job: run_pipeline | digest | verify.")
    ] = "",
    cancel: Annotated[int | None, typer.Option("--cancel", help="Cancel a queued job by id.")] = None,
) -> None:
    """List the job queue, or add to it."""
    from scout.jobs import JOB_KINDS, job_label

    settings = Settings()
    store = _open_store(settings)

    if cancel is not None:
        ok = store.cancel_job(cancel)
        console.print(
            f"Cancelled job {cancel}." if ok
            else f"[yellow]Job {cancel} is not queued[/] — running and finished "
                 "jobs cannot be cancelled."
        )
        return

    if enqueue:
        if enqueue not in JOB_KINDS:
            console.print(f"[red]Unknown job kind:[/] {enqueue} "
                          f"({', '.join(sorted(JOB_KINDS))})")
            raise typer.Exit(1)
        job_id = store.enqueue_job(enqueue, {}, dedupe=True)
        console.print(
            f"Queued job [bold]{job_id}[/bold]." if job_id
            else "[yellow]An equivalent job is already queued or running.[/]"
        )
        return

    rows = store.jobs(status=status or None, limit=limit)
    if not rows:
        console.print("No jobs yet. Queue one with --enqueue, or start the "
                      "worker with --bootstrap for the default schedules.")
        return
    table = Table(box=box.SIMPLE)
    for column in ("id", "job", "status", "attempts", "created", "detail"):
        table.add_column(column)
    tint = {"done": "green", "failed": "red", "running": "cyan",
            "cancelled": "dim"}
    for row in rows:
        detail = row.get("error") or ", ".join(
            f"{k}={v}" for k, v in (row.get("result") or {}).items()
            if k != "log_path"
        )
        colour = tint.get(row["status"], "yellow")
        table.add_row(
            str(row["id"]),
            job_label(row["kind"], row.get("payload")),
            f"[{colour}]{row['status']}[/{colour}]",
            f"{row.get('attempts', 0)}/{row.get('max_attempts', 3)}",
            _short_ts(row.get("created_at")),
            (detail or "")[:60],
        )
    console.print(table)


@app.command("schedule")
def schedule_cmd(
    list_only: Annotated[bool, typer.Option("--list", help="Show schedules.")] = False,
    add: Annotated[
        str, typer.Option("--add", help="Job kind to schedule: run_pipeline | digest.")
    ] = "",
    at: Annotated[
        str, typer.Option("--at", help="Daily time, HH:MM (with --add).")
    ] = "",
    every: Annotated[
        int | None, typer.Option("--every", help="Interval in minutes (with --add).")
    ] = None,
    tz: Annotated[str, typer.Option(help="Timezone for --at, e.g. Europe/London.")] = "UTC",
    weekdays: Annotated[
        bool, typer.Option("--weekdays", help="Monday–Friday only.")
    ] = False,
    name: Annotated[str, typer.Option(help="Label for the schedule.")] = "",
    enable: Annotated[int | None, typer.Option("--enable", help="Enable a schedule by id.")] = None,
    disable: Annotated[int | None, typer.Option("--disable", help="Disable a schedule by id.")] = None,
    delete: Annotated[int | None, typer.Option("--delete", help="Delete a schedule by id.")] = None,
) -> None:
    """Manage recurring work — the reason Scout keeps sourcing without you."""
    from scout.jobs import JOB_KINDS, JOB_LABELS, ScheduleSpec

    settings = Settings()
    store = _open_store(settings)

    for schedule_id, enabled in ((enable, True), (disable, False)):
        if schedule_id is not None:
            store.set_schedule_enabled(schedule_id, enabled)
            console.print(f"Schedule {schedule_id} "
                          f"{'enabled' if enabled else 'disabled'}.")
            return
    if delete is not None:
        store.delete_schedule(delete)
        console.print(f"Deleted schedule {delete}.")
        return

    if add:
        if add not in JOB_KINDS:
            console.print(f"[red]Unknown job kind:[/] {add} "
                          f"({', '.join(sorted(JOB_KINDS))})")
            raise typer.Exit(1)
        spec = ScheduleSpec(
            daily_at=at or None,
            every_minutes=every,
            weekdays=[0, 1, 2, 3, 4] if weekdays else [],
            tz=tz,
        )
        try:
            spec.validate_spec()
        except ValueError as exc:
            console.print(f"[red]{exc}[/]")
            raise typer.Exit(1) from exc
        schedule_id = store.upsert_schedule(
            name or JOB_LABELS.get(add, add), add, spec, {}
        )
        console.print(f"Schedule [bold]{schedule_id}[/bold] — {spec.describe()}.")
        return

    rows = store.schedules()
    if not rows:
        console.print("No schedules. Add one, e.g.:\n"
                      "  scout schedule --add run_pipeline --at 06:00 --weekdays "
                      "--tz Europe/London\n"
                      "or run [bold]scout worker --bootstrap[/bold] for the defaults.")
        return
    table = Table(box=box.SIMPLE)
    for column in ("id", "name", "when", "next run", "state"):
        table.add_column(column)
    for row in rows:
        table.add_row(
            str(row["id"]), row["name"],
            row["spec"].describe() if row["spec"] else "[red]invalid[/red]",
            _short_ts(row.get("next_run_at")) if row["enabled"] else "—",
            "[green]on[/green]" if row["enabled"] else "[dim]off[/dim]",
        )
    console.print(table)


@app.command()
def digest(
    window: Annotated[str, typer.Option(help="daily | weekly.")] = "daily",
    force: Annotated[
        bool, typer.Option("--force", help="Send even when nothing happened.")
    ] = False,
) -> None:
    """Post the Slack digest now (the scheduled version runs via the worker)."""
    from scout import notify

    settings = Settings()
    store = _open_store(settings)
    if not notify.slack_configured(store):
        console.print("[yellow]No Slack webhook configured[/] — set it in "
                      "Settings → Notifications.")
        raise typer.Exit(1)
    hours = 168 if window == "weekly" else 24
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    data = notify.digest_data(store, since, window=window)
    if not data["has_content"] and not force:
        console.print("Nothing happened worth reporting — not sending. "
                      "(--force overrides.)")
        return
    ok = notify.post_slack(store, notify.digest_fallback_text(data),
                           notify.digest_blocks(data))
    console.print("[green]Digest sent.[/]" if ok
                  else "[red]Slack rejected the digest[/] — check the webhook.")


def _short_ts(value: str | None) -> str:
    """'Aug 03 14:22' from an ISO timestamp — table-friendly."""
    if not value:
        return "—"
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%b %d %H:%M")
    except ValueError:
        return str(value)[:16]


@app.command()
def hindsight(
    outcomes_path: Annotated[
        Path,
        typer.Option("--outcomes", help="YAML of companies that raised, plus controls."),
    ] = Path("outcomes.yaml"),
    cutoff: Annotated[
        str, typer.Option("--cutoff", help="Point-in-time date, YYYY-MM-DD.")
    ] = "",
    months_ago: Annotated[
        int,
        typer.Option("--months-ago", help="Cutoff as N months back (if --cutoff unset)."),
    ] = 18,
    threshold: Annotated[
        float, typer.Option(help="Score at or above which a lead counts as surfaced.")
    ] = 60.0,
    blinded: Annotated[
        bool,
        typer.Option("--blinded", help="Also score with names redacted, to measure "
                                       "how much the model is recognising rather "
                                       "than judging."),
    ] = False,
    sweep: Annotated[
        int,
        typer.Option("--sweep", help="Run N cutoffs six months apart, to show "
                                     "how each signal's power moves over time."),
    ] = 0,
    suggest: Annotated[
        bool,
        typer.Option("--suggest-weights", help="Propose thesis weights from the "
                                               "measured predictive power."),
    ] = False,
    out: Annotated[
        Path, typer.Option("--out", help="Where to write the markdown report.")
    ] = Path("out"),
    thesis_path: Annotated[
        Path, typer.Option("--thesis", help="Path to thesis.yaml.")
    ] = Path("thesis.yaml"),
) -> None:
    """Backtest the scorer: would it have surfaced these companies pre-round?

    Reconstructs each company's public evidence as it stood on the cutoff
    date (HN archive + GitHub starring timestamps), scores it with the same
    pipeline production uses, and compares against a control group that did
    not go on to raise. Writes a report with recall, separation (AUC), lead
    time, and a plainly stated list of what the exercise cannot show.
    """
    from scout import hindsight as hs

    settings = Settings()
    store = _open_store(settings)
    thesis = _resolve_thesis_or_exit(store, thesis_path)

    outcomes: list = []
    controls: list = []
    if outcomes_path.exists():
        try:
            outcomes, controls = hs.load_outcomes(outcomes_path)
        except Exception as exc:
            console.print(f"[red]Could not read {outcomes_path}:[/] {exc}")
            raise typer.Exit(1) from exc
    # Auto-captured rounds from the refresh — the self-accumulating half of
    # the dataset. Curated YAML wins key collisions (it usually carries the
    # real announce date; the auto row only knows when the refresh noticed).
    auto = [hs.outcome_from_auto(row) for row in store.auto_outcomes()]
    # Matched Form Ds: the one outcomes source with a real first-sale date.
    for row in store.matched_filings():
        tracked = store.latest_lead(row["matched_handle"])
        domain = ""
        if tracked is not None:
            domain = (urlparse(
                (tracked.llm.company_url if tracked.llm else None)
                or tracked.account.website or "").hostname or "").removeprefix("www.")
        outcome = hs.outcome_from_filing(row, domain=domain)
        if outcome is not None:
            auto.append(outcome)
    if auto:
        before = len(outcomes)
        outcomes = hs.merge_outcomes(outcomes, auto)
        console.print(
            f"[dim]{len(outcomes) - before} auto-captured outcome(s) merged "
            f"from the refresh ledger ({len(auto)} total on file).[/dim]"
        )
    if not outcomes:
        console.print(
            f"[red]No outcomes to test.[/red] Curate {outcomes_path} (see "
            "outcomes.example.yaml) — or let the daily refresh capture "
            "rounds automatically as tracked companies raise."
        )
        raise typer.Exit(1)


    if cutoff:
        try:
            when = datetime.fromisoformat(cutoff).replace(tzinfo=timezone.utc)
        except ValueError:
            console.print(f"[red]--cutoff must be YYYY-MM-DD, got[/] {cutoff!r}")
            raise typer.Exit(1) from None
    else:
        when = datetime.now(timezone.utc) - timedelta(days=int(months_ago * 30.44))

    console.print(
        f"Backtesting [bold]{len(outcomes)}[/bold] outcomes against "
        f"[bold]{len(controls)}[/bold] controls, as of "
        f"[bold]{when:%d %B %Y}[/bold]."
    )
    # If the weights under test were derived from an earlier backtest, this
    # run is in-sample and will flatter itself. Say so before it produces a
    # number, not after.
    prior_backtest = store.get_setting("weights_from_backtest")
    if prior_backtest:
        console.print(f"[yellow]{hs.CIRCULARITY_WARNING}[/yellow]")
    if not controls:
        console.print(
            "[yellow]No controls supplied[/] — recall without a control group "
            "cannot show whether the scorer discriminates, and weight "
            "suggestions stay off until both sides have samples. The refresh "
            "auto-captures only the RAISED side; add a `controls:` "
            "list of companies from the same window that did not raise."
        )

    with Progress(console=console) as progress:
        task = progress.add_task("Reconstructing evidence…",
                                 total=len(outcomes) + len(controls))

        def on_progress(done: int, total: int, company: str) -> None:
            progress.update(task, completed=done,
                            description=f"Reconstructing… {company[:32]}")

        report = hs.run_backtest(
            outcomes, controls, when, thesis, settings,
            threshold=threshold, blinded=blinded, on_progress=on_progress,
        )
    if prior_backtest:
        try:
            report.weights_from_backtest = int(prior_backtest)
        except ValueError:
            report.weights_from_backtest = 0

    metrics = report.metrics()
    table = Table(box=box.SIMPLE, title=f"Hindsight — as of {when:%d %b %Y}")
    for column in ("company", "score", "rank", "surfaced", "lead time", "evidence"):
        table.add_column(column)
    for verdict in sorted(report.outcomes, key=lambda v: -v.score):
        table.add_row(
            verdict.company,
            f"{verdict.score:.0f}",
            str(verdict.rank or "—"),
            "[green]yes[/green]" if verdict.surfaced else "[red]no[/red]",
            f"{verdict.lead_time_months} mo" if verdict.lead_time_months else "—",
            verdict.evidence[:48],
        )
    console.print(table)
    console.print(
        f"Recall [bold]{metrics.recall:.0%}[/bold] at a threshold of "
        f"{threshold:.0f} · AUC [bold]{metrics.auc:.2f}[/bold] "
        f"(0.5 = coin flip)"
        + (f" · median lead [bold]{metrics.median_lead_days / 30.44:.1f}[/bold] months"
           if metrics.median_lead_days else "")
    )

    # ---- Which individual signals carried the information.
    evaluation = report.evaluate_signals(thesis.weights)
    if evaluation.underpowered:
        console.print(f"\n[yellow]{evaluation.notes[0]}[/yellow]")
    else:
        sig_table = Table(box=box.SIMPLE, title="Which signals predicted it")
        for column in ("signal", "AUC", "95% CI", "coverage", "adds", "verdict"):
            sig_table.add_column(column)
        for finding in evaluation.ranked:
            marginal = ("—" if finding.marginal_auc is None
                        else f"{finding.marginal_auc:+.3f}")
            tint = "green" if finding.significant else "dim"
            sig_table.add_row(
                finding.name,
                f"[{tint}]{finding.auc:.2f}[/{tint}]",
                f"{finding.ci_low:.2f}–{finding.ci_high:.2f}",
                f"{finding.coverage:.0%}", marginal, finding.verdict,
            )
        console.print(sig_table)
        for note in evaluation.notes:
            console.print(f"[dim]{note}[/dim]")

    trends = []
    if sweep > 1:
        console.print(f"\nSweeping [bold]{sweep}[/bold] cutoffs six months apart…")
        cutoffs = hs.sweep_cutoffs(when, n_windows=sweep, months_apart=6)
        sweep_results = hs.run_sweep(
            outcomes, controls, cutoffs, thesis, settings, threshold=threshold,
        )
        trends = hs.build_signal_trends(sweep_results, thesis.weights)
        if trends:
            trend_table = Table(box=box.SIMPLE, title="Signal power over time")
            trend_table.add_column("signal")
            for point in trends[0].points:
                trend_table.add_column(point[0][:7])
            trend_table.add_column("reading")
            for trend in trends:
                trend_table.add_row(
                    trend.name,
                    *[f"{point[1]:.2f}" for point in trend.points],
                    ("[yellow]" + trend.summary + "[/yellow]"
                     if trend.decayed else trend.summary),
                )
            console.print(trend_table)
        for saved_cutoff, saved in sweep_results:
            store.save_backtest({**saved.model_dump(mode="json"),
                                 "metrics": saved.metrics().model_dump()})

    if suggest:
        from scout.signal_eval import suggest_weights as _suggest

        proposals = _suggest(evaluation, thesis.weights)
        if not proposals:
            console.print("\n[yellow]Not enough evidence to propose weights.[/]")
        else:
            weight_table = Table(box=box.SIMPLE,
                                 title="Weights suggested by the evidence")
            for column in ("signal", "current", "suggested", "why"):
                weight_table.add_column(column)
            for proposal in proposals:
                weight_table.add_row(
                    proposal.name, f"{proposal.current:.0f}",
                    f"{proposal.suggested:.0f} ({proposal.delta:+.0f})"
                    if proposal.delta else f"{proposal.suggested:.0f}",
                    proposal.reason,
                )
            console.print(weight_table)
            console.print(
                "[dim]Shrunk halfway toward the evidence on purpose — one "
                "backtest on one window is evidence, not proof. Apply in "
                "Settings → Signals & scoring.[/dim]"
            )

    out.mkdir(parents=True, exist_ok=True)
    report_path = out / f"hindsight_{when:%Y%m%d}.md"
    markdown = hs.render_report(report, signal_evaluation=evaluation)
    if trends:
        markdown += "\n" + "\n".join(hs.render_trend_section(trends))
    report_path.write_text(markdown, encoding="utf-8")
    store.save_backtest({**report.model_dump(mode="json"),
                         "metrics": metrics.model_dump()})
    console.print(f"\nReport: [bold]{report_path}[/bold]")


@app.command()
def migrate(
    owner: Annotated[
        str, typer.Option("--owner", help="Email of the person whose solo work this is.")
    ] = "",
) -> None:
    """Adopt a single-user database into the multiplayer schema.

    Idempotent and additive: attributes existing triage/notes/overrides to
    --owner, snapshots current memos as version 1 so regeneration can never
    destroy them, and imports past triage decisions as that person's votes
    (marked as imports) so disagreement and taste features have real data
    from day one.
    """
    settings = Settings()
    store = _open_store(settings)
    owner = (owner or os.environ.get("SCOUT_OWNER_EMAIL", "")).strip().lower()
    if not owner:
        console.print(
            "[red]--owner is required[/] — the email of the person whose "
            "solo judgments these are, e.g. --owner you@yourfund.com"
        )
        raise typer.Exit(1)
    console.print(f"Migrating [bold]{store.db_path}[/bold] for [bold]{owner}[/bold]…")
    try:
        counts = store.migrate_multiplayer(owner)
    except Exception as exc:
        console.print(f"[red]Migration failed:[/] {exc}")
        raise typer.Exit(1) from exc
    console.print(
        f"Attributed [bold]{counts['attributed']}[/bold] existing judgment rows · "
        f"snapshotted [bold]{counts['memo_versions']}[/bold] memos as v1 · "
        f"imported [bold]{counts['votes']}[/bold] triage decisions as votes."
    )
    console.print("[dim]Safe to re-run; nothing is overwritten.[/dim]")


def _warm_context(store: Store, thesis_path: Path):
    """(ledger, pipeline, network, paths, company key → best ledger entry)."""
    from scout import intros
    from scout.graph import company_node

    ledger = store.load_lead_ledger()
    pipeline = store.all_pipeline()
    if ledger and not store.all_graph_edges():
        _rebuild_graph(store)
    firm = _resolve_thesis_or_exit(store, thesis_path, "").firm_name or ""
    net = intros.network_for(store, ledger, pipeline, firm_name=firm)
    paths = intros.warm_paths(store.all_graph_edges(), net)
    by_company: dict = {}
    for entry in ledger:
        key = company_node(entry.lead)[0]
        if key not in by_company or entry.lead.score > by_company[key].lead.score:
            by_company[key] = entry
    return ledger, pipeline, net, paths, by_company


@app.command()
def network(
    investors: Annotated[
        str | None,
        typer.Option("--investors", help="Funds and angels you have a relationship "
                     "with, comma- or newline-separated. Replaces the list."),
    ] = None,
    people: Annotated[
        str | None,
        typer.Option("--people", help="People who would make an intro — advisors, "
                     "founders you know, partners' friends. 'Name', '@handle', or "
                     "'Name (@handle)'. Replaces the list."),
    ] = None,
    thesis_path: Annotated[Path, typer.Option("--thesis")] = Path("thesis.yaml"),
) -> None:
    """Who the firm knows — the other end of every warm-intro path.

    Most of it is derived: portfolio companies (status Allocated), the
    companies you are talking to (contacted / meeting / diligence), and
    every investor cited on a portfolio company (your co-investors). The
    two lists here cover what Scout cannot see. Firm-private: never
    published.
    """
    from scout.intros import parse_list

    settings = Settings()
    store = _open_store(settings)
    if investors is not None:
        store.set_setting("network_investors", "\n".join(parse_list(investors)))
    if people is not None:
        store.set_setting("network_people", "\n".join(parse_list(people)))
    _ledger, _pipeline, net, _paths, _by = _warm_context(store, thesis_path)

    def show(title: str, items) -> None:
        items = sorted(items)
        console.print(f"[bold]{title}[/bold] ({len(items)})"
                      + (f": {', '.join(items[:12])}" + (" …" if len(items) > 12 else "")
                         if items else " [dim]— none[/dim]"))

    show("Portfolio (Allocated)", net.portfolio.values())
    show("In conversation (contacted / meeting / diligence)", net.met.values())
    show("Funds you listed", net.investors.values())
    show("People you listed", list(net.people.values()) + list(net.handles.values()))
    if net.empty:
        console.print("[dim]Empty — mark portfolio companies Allocated in the "
                      "pipeline, or add lists: scout network --investors 'Accel, "
                      "Index' --people 'Jane Doe (@jane)'.[/dim]")


@app.command()
def intros(
    company: Annotated[
        str | None,
        typer.Argument(help="A company name or handle. Omit to rank every "
                            "company by its warmest path."),
    ] = None,
    thesis_path: Annotated[Path, typer.Option("--thesis")] = Path("thesis.yaml"),
) -> None:
    """Warm-intro paths: who in your network connects to a company.

    Graded by who you would actually ask — 3: your firm already backs it,
    or its founder is someone you backed or listed; 2: its investor
    co-invested with you or is a fund you listed, or you have met its
    founder on another deal; 1: a founder shares a lab with someone you
    know, or a person you listed follows it on X. Every path is two cited
    facts meeting in the knowledge graph; none is inferred.
    """
    from scout.graph import company_node, node_key
    from scout.intros import warmth

    settings = Settings()
    store = _open_store(settings)
    _ledger, pipeline, net, paths, by_company = _warm_context(store, thesis_path)
    if net.empty and not net.firm_key:
        console.print("[yellow]Your network is empty[/yellow] — see `scout network`.")
        return
    dots = {3: "[green]●●●[/green]", 2: "[yellow]●●○[/yellow]", 1: "[dim]●○○[/dim]"}

    if company:
        key = node_key(company)
        if key not in by_company:
            lead = store.latest_lead(company.lstrip("@"))
            key = company_node(lead)[0] if lead is not None else key
        if key not in by_company:
            console.print(f"[red]No company matching {company!r}.[/red]")
            raise typer.Exit(1)
        name = display_name(by_company[key].lead)
        if key in net.portfolio:
            console.print(f"[green]{name} is in your portfolio.[/green]")
            return
        found = paths.get(key, [])
        if not found:
            console.print(f"No warm path to [bold]{name}[/bold] yet — nothing in "
                          "your network touches its investors, founders or labs.")
            return
        console.print(f"[bold]{name}[/bold] — {len(found)} warm path"
                      f"{'s' if len(found) != 1 else ''}:")
        for path in found:
            console.print(f"  {dots[path.strength]} {path.text}  [dim]→ ask "
                          f"{path.via}[/dim]")
            if path.evidence:
                console.print(f"        [dim]evidence: {path.evidence[:120]}[/dim]")
        return

    rows = []
    for key, found in paths.items():
        entry = by_company.get(key)
        if entry is None:
            continue
        status = (pipeline.get(entry.lead.account.handle.lower()) or {}).get("status") or "new"
        if status == "passed":
            continue
        rows.append((warmth(found), entry.lead.score, key, entry, status, found))
    if not rows:
        console.print("No warm paths yet — nothing in your network touches a tracked "
                      "company. `scout network` shows what the network holds.")
        return
    rows.sort(key=lambda r: (-r[0], -r[1]))
    table = Table(title="Warm-intro paths", box=box.SIMPLE)
    for col in ("", "company", "status", "score", "warmest path", "more"):
        table.add_column(col, overflow="fold", no_wrap=col in ("", "company"))
    for strength, score, _key, entry, status, found in rows[:25]:
        table.add_row(dots[strength], display_name(entry.lead),
                      STATUS_LABELS.get(status, status), f"{score:.0f}",
                      found[0].text, f"+{len(found) - 1}" if len(found) > 1 else "")
    console.print(table)
    console.print("[dim]`scout intros <company>` for every path and its evidence.[/dim]")


@app.command("yield")
def yield_cmd() -> None:
    """Which discovery sources and X queries produce companies you triage.

    Per source: companies scored, triaged (longlisted or further), passed,
    and — the number that decides whether to switch a source off — how
    many triaged companies NO other source found. Then the X query bank,
    query by query. Both are measured over every run and triage decision
    in the database; the strategy agent reads the same numbers.
    """
    from scout.insights import query_yield, source_yield

    settings = Settings()
    store = _open_store(settings)
    ledger = store.load_lead_ledger()
    pipeline = store.all_pipeline()
    sources = source_yield(ledger, pipeline)
    if not sources:
        console.print("[dim]Nothing scored yet — run `scout run` first.[/dim]")
        return

    table = Table(title="Discovery sources", box=box.SIMPLE)
    for col, just in (("source", "left"), ("scored", "right"), ("triaged", "right"),
                      ("hit rate", "right"), ("only here", "right"),
                      ("passed", "right"), ("", "left")):
        table.add_column(col, justify=just, no_wrap=col == "source")
    for y in sources:
        verdict = ("[red]nothing triaged[/red]" if y.dead else
                   "[yellow]all also found elsewhere[/yellow]" if y.redundant else "")
        table.add_row(y.label, str(y.scored), str(y.triaged), f"{y.hit_rate:.0%}",
                      str(y.unique_triaged), str(y.passed), verdict)
    console.print(table)
    console.print("[dim]only here = triaged companies no other source surfaced — "
                  "what you would lose by switching the source off.[/dim]")

    queries = query_yield(store.query_hits(),
                          {e.lead.account.handle.lower() for e in ledger}, pipeline)
    if queries:
        qt = Table(title="X query bank", box=box.SIMPLE)
        for col, just in (("query", "left"), ("category", "left"),
                          ("surfaced", "right"), ("triaged", "right"), ("", "left")):
            qt.add_column(col, justify=just, overflow="fold")
        for q in queries[:25]:
            qt.add_row(q.query, q.category, str(q.surfaced), str(q.triaged),
                       "[red]dead[/red]" if q.dead else "")
        console.print(qt)


@app.command()
def early(
    limit: Annotated[int, typer.Option("--limit", help="How many to show.")] = 20,
    thesis_path: Annotated[
        Path, typer.Option("--thesis", help="Path to thesis.yaml.")
    ] = Path("thesis.yaml"),
) -> None:
    """Pre-seed and seed: who to meet before anyone else, ranked by how early
    they are and how much has just changed around them, not by how proven they
    look. `scout growth` is the Series B and C list. Reads what is already
    stored; costs nothing."""
    from scout.window import early_call

    store = _open_store(Settings())
    thesis = _resolve_thesis_or_exit(store, thesis_path, "")
    passed = {h.lower() for h, row in store.all_pipeline().items()
              if row.get("status") == "passed"}
    ranked = [
        (call, entry.lead) for entry in store.load_lead_ledger()
        if entry.lead.account.handle.lower() not in passed
        and (call := early_call(entry.lead, thesis)) is not None and call.score > 0
    ]
    if not ranked:
        console.print("[dim]No classified startups yet — run `scout run` first.[/dim]")
        return
    ranked.sort(key=lambda pair: (-pair[0].score, pair[1].account.handle))
    table = Table(title=f"Earliest {min(limit, len(ranked))} of {len(ranked)}")
    table.add_column("Early", justify="right")
    table.add_column("Startup", style="bold")
    table.add_column("Why")
    for call, lead in ranked[:limit]:
        table.add_row(f"{call.score:.0f}", f"{display_name(lead)}\n[dim]@{lead.account.handle}[/dim]",
                      " · ".join(call.reasons))
    console.print(table)


@app.command()
def growth(
    limit: Annotated[int, typer.Option("--limit", help="How many to show.")] = 20,
    thesis_path: Annotated[
        Path, typer.Option("--thesis", help="Path to thesis.yaml.")
    ] = Path("thesis.yaml"),
) -> None:
    """Series B and C candidates: companies whose last round was an A or B, or
    that are scaling with no round on file, ranked by what they have built and
    thesis fit. Reads what is already stored; costs nothing."""
    from scout.score import company_quality
    from scout.tracks import track_of
    from scout.window import growth_window, round_line

    store = _open_store(Settings())
    thesis = _resolve_thesis_or_exit(store, thesis_path, "")
    if "growth" not in thesis.tracks:
        console.print("[yellow]This thesis has the growth track off[/yellow] — add "
                      "\"growth\" to `tracks` in thesis.yaml.")
        return
    passed = {h.lower() for h, row in store.all_pipeline().items()
              if row.get("status") == "passed"}
    # Rescored in memory, so rows stored under older rules rank correctly too.
    ranked = [
        x for x in score_leads([e.lead for e in store.load_lead_ledger()], thesis)
        if x.llm and x.llm.is_founder and track_of(x, thesis) == "growth"
        and x.account.handle.lower() not in passed
    ]
    if not ranked:
        console.print("[dim]No growth-stage companies yet — run `scout run` first.[/dim]")
        return
    table = Table(title=f"Growth stage: top {min(limit, len(ranked))} of {len(ranked)}")
    table.add_column("Score", justify="right")
    table.add_column("Startup", style="bold")
    table.add_column("Last round")
    table.add_column("Why")
    for lead in ranked[:limit]:
        why = []
        if (quality := company_quality(lead.llm, thesis)) is not None:
            why.append(f"quality {quality:.0f}")
        if lead.llm.thesis_fit is not None:
            why.append(f"fit {lead.llm.thesis_fit:.0%}")
        why += growth_window(lead).reasons
        table.add_row(f"{lead.score:.0f}",
                      f"{display_name(lead)}\n[dim]@{lead.account.handle}[/dim]",
                      round_line(lead), " · ".join(why))
    console.print(table)


@app.command()
def forward(
    horizon: Annotated[
        int, typer.Option(help="Days after first sight a raise must land within "
                               "to count as a catch (90, 180 or 365 are typical).")
    ] = 180,
    threshold: Annotated[
        float, typer.Option(help="Score that counts as 'flagged' for precision "
                                 "and recall.")
    ] = 60.0,
    all_sources: Annotated[
        bool, typer.Option("--all-sources", help="Count rounds the tracked refresh "
                           "detected as well as SEC Form Ds. Inflated: the refresh "
                           "only re-researches startups you already triaged.")
    ] = False,
    as_json: Annotated[
        bool, typer.Option("--json", help="Print the full report as JSON.")
    ] = False,
) -> None:
    """Did Scout catch them at the time? The forward scorecard.

    Each startup is frozen at its FIRST score — the one Scout gave it under
    that day's thesis — and checked against the raises recorded since (SEC
    Form D first-sale dates; with --all-sources, refresh-detected rounds
    too). Only startups first seen at least --horizon days ago count as hits
    or misses, and the rates are withheld until there are enough of both.
    The backtest (`scout hindsight`) asks what today's thesis would have
    ranked; this asks what Scout actually ranked, back then.
    """
    from rich.markdown import Markdown

    from scout.forward import build_forward, inputs_from_store, render_markdown

    try:
        settings = Settings()
        store = _open_store(settings)
        sightings, raises = inputs_from_store(store)
        if not sightings:
            console.print("[dim]No startups sighted yet — run `scout run` first.[/dim]")
            return
        report = build_forward(
            sightings, raises, horizon_days=horizon, threshold=threshold,
            sources=("form_d", "detected") if all_sources else ("form_d",),
        )
    except Exception as exc:  # a clean message, never a traceback
        console.print(f"[red]Forward scorecard failed:[/red] {exc}")
        raise typer.Exit(1) from exc
    if as_json:
        print(report.model_dump_json(indent=2))
        return
    console.print(Markdown(render_markdown(report)))


@app.command()
def doctor(
    offline: Annotated[
        bool, typer.Option("--offline", help="Skip the network probes.")
    ] = False,
    thesis_path: Annotated[
        Path, typer.Option("--thesis", help="Path to thesis.yaml.")
    ] = Path("thesis.yaml"),
    seeds_path: Annotated[
        Path, typer.Option("--seeds", help="Path to seeds.yaml.")
    ] = Path("seeds.yaml"),
    thesis_id: Annotated[
        str, typer.Option("--thesis-id", help="Check a specific thesis "
                                              "(default: the firm's).")
    ] = "",
) -> None:
    """Is this installation ready to source? Every part, and the fix.

    Keys, X cookies, the thesis and seeds, the database, the worker and its
    schedules, then a probe of every host the current config would use —
    from THIS machine, with THIS config (SEC gets the real User-Agent,
    GitHub the real token). Judged against one outcome: will the daily
    scan produce classified leads. Spends nothing: the Anthropic probe is
    the free models endpoint and Slack is never posted to.

    Exits 1 when something blocks the scan, so scripts and deploys can
    gate on it.
    """
    from scout import doctor as dr

    settings = Settings()
    store = _open_store(settings)
    thesis: Thesis | None = None
    thesis_error = ""
    try:
        thesis = _resolve_thesis_or_exit(store, thesis_path, thesis_id)
    except typer.Exit:
        thesis_error = f"{thesis_path} did not load"
    seeds = _resolve_seeds(store, seeds_path, thesis_id)

    checks = dr.config_checks(settings, thesis, seeds, store, thesis_error=thesis_error)
    if not offline:
        with console.status("Probing the hosts this config would use..."):
            checks += dr.network_checks(settings, thesis, seeds)

    marks = {"ok": "[green]✓[/green]", "warn": "[yellow]![/yellow]",
             "fail": "[red]✗[/red]", "info": "[dim]·[/dim]"}
    table = Table(box=box.SIMPLE, show_header=False, pad_edge=False)
    table.add_column("", width=1)
    table.add_column("check", style="bold", no_wrap=True)
    table.add_column("detail", overflow="fold")
    area = None
    for check in checks:
        if check.area != area:
            area = check.area
            table.add_row("", f"[dim]{area.upper()}[/dim]", "")
        detail = check.detail
        if check.fix and check.status in ("warn", "fail", "info"):
            detail += f"\n[dim]→ {check.fix}[/dim]"
        table.add_row(marks[check.status], check.name, detail)
    console.print(table)
    ready, summary = dr.verdict(checks)
    console.print(f"[bold {'green' if ready else 'red'}]{summary}[/]"
                  + ("" if not offline else " [dim](network not checked)[/dim]"))
    if not ready:
        raise typer.Exit(1)


@app.command()
def budget() -> None:
    """Both spend ledgers: today's envelope, Claude to date, X API vs its cap."""
    settings = Settings()
    store = _open_store(settings)

    # The daily envelope — the number that makes an unattended daily scan safe.
    today = store.spend_today_usd()
    day_cap = settings.daily_spend_cap_usd
    if day_cap > 0:
        console.print(
            f"Today's envelope: [bold]${today:.2f}[/bold] of ${day_cap:.2f} "
            "(DAILY_SPEND_CAP_USD, Claude + X API; resets at midnight UTC)"
        )
        console.print(ProgressBar(total=day_cap, completed=min(today, day_cap),
                                  width=40))
    else:
        console.print(f"Today's spend: [bold]${today:.2f}[/bold] "
                      "(daily cap disabled — DAILY_SPEND_CAP_USD=0)")

    llm_total = store.llm_spend_usd()
    console.print(f"\nClaude spend to date: [bold]${llm_total:.2f}[/bold] "
                  f"({settings.claude_model})")

    spent = store.xapi_spend_usd()
    cap = settings.xapi_spend_cap_usd
    remaining = max(cap - spent, 0.0)
    reads_left = int(remaining / settings.xapi_cost_per_post_read)
    console.print(f"\nX API budget: [bold]${spent:.2f}[/bold] spent of ${cap:.2f} cap")
    console.print(ProgressBar(total=cap, completed=min(spent, cap), width=40))
    console.print(
        f"\n~[bold]{reads_left:,}[/bold] tweet reads remaining "
        f"@ ${settings.xapi_cost_per_post_read}/post"
    )
    console.print(f"Ledger: [dim]{store.db_path.resolve()}[/dim]")


# ---------------------------------------------------------------------- source


_X_STRATEGIES = {"lists", "searches", "bio", "graph"}
_DISCOVERY_STRATEGIES = {"github", "hn", "arxiv", "rss", "sec", "yc"}


@app.command("source")
def source_preview(
    strategy: Annotated[
        str,
        typer.Option(
            help="Comma-separated subset of: lists,searches,bio,graph,github,hn "
            "(default: all)."
        ),
    ] = "all",
    max_accounts: Annotated[
        int | None, typer.Option(help="Cap X-sourced accounts (default: settings).")
    ] = None,
    thesis_path: Annotated[Path, typer.Option("--thesis")] = Path("thesis.yaml"),
    seeds_path: Annotated[Path, typer.Option("--seeds")] = Path("seeds.yaml"),
) -> None:
    """Preview DISCOVERY only: which accounts each strategy finds, raw.

    No scoring, no LLM, no exports — the recall/precision eyeball tool.
    Free: twscrape + GitHub + HN (no paid X API calls).
    """
    settings = Settings()
    thesis = _load_thesis_or_exit(thesis_path)
    seeds = _load_seeds_or_exit(seeds_path)
    store = _open_store(settings)
    effective_max = max_accounts if max_accounts is not None else settings.max_accounts

    if strategy == "all":
        # Stage-aware default: only the strategies that fit thesis.target_stages.
        chosen = {"lists", "searches"} | (
            {"bio", "graph"} if thesis.bio_graph_active else set()
        )
        chosen |= thesis.active_discovery_sources
        console.print(
            f"Targeting stages: [bold]{', '.join(thesis.hunted_stages)}[/bold] (tracks: {', '.join(thesis.tracks)}) → "
            f"strategies: {', '.join(sorted(chosen))}"
        )
    else:
        chosen = {s.strip() for s in strategy.split(",") if s.strip()}
    unknown = chosen - _X_STRATEGIES - _DISCOVERY_STRATEGIES
    if unknown:
        console.print(f"[red]Unknown strategies:[/red] {', '.join(sorted(unknown))}")
        raise typer.Exit(1)

    store.scan_start("source preview", os.getpid(), phases=["discovering"])
    store.scan_update("discovering", ", ".join(sorted(chosen)))
    x_accounts: list[Account] = []
    x_chosen = chosen & _X_STRATEGIES
    if x_chosen:
        try:
            from scout.ingest.twscrape_src import TwscrapeSource

            adapter = TwscrapeSource(settings, store)
            with console.status(f"X discovery ({', '.join(sorted(x_chosen))})..."):
                x_accounts = asyncio.run(
                    adapter.fetch_accounts(
                        seeds,
                        max_accounts=effective_max,
                        strategies=x_chosen,
                        search_categories=thesis.active_search_categories,
                        recent_follow_days=settings.recent_follow_days,
                        time_budget_s=settings.sourcing_time_budget_s,
                    )
                )
        except RuntimeError as exc:
            console.print(f"[yellow]X strategies skipped:[/yellow] {exc}")
        except Exception as exc:
            console.print(f"[yellow]X discovery failed ({exc}) — continuing.[/yellow]")

    discovered, unlinked = _run_discovery(
        chosen & _DISCOVERY_STRATEGIES, seeds, thesis, settings, store
    )
    accounts = _merge_accounts(x_accounts, discovered)
    accounts = _reconcile_identities(accounts, store)
    _enrich_accounts(accounts, store, thesis, settings)

    if not accounts and not unlinked:
        console.print(
            "[yellow]Nothing discovered — check credentials/seeds, or loosen queries.[/yellow]"
        )
        store.scan_finish("done", "nothing discovered")
        raise typer.Exit()

    by_strategy: dict[str, int] = {}
    for account in accounts:
        by_strategy[account.source] = by_strategy.get(account.source, 0) + 1
    console.print(
        "Found via: "
        + "  ·  ".join(f"[bold]{k}[/bold] {v}" for k, v in sorted(by_strategy.items()))
    )

    table = Table(title=f"Discovered accounts ({len(accounts)})")
    table.add_column("via")
    table.add_column("handle")
    table.add_column("name", overflow="fold")
    table.add_column("bio", overflow="fold", max_width=60)
    table.add_column("new follows", overflow="fold")
    for account in sorted(accounts, key=lambda a: (a.source, a.handle.lower())):
        table.add_row(
            account.source,
            f"@{account.handle}",
            account.name,
            " ".join(account.bio.split())[:120],
            ", ".join(account.recent_followed_by),
        )
    console.print(table)

    if unlinked:
        missing = Table(title=f"Unlinked leads — no X handle ({len(unlinked)})")
        missing.add_column("via")
        missing.add_column("ref")
        missing.add_column("what", overflow="fold", max_width=60)
        missing.add_column("url", overflow="fold")
        for lead in unlinked:
            missing.add_row(lead.source, lead.ref, lead.bio[:100], lead.url)
        console.print(missing)

    console.print(
        "[dim]Preview only — nothing scored or exported. "
        "Run `scout run` for the full pipeline.[/dim]"
    )
    store.scan_finish("done")


# ---------------------------------------------------------------------- verify


@app.command()
def verify(
    max_leads: Annotated[
        int, typer.Option("--max", help="How many top leads to hydrate.")
    ] = 50,
    tweets_each: Annotated[
        int, typer.Option("--tweets", help="Tweets to pull per account (paid).")
    ] = 10,
    min_score: Annotated[
        float, typer.Option(help="Only hydrate leads at/above this score.")
    ] = 0.0,
    discovered: Annotated[
        bool,
        typer.Option(
            "--discovered",
            help="Hydrate recently-DISCOVERED accounts (github/hn/twscrape finds) "
            "instead of the latest scored run.",
        ),
    ] = False,
) -> None:
    """Hydrate the current shortlist with FRESH paid X API data and re-score.

    The precision instrument at the end of the funnel: discovery stays free,
    only the shortlist costs money (~$0.01/profile + $0.005/tweet, hard-capped
    by XAPI_SPEND_CAP_USD).
    """
    settings = Settings()
    thesis = _load_thesis_or_exit(Path("thesis.yaml"))
    store = _open_store(settings)

    if discovered:
        shortlist = store.recent_discovered_accounts(days=7)[:max_leads]
        leads = [Lead(account=account) for account in shortlist]
        if not leads:
            console.print(
                "[yellow]No recently discovered accounts — run `scout source` first.[/yellow]"
            )
            raise typer.Exit(1)
    else:
        leads = [
            lead
            for lead in store.load_latest_leads()
            if lead.score >= min_score and not lead.disqualified
        ][:max_leads]
        if leads and all(lead.account.source == "demo" for lead in leads):
            console.print(
                "[yellow]Latest run is the demo (fake handles) — refusing to spend "
                "money on it. Use `scout verify --discovered` or run a real "
                "`scout run` first.[/yellow]"
            )
            raise typer.Exit(1)
        if not leads:
            console.print(
                "[yellow]No shortlist to verify — run `scout run` (or `scout source` "
                "+ `scout run`) first.[/yellow]"
            )
            raise typer.Exit(1)

    est = len(leads) * (
        settings.xapi_cost_per_user_read
        + tweets_each * settings.xapi_cost_per_post_read
    )
    console.print(
        f"Hydrating [bold]{len(leads)}[/bold] leads via X API "
        f"(worst case ≈ [bold]${est:.2f}[/bold], cap ${settings.xapi_spend_cap_usd:.2f})."
    )

    verify_phases = ["hydrating", "reading websites", "classifying"]
    if settings.verify_top_n > 0:
        verify_phases.append("verifying")
    verify_phases.append("scoring & saving")
    store.scan_start("verify", os.getpid(), phases=verify_phases)
    ok = False
    try:
        from scout.ingest.xapi_src import XApiSource

        adapter = XApiSource(settings, store)
        store.scan_update("hydrating", f"{len(leads)} leads via paid X API",
                          done=0, total=len(leads), unit="items")

        async def hydrate() -> list[tuple[Account, list[Tweet]]]:
            out: list[tuple[Account, list[Tweet]]] = []
            for i, lead in enumerate(leads, start=1):
                stale = lead.account
                store.scan_update("hydrating", f"{i}/{len(leads)} leads hydrated",
                                  done=i, total=len(leads), unit="items")
                try:
                    account = await adapter.fetch_account(stale.handle, fresh=True)
                    if account is None:
                        console.print(
                            f"[yellow]@{stale.handle} not found — skipped.[/yellow]"
                        )
                        continue
                    # Preserve discovery provenance on the fresh record.
                    account.source = stale.source or account.source
                    account.github_repo = stale.github_repo
                    for watcher in stale.followed_by:
                        if watcher not in account.followed_by:
                            account.followed_by.append(watcher)
                    tweets = await adapter.fetch_tweets(account, limit=tweets_each)
                    out.append((account, tweets))
                except BudgetExceededError:
                    console.print(
                        "[yellow]Budget cap reached — verifying what we have.[/yellow]"
                    )
                    break
                except Exception as exc:
                    console.print(
                        f"[yellow]@{stale.handle} hydration failed ({exc}) — skipped.[/yellow]"
                    )
            return out

        with console.status("Hydrating shortlist..."):
            hydrated = asyncio.run(hydrate())
        if not hydrated:
            console.print("[red]Nothing hydrated — check token/budget.[/red]")
            raise typer.Exit(1)

        accounts = [account for account, _ in hydrated]
        _enrich_accounts(accounts, store, thesis, settings)
        tweets_by_handle = {
            account.handle.lower(): tweets for account, tweets in hydrated
        }
        fresh_leads: list[Lead] = []
        for account, tweets in hydrated:
            signals, disqualified = run_heuristics(account, tweets, thesis)
            if not disqualified:
                fresh_leads.append(Lead(account=account, signals=signals))

        candidates = [
            (lead.account, tweets_by_handle.get(lead.account.handle.lower(), []))
            for lead in fresh_leads
            if lead.signals_hit
        ]
        v_sites: dict[str, SitePage] = {}
        if candidates:
            v_sites = _fetch_candidate_sites(candidates, settings, store)
            console.print(
                f"Classifying [bold]{len(candidates)}[/bold] candidates with Claude..."
            )
            store.scan_update("classifying", f"{len(candidates)} candidates",
                              done=0, total=len(candidates), unit="items")
            verdicts = classify(
                candidates, thesis, settings, store=store,
                progress=lambda done, total: store.scan_update(
                    "classifying", f"{done}/{total} classified by Claude",
                    done=done, total=total, unit="items"),
                sites=v_sites,
            )
            for lead in fresh_leads:
                lead.llm = verdicts.get(lead.account.handle.lower())

        _verification_pass(fresh_leads, tweets_by_handle, v_sites,
                           thesis, settings, store)

        store.scan_update("scoring & saving")
        fresh_leads = score_leads(fresh_leads, thesis)
        run_id = datetime.now(timezone.utc).strftime("verify-%Y%m%d-%H%M%S-%f")
        store.save_leads(run_id, fresh_leads)
        _record_run(store, run_id, "xapi", thesis, _load_seeds_or_default())
        csv_path = write_csv(fresh_leads, settings.out_dir, thesis)
        md_path = write_markdown(fresh_leads, thesis, settings.out_dir)
        print_top_table(fresh_leads, thesis=thesis)
        console.print(f"Verified [bold]{len(fresh_leads)}[/bold] leads (run {run_id}).")
        console.print(f"CSV: [bold]{csv_path}[/bold]  Report: [bold]{md_path}[/bold]")
        _print_budget_line(store, settings)
        ok = True
    except typer.Exit:
        raise
    except BudgetExceededError as exc:
        console.print(f"[red]X API spend cap reached:[/red] {exc}")
        _print_budget_line(store, settings)
        raise typer.Exit(1) from None
    except RuntimeError as exc:
        console.print(f"[red]Cannot verify:[/red] {exc}")
        raise typer.Exit(1) from None
    except Exception as exc:
        console.print(f"[red]{type(exc).__name__}:[/red] {exc}")
        raise typer.Exit(1) from None
    finally:
        store.scan_finish("done" if ok else "failed")


# -------------------------------------------------------------------- strategy


@app.command()
def strategy(
    description: Annotated[
        str, typer.Argument(help="Your thesis in plain language, quoted.")
    ],
    apply: Annotated[
        bool, typer.Option("--apply", help="Write the proposal to thesis.yaml + seeds.yaml.")
    ] = False,
    thesis_path: Annotated[Path, typer.Option("--thesis")] = Path("thesis.yaml"),
    seeds_path: Annotated[Path, typer.Option("--seeds")] = Path("seeds.yaml"),
) -> None:
    """AI strategy agent: thesis in plain language -> full sourcing config.

    Prints the proposed targeting, query bank, and watchlist with the agent's
    rationale. Add --apply to write it (weights/params/prompt are untouched).
    """
    from scout.agents import apply_strategy, generate_strategy, validate_watchlist

    settings = Settings()
    thesis = _load_thesis_or_exit(thesis_path)
    seeds = _load_seeds_or_exit(seeds_path)
    store = _open_store(settings)

    from scout.insights import performance_block_for

    performance = performance_block_for(store)
    if performance:
        console.print("[dim]Feeding measured query yield + graph-derived "
                      "watchlist leads to the strategy agent.[/dim]")
    try:
        with console.status("Designing sourcing strategy with Claude..."):
            proposal = generate_strategy(description, thesis, seeds, settings,
                                         performance=performance)
    except RuntimeError as exc:
        console.print(f"[red]Cannot generate strategy:[/red] {exc}")
        raise typer.Exit(1) from None

    with console.status("Validating watchlist handles (free, via twscrape)..."):
        _, invalid_handles, validated = validate_watchlist(
            proposal.watchlist, settings, store
        )
    invalid_set = set(invalid_handles)

    console.print(f"\n[bold]Thesis:[/bold] {proposal.thesis}")
    console.print(f"[dim]{proposal.rationale}[/dim]\n")
    table = Table(title="Proposed sourcing strategy")
    table.add_column("field")
    table.add_column("proposal", overflow="fold")
    rows = [
        ("target_stages", ", ".join(proposal.target_stages)),
        ("keywords", ", ".join(proposal.keywords)),
        ("target_bios", ", ".join(proposal.target_bios)),
        ("sectors", ", ".join(proposal.sectors)),
        ("disqualifiers", ", ".join(proposal.disqualifiers)),
        ("searches_departure", "\n".join(proposal.searches_departure)),
        ("searches_stealth_intent", "\n".join(proposal.searches_stealth_intent)),
        ("searches_hiring", "\n".join(proposal.searches_hiring)),
        ("searches_launch", "\n".join(proposal.searches_launch)),
        ("searches_growth", "\n".join(proposal.searches_growth)),
        ("bio_searches", ", ".join(proposal.bio_searches)),
        ("github_topics", ", ".join(proposal.github_topics)),
        ("watchlist", ", ".join(
            f"[red strike]{h}[/red strike]" if h in invalid_set else h
            for h in proposal.watchlist
        )),
    ]
    for field, value in rows:
        table.add_row(field, value or "[dim](keep current)[/dim]")
    console.print(table)
    if invalid_set:
        console.print(
            f"[yellow]{len(invalid_set)} watchlist handle(s) not found on X "
            f"(struck through) — dropped on --apply.[/yellow]"
        )
    elif not validated:
        console.print(
            "[dim]Watchlist handles not validated — configure twscrape cookies "
            "to check they exist.[/dim]"
        )

    if apply:
        from scout.config import save_seeds, save_thesis

        if invalid_set:
            proposal = proposal.model_copy(update={
                "watchlist": [h for h in proposal.watchlist if h not in invalid_set]
            })
            console.print(
                f"Dropped [bold]{len(invalid_set)}[/bold] unresolvable handles: "
                + ", ".join(sorted(invalid_set))
            )
        new_thesis, new_seeds = apply_strategy(proposal, thesis, seeds)
        save_thesis(new_thesis, thesis_path)
        save_seeds(new_seeds, seeds_path)
        console.print(
            f"Applied to [bold]{thesis_path}[/bold] + [bold]{seeds_path}[/bold]. "
            "Run `scout source` to preview discovery."
        )
    else:
        console.print("[dim]Preview only — re-run with --apply to write the config.[/dim]")


# --------------------------------------------------------------------- publish


def _vercel_linked(docs: Path, settings: Settings) -> bool:
    """Whether `scout publish --vercel` has somewhere to deploy: a project
    linked in docs/ (`vercel link`, one-time) or a token for a headless
    deploy from the worker."""
    return (docs / ".vercel" / "project.json").exists() or bool(settings.vercel_token)


def _deploy_to_vercel(docs: Path, settings: Settings) -> str:
    """Deploy the rendered directory as a static Vercel production
    deployment; returns the URL. The CLI does the work — no build, the
    files are the site — so the requirements are the CLI itself and a
    linked project (or VERCEL_TOKEN)."""
    import shutil
    import subprocess as sp

    if shutil.which("vercel") is None:
        raise RuntimeError(
            "Vercel CLI not found — `npm i -g vercel`, then run `vercel link` "
            "once inside docs/ (or set VERCEL_TOKEN for headless deploys)."
        )
    if not _vercel_linked(docs, settings):
        raise RuntimeError(
            "docs/ is not linked to a Vercel project — run `vercel link` inside "
            "docs/ once (or set VERCEL_TOKEN in .env)."
        )
    args = ["vercel", "deploy", "--prod", "--yes"]
    if settings.vercel_token:
        args += ["--token", settings.vercel_token]
    result = sp.run(args, cwd=str(docs), capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout).strip()[-800:])
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    return lines[-1] if lines else "(no URL reported)"


@app.command()
def publish(
    push: Annotated[
        bool,
        typer.Option("--push", help="Commit docs/ and push — updates GitHub Pages."),
    ] = False,
    vercel: Annotated[
        bool,
        typer.Option("--vercel", help="Deploy docs/ to Vercel (production) with "
                     "the Vercel CLI — needs `vercel link` once in docs/, or "
                     "VERCEL_TOKEN."),
    ] = False,
    auto: Annotated[
        bool,
        typer.Option("--auto", help="The scheduled form: push and/or deploy "
                     "wherever configured (DIGEST_REPO, a linked Vercel project); "
                     "just render when nothing is."),
    ] = False,
    thesis_path: Annotated[Path, typer.Option("--thesis")] = Path("thesis.yaml"),
) -> None:
    """Render the phone app (docs/) and, optionally, deploy it.

    A read-only, installable snapshot of the deal flow — four views behind
    a tab bar: Startups (search, sort, filters), Funnel (pipeline by
    status), Graph (the knowledge-graph canvas), Alerts (acquisitions,
    arrivals, movers) — plus a manifest and service worker so it opens
    offline. Lead data only — never notes, votes, spend, secrets or config.

    Two hosts, same output: --push commits docs/ to DIGEST_REPO for GitHub
    Pages; --vercel deploys it to Vercel, where the bundled middleware puts
    a password on it (set DIGEST_PASSWORD in the Vercel project). The
    worker runs `publish --auto` every morning after the digest, so the
    deployed app is never older than today's run.
    """
    import subprocess as sp

    from scout.publish import build_digest

    settings = Settings()
    thesis = _load_thesis_or_exit(thesis_path)
    store = _open_store(settings)
    docs = Path("docs")
    path = build_digest(store, thesis, docs)
    console.print(f"Digest written: [bold]{path}[/bold]")
    if auto:
        push = bool(settings.digest_repo)
        vercel = _vercel_linked(docs, settings)
        if not push and not vercel:
            console.print("[dim]No deploy target configured (DIGEST_REPO or a "
                          "linked Vercel project) — rendered only.[/dim]")
            return
    if not push and not vercel:
        console.print("[dim]Re-run with --push (GitHub Pages) or --vercel to "
                      "deploy it.[/dim]")
        return
    if vercel:
        try:
            url = _deploy_to_vercel(docs, settings)
        except RuntimeError as exc:
            console.print(f"[red]Vercel deploy failed:[/red] {exc}")
            raise typer.Exit(1) from None
        console.print(f"Deployed to Vercel — [bold]{url}[/bold] [dim](the password "
                      "is the DIGEST_PASSWORD env var in the Vercel project; "
                      "unset = open)[/dim]")
        if not push:
            return
    if not settings.digest_repo:
        console.print(
            "[red]DIGEST_REPO is not set in .env[/red] — point it at a PUBLIC "
            "repo (e.g. https://github.com/you/scout-digest.git). The digest "
            "repo is separate from the code repo on purpose: only the rendered "
            "page goes public."
        )
        raise typer.Exit(1)

    def git(*args: str) -> sp.CompletedProcess:
        return sp.run(["git", "-C", str(docs), *args], capture_output=True, text=True)

    # docs/ is its own tiny checkout of the digest repo (ignored by the code repo).
    if not (docs / ".git").exists():
        git("init", "-b", "main")
        git("remote", "add", "origin", settings.digest_repo)
    git("add", "-A")
    commit = git("commit", "-m", "Update digest")
    if commit.returncode != 0 and "nothing to commit" in (commit.stdout + commit.stderr):
        console.print("Digest unchanged — nothing to push.")
        return
    pushed = git("push", "-u", "origin", "main")
    if pushed.returncode != 0:
        console.print(f"[red]git push failed:[/red] {pushed.stderr.strip()}")
        raise typer.Exit(1)
    console.print("Pushed — GitHub Pages refreshes in about a minute.")


# ----------------------------------------------------------------------- probe


@app.command()
def probe(
    list_id: Annotated[
        str | None,
        typer.Option(help="Optionally probe list-member billing with this List ID."),
    ] = None,
) -> None:
    """Empirically settle the unverified X API facts (~$0.20–0.50, budget-guarded).

    Checks: auth works; /2/users/search availability on pay-per-use; recent
    search accepts our departure queries; engagement operators are rejected.
    Every call is recorded in the spend ledger.
    """
    import httpx as _httpx

    settings = Settings()
    store = _open_store(settings)
    if not settings.x_bearer_token:
        console.print("[red]X_BEARER_TOKEN not set — cannot probe.[/red]")
        raise typer.Exit(1)

    headers = {"Authorization": f"Bearer {settings.x_bearer_token}"}
    results: list[tuple[str, str]] = []

    def guard(worst_case: float) -> None:
        spent = store.xapi_spend_usd()
        if spent + worst_case > settings.xapi_spend_cap_usd:
            raise BudgetExceededError(
                f"probe would exceed cap (${spent:.2f} + ${worst_case:.2f} "
                f"> ${settings.xapi_spend_cap_usd:.2f})"
            )

    def record(endpoint: str, posts: int, users: int) -> None:
        cost = (
            posts * settings.xapi_cost_per_post_read
            + users * settings.xapi_cost_per_user_read
        )
        store.record_xapi_usage(endpoint, posts, users, cost)

    try:
        with _httpx.Client(
            base_url="https://api.x.com/2", headers=headers, timeout=20
        ) as client:
            # 1. auth + user read
            guard(settings.xapi_cost_per_user_read)
            r = client.get("/users/by", params={"usernames": "jack"})
            record("probe:users/by", 0, len(r.json().get("data", [])) if r.is_success else 0)
            results.append(
                ("auth + GET /2/users/by", "OK" if r.is_success else f"HTTP {r.status_code}")
            )
            if not r.is_success:
                raise RuntimeError(f"auth failed: HTTP {r.status_code} — {r.text[:200]}")

            # 2. users/search availability (the big unknown)
            guard(10 * settings.xapi_cost_per_user_read)
            r = client.get("/users/search", params={"query": "stealth", "max_results": 10})
            record("probe:users/search", 0, len(r.json().get("data", [])) if r.is_success else 0)
            results.append(
                (
                    "GET /2/users/search (people/bio search)",
                    "AVAILABLE on this tier ✓"
                    if r.is_success
                    else f"NOT available (HTTP {r.status_code})",
                )
            )

            # 3. departure query on recent search
            guard(10 * settings.xapi_cost_per_post_read)
            r = client.get(
                "/tweets/search/recent",
                params={"query": '"some personal news" openai', "max_results": 10},
            )
            record(
                "probe:search/recent", len(r.json().get("data", [])) if r.is_success else 0, 0
            )
            results.append(
                (
                    "recent search: departure query",
                    f"OK ({len(r.json().get('data', []))} hits)"
                    if r.is_success
                    else f"HTTP {r.status_code}",
                )
            )

            # 4. engagement operator should be REJECTED (free to confirm)
            r = client.get(
                "/tweets/search/recent",
                params={"query": "stealth min_faves:20", "max_results": 10},
            )
            if r.is_success:
                record(
                    "probe:min_faves", len(r.json().get("data", [])), 0
                )
            results.append(
                (
                    "min_faves: operator",
                    "REJECTED as expected (web-only) ✓"
                    if r.status_code == 400
                    else f"unexpectedly HTTP {r.status_code}",
                )
            )

            # 5. optional list-member billing probe
            if list_id:
                guard(5 * settings.xapi_cost_per_user_read)
                r = client.get(f"/lists/{list_id}/members", params={"max_results": 5})
                record(
                    "probe:list-members",
                    0,
                    len(r.json().get("data", [])) if r.is_success else 0,
                )
                results.append(
                    (
                        f"GET /2/lists/{list_id}/members",
                        "OK" if r.is_success else f"HTTP {r.status_code}",
                    )
                )

        table = Table(title="X API probe results")
        table.add_column("check")
        table.add_column("result", overflow="fold")
        for name, verdict in results:
            table.add_row(name, verdict)
        console.print(table)
        console.print(
            "[dim]Costs are worst-case estimates recorded in the ledger; "
            "compare against the X dev console for exact billing.[/dim]"
        )
        _print_budget_line(store, settings)
    except typer.Exit:
        raise
    except BudgetExceededError as exc:
        console.print(f"[red]X API spend cap reached:[/red] {exc}")
        raise typer.Exit(1) from None
    except Exception as exc:
        console.print(f"[red]{type(exc).__name__}:[/red] {exc}")
        raise typer.Exit(1) from None


@app.command()
def demo(
    thesis_path: Annotated[Path, typer.Option("--thesis")] = Path("thesis.yaml"),
) -> None:
    """Score a set of built-in SAMPLE founders — a $0, offline end-to-end test.

    Seeds synthetic accounts into the cache and runs the full heuristics ->
    Claude -> score -> export pipeline with no live X calls. Uses your Anthropic
    key if set (a few cents); otherwise runs heuristics-only.
    """
    from scout.demo_data import sample_data

    settings = Settings()
    thesis = _load_thesis_or_exit(thesis_path)
    store = _open_store(settings)

    accounts, tweets = sample_data(datetime.now(timezone.utc))
    for account in accounts:
        store.upsert_account(account)
    store.upsert_tweets(tweets)
    tweets_by_handle: dict[str, list[Tweet]] = {}
    for tweet in tweets:
        acct = next(a for a in accounts if a.id == tweet.account_id)
        tweets_by_handle.setdefault(acct.handle, []).append(tweet)

    console.print(
        f"[dim]Seeded {len(accounts)} sample accounts (source=demo) — "
        f"no X API calls, $0 spent.[/dim]"
    )

    leads: list[Lead] = []
    for account in accounts:
        acct_tweets = tweets_by_handle.get(account.handle, [])
        signals, disqualified = run_heuristics(account, acct_tweets, thesis)
        if disqualified:
            console.print(f"[dim]Dropped @{account.handle} (disqualified).[/dim]")
            continue
        leads.append(Lead(account=account, signals=signals))

    candidates = [
        (lead.account, tweets_by_handle.get(lead.account.handle, []))
        for lead in leads
        if lead.signals_hit
    ]
    if candidates:
        console.print(f"Classifying [bold]{len(candidates)}[/bold] candidates with Claude...")
        verdicts = classify(candidates, thesis, settings, store=store)
        for lead in leads:
            lead.llm = verdicts.get(lead.account.handle.lower())

    leads = score_leads(leads, thesis)
    run_id = datetime.now(timezone.utc).strftime("demo-%Y%m%d-%H%M%S-%f")
    store.save_leads(run_id, leads)
    _record_run(store, run_id, "demo", thesis, _load_seeds_or_default())
    csv_path = write_csv(leads, settings.out_dir, thesis)
    md_path = write_markdown(leads, thesis, settings.out_dir)

    print_top_table(leads, thesis=thesis)
    console.print(f"\nSaved [bold]{len(leads)}[/bold] demo leads — view them on the UI's Startups page.")
    console.print(f"CSV:    [bold]{csv_path}[/bold]")
    console.print(f"Report: [bold]{md_path}[/bold]")


@app.command()
def ui(
    port: Annotated[int, typer.Option(help="Port to serve the panel on.")] = 8501,
) -> None:
    """Launch the browser control panel (edit thesis, scoring, sources; run and inspect)."""
    import subprocess
    import sys

    ui_path = Path(__file__).resolve().parent / "ui.py"
    console.print(f"Opening scout control panel at [bold]http://localhost:{port}[/bold] …")
    try:
        subprocess.run(
            [
                sys.executable, "-m", "streamlit", "run", str(ui_path),
                "--server.port", str(port),
                "--server.address", "localhost",
            ],
            check=False,
        )
    except FileNotFoundError:
        console.print(
            "[red]streamlit is not installed.[/red] Run [bold]uv sync[/bold] "
            "(or [bold]pip install streamlit[/bold]) first."
        )
        raise typer.Exit(1)


# --------------------------------------------------------------------- thesis

thesis_app = typer.Typer(
    help="Manage the thesis library: what you source and score against.",
    no_args_is_help=True,
)
app.add_typer(thesis_app, name="thesis")


def _thesis_store() -> Store:
    return _open_store(Settings())


@thesis_app.command("list")
def thesis_list(
    archived: Annotated[
        bool, typer.Option("--archived", help="Include archived theses.")
    ] = False,
) -> None:
    """Every thesis, with the runs and startups each produced."""
    store = _thesis_store()
    store.backfill_thesis_ids()
    path = Path("thesis.yaml")
    if path.exists():
        active = load_thesis(path)
        active_id = ensure_thesis_id(active)
        store.adopt_history(active_id, active.thesis)
        store.upsert_thesis(
            active_id, name=active.name or active_id,
            statement=active.thesis,
            version=thesis_version(active, _load_seeds_or_default()),
            make_active=True,
        )
    rows = store.list_theses(include_archived=archived)
    if not rows:
        console.print("[yellow]No theses recorded yet[/yellow] — run `scout run`.")
        return
    table = Table(title="Theses", box=box.SIMPLE)
    for col in ("", "Id", "Name", "Runs", "Startups", "Version", "Last run"):
        table.add_column(col)
    for row in rows:
        versions = store.thesis_version_history(row["id"])
        n = next(
            (v["n"] for v in versions if v["version"] == row["current_version"]),
            len(versions),
        )
        table.add_row(
            "●" if row["is_active"] else "",
            row["id"],
            (row["name"] or "")[:34],
            str(row["run_count"]),
            str(row["lead_count"]),
            f"v{n}",
            (row["last_run_at"] or "—")[:10],
        )
    console.print(table)


@thesis_app.command("show")
def thesis_show(
    thesis_id: Annotated[str, typer.Argument(help="Thesis id (see `scout thesis list`).")],
) -> None:
    """One thesis: its statement, version history, and staleness."""
    store = _thesis_store()
    row = store.get_thesis(thesis_id)
    if row is None:
        console.print(f"[red]No thesis {thesis_id!r}[/red] — see `scout thesis list`.")
        raise typer.Exit(1)
    console.print(f"[bold]{row['name']}[/bold] ({row['id']})")
    console.print(f"  {row['statement']}\n")
    for version in store.thesis_version_history(thesis_id):
        marker = " ← current" if version["version"] == row["current_version"] else ""
        console.print(
            f"  v{version['n']}  {version['version'][:12]}  "
            f"{version['run_count']} run(s)  {version['created_at'][:10]}{marker}"
        )
    stale = store.stale_handles(thesis_id)
    if stale:
        console.print(
            f"\n[yellow]{len(stale)} startup(s) scored under an older version[/yellow]"
            " — `scout reclassify --stale-only` to bring them current."
        )


@thesis_app.command("new")
def thesis_new(
    name: Annotated[str, typer.Argument(help="Display name, e.g. 'Novel Architectures'.")],
    statement: Annotated[
        str, typer.Option("--statement", help="The thesis in plain language.")
    ] = "",
) -> None:
    """Start a new thesis from the current one, then edit it in the UI."""
    path = Path("thesis.yaml")
    base = load_thesis(path) if path.exists() else Thesis()
    base.id = slugify(name)
    base.name = name
    if statement:
        base.thesis = statement
    save_thesis(base, path)
    _thesis_store().upsert_thesis(
        base.id, name=name, statement=base.thesis, version="", make_active=True
    )
    console.print(
        f"Created [bold]{name}[/bold] ({base.id}) and made it active — "
        f"library copy at [bold]{thesis_library_path(base.id, path)}[/bold]."
    )


@thesis_app.command("install")
def thesis_install(
    thesis_file: Annotated[
        Path, typer.Argument(help="Thesis YAML to install.")
    ],
    seeds_file: Annotated[
        Path,
        typer.Option("--seeds", help="Sourcing config to install WITH it "
                                     "(query bank, topics, arXiv categories)."),
    ] = Path(""),
    activate: Annotated[
        bool, typer.Option("--activate/--no-activate",
                           help="Make it the firm default for unattended runs."),
    ] = True,
) -> None:
    """Install a thesis file (and its seeds) into the workspace.

    The seeds half is the point. Sourcing config travels WITH a thesis, so a
    thesis whose seeds are never installed silently sources using whatever
    seeds.yaml holds — a systems thesis sweeping cs.DC/cs.AR would inherit an
    ML thesis's cs.LG sweep and miss the population it was written for.
    """
    from scout import theses as theses_mod

    thesis = _load_thesis_or_exit(thesis_file)
    seeds = None
    if str(seeds_file):
        if not seeds_file.exists():
            console.print(f"[red]No seeds file at[/] {seeds_file}")
            raise typer.Exit(1)
        seeds = _load_seeds_or_exit(seeds_file)

    store = _thesis_store()
    thesis_id = theses_mod.persist(store, thesis, seeds=seeds,
                                   write_active_file=False)
    store.upsert_thesis(
        thesis_id, name=thesis.name or thesis_id, statement=thesis.thesis,
        version=thesis_version(thesis, seeds or Seeds()),
        make_active=activate,
    )
    console.print(
        f"Installed [bold]{thesis.name or thesis_id}[/bold] ({thesis_id})"
        + (f" with {len(seeds.arxiv_categories)} arXiv categories, "
           f"{len(seeds.github_topics)} GitHub topics" if seeds else
           " [yellow]without seeds — it will use seeds.yaml[/yellow]")
    )
    if activate:
        console.print("It is now the firm default for unattended runs.")
    console.print(f"Run it with: [bold]scout run --thesis-id {thesis_id}[/bold]")


@thesis_app.command("use")
def thesis_use(
    thesis_id: Annotated[str, typer.Argument(help="Thesis id to activate.")],
) -> None:
    """Switch the active thesis. The one you leave is saved, not lost."""
    try:
        activated = switch_thesis(thesis_id, Path("thesis.yaml"))
    except FileNotFoundError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from None
    store = _thesis_store()
    store.set_active_thesis(ensure_thesis_id(activated))
    console.print(f"Now sourcing and scoring against [bold]{activated.name or thesis_id}[/bold].")
    stale = store.stale_handles(ensure_thesis_id(activated))
    if stale:
        console.print(
            f"[yellow]{len(stale)} startup(s) were scored under an older version "
            "of this thesis[/yellow] — `scout reclassify --stale-only` to update."
        )


@thesis_app.command("clone")
def thesis_clone(
    thesis_id: Annotated[str, typer.Argument(help="Thesis id to copy.")],
    name: Annotated[str, typer.Argument(help="Name for the copy.")],
) -> None:
    """Fork a thesis so you can diverge without losing the original."""
    source = thesis_library_path(thesis_id, Path("thesis.yaml"))
    if not source.exists():
        console.print(f"[red]No thesis {thesis_id!r}[/red] — see `scout thesis list`.")
        raise typer.Exit(1)
    clone = load_thesis(source)
    clone.id = slugify(name)
    clone.name = name
    save_thesis(clone, Path("thesis.yaml"))
    _thesis_store().upsert_thesis(
        clone.id, name=name, statement=clone.thesis, version="", make_active=True
    )
    console.print(f"Cloned [bold]{thesis_id}[/bold] → [bold]{name}[/bold] ({clone.id}), now active.")


@thesis_app.command("archive")
def thesis_archive(
    thesis_id: Annotated[str, typer.Argument(help="Thesis id to archive.")],
    undo: Annotated[bool, typer.Option("--undo", help="Un-archive instead.")] = False,
) -> None:
    """Hide a thesis from the pickers. Its runs and startups are kept."""
    _thesis_store().archive_thesis(thesis_id, archived=not undo)
    console.print(
        f"{'Un-archived' if undo else 'Archived'} [bold]{thesis_id}[/bold]"
        f"{'' if undo else ' — its history is kept.'}"
    )


# ------------------------------------------------------------------------ crm

crm_app = typer.Typer(
    help="CRM write-back: startups you pursue land in Attio or Affinity.",
    no_args_is_help=True,
)
app.add_typer(crm_app, name="crm")


def _crm_thesis_name(store: Store) -> str:
    from scout.theses import resolve as resolve_thesis

    try:
        return resolve_thesis(store).name or ""
    except Exception:  # noqa: BLE001 — a note without a thesis name is fine
        return ""


def _print_crm_results(results) -> None:
    for r in results:
        where = f" [dim]{r.remote_url}[/dim]" if r.remote_url else ""
        if r.skipped:
            console.print(f"[yellow]·[/yellow] @{r.handle} → {r.provider}: skipped — {r.skipped}")
        elif r.error:
            console.print(f"[red]✗[/red] @{r.handle} → {r.provider} ({r.domain}): {r.error}")
        elif r.changed:
            did = (["created the record"] if r.created else []) + (
                ["added to the list"] if r.listed else []) + [f"note: {n}" for n in r.notes]
            console.print(f"[green]✓[/green] @{r.handle} → {r.provider} ({r.domain}): "
                          f"{', '.join(did)}{where}")
        else:
            console.print(f"[dim]= @{r.handle} → {r.provider} ({r.domain}): "
                          f"already up to date[/dim]{where}")


@crm_app.command("status")
def crm_status() -> None:
    """What is connected, the push rule, and what is waiting to go."""
    from scout import crm

    settings = Settings()
    store = _open_store(settings)
    clients = crm.clients_from(settings)
    if not clients:
        console.print("[yellow]No CRM connected.[/yellow] Set ATTIO_API_KEY (+ ATTIO_LIST) "
                      "or AFFINITY_API_KEY (+ AFFINITY_LIST_ID).")
        return
    threshold = store.get_setting("crm_push_threshold") or crm.DEFAULT_THRESHOLD
    auto = (store.get_setting("crm_auto_push") or "1") != "0"
    for client in clients:
        console.print(f"[bold]{client.label}[/bold] — list: {client.list_ref or 'none'}")
    console.print(f"Pushes at: [bold]{STATUS_LABELS.get(threshold, threshold)}[/bold] "
                  f"or later · on status change: {'yes' if auto else 'no (sync only)'}")
    links = store.crm_links()
    errors = [x for rows in links.values() for x in rows if x.get("last_error")]
    waiting = crm.pending(store, settings, clients)
    linked = sum(1 for rows in links.values() for x in rows if x.get("remote_id"))
    console.print(f"{linked} linked record(s), "
                  f"{len(errors)} with an error, {len(waiting)} waiting to sync"
                  + (f" ({', '.join('@' + h for h in waiting[:5])})" if waiting else ""))
    for row in errors[:10]:
        console.print(f"  [red]✗[/red] @{row['handle']} → {row['provider']}: {row['last_error']}")


@crm_app.command("push")
def crm_push(
    handles: Annotated[list[str], typer.Argument(help="Startups to send, by handle.")],
) -> None:
    """Send these startups to the CRM now, whatever their status."""
    from scout import crm

    settings = Settings()
    store = _open_store(settings)
    if not crm.configured(settings):
        console.print("[red]No CRM connected[/red] — set ATTIO_API_KEY or AFFINITY_API_KEY.")
        raise typer.Exit(1)
    results = crm.sync(store, settings, handles=handles,
                       thesis_name=_crm_thesis_name(store))
    missing = {h.lstrip("@").lower() for h in handles} - {r.handle for r in results}
    for handle in sorted(missing):
        console.print(f"[yellow]·[/yellow] @{handle}: not in the ledger")
    _print_crm_results(results)
    if any(r.error for r in results):
        raise typer.Exit(1)


@crm_app.command("sync")
def crm_sync(
    limit: Annotated[int, typer.Option(help="Most companies to push this pass.")] = 50,
) -> None:
    """Push every startup at or past the threshold that has something new —
    a first push, a list entry, or a changed memo. An unchanged pipeline
    makes no API calls."""
    from scout import crm

    settings = Settings()
    store = _open_store(settings)
    if not crm.configured(settings):
        console.print("[yellow]No CRM connected[/yellow] — nothing to sync.")
        return
    results = crm.sync(store, settings, limit=limit, thesis_name=_crm_thesis_name(store))
    _print_crm_results(results)
    console.print(f"CRM sync: {crm.summarize(results) if results else 'nothing new'}.")
    if results and all(r.error for r in results):
        raise typer.Exit(1)


@crm_app.command("config")
def crm_config(
    threshold: Annotated[
        str | None, typer.Option(help="Push at this status or later: longlisted | "
                                      "shortlisted | contacted | meeting | diligence. "
                                      "Allocated (portfolio) never auto-pushes.")
    ] = None,
    auto: Annotated[
        bool | None, typer.Option("--auto/--no-auto",
                                  help="Queue a push the moment a status crosses the "
                                       "threshold (needs the worker).")
    ] = None,
) -> None:
    """Set the firm-wide push rule (also in Settings → Integrations)."""
    from scout.crm import THRESHOLDS

    store = _open_store(Settings())
    if threshold is not None:
        if threshold not in THRESHOLDS:
            console.print(f"[red]Unknown threshold {threshold!r}[/red] — one of "
                          f"{', '.join(THRESHOLDS)}.")
            raise typer.Exit(1)
        store.set_setting("crm_push_threshold", threshold)
    if auto is not None:
        store.set_setting("crm_auto_push", "1" if auto else "0")
    crm_status()


if __name__ == "__main__":
    app()
