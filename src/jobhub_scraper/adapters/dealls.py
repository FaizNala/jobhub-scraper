from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from ..extractors.nextdata import extract_next_data
from ..fetchers.scrapling_fetcher import ScraplingClient
from ..models import NormalizedVacancy, ScrapeTarget

logger = logging.getLogger("jobhub_scraper")

_DEALLS_API_URL = "https://api.sejutacita.id/v1/explore-job/job"
_DEALLS_API_LIMIT = 50
_DEALLS_LIST_URL = "https://dealls.com/loker"
_DEALLS_PAGE_SIZE = 18


class DeallsAdapter:
    """Extracts fresh Indonesian UMKM, startup, and corporate jobs from Dealls."""

    name = "dealls"

    def __init__(self, fetcher: ScraplingClient) -> None:
        self._fetcher = fetcher

    def supports(self, target: ScrapeTarget) -> bool:
        return target.country_code is None or target.country_code.upper() == "ID"

    async def fetch(
        self,
        target: ScrapeTarget | None = None,
        *,
        live: bool = False,
        request_timeout: float | None = None,
    ) -> list[NormalizedVacancy]:
        query = target.query.strip() if target else ""
        try:
            items = await self._fetch_api(
                query=query,
                max_pages=1 if live else (3 if query else 15),
                request_timeout=request_timeout,
            )
            if items or live:
                return items
        except Exception as exc:
            if live:
                raise
            logger.warning("Dealls JSON API failed (%s); falling back to SSR", exc)

        return await self._fetch_ssr(
            query=query,
            max_pages=3 if query else 5,
            request_timeout=request_timeout,
        )

    async def _fetch_api(
        self,
        query: str,
        max_pages: int,
        request_timeout: float | None = None,
    ) -> list[NormalizedVacancy]:
        collected: list[NormalizedVacancy] = []
        seen_ids: set[str] = set()

        for page in range(1, max_pages + 1):
            params: dict[str, str] = {
                "published": "true",
                "status": "active",
                "sortParam": "createdAt",
                "sortBy": "desc",
                "limit": str(_DEALLS_API_LIMIT),
                "page": str(page),
            }
            if query:
                params["search"] = query

            res = (
                await self._fetcher.get(_DEALLS_API_URL, params=params, timeout=request_timeout)
                if request_timeout is not None
                else await self._fetcher.get(_DEALLS_API_URL, params=params)
            )
            if res.status_code >= 400:
                if page == 1:
                    raise RuntimeError(f"Dealls API HTTP {res.status_code}")
                break

            payload = res.json()
            if not isinstance(payload, dict):
                break
            data = payload.get("data")
            docs = data.get("docs") if isinstance(data, dict) else None
            if not isinstance(docs, list) or not docs:
                break

            batch = extract_dealls_docs(
                [doc for doc in docs if isinstance(doc, dict)],
                max_age_days=30,
            )
            for item in batch:
                if item.external_id not in seen_ids:
                    seen_ids.add(item.external_id)
                    collected.append(item)

            if len(docs) < _DEALLS_API_LIMIT or len(batch) == 0:
                break

        return collected

    async def _fetch_ssr(
        self,
        query: str,
        max_pages: int,
        request_timeout: float | None = None,
    ) -> list[NormalizedVacancy]:
        collected: list[NormalizedVacancy] = []
        seen_ids: set[str] = set()

        for page in range(1, max_pages + 1):
            params: dict[str, str] = {
                "sortParam": "mostRecent",
                "page": str(page),
            }
            if query:
                params["search"] = query

            res = (
                await self._fetcher.get(_DEALLS_LIST_URL, params=params, timeout=request_timeout)
                if request_timeout is not None
                else await self._fetcher.get(_DEALLS_LIST_URL, params=params)
            )
            next_data = extract_next_data(res.text)
            if next_data is None:
                break

            docs = _find_dealls_docs(next_data)
            if not docs:
                break

            batch = extract_dealls_docs(docs, max_age_days=30)
            for item in batch:
                if item.external_id not in seen_ids:
                    seen_ids.add(item.external_id)
                    collected.append(item)

            if len(docs) < _DEALLS_PAGE_SIZE or len(batch) == 0:
                break

        return collected


def _find_dealls_docs(next_data: dict[str, Any]) -> list[dict[str, Any]]:
    page_props = next_data.get("props", {}).get("pageProps", {})
    queries = page_props.get("dehydratedState", {}).get("queries", [])
    if not isinstance(queries, list):
        return []
    for query_item in queries:
        if not isinstance(query_item, dict):
            continue
        pages = query_item.get("state", {}).get("data", {}).get("pages", [])
        if not isinstance(pages, list) or not pages:
            continue
        first_page = pages[0]
        if isinstance(first_page, dict) and isinstance(first_page.get("docs"), list):
            return [doc for doc in first_page["docs"] if isinstance(doc, dict)]
    return []


