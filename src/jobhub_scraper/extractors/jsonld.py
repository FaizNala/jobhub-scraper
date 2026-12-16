from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from ..models import NormalizedVacancy

_LD_JSON_RE = re.compile(
    r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)

_PERIOD_MAP = {
    "MONTH": "monthly",
    "YEAR": "yearly",
    "HOUR": "hourly",
}


def extract_job_postings_from_html(
    html: str, page_url: str, provider: str
) -> list[NormalizedVacancy]:
    """Extract schema.org/JobPosting entries from HTML JSON-LD blocks."""
    vacancies: list[NormalizedVacancy] = []
    seen_ids: set[str] = set()

    for raw_block in _LD_JSON_RE.findall(html or ""):
        raw_text = raw_block.strip()
        if not raw_text:
            continue
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            continue

        for node in _iter_job_posting_nodes(parsed):
            vacancy = _map_job_posting(node, page_url, provider)
            if vacancy is None or vacancy.external_id in seen_ids:
                continue
            seen_ids.add(vacancy.external_id)
            vacancies.append(vacancy)

    return vacancies


def _iter_job_posting_nodes(node: Any):
    if isinstance(node, list):
        for item in node:
            yield from _iter_job_posting_nodes(item)
        return
    if not isinstance(node, dict):
        return

    graph = node.get("@graph")
    if isinstance(graph, list):
        for item in graph:
            yield from _iter_job_posting_nodes(item)

    raw_type = node.get("@type")
    types = [raw_type] if isinstance(raw_type, str) else list(raw_type or [])
    if any(str(t).strip().lower().endswith("jobposting") for t in types):
        yield node


def _map_job_posting(
    node: dict[str, Any], page_url: str, provider: str
) -> NormalizedVacancy | None:
    title = str(node.get("title") or "").strip()
    org = node.get("hiringOrganization")
    company = ""
    if isinstance(org, dict):
        company = str(org.get("name") or "").strip()
    elif isinstance(org, str):
        company = org.strip()

    if not title or not company:
        return None

    url_val = str(node.get("url") or page_url).strip() or None
    ident = node.get("identifier")
    ext_id = ""
    if isinstance(ident, dict):
        ext_id = str(ident.get("value") or "").strip()
    elif isinstance(ident, str):
        ext_id = ident.strip()
    if not ext_id:
        ext_id = hashlib.sha256(f"{company}|{title}|{url_val or ''}".encode("utf-8")).hexdigest()[:16]

    location, country_code = _parse_job_location(node.get("jobLocation"))
    job_loc_type = str(node.get("jobLocationType") or "").upper()
    workplace_type = "Remote" if "TELECOMMUTE" in job_loc_type else ""
    if workplace_type == "Remote" and not location:
        location = "Worldwide"

    raw_emp = node.get("employmentType")
    if isinstance(raw_emp, list):
        emp_type = str(raw_emp[0] if raw_emp else "")
    else:
        emp_type = str(raw_emp or "")

    salary_min, salary_max, salary_cur, salary_period = _parse_base_salary(node.get("baseSalary"))
    desc = str(node.get("description") or "").strip() or None
    date_posted = str(node.get("datePosted") or "").strip()[:10] or None

    return NormalizedVacancy(
        title=title,
        company=company,
        location=location or "Worldwide",
        workplace_type=workplace_type,
        employment_type=emp_type,
        description=desc,
        posted_at=date_posted,
        source_provider=provider,
        external_id=ext_id,
        raw_url=url_val,
        country_code=country_code,
        salary_min=salary_min,
        salary_max=salary_max,
        salary_currency=salary_cur,
        salary_period=salary_period,
    )


def _parse_job_location(raw_loc: Any) -> tuple[str, str | None]:
    if isinstance(raw_loc, list):
        raw_loc = raw_loc[0] if raw_loc else None
    if not isinstance(raw_loc, dict):
        return "", None

    addr = raw_loc.get("address")
    if not isinstance(addr, dict):
        return "", None

    locality = str(addr.get("addressLocality") or "").strip()
    region = str(addr.get("addressRegion") or "").strip()
    country_raw = addr.get("addressCountry")
    if isinstance(country_raw, dict):
        country_raw = country_raw.get("name")
    country_str = str(country_raw or "").strip()

    parts = [p for p in (locality, region, country_str) if p]
    deduped_parts = list(dict.fromkeys(parts))
    cc = country_str.upper() if len(country_str) == 2 and country_str.isalpha() else None
    return ", ".join(deduped_parts), cc


def _parse_base_salary(
    raw_salary: Any,
) -> tuple[int | None, int | None, str | None, str | None]:
    if not isinstance(raw_salary, dict):
        return None, None, None, None

    currency = str(raw_salary.get("currency") or "").strip().upper() or None
    val_node = raw_salary.get("value")
    if not isinstance(val_node, dict):
        return None, None, currency, None

    min_v = _to_positive_int(val_node.get("minValue") or val_node.get("value"))
    max_v = _to_positive_int(val_node.get("maxValue"))
    unit_raw = str(val_node.get("unitText") or "").strip().upper()
    period = _PERIOD_MAP.get(unit_raw)
    if (min_v is None and max_v is None) or currency is None:
        return None, None, None, None
    return min_v, max_v, currency, period  # type: ignore[return-value]


def _to_positive_int(raw: Any) -> int | None:
    if raw is None:
        return None
    try:
        val = int(round(float(raw)))
        return val if val > 0 else None
    except (TypeError, ValueError):
        return None
