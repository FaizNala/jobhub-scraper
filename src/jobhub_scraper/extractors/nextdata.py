from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from ..models import NormalizedVacancy

_NEXT_DATA_RE = re.compile(
    r'<script[^>]*id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)


def extract_next_data(html: str) -> dict[str, Any] | None:
    match = _NEXT_DATA_RE.search(html or "")
    if not match:
        return None
    try:
        data = json.loads(match.group(1).strip())
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None


def extract_kalibrr_jobs(
    next_data: dict[str, Any],
    max_age_days: int | None = 30,
    now: datetime | None = None,
) -> list[NormalizedVacancy]:
    """Extract fresh Indonesian and regional job cards from Kalibrr payloads."""
    raw_jobs = _find_job_list(next_data)
    out: list[NormalizedVacancy] = []
    seen: set[str] = set()
    ref_now = now or datetime.now(timezone.utc)
    cutoff = ref_now - timedelta(days=max_age_days) if max_age_days is not None else None

    for item in raw_jobs:
        if not isinstance(item, dict):
            continue
        if _is_expired(item.get("application_end_date"), ref_now):
            continue
        activation_dt = _parse_iso_datetime(item.get("activation_date"))
        if cutoff is not None and activation_dt is not None and activation_dt < cutoff:
            continue

        title = str(item.get("name") or item.get("title") or "").strip()
        company_obj = (
            item.get("company")
            if isinstance(item.get("company"), dict)
            else (item.get("company_info") if isinstance(item.get("company_info"), dict) else {})
        )
        company = str(
            item.get("company_name") or company_obj.get("name") or ""
        ).strip()
        ext_id = str(item.get("id") or item.get("slug") or "").strip()
        if not title or not company or not ext_id or ext_id in seen:
            continue
        seen.add(ext_id)

        slug = str(item.get("slug") or ext_id).strip()
        company_slug = str(
            company_obj.get("url_identifier") or company_obj.get("code") or "company"
        ).strip()
        raw_url = str(item.get("url") or "").strip()
        if not raw_url:
            raw_url = f"https://www.kalibrr.com/c/{company_slug}/jobs/{ext_id}/{slug}"

        location, country_code = _parse_kalibrr_location(item)
        workplace = "Remote" if item.get("is_work_from_home") else (
            "Hybrid" if item.get("is_hybrid") else ""
        )
        employment = str(item.get("tenure") or "")

        sal_min = _as_int(item.get("base_salary"))
        sal_max = _as_int(item.get("maximum_salary"))
        sal_cur = str(item.get("salary_currency") or "").strip().upper() or None
        if (sal_min or sal_max) and not sal_cur:
            sal_cur = "IDR" if country_code == "ID" else "USD"
        sal_period = _infer_kalibrr_period(item.get("salary_interval"), sal_cur) if (sal_min or sal_max) else None

        desc_parts = [str(item.get("description") or "").strip()]
        quals = str(item.get("qualifications") or "").strip()
        if quals:
            desc_parts.append("<h3>Qualifications</h3>\n" + quals)
        description = "\n\n".join(p for p in desc_parts if p) or None
        posted_at = str(item.get("activation_date") or "").strip()[:10] or None

        out.append(
            NormalizedVacancy(
                title=title,
                company=company,
                location=location or "Indonesia",
                workplace_type=workplace,
                employment_type=employment,
                description=description,
                posted_at=posted_at,
                source_provider="kalibrr",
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


def _find_job_list(root: Any) -> list[Any]:
    if isinstance(root, dict):
        for key in ("jobs", "results", "initialJobs", "jobPostings"):
            candidate = root.get(key)
            if isinstance(candidate, list) and candidate and isinstance(candidate[0], dict):
                return candidate
        for value in root.values():
            found = _find_job_list(value)
            if found:
                return found
    elif isinstance(root, list):
        for value in root:
            found = _find_job_list(value)
            if found:
                return found
    return []


def _parse_kalibrr_location(item: dict[str, Any]) -> tuple[str, str | None]:
    gloc = item.get("google_location")
    if isinstance(gloc, dict):
        comps = gloc.get("address_components")
        if isinstance(comps, dict):
            city = str(comps.get("city") or comps.get("region") or "").strip()
            country = str(comps.get("country") or "").strip()
            cc = "ID" if "indonesia" in country.lower() else ("SG" if "singapore" in country.lower() else None)
            loc = ", ".join(p for p in (city, country) if p)
            return loc, cc
    raw_loc = str(item.get("location") or "").strip()
    cc = "ID" if any(k in raw_loc.lower() for k in ("indonesia", "jakarta", "bandung", "surabaya", "bali")) else None
    return raw_loc, cc


def _as_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        num = int(round(float(value)))
        return num if num > 0 else None
    except (TypeError, ValueError):
        return None


def _infer_kalibrr_period(interval: Any, currency: str | None) -> str:
    lower = str(interval or "").strip().lower()
    if "year" in lower or "annual" in lower:
        return "yearly"
    if "hour" in lower:
        return "hourly"
    if "month" in lower:
        return "monthly"
    return "monthly" if currency in ("IDR", "SGD", "MYR") else "yearly"


def _parse_iso_datetime(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if len(text) == 10:
        text += "T00:00:00+00:00"
    elif text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _is_expired(raw_end_date: Any, ref_now: datetime) -> bool:
    end_dt = _parse_iso_datetime(raw_end_date)
    return end_dt is not None and end_dt < ref_now
