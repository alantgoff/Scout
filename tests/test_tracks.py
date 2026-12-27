"""Early and growth tracks: assignment, separate rules, shared budgets."""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from scout import cli
from scout.config import Seeds, Thesis
from scout.export import write_markdown
from scout.ingest.sec_src import GROWTH_FILING_NOTE, is_startup_filing, parse_form_d
from scout.ingest.yc_src import parse_companies
from scout.models import Account, Lead, LedgerEntry, LLMVerdict, Signal, UnlinkedLead
from scout.score import rescore_stale_entries, score_breakdown, score_leads
from scout.store import Store
from scout.tracks import YC_GROWTH_NOTE, take_per_track, track_of
from scout.window import early_call, growth_window, months_since_round, round_line
from tests.test_sec import FORM_D

BOTH = Thesis(thesis="t", target_stages=["stealth", "launched"], keywords=["agents"],
              weights={"bio_intent": 20.0, "builder_evidence": 5.0})
EARLY = BOTH.model_copy(update={"tracks": ["early"]})


def lead(handle="acme", *, followers=0, source="", signals=(), **verdict) -> Lead:
    base = dict(handle=handle, is_founder=True, account_type="startup", stage="launched",
                company_name=handle, thesis_fit=0.8, confidence=0.9, grounding="website",
                product_summary="x", quality={"team": 0.8, "traction": 0.8})
    if verdict.get("funding_stage"):
        base["funding_evidence"] = "press"
    return Lead(account=Account(id=handle, handle=handle, followers=followers, source=source),
                signals=list(signals), llm=LLMVerdict(**{**base, **verdict}))


@pytest.mark.parametrize(("verdict", "track"), [
    ({}, "early"),
    ({"funding_stage": "seed", "stage": "scaling"}, "early"),
    ({"funding_stage": "series_a"}, "growth"),
    ({"funding_stage": "series_b"}, "growth"),
    ({"stage": "scaling"}, "growth"),
    ({"stage": "stealth"}, "early"),
])
def test_the_last_round_decides_the_track(verdict, track) -> None:
    assert track_of(lead(**verdict), BOTH) == track
    assert track_of(lead(**verdict), EARLY) == "early"  # one track on judges everyone


def test_a_growth_company_is_not_marked_down_for_being_known_or_raising() -> None:
    b = lead(followers=400_000, stage="scaling", funding_stage="series_b")
    labels = [label for label, _ in score_breakdown(b, BOTH)]
    assert not any("entry window" in x or "outside target" in x for x in labels)
    assert score_breakdown(b, BOTH)[-1][1] > 3 * score_breakdown(b, EARLY)[-1][1]
    # A Series A company Claude calls "launched" is still in range.
    ideas = BOTH.model_copy(update={"target_stages": ["idea"]})
    assert not any("outside target" in x
                   for x, _ in score_breakdown(lead(funding_stage="series_a"), ideas))


def test_missing_founder_signals_cost_a_growth_company_little() -> None:
    fired = [Signal(name="bio_intent", value=1.0)]
    gap = {
        stage: score_breakdown(lead(stage=stage, signals=fired), BOTH)[-1][1]
        - score_breakdown(lead(stage=stage), BOTH)[-1][1]
        for stage in ("launched", "scaling")
    }
    assert 0 < gap["scaling"] < gap["launched"] / 2


def test_growth_window_closes_past_c_and_right_after_a_raise() -> None:
    today = date(2026, 12, 27)

    def window(**kw):
        return growth_window(lead(**kw), today)

    assert window(funding_stage="series_b", funding_date="2025-10-01").multiplier == 1.0
    assert window(funding_stage="series_b").multiplier == 1.0  # undated: no guess
    recent = window(funding_stage="series_b", funding_date="2026-10-28")
    assert recent.multiplier < 1.0 and recent.reasons == ["raised 1 month ago"]
    assert window(funding_stage="series_c_plus").multiplier < 1.0
    assert window(funding_stage="series_b", company_status="acquired",
                  company_status_evidence="press").multiplier < 0.1
    assert months_since_round(lead(funding_stage="seed", funding_date="soon"), today) is None


