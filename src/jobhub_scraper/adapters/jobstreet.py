from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from ..fetchers.scrapling_fetcher import ScraplingClient
from ..guardrails import BlockedSourceError
from ..models import NormalizedVacancy, ScrapeTarget

logger = logging.getLogger("jobhub_scraper")

_JOBSTREET_BROAD_URL = "https://id.jobstreet.com/id/jobs"
_SEEK_REDUX_RE = re.compile(
    r"window\.SEEK_REDUX_DATA\s*=\s*(\{.*?\});\s*(?:window\.|</script>)",
    re.DOTALL,
)
_UNDEFINED_RE = re.compile(r":\s*undefined\b")
_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_IDR_NUM_RE = re.compile(r"\b\d{1,3}(?:\.\d{3})+\b|\b\d{6,9}\b")


class JobStreetAdapter:
    """Extracts fresh Indonesian vacancies from JobStreet Indonesia SSR state."""

    name = "jobstreet"

    def __init__(self, fetcher: ScraplingClient) -> None:
        self._fetcher = fetcher

    def supports(self, target: ScrapeTarget) -> bool:
        return target.country_code is None or target.country_code.upper() == "ID"

    async def fetch(self, target: ScrapeTarget | None = None) -> list[NormalizedVacancy]:
        query = target.query.strip() if target else ""
        max_pages = 2 if query else 12
        base_url = _build_search_url(query)
        collected: list[NormalizedVacancy] = []
        seen_ids: set[str] = set()

        for page in range(1, max_pages + 1):
            params = {"sortmode": "ListedDate", "page": str(page)}
            try:
                res = await self._fetcher.get(base_url, params=params)
                if res.status_code >= 400:
                    if page == 1:
                        raise RuntimeError(f"JobStreet HTTP {res.status_code}")
                    break
            except BlockedSourceError:
                if page == 1:
                    raise
                logger.warning("JobStreet blocked at page %d after collecting %d jobs", page, len(collected))
                break

            raw_jobs = _find_seek_jobs(res.text)
            if not raw_jobs:
                break

            batch = extract_jobstreet_jobs(res.text, max_age_days=30)
            for item in batch:
                if item.external_id not in seen_ids:
                    seen_ids.add(item.external_id)
                    collected.append(item)

            if len(batch) == 0:
                break

        return collected


def _build_search_url(query: str) -> str:
    if not query:
        return _JOBSTREET_BROAD_URL
    slug = _SLUG_NON_ALNUM_RE.sub("-", query.lower()).strip("-")
    if not slug:
        return _JOBSTREET_BROAD_URL
    return f"https://id.jobstreet.com/id/{slug}-jobs"


def _find_seek_jobs(html: str) -> list[dict[str, Any]]:
    match = _SEEK_REDUX_RE.search(html or "")
    if not match:
        return []
    raw_json = _UNDEFINED_RE.sub(":null", match.group(1))
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, dict):
        return []
    results = data.get("results")
    if isinstance(results, dict) and isinstance(results.get("results"), dict):
        jobs = results["results"].get("jobs") or []
    elif isinstance(results, dict):
        jobs = results.get("jobs") or []
    else:
        jobs = []
    return [job for job in jobs if isinstance(job, dict)]


