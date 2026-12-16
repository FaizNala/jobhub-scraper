from __future__ import annotations

from ..extractors.rss import extract_wwr_rss
from ..fetchers.scrapling_fetcher import ScraplingClient
from ..models import NormalizedVacancy, ScrapeTarget


class WeWorkRemotelyAdapter:
    name = "wwr"
    feed_url = "https://weworkremotely.com/remote-jobs.rss"

    def __init__(self, fetcher: ScraplingClient) -> None:
        self._fetcher = fetcher

    def supports(self, target: ScrapeTarget) -> bool:
        wp = (target.workplace_type or "").lower()
        return wp == "remote" or target.country_code is None

    async def fetch(self, target: ScrapeTarget | None = None) -> list[NormalizedVacancy]:
        res = await self._fetcher.get(self.feed_url)
        items = extract_wwr_rss(res.text)
        if target is None or not target.query.strip():
            return items

        terms = [t.lower() for t in target.query.split() if len(t) >= 2]
        if not terms:
            return items

        return [
            item
            for item in items
            if any(
                term in f"{item.title} {item.category} {item.description or ''}".lower()
                for term in terms
            )
        ]
