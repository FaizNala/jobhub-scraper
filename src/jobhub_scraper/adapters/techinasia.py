from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from ..fetchers.scrapling_fetcher import ScraplingClient
from ..models import NormalizedVacancy, ScrapeTarget

_TIA_API_URL = "https://www.techinasia.com/api/2.0/job-postings"
_TIA_PER_PAGE = 30
_TIA_MAX_PAGES = 10


class TechInAsiaAdapter:
    """Extracts fresh Indonesian startup and tech vacancies from Tech in Asia's public API."""

    name = "techinasia"

    def __init__(self, fetcher: ScraplingClient) -> None:
        self._fetcher = fetcher

    def supports(self, target: ScrapeTarget) -> bool:
        return target.country_code is None or target.country_code.upper() == "ID"

    async def fetch(self, target: ScrapeTarget | None = None) -> list[NormalizedVacancy]:
        collected: list[NormalizedVacancy] = []
        seen_ids: set[str] = set()

        for page in range(1, _TIA_MAX_PAGES + 1):
            params: dict[str, str] = {
                "country_name[]": "Indonesia",
                "per_page": str(_TIA_PER_PAGE),
                "page": str(page),
            }
            res = await self._fetcher.get(_TIA_API_URL, params=params)
            if res.status_code >= 400:
                if page == 1:
                    raise RuntimeError(f"Tech in Asia HTTP {res.status_code}")
                break

            payload = res.json()
            if not isinstance(payload, dict):
                break
            raw_rows = payload.get("data") or []
            if not isinstance(raw_rows, list) or not raw_rows:
                break

            batch = extract_techinasia_jobs(payload, max_age_days=30)
            for item in batch:
                if item.external_id not in seen_ids:
                    seen_ids.add(item.external_id)
                    collected.append(item)

            if len(raw_rows) < _TIA_PER_PAGE or len(batch) == 0:
                break

        return collected


def extract_techinasia_jobs(
    payload: dict[str, Any],
    max_age_days: int | None = 30,
    now: datetime | None = None,
) -> list[NormalizedVacancy]:
    """Extract fresh published Indonesian vacancies from a Tech in Asia API payload."""
    rows = payload.get("data") or []
    if not isinstance(rows, list):
        return []

    ref_now = now or datetime.now(timezone.utc)
    cutoff = ref_now - timedelta(days=max_age_days) if max_age_days is not None else None
    out: list[NormalizedVacancy] = []

    for item in rows:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "").strip().lower()
        if status and status != "published":
            continue

        expires_dt = _parse_tia_datetime(str(item.get("expires_at") or "").strip())
        if expires_dt is not None and expires_dt < ref_now:
            continue

        published_raw = str(item.get("published_at") or item.get("created_at") or "").strip()
        published_dt = _parse_tia_datetime(published_raw)
        if cutoff is not None and published_dt is not None and published_dt < cutoff:
            continue

        ext_id = str(item.get("id") or "").strip()
        title = str(item.get("title") or "").strip()
        company_obj = item.get("company") if isinstance(item.get("company"), dict) else {}
        company = str(company_obj.get("name") or "").strip()
        if not ext_id or not title or not company:
            continue

        city_obj = item.get("city") if isinstance(item.get("city"), dict) else {}
        city = str(city_obj.get("name") or "").strip()
        location = f"{city}, Indonesia" if city else "Indonesia"

        workplace = _map_workplace(item.get("is_remote"), item.get("work_arrangement"))
        employment = _map_employment(item.get("job_type"))
        sal_min, sal_max, sal_cur, sal_period = _parse_tia_salary(item)
        tags = _collect_tia_tags(item)

        description_raw = str(item.get("description") or "").strip()
        description = description_raw or None
        posted_at = published_raw[:10] if len(published_raw) >= 10 else None

        out.append(
            NormalizedVacancy(
                title=title,
                company=company,
                location=location,
                workplace_type=workplace,
                employment_type=employment,
                tags=tags,
                description=description,
                posted_at=posted_at,
                source_provider="techinasia",
                external_id=ext_id,
                raw_url=f"https://www.techinasia.com/jobs/{ext_id}",
                country_code="ID",
                salary_min=sal_min,
                salary_max=sal_max,
                salary_currency=sal_cur,
                salary_period=sal_period,  # type: ignore[arg-type]
            )
        )

    return out


def _map_workplace(is_remote: Any, arrangement: Any) -> str:
    lower = str(arrangement or "").strip().lower()
    if is_remote is True or "remote" in lower:
        return "Remote"
    if "hybrid" in lower:
        return "Hybrid"
    return "On-Site"


def _map_employment(raw: Any) -> str:
    label = raw.get("name") if isinstance(raw, dict) else raw
    lower = str(label or "").strip().lower()
    if "intern" in lower:
        return "Internship"
    if "contract" in lower or "freelance" in lower:
        return "Contract"
    if "part" in lower:
        return "Part-time"
    return "Full-time"


def _parse_tia_salary(item: dict[str, Any]) -> tuple[int | None, int | None, str | None, str | None]:
    if item.get("is_salary_visible") is False:
        return None, None, None, None
    sal_min = _as_positive_int(item.get("salary_min"))
    sal_max = _as_positive_int(item.get("salary_max"))
    if sal_min is None and sal_max is None:
        return None, None, None, None
    if sal_min is not None and sal_max is not None and sal_max < sal_min:
        sal_min, sal_max = sal_max, sal_min

    cur_raw = item.get("currency")
    cur_code = cur_raw.get("currency_code") if isinstance(cur_raw, dict) else cur_raw
    currency = str(cur_code or "IDR").strip().upper() or "IDR"
    period_raw = str(item.get("period") or "").strip().upper()
    period = {"MONTHLY": "monthly", "YEARLY": "yearly", "HOURLY": "hourly"}.get(period_raw)
    return sal_min, sal_max, currency, period


def _collect_tia_tags(item: dict[str, Any]) -> list[str]:
    candidates: list[str] = []
    pos = item.get("position")
    if isinstance(pos, dict):
        candidates.append(str(pos.get("name") or ""))
    elif pos:
        candidates.append(str(pos))

    skills = item.get("job_skills")
    if isinstance(skills, list):
        for skill in skills:
            if isinstance(skill, dict):
                candidates.append(str(skill.get("name") or ""))
            elif skill:
                candidates.append(str(skill))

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


def _parse_tia_datetime(raw: str) -> datetime | None:
    if not raw:
        return None
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    if " " in normalized and "T" not in normalized:
        normalized = normalized.replace(" ", "T", 1)
    try:
        dt = datetime.fromisoformat(normalized)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None
