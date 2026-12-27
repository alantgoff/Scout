"""Finding people sooner: X leg order, departures, graded relevance, GitHub
sites, and the announced-round check."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from scout import cli
from scout.agents import parse_funding
from scout.config import Seeds, Settings, Thesis
from scout.ingest.github_src import owner_site
from scout.ingest.twscrape_src import TwscrapeSource, interleave_queries, talent_queries
from scout.models import Account, Lead, LLMVerdict
from scout.signals.heuristics import employer_left, relevance, target_orgs, works_at
from scout.store import Store

THESIS = Thesis(
    sectors=["agentic AI", "AI for finance", "AI for robotics", "novel model architectures"],
    keywords=["building in stealth"],
    target_bios=["ex-OpenAI", "prev @OpenAI", "ex-Google Brain"],
    weights={"bio_change": 10.0},
)


# ------------------------------------------------------------------- X legs


def _user(handle: str, bio: str = "") -> SimpleNamespace:
    return SimpleNamespace(id=abs(hash(handle)) % 10**9, username=handle, displayname=handle,
                           rawDescription=bio, descriptionLinks=[], pinnedIds=[],
                           followersCount=1, friendsCount=1)


@pytest.fixture
def adapter(tmp_path: Path, monkeypatch) -> TwscrapeSource:
    monkeypatch.chdir(tmp_path)
    cookies = tmp_path / "c.json"
    cookies.write_text('{"auth_token": "a", "ct0": "b"}')
    source = TwscrapeSource(Settings(tw_cookies=cookies, _env_file=None),
                            Store(tmp_path / "t.db"))

    async def ready() -> None: ...

    monkeypatch.setattr(source, "_ensure_ready", ready)
    return source


def test_a_greedy_query_bank_cannot_starve_the_other_legs(adapter, monkeypatch) -> None:
    """Regression: the first queries filled max_accounts, so bio search, the
    follow graph and later categories never ran in any live run."""
    ran: list[str] = []

    async def search(query):
        ran.append(query)
        return [SimpleNamespace(user=_user(f"{query}{i}")) for i in range(100)]

    async def search_user(query):
        ran.append(query)
        return [_user(f"{query}{i}") for i in range(100)]

    async def by_login(handle):
        ran.append(f"login:{handle}")
        return _user(handle)

    async def following(uid):
        return [_user("newco")]

    monkeypatch.setattr(adapter, "_search", search)
    monkeypatch.setattr(adapter, "_search_user", search_user)
    monkeypatch.setattr(adapter, "_user_by_login", by_login)
    monkeypatch.setattr(adapter, "_following", following)
    monkeypatch.setattr("scout.ingest.twscrape_src._to_tweet", lambda t: None)
    monkeypatch.setattr(adapter.store, "upsert_tweets", lambda tweets: None)

    seeds = Seeds(searches_departure=["d1", "d2"], searches_launch=["l1"],
                  searches_hiring=["h1"], bio_searches=["b1"], watchlist=["investor"])
    found = asyncio.run(adapter.fetch_accounts(seeds, max_accounts=50, time_budget_s=30))

    assert {"login:investor", "b1", "d1", "d2", "l1", "h1"} <= set(ran)
    assert len(found) == 50
    assert {a.source for a in found} == {
        "bio_search", "search:departure", "search:launch", "search:hiring"}


def test_a_long_watchlist_rotates_across_runs(adapter, monkeypatch) -> None:
    """A watcher the clock cut off goes first next time, so the tail of a
    77-name list is read too."""
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr("scout.ingest.twscrape_src.time.monotonic", lambda: clock.now)
    read: list[str] = []

    async def by_login(handle):
        read.append(handle)
        return _user(handle)

    async def following(uid):
        clock.now += 9
        return [_user("someone")]

    monkeypatch.setattr(adapter, "_user_by_login", by_login)
    monkeypatch.setattr(adapter, "_following", following)
    seeds = Seeds(watchlist=["a", "b", "C", "d"])

    def run() -> list[str]:
        read.clear()
        asyncio.run(adapter.fetch_accounts(
            seeds, max_accounts=50, time_budget_s=60, strategies={"graph"}))
        return list(read)

    assert run() == ["a", "b"]  # 30% of 60s is two 9s reads
    assert run() == ["C", "d"]
    assert run() == ["a", "b"]


def test_new_follows_keep_to_their_share_and_convergence_goes_first(
        adapter, monkeypatch) -> None:
    follows = {"a": [_user("old")], "b": [_user("old")]}
    ids = {_user(h).id: h for h in follows}

    async def by_login(handle):
        return _user(handle)

    async def following(uid):
        return follows[ids[uid]]

    monkeypatch.setattr(adapter, "_user_by_login", by_login)
    monkeypatch.setattr(adapter, "_following", following)
    seeds = Seeds(watchlist=["a", "b"])

    def run():
        return asyncio.run(adapter.fetch_accounts(
            seeds, max_accounts=10, strategies={"graph"}))

    assert run() == []  # baseline
    crowd = [_user(f"n{i}") for i in range(20)]
    famous = _user("famous")
    famous.followersCount = 10**6
    follows["a"] = [famous, *crowd, _user("both")]
    follows["b"] = [_user("both")]
    found = {a.handle: a for a in run()}
    assert len(found) == 4  # 40% of the cap
    assert sorted(found["both"].followed_by) == ["a", "b"]
    assert "famous" not in found


def test_talent_watch_surfaces_only_the_person_who_left(adapter, monkeypatch) -> None:
    store = adapter.store
    store.record_bio("stayer", "Research @OpenAI")
    store.record_bio("leaver", "Research @OpenAI")
    bios = {"stayer": "Research @OpenAI", "leaver": "ex-OpenAI. something new"}

    async def by_login(handle):
        return _user(handle, bios[handle])

    async def search_user(query):
        return [_user("newhire", "engineer at OpenAI"), _user("fan", "I love OpenAI")]

    monkeypatch.setattr(adapter, "_user_by_login", by_login)
    monkeypatch.setattr(adapter, "_search_user", search_user)
    found = asyncio.run(adapter.fetch_accounts(
        Seeds(), max_accounts=50, talent_orgs=["openai"], talent_limit=10))

    assert [(a.handle, a.source) for a in found] == [("leaver", "talent")]
    remembered = dict(store.latest_bios())
    assert "newhire" in remembered and "fan" not in remembered
    cli._enrich_accounts(found, store, THESIS, Settings(_env_file=None))
    assert found[0].left_employer == "openai"


def test_queries_take_turns_and_talent_queries_rotate() -> None:
    bank = [("a", "1"), ("a", "2"), ("b", "3"), ("c", "4")]
    assert interleave_queries(bank) == [("a", "1"), ("b", "3"), ("c", "4"), ("a", "2")]
    assert interleave_queries([]) == []
    days = {q for day in range(6) for q in talent_queries(["openai", "mistral"], day)}
    assert len(days) == 6 and talent_queries([], 1) == []


# --------------------------------------------------------------- departures


def test_employer_left_needs_a_real_job_before_and_none_after() -> None:
    assert target_orgs(THESIS) == ["openai", "google brain"]
    assert employer_left("Research @OpenAI", "ex-OpenAI, building", THESIS) == "openai"
    assert employer_left("Engineer at Google Brain", "Building something", THESIS) == "google brain"
    assert employer_left("Research @OpenAI", "Research @OpenAI. Dad", THESIS) == ""
    assert employer_left("ex-OpenAI", "Founder", THESIS) == ""  # had already left
    assert employer_left("Research @OpenAI", "", THESIS) == ""  # went quiet, not left
    assert employer_left(None, "ex-OpenAI", THESIS) == ""  # first sighting
    assert not works_at("Stocks: OpenAI, Tesla, SpaceX", "openai")


# ---------------------------------------------------------------- relevance


@pytest.mark.parametrize("text, floor", [
    ("agentic AI for insurers", 1.0),
    ("AI accounting team for construction. Fintech, Finance, B2B", 0.5),
    ("Robots for warehouses, with financial controls", 0.8),
    ("Inference kernels that run open models faster. AI", 0.25),
])
def test_relevance_grades_what_an_exact_phrase_gate_dropped(text, floor) -> None:
    assert relevance(text, THESIS) == floor


def test_relevance_zero_and_near_misses() -> None:
    assert relevance("Artisanal candles, delivered", THESIS) == 0.0
    assert relevance("A digital archive for a travel agency", THESIS) == 0.0
    assert relevance("anything", Thesis()) == 1.0


# ------------------------------------------------------------------- GitHub


def test_owner_site_prefers_the_company_and_ignores_project_hosting() -> None:
    assert owner_site({"blog": "acme.ai"}) == "https://acme.ai/"
    assert owner_site({"blog": ""}, "https://acme.ai/docs") == "https://acme.ai/"
    assert owner_site({"blog": "https://x.com/acme"}, "https://acme.github.io/kit") is None


# ------------------------------------------------------------ funding check


def test_a_round_without_a_page_is_no_round() -> None:
    good = ('{"stage": "Seed", "amount": "$10M", "investors": ["Square Peg"], '
            '"date": "2026-04-22", "source_url": "https://news.example/octen"}')
    assert parse_funding(good)["stage"] == "seed"
    assert parse_funding(good)["date"] == "2026-04-22"
    assert parse_funding('{"stage": "seed", "source_url": null}') == {}
    assert parse_funding('{"stage": null}') == {}
    assert parse_funding("sorry") is None


def _founder(handle: str, **kw) -> Lead:
    return Lead(account=Account(id=handle, handle=handle), llm=LLMVerdict(
        handle=handle, is_founder=True, company_name=handle, stage="launched",
        thesis_fit=0.8, confidence=0.9, grounding="website", **kw))


def test_funding_pass_corrects_ranks_and_remembers(tmp_path: Path, monkeypatch) -> None:
    store = Store(tmp_path / "t.db")
    settings = Settings(anthropic_api_key="k", _env_file=None)
    asked: list[str] = []

    def fake(company, *a, **kw):
        asked.append(company)
        if company == "raised":
            return {"stage": "series_b", "amount": "$50M", "investors": [],
                    "date": "2026-04-22", "source_url": "https://news.example/r"}
        return None if company == "failed" else {}

    monkeypatch.setattr(cli, "check_funding", fake)
    leads = [_founder("raised"), _founder("quiet"), _founder("failed"),
             _founder("known", funding_stage="seed", funding_evidence="site")]
    early = THESIS.model_copy(update={"tracks": ["early"]})
    ranked = cli._funding_pass(leads, early, settings, store)

    assert "known" not in asked
    assert ranked[-1].account.handle == "raised"
    by = {x.account.handle: x.llm for x in ranked}
    assert by["raised"].funding_evidence == "https://news.example/r"
    assert by["quiet"].funding_stage in (None, "unknown") and by["quiet"].funding_checked_at
    assert by["failed"].funding_checked_at is None  # nothing was learned

    asked.clear()
    cli._funding_pass([_founder("raised"), _founder("quiet")], THESIS, settings, store)
    assert asked == []


def test_funding_pass_stops_at_the_daily_cap(tmp_path: Path, monkeypatch) -> None:
    store = Store(tmp_path / "t.db")
    monkeypatch.setattr(store, "daily_budget_left_usd", lambda cap: 0.0)
    monkeypatch.setattr(cli, "check_funding", lambda *a, **kw: pytest.fail("spent past the cap"))
    settings = Settings(anthropic_api_key="k", daily_spend_cap_usd=1.0, _env_file=None)
    assert len(cli._funding_pass([_founder("a")], THESIS, settings, store)) == 1
