from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from ..extractors.nextdata import extract_next_data
from ..fetchers.scrapling_fetcher import ScraplingClient
from ..guardrails import BlockedSourceError
from ..models import NormalizedVacancy, ScrapeTarget

logger = logging.getLogger("jobhub_scraper")

_GLINTS_EXPLORE_URL = "https://glints.com/id/opportunities/jobs/explore"
_GLINTS_HREF_RE = re.compile(r'href="(/id/opportunities/jobs/[^"?]+/([0-9a-f-]{36}))', re.IGNORECASE)
_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

_GLINTS_BROAD_KEYWORDS: tuple[str, ...] = (
    "software engineer",
    "developer",
    "backend",
    "frontend",
    "fullstack",
    "data analyst",
    "product manager",
    "project manager",
    "ui/ux",
    "desain",
    "marketing",
    "sales",
    "finance",
    "accounting",
    "hr",
    "operasional",
    "logistik",
    "customer service",
    "magang",
    "remote",
)


_GLINTS_NON_CITY = frozenset({
    "",
    "indonesia",
    "id",
    "remote",
    "worldwide",
    "global",
    "anywhere",
    "all",
    "remote / worldwide",
    "remote / flexible",
    "remote (global)",
})
_GLINTS_CITY_ALIASES = {
    "jogja": "Yogyakarta",
    "jogjakarta": "Yogyakarta",
    "sby": "Surabaya",
    "bdg": "Bandung",
    "jkt": "Jakarta",
    "tangsel": "Tangerang Selatan",
    "south tangerang": "Tangerang Selatan",
    "jaksel": "Jakarta Selatan",
    "south jakarta": "Jakarta Selatan",
    "jakpus": "Jakarta Pusat",
    "central jakarta": "Jakarta Pusat",
    "jakbar": "Jakarta Barat",
    "west jakarta": "Jakarta Barat",
    "jaktim": "Jakarta Timur",
    "east jakarta": "Jakarta Timur",
    "jakut": "Jakarta Utara",
    "north jakarta": "Jakarta Utara",
    "surakarta": "Solo",
}


def _normalize_glints_location(raw_loc: str) -> str:
    raw = (raw_loc or "").strip()
    if raw.lower() in _GLINTS_NON_CITY:
        return "All Cities/Provinces"
    city = raw.split(",", 1)[0].strip()
    city_lower = city.lower()
    for prefix in ("kota ", "kab. ", "kabupaten "):
        if city_lower.startswith(prefix):
            city = city[len(prefix) :].strip()
            city_lower = city.lower()
            break
    if city_lower in _GLINTS_NON_CITY:
        return "All Cities/Provinces"
    return _GLINTS_CITY_ALIASES.get(city_lower, city)


class GlintsAdapter:
    """Extracts fresh Indonesian UMKM, retail, startup, and corporate jobs from Glints SSR."""

    name = "glints"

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
        if live and (target is None or not target.query.strip()):
            return []
        keywords: tuple[str, ...] = (
            (target.query.strip(),) if (target and target.query.strip()) else _GLINTS_BROAD_KEYWORDS
        )
        collected: list[NormalizedVacancy] = []
        seen_ids: set[str] = set()

        location_name = (
            _normalize_glints_location(target.location)
            if (target and target.location)
            else "All Cities/Provinces"
        )

        for idx, kw in enumerate(keywords):
            params: dict[str, str] = {
                "country": "ID",
                "locationName": location_name,
                "sortBy": "LATEST",
            }
            if kw:
                params["keyword"] = kw

            try:
                res = (
                    await self._fetcher.get(
                        _GLINTS_EXPLORE_URL, params=params, timeout=request_timeout
                    )
                    if request_timeout is not None
                    else await self._fetcher.get(_GLINTS_EXPLORE_URL, params=params)
                )
                if res.status_code >= 400:
                    raise RuntimeError(f"Glints HTTP {res.status_code}")
            except BlockedSourceError:
                if idx == 0 or not collected:
                    raise
                logger.warning("Glints blocked on keyword=%r after collecting %d jobs", kw, len(collected))
                break
            except Exception as exc:
                if idx == 0 and len(keywords) == 1:
                    raise
                logger.warning("Glints keyword=%r failed: %s", kw, exc)
                continue

            next_data = extract_next_data(res.text)
            if next_data is None:
                continue

            batch = extract_glints_jobs(next_data, max_age_days=30, html=res.text)
            for item in batch:
                if item.external_id not in seen_ids:
                    seen_ids.add(item.external_id)
                    collected.append(item)

        return collected


