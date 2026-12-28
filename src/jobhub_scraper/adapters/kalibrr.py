from __future__ import annotations

import logging
from urllib.parse import quote_plus

from ..extractors.jsonld import extract_job_postings_from_html
from ..extractors.nextdata import extract_kalibrr_jobs, extract_next_data
from ..fetchers.scrapling_fetcher import ScraplingClient
from ..models import NormalizedVacancy, ScrapeTarget

logger = logging.getLogger("jobhub_scraper")

_SEARCH_API_URL = "https://www.kalibrr.com/kjs/job_board/search"
_PAGE_SIZE = 50


class KalibrrAdapter:
    name = "kalibrr"

    def __init__(self, fetcher: ScraplingClient) -> None:
        self._fetcher = fetcher

    def supports(self, target: ScrapeTarget) -> bool:
        if target.country_code is not None and target.country_code.upper() not in ("ID", "PH"):
            return False
        return True

    async def fetch(
        self,
        target: ScrapeTarget | None = None,
        *,
        live: bool = False,
        request_timeout: float | None = None,
    ) -> list[NormalizedVacancy]:
        query = target.query.strip() if target else ""
        max_pages = 1 if live else (3 if query else 20)
        country = "Philippines" if (target and target.country_code and target.country_code.upper() == "PH") else "Indonesia"

        try:
            items = await self._fetch_search_api(
                query=query,
                country=country,
                max_pages=max_pages,
                request_timeout=request_timeout,
            )
            if items or live:
                return items
        except Exception as exc:
            if live:
                raise
            logger.warning("Kalibrr JSON search failed (%s); falling back to SSR HTML", exc)

        url = self._build_search_url(target)
        res = (
            await self._fetcher.get(url, timeout=request_timeout)
            if request_timeout is not None
            else await self._fetcher.get(url)
        )
        next_data = extract_next_data(res.text)
        if next_data is not None:
            items = extract_kalibrr_jobs(next_data)
            if items:
                return items

        return extract_job_postings_from_html(res.text, url, provider="kalibrr")

    async def _fetch_search_api(
        self,
        query: str,
        country: str,
        max_pages: int,
        request_timeout: float | None = None,
    ) -> list[NormalizedVacancy]:
        collected: list[NormalizedVacancy] = []
        seen_ids: set[str] = set()

        for page in range(max_pages):
            params: dict[str, str] = {
                "country": country,
                "limit": str(_PAGE_SIZE),
                "offset": str(page * _PAGE_SIZE),
                "sort_field": "activation_date",
                "sort_direction": "desc",
            }
            if query:
                params["text"] = query

            res = (
                await self._fetcher.get(_SEARCH_API_URL, params=params, timeout=request_timeout)
                if request_timeout is not None
                else await self._fetcher.get(_SEARCH_API_URL, params=params)
            )
            if res.status_code >= 400:
                raise RuntimeError(f"Kalibrr search HTTP {res.status_code}")

            payload = res.json()
            if not isinstance(payload, dict):
                break

            raw_jobs = payload.get("jobs") or []
            if not raw_jobs:
                break
            batch = extract_kalibrr_jobs({"jobs": raw_jobs}, max_age_days=30)
            for item in batch:
                if item.external_id not in seen_ids:
                    seen_ids.add(item.external_id)
                    collected.append(item)

            if len(raw_jobs) < _PAGE_SIZE or len(batch) == 0:
                break

        return collected

    @staticmethod
    def _build_search_url(target: ScrapeTarget | None) -> str:
        if target and target.query.strip():
            encoded = quote_plus(target.query.strip())
            return f"https://www.kalibrr.com/id-ID/home/te/{encoded}"
        return "https://www.kalibrr.com/id-ID/home"
