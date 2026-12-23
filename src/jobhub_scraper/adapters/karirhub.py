from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from ..fetchers.scrapling_fetcher import ScraplingClient
from ..models import NormalizedVacancy, ScrapeTarget

logger = logging.getLogger("jobhub_scraper")

_KARIRHUB_LIST_URL = "https://karirhub.kemnaker.go.id/lowongan-dalam-negeri/lowongan"
_KARIRHUB_MAX_PAGES = 10
_RSC_PUSH_RE = re.compile(r'self\.__next_f\.push\(\[1,"((?:\\.|[^"\\])*)"\]\)')
_WIB_TZ = timezone(timedelta(hours=7))


class KarirhubAdapter:
    """Extracts fresh Indonesian UMKM and regional jobs from Kemnaker Karirhub SSR."""

    name = "karirhub"

    def __init__(self, fetcher: ScraplingClient) -> None:
        self._fetcher = fetcher

    def supports(self, target: ScrapeTarget) -> bool:
        return target.country_code is None or target.country_code.upper() == "ID"

    async def fetch(self, target: ScrapeTarget | None = None) -> list[NormalizedVacancy]:
        collected: list[NormalizedVacancy] = []
        seen_ids: set[str] = set()
        query = target.query.strip() if target else ""
        max_pages = _KARIRHUB_MAX_PAGES

        for page in range(1, max_pages + 1):
            res = await self._fetcher.get(_KARIRHUB_LIST_URL, params={"page": str(page)})
            if res.status_code >= 400:
                if page == 1:
                    raise RuntimeError(f"Karirhub HTTP {res.status_code}")
                break

            raw_jobs = _find_rsc_jobs(res.text)
            if not raw_jobs:
                break

            batch = extract_karirhub_jobs(res.text, max_age_days=30, query=query)
            for item in batch:
                if item.external_id not in seen_ids:
                    seen_ids.add(item.external_id)
                    collected.append(item)

            if len(raw_jobs) == 0:
                break

        return collected


def _find_rsc_jobs(html: str) -> list[dict[str, Any]]:
    chunks: list[str] = []
    for escaped in _RSC_PUSH_RE.findall(html or ""):
        try:
            chunks.append(json.loads('"' + escaped + '"'))
        except json.JSONDecodeError:
            continue
    blob = "".join(chunks)
    if not blob:
        return []

    marker_idx = blob.find('"employerId"')
    if marker_idx == -1:
        return []

    arr_start = blob.rfind('[{"id":', 0, marker_idx)
    if arr_start == -1:
        arr_start = blob.rfind("[{", 0, marker_idx)
    if arr_start == -1:
        return []

    try:
        parsed, _ = json.JSONDecoder().raw_decode(blob, arr_start)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    return [row for row in parsed if isinstance(row, dict)]