def extract_glints_jobs(
    next_data: dict[str, Any],
    max_age_days: int | None = 30,
    now: datetime | None = None,
    html: str | None = None,
) -> list[NormalizedVacancy]:
    """Extract fresh active Indonesian vacancies from a Glints __NEXT_DATA__ payload."""
    initial_jobs = (
        next_data.get("props", {}).get("pageProps", {}).get("initialJobs") or {}
    )
    if not isinstance(initial_jobs, dict):
        return []
    jobs = initial_jobs.get("jobsInPage") or []
    if not isinstance(jobs, list):
        return []

    href_by_id: dict[str, str] = {}
    if html:
        for path, job_id in _GLINTS_HREF_RE.findall(html):
            href_by_id.setdefault(job_id.lower(), path)

    ref_now = now or datetime.now(timezone.utc)
    cutoff = ref_now - timedelta(days=max_age_days) if max_age_days is not None else None
    out: list[NormalizedVacancy] = []

    for job in jobs:
        if not isinstance(job, dict):
            continue
        status = str(job.get("status") or "").strip().lower()
        if status and status != "open":
            continue
        if job.get("fraudReportFlag"):
            continue

        raw_ts = str(job.get("updatedAt") or job.get("createdAt") or "").strip()
        ts_dt = _parse_glints_datetime(raw_ts)
        if cutoff is not None and ts_dt is not None and ts_dt < cutoff:
            continue

        ext_id = str(job.get("id") or "").strip()
        title = str(job.get("title") or "").strip()
        company_obj = job.get("company") if isinstance(job.get("company"), dict) else {}
        company = str(company_obj.get("name") or "").strip()
        if not ext_id or not title or not company:
            continue

        country_obj = job.get("country") if isinstance(job.get("country"), dict) else {}
        raw_cc = str(country_obj.get("code") or "ID").strip().upper()
        country_code = raw_cc or "ID"

        location = _parse_glints_location(job)
        workplace = _map_workplace(job.get("workArrangementOption"))
        employment = _map_employment(job.get("type"))
        sal_min, sal_max, sal_cur, sal_period = _parse_glints_salary(job.get("salaries"))
        tags = _collect_glints_tags(job, company_obj)

        canonical_path = href_by_id.get(ext_id.lower())
        if canonical_path:
            raw_url = f"https://glints.com{canonical_path}"
        else:
            raw_url = f"https://glints.com/id/opportunities/jobs/{_slugify(title)}/{ext_id}"

        raw_desc = str(job.get("description") or job.get("jobDescription") or "").strip() or None
        posted_at = raw_ts[:10] if len(raw_ts) >= 10 else None
        out.append(
            NormalizedVacancy(
                title=title,
                company=company,
                location=location,
                workplace_type=workplace,
                employment_type=employment,
                tags=tags,
                description=raw_desc,
                posted_at=posted_at,
                source_provider="glints",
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


def _parse_glints_location(job: dict[str, Any]) -> str:
    loc_obj = job.get("location")
    city_name = ""
    province_name = ""

    if isinstance(loc_obj, dict):
        city_name, province_name = _extract_location_levels(loc_obj)
        if not city_name:
            loc_level = loc_obj.get("level")
            fallback_name = str(loc_obj.get("formattedName") or loc_obj.get("name") or "").strip()
            if fallback_name and fallback_name.lower() != "indonesia":
                if loc_level == 2 and not province_name:
                    province_name = fallback_name
                else:
                    city_name = fallback_name

    if not city_name and isinstance(job.get("city"), dict):
        city_name = str(job["city"].get("name") or "").strip()

    parts: list[str] = []
    if city_name:
        parts.append(city_name)
    if province_name and province_name.lower() != city_name.lower():
        parts.append(province_name)
    parts.append("Indonesia")
    return ", ".join(parts)


def _extract_location_levels(node: dict[str, Any]) -> tuple[str, str]:
    city_name = ""
    province_name = ""

    def _visit(item: Any) -> None:
        nonlocal city_name, province_name
        if not isinstance(item, dict):
            return
        level = item.get("level")
        name = str(item.get("formattedName") or item.get("name") or "").strip()
        if level == 3 and name and not city_name:
            city_name = name
        elif level == 2 and name and not province_name:
            province_name = name
        parents = item.get("parents")
        if isinstance(parents, list):
            for parent in parents:
                _visit(parent)

    _visit(node)
    return city_name, province_name


def _map_workplace(raw: Any) -> str:
    upper = str(raw or "").strip().upper()
    if upper == "REMOTE":
        return "Remote"
    if upper == "HYBRID":
        return "Hybrid"
    return "On-Site"


def _map_employment(raw: Any) -> str:
    upper = str(raw or "").strip().upper()
    if upper == "PART_TIME":
        return "Part-time"
    if upper == "INTERNSHIP":
        return "Internship"
    if upper in ("CONTRACT", "PROJECT_BASED", "FREELANCE"):
        return "Contract"
    return "Full-time"


def _parse_glints_salary(raw: Any) -> tuple[int | None, int | None, str | None, str | None]:
    if not isinstance(raw, list):
        return None, None, None, None
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        sal_min = _as_positive_int(entry.get("minAmount"))
        sal_max = _as_positive_int(entry.get("maxAmount"))
        if sal_min is None and sal_max is None:
            continue
        if sal_min is not None and sal_max is not None and sal_max < sal_min:
            sal_min, sal_max = sal_max, sal_min
        currency = str(entry.get("CurrencyCode") or entry.get("currencyCode") or "IDR").strip().upper() or "IDR"
        mode = str(entry.get("salaryMode") or "").strip().upper()
        period = {"MONTH": "monthly", "YEAR": "yearly", "HOUR": "hourly"}.get(mode)
        return sal_min, sal_max, currency, period
    return None, None, None, None


def _collect_glints_tags(job: dict[str, Any], company_obj: dict[str, Any]) -> list[str]:
    # Exclude company industry and job-category labels because they poison ATS skill overlap and category inference.
    del company_obj
    candidates: list[str] = []
    skills = job.get("skills")
    if isinstance(skills, list):
        for skill in skills:
            if isinstance(skill, dict):
                nested = skill.get("skill") if isinstance(skill.get("skill"), dict) else skill
                candidates.append(str(nested.get("name") or ""))
            elif isinstance(skill, str):
                candidates.append(skill)

    tags: list[str] = []
    seen: set[str] = set()
    for raw_tag in candidates:
        cleaned = raw_tag.strip()
        if not cleaned or len(cleaned) > 24:
            continue
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        tags.append(cleaned)
        if len(tags) >= 4:
            break
    return tags


def _as_positive_int(value: Any) -> int | None:
    try:
        num = int(round(float(value)))
        return num if num > 0 else None
    except (TypeError, ValueError):
        return None


def _slugify(title: str) -> str:
    slug = _SLUG_NON_ALNUM_RE.sub("-", title.lower()).strip("-")
    return slug or "lowongan"


def _parse_glints_datetime(raw: str) -> datetime | None:
    if not raw:
        return None
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(normalized)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None
