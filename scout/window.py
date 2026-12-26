"""Entry window: is it still early for this startup?

Thesis fit and quality both go UP as a company gets bigger: more site copy,
more customers, more evidence, more confidence. Without something pulling the
other way, a sourcing tool ranks the companies everybody already knows. The
first live database put Thinking Machines (177,000 followers) at the top.

Two views of one judgment, both pure:

- `entry_window(lead, params)` is a multiplier (0..1) the main score applies,
  read from facts on file: the announced round, whether the company is still
  independent, and how well known the COMPANY's own account is.
- `early_call(lead, thesis)` ranks for "who should I meet before anyone
  else": the same window, times how much has just CHANGED around the person,
  without the confidence discount that buries quiet founders.

What it does not do: guess. An unknown round is not treated as "unraised"
anywhere it is shown; it carries no penalty and says so. A founder's personal
following is not held against them, because a well-known researcher who left a
lab last week is the earliest lead there is.
"""

from __future__ import annotations

import math

from pydantic import BaseModel, Field

from scout.config import SignalParams, Thesis
from scout.models import FUNDING_STAGE_LABELS, Lead

# A company account below this is not "known"; above it the window closes with
# the log of its audience: 100k → 0.5, 1M → 0.1.
REACH_FREE = 10_000
REACH_FLOOR = 0.1
GONE_MULTIPLIER = 0.05  # acquired, merged or shut down

STAGE_FACTOR = {"idea": 1.0, "stealth": 1.0, "launched": 0.85, "scaling": 0.3}
# Signals that record something HAPPENING, and what share of their thesis
# weight counts. "ex-OpenAI" in a bio may be five years old, so it counts half.
CHANGE_SIGNALS = {
    "smart_money_convergence": 1.0, "lab_departure": 1.0, "bio_change": 1.0,
    "star_velocity": 1.0, "source_corroboration": 1.0, "departure_signal": 0.5,
}
CHANGE_FULL_POINTS = 30.0


class EntryWindow(BaseModel):
    multiplier: float = 1.0
    reasons: list[str] = Field(default_factory=list)  # empty when nothing applies


class EarlyCall(BaseModel):
    score: float  # 0..100, comparable only with other early scores
    reasons: list[str] = Field(default_factory=list)


def entry_window(lead: Lead, params: SignalParams) -> EntryWindow:
    verdict = lead.llm
    if verdict is None:
        return EntryWindow()
    multiplier = 1.0
    reasons: list[str] = []

    if verdict.company_status in ("acquired", "merged", "shut_down"):
        multiplier *= GONE_MULTIPLIER
        reasons.append(verdict.company_status.replace("_", " "))

    stage = verdict.funding_stage or "unknown"
    round_factor = params.round_multipliers.get(stage, 1.0)
    if round_factor < 1.0:
        multiplier *= round_factor
        reasons.append(f"already raised {FUNDING_STAGE_LABELS.get(stage, stage)}")

    followers = lead.account.followers or 0
    if verdict.account_type == "startup" and followers > REACH_FREE:
        reach = max(REACH_FLOOR, 1.0 - 0.5 * math.log10(followers / REACH_FREE))
        multiplier *= reach
        reasons.append(f"company account has {followers:,} followers")

    return EntryWindow(multiplier=min(max(multiplier, 0.0), 1.0), reasons=reasons)


def early_call(lead: Lead, thesis: Thesis) -> EarlyCall | None:
    """None when this isn't someone building a company, or nobody has judged."""
    verdict = lead.llm
    if verdict is None or not verdict.is_founder:
        return None
    window = entry_window(lead, thesis.signal_params)
    fit = min(max(verdict.thesis_fit or 0.0, 0.0), 1.0)

    points = 0.0
    changes: list[str] = []
    for signal in lead.signals:
        share = CHANGE_SIGNALS.get(signal.name, 0.0)
        got = signal.value * thesis.weights.get(signal.name, 0.0) * share
        if got > 0:
            points += got
            label = signal.name.replace("_", " ")
            changes.append(f"{label}: {signal.detail}" if signal.detail else label)
    change = min(points / CHANGE_FULL_POINTS, 1.0)

    stage = STAGE_FACTOR.get(verdict.stage or "", 0.8)
    if verdict.funding_stage in (None, "unknown"):
        funding = ("no announced round found"
                   if verdict.funding_checked_at else "funding not checked")
    else:
        funding = FUNDING_STAGE_LABELS[verdict.funding_stage]
    reasons = [*changes, f"fit {fit:.0%}", verdict.stage or "stage unknown", funding]
    reasons += [r for r in window.reasons if not r.startswith("already raised")]
    return EarlyCall(
        score=round(100.0 * window.multiplier * stage * (0.5 * fit + 0.5 * change), 1),
        reasons=reasons,
    )
