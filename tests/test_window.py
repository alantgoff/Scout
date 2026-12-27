"""Entry window, signal saturation and the early ranking (scout/window.py)."""

from __future__ import annotations

import pytest

from scout.config import SignalParams, Thesis
from scout.models import Account, Lead, LLMVerdict, Signal
from scout.score import score_breakdown, score_leads
from scout.window import early_call, entry_window

WEIGHTS = {"smart_money_convergence": 20.0, "bio_change": 10.0,
           "bio_intent": 20.0, "builder_evidence": 85.0}


def thesis(**kw) -> Thesis:
    return Thesis(weights=WEIGHTS, target_stages=["stealth", "launched"], **kw)


def lead(handle="acme", *, followers=0, signals=(), **verdict) -> Lead:
    base = dict(handle=handle, is_founder=True, account_type="founder", stage="launched",
                thesis_fit=0.8, confidence=0.9, grounding="website", product_summary="x")
    return Lead(account=Account(id=handle, handle=handle, followers=followers),
                signals=list(signals), llm=LLMVerdict(**{**base, **verdict}))


def test_unknown_round_is_never_penalised_and_later_rounds_close_the_window() -> None:
    params = SignalParams()
    assert entry_window(lead(), params).multiplier == 1.0
    seen = [entry_window(lead(funding_stage=s, funding_evidence="press"), params).multiplier
            for s in ("pre_seed", "seed", "series_a", "series_b", "series_c_plus")]
    assert seen == sorted(seen, reverse=True)
    assert seen[0] == 1.0 and seen[-1] < 0.1


def test_reach_counts_against_a_company_account_not_a_person() -> None:
    params = SignalParams()
    company = lead(followers=177_000, account_type="startup")
    person = lead(followers=177_000, account_type="founder")
    assert entry_window(company, params).multiplier < 0.5
    assert entry_window(person, params).multiplier == 1.0
    assert entry_window(lead(followers=5_000, account_type="startup"), params).multiplier == 1.0


def test_a_famous_company_no_longer_outranks_an_unknown_one() -> None:
    famous = lead("famous", followers=177_000, account_type="startup",
                  thesis_fit=0.95, confidence=0.92)
    unknown = lead("unknown", followers=400, thesis_fit=0.85, confidence=0.85)
    ranked = score_leads([famous, unknown], thesis())
    assert [x.account.handle for x in ranked] == ["unknown", "famous"]
    assert any("177,000 followers" in label for label, _ in score_breakdown(famous, thesis()))


def test_a_thesis_for_scaling_companies_has_no_window() -> None:
    late = lead(stage="scaling", funding_stage="series_c_plus", funding_evidence="press")
    steps = score_breakdown(late, Thesis(weights=WEIGHTS, target_stages=["scaling"]))
    assert not any("entry window" in label for label, _ in steps)


def test_two_strong_signals_fill_the_signal_component() -> None:
    fired = [Signal(name="smart_money_convergence", value=1.0),
             Signal(name="bio_intent", value=1.0), Signal(name="bio_change", value=1.0)]
    capped = score_breakdown(lead(signals=fired), thesis())[0][1]
    legacy = score_breakdown(lead(signals=fired), thesis(
        signal_params=SignalParams(signal_full_points=0)))[0][1]
    assert capped == 100.0
    assert legacy == pytest.approx(100 * 50 / 135)


def test_early_ranks_change_over_polish() -> None:
    t = thesis()
    quiet = lead("quiet", stage="stealth", thesis_fit=0.3, confidence=0.3, grounding="none",
                 product_summary=None, signals=[
                     Signal(name="smart_money_convergence", value=1.0, detail="a, b"),
                     Signal(name="bio_change", value=1.0, detail="left openai")])
    polished = lead("polished", stage="scaling", thesis_fit=0.95,
                    funding_stage="series_a", funding_evidence="press")
    assert early_call(quiet, t).score > early_call(polished, t).score
    assert "funding not checked" in early_call(quiet, t).reasons
    checked = lead(funding_checked_at="2026-12-01T00:00:00+00:00")
    assert "no announced round found" in early_call(checked, t).reasons
    assert early_call(lead(is_founder=False), t) is None
