from __future__ import annotations

from ..extractors.jsonld import extract_job_postings_from_html
from ..fetchers.scrapling_fetcher import ScraplingClient
from ..models import NormalizedVacancy, ScrapeTarget


class CareerJsonLdAdapter:
    """Universal company career portal adapter using JSON-LD."""

    name = "career_jsonld"

    def __init__(
        self,
        fetcher: ScraplingClient,
        career_urls: list[str] | None = None,
    ) -> None:
        self._fetcher = fetcher
        self._urls = career_urls or []

    def supports(self, target: ScrapeTarget) -> bool:
        return len(self._urls) > 0

    async def fetch(self, target: ScrapeTarget | None = None) -> list[NormalizedVacancy]:
        if not self._urls:
            return []

        collected: list[NormalizedVacancy] = []
        for url in self._urls:
            res = await self._fetcher.get(url)
            jobs = extract_job_postings_from_html(res.text, url, provider="career_page")
            collected.extend(jobs)

        if target and target.query.strip():
            terms = [t.lower() for t in target.query.split() if len(t) >= 2]
            if terms:
                collected = [
                    item
                    for item in collected
                    if any(
                        term in f"{item.title} {item.company} {item.description or ''}".lower()
                        for term in terms
                    )
                ]
        return collected
