"""Deterministic, cheap signal scorers — always run before any LLM call.

Emits ALL signals (value 0.0 when not hit) so `scout inspect` can show a
complete per-signal breakdown. Weights are filled in later by score.py.

Three signals read enrichment fields the pipeline sets from store history
(Account.recent_followed_by / bio_changed / github_repo) rather than raw
adapter data — see cli._enrich_accounts. source_corroboration reads
Account.sources, filled by the pipeline's merge step (cli._merge_accounts).
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from urllib.parse import urlparse

from scout.config import Thesis
from scout.models import Account, Signal, Tweet

_GITHUB_LINK_RE = re.compile(r"(?:https?://)?(?:www\.)?github\.com/?\S*", re.IGNORECASE)

# Hosts that don't count as a personal site for builder_evidence.
# "t.co" covers unexpanded X shortlinks — they say nothing about the person.
_NON_PERSONAL_HOSTS = ("twitter.com", "x.com", "linktr.ee", "t.co")

# Traction/convergence constants live in thesis.signal_params (UI-editable);
# the module defaults below are only the pydantic defaults' documentation.


# Separators a multi-word term may be written with. Technical vocabulary is
# hyphenated and slashed at least as often as it is spaced — "KV-cache",
# "prefill/decode", "multi-agent" — and escaping the space literally meant a
# thesis keyword of "kv cache" silently missed the commonest spelling of the
# thing it was looking for. Every multi-word keyword in every thesis was
# affected; found by running a real inference-infrastructure thesis through
# the scorer and watching an obviously on-thesis founder score 25.
_SEPARATORS = r"[\s\-_/]+"


def _term_pattern(term: str) -> str:
    """Word-boundary-aware pattern source: "day 1" must not match "day 10",
    but multi-word phrases still match, in any of the ways people write
    them. \\b only applies where the term edge is a word character (so terms
    like "prev @" stay matchable)."""
    prefix = r"\b" if term[:1].isalnum() else ""
    suffix = r"\b" if term[-1:].isalnum() else ""
    body = _SEPARATORS.join(re.escape(part) for part in term.split())
    return prefix + body + suffix


@lru_cache(maxsize=512)
def _keyword_pattern(term: str) -> re.Pattern[str]:
    """Cached per term: these are matched against every candidate's bio, and
    rebuilding the pattern per account × keyword was pure rework (thesis
    keyword lists are small and fixed for the life of a run)."""
    return re.compile(_term_pattern(term), re.IGNORECASE)


@lru_cache(maxsize=16)
def _launch_regex(phrases: tuple[str, ...]) -> re.Pattern[str]:
    """Launch-y language regex, built from thesis.launch_phrases and cached
    per phrase-tuple (the thesis is fixed for the life of a run)."""
    return re.compile(
        "|".join(_term_pattern(p) for p in phrases), re.IGNORECASE
    )


def matches_any(text: str, terms: list[str]) -> bool:
    """Does `text` contain any of `terms`, on the same word-boundary rules the
    signals use? Shared so a caller filtering on thesis terms (the RSS
    source screening feed entries) can never drift from what bio_intent
    counts as a match."""
    return any(_keyword_pattern(term).search(text) for term in terms if term)


# Words that appear in thesis terms without saying what the thesis is ABOUT.
# "AI for legal" is about legal; "novel model architectures" is about
# architectures. Everything left after these is a distinctive token.
_GENERIC_WORDS = frozenset(
    "a an and at by for from in into is it of on or the to via with "
    "ai ml llm llms artificial intelligence machine learning "
    "build building built new novel proprietary stealth startup startups "
    "company companies founder founders data dataset model models foundation "
    "training trained tuned fine tuning specific domain expert vertical "
    "platform software saas system systems tech technology technologies tool "
    "tools infrastructure infra open source".split()
)
_AI_WORDS = re.compile(
    r"\b(ai|a\.i\.|ml|llms?|agents?|agentic|artificial intelligence|"
    r"machine learning|inference|neural)\b", re.IGNORECASE)


@lru_cache(maxsize=32)
def _distinctive(terms: tuple[str, ...]) -> tuple[str, ...]:
    out: dict[str, None] = {}
    for term in terms:
        for word in re.findall(r"[a-z0-9]+", term.lower()):
            if len(word) >= 3 and word not in _GENERIC_WORDS:
                out[word] = None
    return tuple(out)


def distinctive_tokens(thesis: Thesis) -> list[str]:
    """The words that make this thesis this thesis: sectors first, then
    keywords, generic vocabulary dropped, order preserved."""
    return list(_distinctive((*thesis.sectors, *thesis.keywords)))


@lru_cache(maxsize=512)
def _token_pattern(token: str) -> re.Pattern[str]:
    # Match the stem, so "finance" finds "financial" and "robotics" finds
    # "robots". Never fewer than five letters: "agent" must not find "agency",
    # and "architectures" must not find "archive".
    if len(token) < 6:
        return re.compile(rf"\b{re.escape(token)}s?\b", re.IGNORECASE)
    stem = token[: max(5, len(token) - 3)]
    return re.compile(rf"\b{re.escape(stem)}\w*", re.IGNORECASE)


def relevance(text: str, thesis: Thesis) -> float:
    """How on-thesis a piece of text looks BEFORE anything is spent on it, 0..1.

    `matches_any` answers "does it contain one of my phrases", which is the
    wrong gate for a directory or a feed: ProcIndex ("AI accounting team…",
    tagged Finance) contains no phrase from a thesis listing "AI for finance"
    and was dropped before anyone looked. This grades instead, so a caller can
    rank and cap rather than discard:

      1.0  a thesis phrase, verbatim
      0.8  two or more distinctive thesis words
      0.5  one distinctive word
      0.25 only "it is an AI company", when the thesis is an AI thesis
      0.0  nothing (or 1.0 when the thesis names no terms at all)
    """
    terms = [*thesis.keywords, *thesis.sectors]
    if not terms:
        return 1.0
    if matches_any(text, terms):
        return 1.0
    hits = sum(1 for t in distinctive_tokens(thesis) if _token_pattern(t).search(text))
    if hits:
        return 0.8 if hits > 1 else 0.5
    if _AI_WORDS.search(" ".join(terms)) and _AI_WORDS.search(text):
        return 0.25
    return 0.0


def _bio_intent(account: Account, thesis: Thesis) -> Signal:
    matched = [
        term for term in thesis.keywords if _keyword_pattern(term).search(account.bio)
    ]
    return Signal(
        name="bio_intent",
        value=1.0 if matched else 0.0,
        detail=", ".join(matched),
    )


def _departure_signal(account: Account, thesis: Thesis) -> Signal:
    bio_lower = account.bio.lower()
    matched = [org for org in thesis.target_bios if org.lower() in bio_lower]
    return Signal(
        name="departure_signal",
        value=1.0 if matched else 0.0,
        detail=", ".join(matched),
    )


def _launch_traction(account: Account, tweets: list[Tweet], thesis: Thesis) -> Signal:
    phrases = tuple(thesis.launch_phrases)
    params = thesis.signal_params
    if not phrases:
        return Signal(name="launch_traction", value=0.0)
    launch_re = _launch_regex(phrases)
    cutoff = datetime.now(timezone.utc) - timedelta(days=params.traction_window_days)
    best_ratio = 0.0
    best_tweet_id = ""
    for tweet in tweets:
        if tweet.created_at is None:
            continue
        created = tweet.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        if created < cutoff:
            continue
        ratio = tweet.engagement / max(account.followers, 1)
        if (
            ratio > params.traction_floor
            and launch_re.search(tweet.text)
            and ratio > best_ratio
        ):
            best_ratio = ratio
            best_tweet_id = tweet.id
    if not best_tweet_id:
        return Signal(name="launch_traction", value=0.0)
    return Signal(
        name="launch_traction",
        value=min(1.0, best_ratio / params.traction_saturation),
        detail=f"tweet {best_tweet_id} engagement/followers={best_ratio:.3f}",
    )


def _smart_money_follow(account: Account) -> Signal:
    return Signal(
        name="smart_money_follow",
        value=min(len(account.followed_by), 3) / 3,
        detail=", ".join(account.followed_by),
    )


def _smart_money_convergence(account: Account, thesis: Thesis) -> Signal:
    """RECENT follows by watchers — the 'diligence shape'. N+ watchers newly
    following the same account within the window is the strongest X signal
    (N = signal_params.convergence_full_credit); fewer earn partial credit."""
    recent = account.recent_followed_by
    full_at = max(thesis.signal_params.convergence_full_credit, 1)
    value = min(len(recent), full_at) / full_at
    return Signal(
        name="smart_money_convergence",
        value=value,
        detail=", ".join(recent),
    )


def intent_appeared(previous_bio: str | None, new_bio: str, thesis: Thesis) -> bool:
    """True when stealth/intent language (thesis keywords) is present in the
    new bio but was absent from the previous one — the bio-CHANGE moment,
    which is the highest-precision founder signal."""
    if previous_bio is None:
        return False  # first sighting — no change to detect
    def hits(text: str) -> set[str]:
        return {
            term for term in thesis.keywords if _keyword_pattern(term).search(text)
        }
    return bool(hits(new_bio) - hits(previous_bio))


_PAST_MARKER = r"(?:ex|prev|previously|former|formerly|past|left|was)"


def target_orgs(thesis: Thesis) -> list[str]:
    """The employers behind thesis.target_bios: "ex-OpenAI" and
    "prev @OpenAI" are both about "openai". Lowercased, order preserved."""
    out: dict[str, None] = {}
    for marker in thesis.target_bios:
        org = re.sub(rf"^\s*{_PAST_MARKER}\b[\s\-:@]*", "", marker, flags=re.IGNORECASE)
        org = org.strip(" @").lower()
        if len(org) >= 3:
            out[org] = None
    return list(out)


def _employment(bio: str, org: str) -> str:
    """"current" | "past" | "" — how a bio mentions an employer."""
    name = _SEPARATORS.join(re.escape(p) for p in org.split())
    if not re.search(rf"(?<![a-z0-9]){name}(?![a-z0-9])", bio, re.IGNORECASE):
        return ""
    # "ex-Google, ex-OpenAI" and "prev @OpenAI": the marker sits just before.
    if re.search(rf"\b{_PAST_MARKER}\b[\s\-:@]*(?:(?:at|the)\s+)?@?{name}(?![a-z0-9])",
                 bio, re.IGNORECASE):
        return "past"
    return "current"


_ROLE_WORDS = re.compile(
    r"\b(research\w*|engineer\w*|scientist|staff|mts|product|design\w*|infra\w*|"
    r"lead\w*|head|director|working|cto|vp|intern|phd|team)\b", re.IGNORECASE)


def works_at(bio: str, org: str) -> bool:
    """Does this bio read as someone who works there NOW? A bare mention is
    not enough: stock commentators and fans name Nvidia and xAI all day."""
    if _employment(bio, org) != "current":
        return False
    name = _SEPARATORS.join(re.escape(p) for p in org.split())
    return bool(re.search(rf"(?:@\s?|\bat\s+){name}(?![a-z0-9])", bio, re.IGNORECASE)
                or _ROLE_WORDS.search(bio))


def employer_left(previous_bio: str | None, new_bio: str, thesis: Thesis) -> str:
    """The target employer this person's bio stopped claiming, or "".

    People edit "Research @OpenAI" to "ex-OpenAI", or just delete it, weeks
    before they announce anything. Both count. A bio cleared to nothing does
    not: an empty bio says the person went quiet, not that they left.
    """
    if not previous_bio or not new_bio.strip():
        return ""
    for org in target_orgs(thesis):
        if (works_at(previous_bio, org)
                and _employment(new_bio, org) != "current"):
            return org
    return ""


def _bio_change(account: Account) -> Signal:
    if account.left_employer:
        detail = f"bio no longer says they work at {account.left_employer}"
    else:
        detail = "intent language newly appeared in bio" if account.bio_changed else ""
    return Signal(
        name="bio_change",
        value=1.0 if account.bio_changed or account.left_employer else 0.0,
        detail=detail,
    )


def _github_evidence(account: Account) -> Signal:
    if account.github_repo:
        return Signal(name="github_evidence", value=1.0, detail=account.github_repo)
    return Signal(name="github_evidence", value=0.0)


def _star_velocity(account: Account, thesis: Thesis) -> Signal:
    """Stars the discovery repo gained over the signal window — a technical
    founder's launch moment, in the one place it is expensive to fake.
    `star_velocity` is enrichment from store history (cli._enrich_accounts
    over the GitHub source's daily snapshots), so a repo's first sighting
    scores 0 by construction. Saturates at signal_params.star_velocity_full."""
    gained = max(int(account.star_velocity or 0), 0)
    if not gained:
        return Signal(name="star_velocity", value=0.0)
    full = max(thesis.signal_params.star_velocity_full, 1)
    window = thesis.signal_params.star_velocity_window_days
    return Signal(
        name="star_velocity",
        value=min(gained / full, 1.0),
        detail=f"+{gained} stars in {window}d"
               + (f" ({account.github_repo})" if account.github_repo else ""),
    )


def _source_corroboration(account: Account) -> Signal:
    """Independent discovery strategies agreeing on the same account.

    `sources` is filled by the pipeline's merge step (cli._merge_accounts).
    One source is the baseline (value 0); a second independent source earns
    half credit, three or more earn full credit.
    """
    distinct = {s for s in (account.sources or [account.source]) if s}
    extra = max(len(distinct) - 1, 0)
    return Signal(
        name="source_corroboration",
        value=min(extra, 2) / 2,
        detail=", ".join(sorted(distinct)) if extra else "",
    )


def _is_personal_site(website: str) -> bool:
    candidate = website if "://" in website else f"https://{website}"
    parsed = urlparse(candidate)
    if parsed.scheme not in ("http", "https"):
        return False
    host = parsed.netloc.lower().removeprefix("www.")
    if not host:
        return False
    return not any(
        host == blocked or host.endswith(f".{blocked}") for blocked in _NON_PERSONAL_HOSTS
    )


def _builder_evidence(account: Account) -> Signal:
    website = account.website or ""
    if "github.com" in website.lower():
        return Signal(name="builder_evidence", value=1.0, detail=website)
    github_in_bio = _GITHUB_LINK_RE.search(account.bio)
    if github_in_bio:
        return Signal(name="builder_evidence", value=1.0, detail=github_in_bio.group(0))
    if website and _is_personal_site(website):
        return Signal(name="builder_evidence", value=1.0, detail=website)
    return Signal(name="builder_evidence", value=0.0)


def verdict_disqualified(verdict: object | None, thesis: Thesis) -> str | None:
    """The disqualifier hit in what the classifier learned, or None.

    The bio pass in `run_heuristics` runs before classification, so it can only
    see how an account describes itself in a 160-character bio. A company whose
    bio reads "AI inference marketplace" and whose product settles in on-chain
    USDC clears that check and lands in the report — the disqualifying fact
    belongs to the product, and the product is only known afterwards.

    Matched against thesis.product_disqualifiers, NOT thesis.disqualifiers:
    see the note on that field for why the two lists cannot be merged.
    """
    if verdict is None or not thesis.product_disqualifiers:
        return None
    haystack = " ".join(
        text for text in (
            getattr(verdict, "product_summary", "") or "",
            getattr(verdict, "one_line_summary", "") or "",
            getattr(verdict, "sector", "") or "",
            getattr(verdict, "subsector", "") or "",
            getattr(verdict, "business_model", "") or "",
        ) if text
    )
    if not haystack:
        return None
    for term in thesis.product_disqualifiers:
        if _keyword_pattern(term).search(haystack):
            return term
    return None


def _lab_departure(account: Account) -> Signal:
    """Did this person's PUBLISHED affiliation change?

    The same event `departure_signal` looks for, observed at the source
    instead of inferred from self-reported bio language — and typically
    months earlier, because a bio changes when a founder is ready to be
    seen while a paper's affiliation changes the moment the next one lands.

    Reads an enrichment field rather than the store (Account carries no
    store, and adapters only fetch), so a run without arXiv discovery
    simply scores 0 here.
    """
    return Signal(
        name="lab_departure",
        value=1.0 if account.lab_move else 0.0,
        detail=account.lab_move,
    )


def run_heuristics(
    account: Account, tweets: list[Tweet], thesis: Thesis
) -> tuple[list[Signal], bool]:
    """Score all deterministic signals; second element is True when the bio
    contains a disqualifier term (caller drops the account entirely)."""
    signals = [
        _bio_intent(account, thesis),
        _departure_signal(account, thesis),
        _lab_departure(account),
        _launch_traction(account, tweets, thesis),
        _smart_money_follow(account),
        _smart_money_convergence(account, thesis),
        _bio_change(account),
        _builder_evidence(account),
        _github_evidence(account),
        _star_velocity(account, thesis),
        _source_corroboration(account),
    ]
    # Word-boundary matched, like every other bio signal above. A bare
    # substring test drops the account when "VC" appears inside "VC-backed"
    # and when "investor" appears inside "backed by investors" — company bios
    # that describe funding, i.e. precisely the accounts worth keeping.
    disqualified = any(
        _keyword_pattern(term).search(account.bio) for term in thesis.disqualifiers
    )
    return signals, disqualified
