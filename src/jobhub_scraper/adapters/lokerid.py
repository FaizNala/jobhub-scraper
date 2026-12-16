from __future__ import annotations

import hashlib
from urllib.parse import quote_plus, urljoin

from ..extractors.jsonld import extract_job_postings_from_html
from ..fetchers.scrapling_fetcher import ScraplingClient, make_selector
from ..models import NormalizedVacancy, ScrapeTarget


class LokerIdAdapter:
    name = "lokerid"

    def __init__(self, fetcher: ScraplingClient) -> None:
        self._fetcher = fetcher

    def supports(self, target: ScrapeTarget) -> bool:
        return target.country_code is None or target.country_code.upper() == "ID"

    async def fetch(self, target: ScrapeTarget | None = None) -> list[NormalizedVacancy]:
        url = self._build_search_url(target)
        res = await self._fetcher.get(url)

        ld_jobs = extract_job_postings_from_html(res.text, url, provider="lokerid")
        if ld_jobs:
            return ld_jobs

        return parse_lokerid_html(
            res.text,
            page_url=url,
            adaptive_storage_path=self._fetcher.adaptive_storage_path,
        )

    @staticmethod
    def _build_search_url(target: ScrapeTarget | None) -> str:
        if target and target.query.strip():
            encoded = quote_plus(target.query.strip())
            return f"https://www.loker.id/cari-lowongan-kerja?q={encoded}"
        return "https://www.loker.id/lowongan-kerja"


def parse_lokerid_html(
    html: str,
    page_url: str = "https://www.loker.id/lowongan-kerja",
    adaptive_storage_path: str | None = None,
) -> list[NormalizedVacancy]:
    """Parse Loker.id listing cards using Scrapling adaptive CSS selectors."""
    sel = make_selector(html, url=page_url, storage_file=adaptive_storage_path)
    cards = sel.css("article.job-box, div.job-box, div.job-listing, li.job-item")
    if not cards:
        cards = sel.css("[data-job-card], article")

    out: list[NormalizedVacancy] = []
    seen: set[str] = set()
    for card in cards:
        title = (
            card.css("h2 a::text, h3 a::text, .job-title::text, h2::text, h3::text").get("")
            or ""
        ).strip()
        company = (
            card.css(".company-name::text, .job-company::text, [data-company]::text").get("")
            or ""
        ).strip()
        if not title or not company:
            continue

        href = (card.css("h2 a::attr(href), h3 a::attr(href), a::attr(href)").get("") or "").strip()
        raw_url = urljoin(page_url, href) if href else None
        location = (
            card.css(".job-location::text, .location::text, [data-location]::text").get("")
            or "Indonesia"
        ).strip()
        salary = (card.css(".job-salary::text, .salary::text").get("") or "").strip()
        desc = (card.css(".job-summary::text, .job-excerpt::text, p::text").get("") or "").strip() or None

        ext_seed = raw_url or f"{company}|{title}|{location}"
        ext_id = hashlib.sha256(ext_seed.encode("utf-8")).hexdigest()[:16]
        if ext_id in seen:
            continue
        seen.add(ext_id)

        out.append(
            NormalizedVacancy(
                title=title,
                company=company,
                location=location,
                salary=salary,
                description=desc,
                source_provider="lokerid",
                external_id=ext_id,
                raw_url=raw_url,
                country_code="ID",
            )
        )
    return out