def extract_jobstreet_jobs(
    html: str,
    max_age_days: int | None = 30,
    now: datetime | None = None,
) -> list[NormalizedVacancy]:
    """Extract fresh Indonesian vacancies from JobStreet SEEK_REDUX_DATA HTML."""
    raw_jobs = _find_seek_jobs(html)
    if not raw_jobs:
        return []

    ref_now = now or datetime.now(timezone.utc)
    cutoff = ref_now - timedelta(days=max_age_days) if max_age_days is not None else None
    out: list[NormalizedVacancy] = []

    for job in raw_jobs:
        ext_id = str(job.get("id") or "").strip()
        title = str(job.get("title") or "").strip()
        advertiser = job.get("advertiser") if isinstance(job.get("advertiser"), dict) else {}
        company = str(job.get("companyName") or advertiser.get("description") or "").strip()
        if not ext_id or not title or not company:
            continue

        listed_raw = str(job.get("listingDate") or "").strip()
        listed_dt = _parse_jobstreet_datetime(listed_raw)
        if cutoff is not None and listed_dt is not None and listed_dt < cutoff:
            continue

        location = _parse_location(job.get("locations"))
        workplace = _map_workplace(job.get("workArrangements"))
        employment = _map_employment(job.get("workTypes"))

        salary_label = str(job.get("salaryLabel") or "").replace("\xa0", " ").strip()
        sal_min, sal_max, sal_cur, sal_period = _parse_salary_label(salary_label)
        has_numeric_salary = sal_min is not None or sal_max is not None or any(ch.isdigit() for ch in salary_label)
        clean_salary = salary_label if has_numeric_salary else ""

        teaser = str(job.get("teaser") or "").strip()
        bullets = job.get("bulletPoints")
        reqs = [str(b).strip() for b in bullets if str(b).strip()] if isinstance(bullets, list) else []
        desc_parts = [p for p in (teaser, "\n".join(f"- {r}" for r in reqs)) if p]
        description = "\n\n".join(desc_parts) or None

        tags = _collect_tags(job.get("classifications"))
        posted_at = listed_raw[:10] if len(listed_raw) >= 10 else None

        out.append(
            NormalizedVacancy(
                title=title,
                company=company,
                location=location,
                workplace_type=workplace,
                employment_type=employment,
                salary=clean_salary,
                tags=tags,
                description=description,
                requirements=reqs[:8],
                posted_at=posted_at,
                source_provider="jobstreet",
                external_id=ext_id,
                raw_url=f"https://id.jobstreet.com/id/job/{ext_id}",
                country_code="ID",
                salary_min=sal_min,
                salary_max=sal_max,
                salary_currency=sal_cur,
                salary_period=sal_period,  # type: ignore[arg-type]
            )
        )

    return out


def _parse_location(locations: Any) -> str:
    if isinstance(locations, list) and locations:
        first = locations[0]
        if isinstance(first, dict):
            label = str(first.get("label") or "").strip()
            if label:
                return label if "indonesia" in label.lower() else f"{label}, Indonesia"
    return "Indonesia"


def _map_workplace(raw: Any) -> str:
    texts: list[str] = []
    items = raw.get("data") if isinstance(raw, dict) else raw
    if isinstance(items, list):
        for entry in items:
            if isinstance(entry, dict):
                lbl = entry.get("label")
                if isinstance(lbl, dict):
                    texts.append(str(lbl.get("text") or ""))
                elif lbl:
                    texts.append(str(lbl))
                texts.append(str(entry.get("name") or ""))
    joined = " ".join(texts).lower()
    if "remote" in joined:
        return "Remote"
    if "hybrid" in joined:
        return "Hybrid"
    return "On-Site"


def _map_employment(raw: Any) -> str:
    if isinstance(raw, list) and raw:
        lower = str(raw[0] or "").strip().lower()
        if "intern" in lower or "magang" in lower:
            return "Internship"
        if "contract" in lower or "casual" in lower or "kontrak" in lower:
            return "Contract"
        if "part" in lower:
            return "Part-time"
    return "Full-time"


def _parse_salary_label(label: str) -> tuple[int | None, int | None, str | None, str | None]:
    if not label:
        return None, None, None, None
    lower = label.lower()
    if "rp" not in lower and "idr" not in lower:
        return None, None, None, None

    nums: list[int] = []
    for raw_num in _IDR_NUM_RE.findall(label):
        cleaned = raw_num.replace(".", "")
        try:
            val = int(cleaned)
            if val >= 100_000:
                nums.append(val)
        except ValueError:
            continue
    if not nums:
        return None, None, None, None

    sal_min = nums[0]
    sal_max = nums[1] if len(nums) > 1 else None
    if sal_min is not None and sal_max is not None and sal_max < sal_min:
        sal_min, sal_max = sal_max, sal_min

    period: str | None = "monthly"
    if "year" in lower or "tahun" in lower or "annual" in lower:
        period = "yearly"
    elif "hour" in lower or "jam" in lower:
        period = "hourly"
    return sal_min, sal_max, "IDR", period


def _collect_tags(classifications: Any) -> list[str]:
    if not isinstance(classifications, list):
        return []
    candidates: list[str] = []
    for entry in classifications:
        if not isinstance(entry, dict):
            continue
        cls = entry.get("classification")
        sub = entry.get("subclassification")
        if isinstance(cls, dict):
            candidates.append(str(cls.get("description") or ""))
        if isinstance(sub, dict):
            candidates.append(str(sub.get("description") or ""))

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


def _parse_jobstreet_datetime(raw: str) -> datetime | None:
    if not raw:
        return None
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(normalized)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None
