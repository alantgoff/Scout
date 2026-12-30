"""Entry window: is it still early for this startup?

Thesis fit and quality both go UP as a company gets bigger: more site copy,
more customers, more evidence, more confidence. Without something pulling the
other way, a sourcing tool ranks the companies everybody already knows. The
first live database put Thinking Machines (177,000 followers) at the top.

That is the EARLY track. The growth track (scout/tracks.py) asks a different
question, "can I still get into the next round?", so being known costs nothing
and only being past Series C, or having raised last month, does.

Three views, all pure:

- `entry_window(lead, params)` is a multiplier (0..1) the main score applies,
  read from facts on file: the announced round, whether the company is still
  independent, and how well known the COMPANY's own account is.
- `growth_window(lead)` is its growth-track counterpart, and `lead_window`
  picks between them by the lead's track.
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
from datetime import date

from pydantic import BaseModel, Field

from scout.config import SignalParams, Thesis
from scout.models import FUNDING_STAGE_LABELS, Lead
from scout.tracks import track_of

# A company account below this is not "known"; above it the window closes with
# the log of its audience: 100k → 0.5, 1M → 0.1.
REACH_FREE = 10_000
REACH_FLOOR = 0.1
GONE_MULTIPLIER = 0.05  # acquired, merged or shut down
# Growth track. "Series C or later" is one bucket on file, so it is discounted
# rather than excluded. A company rarely raises again within six months.
PAST_C_MULTIPLIER = 0.5
JUST_RAISED_MONTHS = 6
JUST_RAISED_MULTIPLIER = 0.75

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


def months_since_round(lead: Lead, today: date | None = None) -> int | None:
    """Whole months since the last announced round; None when undated."""
    if lead.llm is None or not lead.llm.funding_date:
        return None
    try:
        raised = date.fromisoformat(lead.llm.funding_date[:10])
    except ValueError:
        return None
    today = today or date.today()
    months = (today.year - raised.year) * 12 + today.month - raised.month
    return max(months - (today.day < raised.day), 0)


def growth_window(lead: Lead, today: date | None = None) -> EntryWindow:
    verdict = lead.llm
    if verdict is None:
        return EntryWindow()
    multiplier = 1.0
    reasons: list[str] = []
    if verdict.company_status in ("acquired", "merged", "shut_down"):
        multiplier *= GONE_MULTIPLIER
        reasons.append(verdict.company_status.replace("_", " "))
    if verdict.funding_stage == "series_c_plus":
        multiplier *= PAST_C_MULTIPLIER
        reasons.append("already raised Series C or later")
    months = months_since_round(lead, today)
    if months is not None and months < JUST_RAISED_MONTHS:
        multiplier *= JUST_RAISED_MULTIPLIER
        reasons.append("raised under a month ago" if months == 0
                       else f"raised {months} month{'s' if months > 1 else ''} ago")
    return EntryWindow(multiplier=multiplier, reasons=reasons)


def lead_window(lead: Lead, thesis: Thesis) -> EntryWindow:
    """The entry window by the rules of the lead's own track."""
    if track_of(lead, thesis) == "growth":
        return growth_window(lead)
    return entry_window(lead, thesis.signal_params)


def round_line(lead: Lead) -> str:
    """The last round in words, saying so when nobody has looked."""
    verdict = lead.llm
    if verdict is None or verdict.funding_stage in (None, "unknown"):
        return ("no announced round found" if verdict and verdict.funding_checked_at
                else "funding not checked")
    bits = [FUNDING_STAGE_LABELS[verdict.funding_stage]]
    if verdict.funding_amount:
        bits.append(verdict.funding_amount)
    months = months_since_round(lead)
    if months is not None:
        bits.append("this month" if months == 0 else f"{months} mo ago")
    return " ".join(bits)


def early_call(lead: Lead, thesis: Thesis) -> EarlyCall | None:
    """None when this isn't someone building a company, nobody has judged, or
    the company belongs to the growth track."""
    verdict = lead.llm
    if verdict is None or not verdict.is_founder or track_of(lead, thesis) == "growth":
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
    reasons = [*changes, f"fit {fit:.0%}", verdict.stage or "stage unknown", round_line(lead)]
    reasons += [r for r in window.reasons if not r.startswith("already raised")]
    return EarlyCall(
        score=round(100.0 * window.multiplier * stage * (0.5 * fit + 0.5 * change), 1),
        reasons=reasons,
    )
