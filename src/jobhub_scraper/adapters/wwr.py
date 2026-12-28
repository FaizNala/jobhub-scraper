from __future__ import annotations

import re
import time

from ..extractors.rss import extract_wwr_rss
from ..fetchers.scrapling_fetcher import ScraplingClient
from ..models import NormalizedVacancy, ScrapeTarget

_CACHE_TTL_SECONDS = 600.0
_GENERIC_ROLE_TOKENS = frozenset({
    "engineer",
    "developer",
    "manager",
    "specialist",
    "lead",
    "senior",
    "junior",
    "intern",
    "remote",
    "staff",
    "principal",
    "associate",
    "analyst",
    "coordinator",
    "executive",
    "officer",
    "consultant",
    "architect",
})


_GLOBAL_REMOTE_LOCATIONS = frozenset({
    "remote",
    "worldwide",
    "global",
    "anywhere",
    "remote / worldwide",
    "remote / flexible",
    "remote (global)",
})


class WeWorkRemotelyAdapter:
    name = "wwr"
    feed_url = "https://weworkremotely.com/remote-jobs.rss"

    def __init__(self, fetcher: ScraplingClient) -> None:
        self._fetcher = fetcher
        self._cached_items: list[NormalizedVacancy] | None = None
        self._cached_at: float = 0.0

    def supports(self, target: ScrapeTarget) -> bool:
        wp = (target.workplace_type or "").strip().lower()
        if wp in ("on-site", "onsite", "hybrid"):
            return False
        loc = (target.location or "").strip().lower()
        if wp == "remote" or loc in _GLOBAL_REMOTE_LOCATIONS:
            return True
        return target.country_code is None and not loc

    async def fetch(
        self,
        target: ScrapeTarget | None = None,
        *,
        live: bool = False,
        request_timeout: float | None = None,
    ) -> list[NormalizedVacancy]:
        now = time.monotonic()
        if (
            self._cached_items is not None
            and (now - self._cached_at) < _CACHE_TTL_SECONDS
        ):
            items = self._cached_items
        else:
            res = (
                await self._fetcher.get(self.feed_url, timeout=request_timeout)
                if request_timeout is not None
                else await self._fetcher.get(self.feed_url)
            )
            if res.status_code >= 400:
                raise RuntimeError(f"WWR HTTP {res.status_code}")
            items = extract_wwr_rss(res.text)
            if items:
                self._cached_items = items
                self._cached_at = time.monotonic()

        if target is None or not target.query.strip():
            return list(items)

        terms = [t.lower() for t in re.split(r"[\s,/|]+", target.query) if len(t) >= 2]
        if not terms:
            return list(items)

        return _filter_and_rank_items(items, terms)


def _term_matches(term: str, haystack: str) -> bool:
    if len(term) <= 3:
        return re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", haystack) is not None
    return term in haystack


def _filter_and_rank_items(
    items: list[NormalizedVacancy], terms: list[str]
) -> list[NormalizedVacancy]:
    specific_terms = [t for t in terms if t not in _GENERIC_ROLE_TOKENS]
    scored: list[tuple[tuple[int, int, int, int, int], NormalizedVacancy]] = []

    for item in items:
        primary = f"{item.title} {item.company} {item.category} {' '.join(item.tags)}".lower()
        desc = (item.description or "").lower()

        total_primary_hits = 0
        specific_primary_hits = 0
        desc_hits = 0
        matched_terms = 0
        matched_specific = 0

        for term in terms:
            in_primary = _term_matches(term, primary)
            in_desc = (not in_primary) and len(term) >= 4 and bool(desc) and _term_matches(term, desc)
            if in_primary or in_desc:
                matched_terms += 1
                if in_primary:
                    total_primary_hits += 1
                else:
                    desc_hits += 1
                if term in specific_terms:
                    matched_specific += 1
                    if in_primary:
                        specific_primary_hits += 1

        if specific_terms:
            if matched_specific == 0:
                continue
        else:
            if matched_terms < len(terms):
                continue

        all_terms = 1 if matched_terms == len(terms) else 0
        all_specific = 1 if (not specific_terms or matched_specific == len(specific_terms)) else 0
        score = (all_terms, all_specific, specific_primary_hits, total_primary_hits, desc_hits)
        scored.append((score, item))

    all_terms_hits = [pair for pair in scored if pair[0][0] == 1]
    if all_terms_hits:
        bucket = all_terms_hits
    else:
        all_specific_hits = [pair for pair in scored if pair[0][1] == 1]
        bucket = all_specific_hits if all_specific_hits else scored

    # Python Timsort is stable so ties preserve RSS recency order.
    bucket.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in bucket]