def extract_dealls_jobs(
    next_data: dict[str, Any],
    max_age_days: int | None = 30,
    now: datetime | None = None,
) -> list[NormalizedVacancy]:
    """Extract fresh active Indonesian vacancies from a Dealls __NEXT_DATA__ payload."""
    return extract_dealls_docs(_find_dealls_docs(next_data), max_age_days=max_age_days, now=now)


def extract_dealls_docs(
    docs: list[dict[str, Any]],
    max_age_days: int | None = 30,
    now: datetime | None = None,
) -> list[NormalizedVacancy]:
    """Extract fresh active Indonesian vacancies from Dealls doc objects."""
    if not docs:
        return []

    ref_now = now or datetime.now(timezone.utc)
    cutoff = ref_now - timedelta(days=max_age_days) if max_age_days is not None else None
    out: list[NormalizedVacancy] = []

    for doc in docs:
        if doc.get("deletedAt") is not None:
            continue
        status = str(doc.get("status") or "").strip().lower()
        if status and status != "active":
            continue

        published_raw = str(doc.get("publishedAt") or doc.get("createdAt") or "").strip()
        published_dt = _parse_dealls_datetime(published_raw)
        if cutoff is not None and published_dt is not None and published_dt < cutoff:
            continue

        ext_id = str(doc.get("id") or "").strip()
        title = str(doc.get("role") or "").strip()
        company_obj = doc.get("company") if isinstance(doc.get("company"), dict) else {}
        company = str(company_obj.get("name") or "").strip()
        if not ext_id or not title or not company:
            continue

        city_obj = doc.get("city") if isinstance(doc.get("city"), dict) else {}
        country_obj = doc.get("country") if isinstance(doc.get("country"), dict) else {}
        city = str(city_obj.get("name") or "").strip()
        country = str(country_obj.get("name") or "Indonesia").strip()
        country_code = "ID" if "indonesia" in country.lower() else None
        location = f"{city}, {country}" if city else country

        workplace = _map_workplace(doc.get("workplaceType"))
        employment = _map_employment(doc.get("employmentTypes"))

        # Keep tags focused on real skills rather than broad company sectors.
        tags: list[str] = []
        raw_skills = doc.get("skills")
        if isinstance(raw_skills, list):
            for s in raw_skills:
                name = str(s.get("name") if isinstance(s, dict) else s).strip()
                if name and len(name) <= 24:
                    tags.append(name)
                    if len(tags) >= 4:
                        break

        raw_desc = str(doc.get("description") or doc.get("jobDescription") or "").strip() or None
        sal_min, sal_max, sal_cur, sal_period = _parse_dealls_salary(doc.get("salaryRange"))
        slug = str(doc.get("slug") or ext_id).strip()
        comp_slug = str(company_obj.get("slug") or "").strip()
        raw_url = (
            f"https://dealls.com/loker/{slug}~{comp_slug}"
            if comp_slug
            else f"https://dealls.com/loker/{slug}"
        )

        posted_at = published_raw[:10] if len(published_raw) >= 10 else None
        out.append(
            NormalizedVacancy(
                title=title,
                company=company,
                location=location or "Indonesia",
                workplace_type=workplace,
                employment_type=employment,
                tags=tags,
                description=raw_desc,
                posted_at=posted_at,
                source_provider="dealls",
                external_id=ext_id,
                raw_url=raw_url,
                country_code=country_code,
                salary_min=sal_min,
                salary_max=sal_max,
                salary_currency=sal_cur,
                salary_period=sal_period,  # type: ignore[arg-type]
            )
        )
    return out


def _map_workplace(raw: Any) -> str:
    lower = str(raw or "").strip().lower()
    if lower == "remote":
        return "Remote"
    if lower == "hybrid":
        return "Hybrid"
    return "On-Site"


def _map_employment(raw: Any) -> str:
    if not isinstance(raw, list) or not raw:
        return "Full-time"
    lower = str(raw[0] or "").strip().lower()
    if "intern" in lower:
        return "Internship"
    if "contract" in lower:
        return "Contract"
    if "part" in lower:
        return "Part-time"
    return "Full-time"


def _parse_dealls_salary(raw: Any) -> tuple[int | None, int | None, str | None, str | None]:
    if not isinstance(raw, dict):
        return None, None, None, None
    start = _as_positive_int(raw.get("start"))
    end = _as_positive_int(raw.get("end"))
    if start is None and end is None:
        return None, None, None, None
    if start is not None and end is not None and end < start:
        start, end = end, start
    return start, end, "IDR", "monthly"


def _as_positive_int(value: Any) -> int | None:
    try:
        num = int(round(float(value)))
        return num if num > 0 else None
    except (TypeError, ValueError):
        return None


def _parse_dealls_datetime(raw: str) -> datetime | None:
    if not raw:
        return None
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(normalized)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None