def extract_karirhub_jobs(
    html: str,
    max_age_days: int | None = 30,
    now: datetime | None = None,
    query: str = "",
) -> list[NormalizedVacancy]:
    """Extract fresh active Indonesian vacancies from Karirhub Kemnaker RSC HTML."""
    raw_jobs = _find_rsc_jobs(html)
    if not raw_jobs:
        return []

    query_tokens = [tok for tok in re.split(r"[^a-z0-9]+", query.lower()) if len(tok) >= 2]
    ref_now = now or datetime.now(timezone.utc)
    cutoff = ref_now - timedelta(days=max_age_days) if max_age_days is not None else None
    out: list[NormalizedVacancy] = []

    for job in raw_jobs:
        if job.get("canceled"):
            continue
        expires_at = _as_positive_int(job.get("expiresAt"))
        if expires_at is not None and expires_at < ref_now.timestamp():
            continue

        created_raw = str(job.get("createdAt") or "").strip()
        created_dt = _parse_karirhub_datetime(created_raw)
        if cutoff is not None and created_dt is not None and created_dt < cutoff:
            continue

        ext_id = str(job.get("id") or "").strip()
        title = str(job.get("title") or "").strip()
        company = str(job.get("companyName") or "").strip()
        if not ext_id or not title or not company:
            continue

        if query_tokens:
            haystack = " ".join(
                (
                    title.lower(),
                    str(job.get("jobFunctionName") or "").lower(),
                    " ".join(
                        str(s.get("name") if isinstance(s, dict) else s).lower()
                        for s in (job.get("skills") or [])
                    ),
                )
            )
            if not any(tok in haystack for tok in query_tokens):
                continue

        location = _parse_location(job)
        workplace = _map_workplace(job)
        employment = _map_employment(job.get("jobTypeName"))
        sal_min, sal_max, sal_cur, sal_period = _parse_salary(job)
        tags = _collect_tags(job)
        raw_desc = str(job.get("description") or job.get("jobDescription") or "").strip() or None

        # Always keep Karirhub's own detail URL so hydration can parse RSC reliably instead of chasing external redirects.
        raw_url = f"https://karirhub.kemnaker.go.id/lowongan-dalam-negeri/lowongan/{ext_id}"

        posted_at = created_raw[:10] if len(created_raw) >= 10 else None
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
                source_provider="karirhub",
                external_id=ext_id,
                raw_url=raw_url,
                country_code="ID",
                salary_min=sal_min,
                salary_max=sal_max,
                salary_currency=sal_cur,
                salary_period=sal_period,  # type: ignore[arg-type]
            )
        )

    return out


def _parse_location(job: dict[str, Any]) -> str:
    raw_city = str(job.get("cityName") or "").strip()
    if not raw_city and isinstance(job.get("locations"), list) and job["locations"]:
        first = job["locations"][0]
        if isinstance(first, dict):
            raw_city = str(first.get("cityName") or first.get("name") or first.get("label") or "").strip()
    if not raw_city:
        return "Indonesia"
    city = raw_city.title() if raw_city.isupper() else raw_city
    return city if "indonesia" in city.lower() else f"{city}, Indonesia"


def _map_employment(raw: Any) -> str:
    lower = str(raw or "").strip().lower()
    if "intern" in lower or "magang" in lower:
        return "Internship"
    if "contract" in lower or "kontrak" in lower or "freelance" in lower or "pkwt" in lower:
        return "Contract"
    if "part" in lower or "paruh" in lower:
        return "Part-time"
    return "Full-time"


def _parse_salary(job: dict[str, Any]) -> tuple[int | None, int | None, str | None, str | None]:
    if job.get("showSalary") is False:
        return None, None, None, None
    sal_min = _as_positive_int(job.get("minSalaryAmount"))
    sal_max = _as_positive_int(job.get("maxSalaryAmount"))
    if sal_min is None and sal_max is None:
        return None, None, None, None
    if sal_min is not None and sal_max is not None and sal_max < sal_min:
        sal_min, sal_max = sal_max, sal_min
    currency = str(job.get("minSalaryCurrency") or job.get("maxSalaryCurrency") or "IDR").strip().upper() or "IDR"
    return sal_min, sal_max, currency, "monthly"


def _map_workplace(job: dict[str, Any]) -> str:
    if job.get("isRemote") is True or job.get("remote") is True:
        return "Remote"
    combined = " ".join(
        str(job.get(k) or "") for k in ("workplaceType", "workArrangement", "workMode", "title")
    ).lower()
    if "remote" in combined or "wfh" in combined or "work from home" in combined:
        return "Remote"
    if "hybrid" in combined or "hibrid" in combined:
        return "Hybrid"
    return "On-Site"


def _collect_tags(job: dict[str, Any]) -> list[str]:
    # Only keep explicit candidate skills so industry names do not pollute category/ATS scoring.
    candidates: list[str] = []
    skills = job.get("skills")
    if isinstance(skills, list):
        for s in skills:
            if isinstance(s, dict):
                candidates.append(str(s.get("name") or ""))
            elif s:
                candidates.append(str(s))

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


def _parse_karirhub_datetime(raw: str) -> datetime | None:
    if not raw:
        return None
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    if " " in normalized and "T" not in normalized:
        normalized = normalized.replace(" ", "T", 1)
    try:
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_WIB_TZ)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None
