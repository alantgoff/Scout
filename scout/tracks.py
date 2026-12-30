"""Investment tracks: early stage and growth stage, each on its own terms.

One ranking cannot serve both. What makes a pre-seed lead good (nobody knows
it yet, something just changed) says nothing about a Series B candidate, and
what makes a Series B candidate good (customers, traction, a real round
behind it) is exactly what buries a pre-seed lead. So every lead belongs to
one track, is scored by that track's rules, and is listed against its own kind.

- **early**: pre-seed and seed. Nothing announced yet, or a pre-seed / seed.
- **growth**: Series B and C. The last announced round is a Series A or
  later, or the company is visibly scaling with no round on file. Series A
  belongs here because the round it raises next is the B.

Pure: no I/O.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from scout.config import Thesis
    from scout.models import Account, Lead

Track = Literal["early", "growth"]
TRACKS: tuple[Track, ...] = ("early", "growth")
TRACK_LABELS: dict[str, str] = {"early": "Early stage", "growth": "Growth stage"}
TRACK_ROUNDS: dict[str, str] = {"early": "pre-seed and seed", "growth": "Series B and C"}

GROWTH_ROUNDS = frozenset({"series_a", "series_b", "series_c_plus"})
EARLY_ROUNDS = frozenset({"pre_seed", "seed"})
# How the YC source says "their directory calls this one Growth" in a bio,
# where the classifier can read it too.
YC_GROWTH_NOTE = "listed by YC as growth stage"


def active_tracks(thesis: Thesis) -> list[str]:
    return [t for t in TRACKS if t in thesis.tracks] or list(TRACKS)


def track_of(lead: Lead, thesis: Thesis) -> str:
    """The track that judges this lead. A thesis hunting one track judges
    everyone by it."""
    active = active_tracks(thesis)
    if len(active) == 1:
        return active[0]
    verdict = lead.llm
    if verdict is None:
        return "early"
    if verdict.funding_stage in GROWTH_ROUNDS:
        return "growth"
    if verdict.funding_stage in EARLY_ROUNDS:
        return "early"
    return "growth" if verdict.stage == "scaling" else "early"


def growth_hint(account: Account) -> bool:
    """Before Claude has read anything: was this account found by a
    growth-stage instrument?"""
    return "search:growth" in [account.source, *account.sources] or YC_GROWTH_NOTE in account.bio


def by_track(leads: list[Lead], thesis: Thesis) -> dict[str, list[Lead]]:
    """Active track → its leads, order kept."""
    out: dict[str, list[Lead]] = {t: [] for t in active_tracks(thesis)}
    for lead in leads:
        out[track_of(lead, thesis)].append(lead)
    return out


def take_per_track(leads: list[Lead], n: int, thesis: Thesis) -> list[Lead]:
    """The first n of a ranked list, shared evenly between the tracks. A
    track with too few leaves its places to the other."""
    groups = [g for g in by_track(leads, thesis).values() if g]
    taken: list[Lead] = []
    position = 0
    while len(taken) < n and any(position < len(g) for g in groups):
        for group in groups:
            if position < len(group) and len(taken) < n:
                taken.append(group[position])
        position += 1
    return taken