def test_early_call_leaves_growth_out_and_rounds_read_plainly() -> None:
    assert early_call(lead(funding_stage="series_a"), BOTH) is None
    assert early_call(lead(funding_stage="seed"), BOTH) is not None
    assert round_line(lead()) == "funding not checked"
    assert round_line(lead(funding_checked_at="2026-12-01")) == "no announced round found"
    assert round_line(lead(funding_stage="series_b", funding_amount="$40M")).endswith("$40M")


def test_paid_checks_are_shared_and_unused_places_pass_over() -> None:
    early = [lead(f"e{i}") for i in range(5)]
    growth = [lead(f"g{i}", stage="scaling") for i in range(5)]
    names = [x.account.handle for x in take_per_track(growth + early, 4, BOTH)]
    assert sorted(names) == ["e0", "e1", "g0", "g1"]
    assert len(take_per_track(early + growth[:1], 5, BOTH)) == 5
    assert take_per_track([], 5, BOTH) == []


def test_growth_finds_keep_a_quarter_of_the_classification_slots() -> None:
    founders = [lead(f"f{i}", signals=[Signal(name="bio_intent", value=1.0)]) for i in range(20)]
    found = [lead(f"g{i}", source="search:growth") for i in range(20)]
    picked, skipped = cli._rank_candidates(founders + found, BOTH, 8)
    assert len(picked) == 8 and skipped == 32
    assert sum(x.account.handle.startswith("g") for x in picked) == 2


def test_yc_growth_label_reaches_the_bio() -> None:
    record = {"name": "Acme", "batch": "Winter 2023", "status": "Active", "stage": "Growth",
              "one_liner": "Agents for claims " * 20, "website": "https://acme.ai"}
    for stage, expected in (("Growth", True), ("Early", False)):
        accounts, _ = parse_companies([{**record, "stage": stage}], thesis=BOTH,
                                      now=datetime.now(timezone.utc))
        assert (YC_GROWTH_NOTE in accounts[0].bio) is expected


def test_large_filings_are_kept_only_for_growth_and_wait_their_own_turn(tmp_path) -> None:
    big = parse_form_d(FORM_D).model_copy(
        update={"amount_sold": 60_000_000, "year_inc": "over5"})
    assert not is_startup_filing(big, [], 15_000_000)[0]
    assert is_startup_filing(big, [], 15_000_000, 250_000_000) == (True, "growth-sized")

    store = Store(tmp_path / "t.db")
    now = datetime.now(timezone.utc)
    store.upsert_unlinked_leads([
        UnlinkedLead(source="sec", ref=f"r{i}", name=f"n{i}", url="https://sec.gov",
                     bio="Form D" + (f" · {GROWTH_FILING_NOTE}" if i else ""), found_at=now)
        for i in range(6)])
    assert "r0" in [x.ref for x in store.unresolved_leads(limit=2)]


def test_report_lists_the_tracks_separately(tmp_path) -> None:
    leads = score_leads([lead("big", stage="scaling"), lead("small")], BOTH)
    text = write_markdown(leads, BOTH, tmp_path).read_text()
    early, growth = text.index("## Early stage"), text.index("## Growth stage")
    assert early < text.index("@small") < growth < text.index("@big")


def test_tracks_validate_and_steer_sourcing() -> None:
    assert Thesis(tracks=["nonsense"]).tracks == ["early", "growth"]
    assert "growth" in BOTH.active_search_categories
    assert "growth" not in EARLY.active_search_categories
    assert BOTH.hunted_stages == ["stealth", "launched", "scaling"]
    assert ("growth", "q") in Seeds(searches_growth=["q"]).all_searches


def test_stale_scores_are_redone_on_copies_only():
    def entry(handle, **kw):
        stored = lead(handle, **kw)
        stored.score = 1.0
        return LedgerEntry(lead=stored, prev_score=5.0)

    grown, young, other = entry("Grown", stage="scaling"), entry("young"), entry("other")
    out = {e.lead.account.handle: e
           for e in rescore_stale_entries([other, young, grown], BOTH, {"grown", "young"})}
    assert out["Grown"].lead.score > 1 and out["Grown"].prev_score is None
    assert out["young"].lead.score > 1
    assert grown.lead.score == 1 and grown.prev_score == 5
    assert out["other"] is other
