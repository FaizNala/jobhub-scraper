from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin

from ..fetchers.scrapling_fetcher import ScraplingClient
from ..models import NormalizedVacancy, ScrapeTarget


@dataclass(frozen=True, slots=True)
class WorkdayTenant:
    slug: str
    company: str
    host: str
    site: str
    country_code: str | None = None


DEFAULT_WORKDAY_TENANTS: tuple[WorkdayTenant, ...] = (
    WorkdayTenant(
        slug="unilever",
        company="Unilever",
        host="unilever.wd3.myworkdayjobs.com",
        site="Unilever_Experienced_Professionals",
        country_code=None,
    ),
    WorkdayTenant(
        slug="mastercard",
        company="Mastercard",
        host="mastercard.wd1.myworkdayjobs.com",
        site="CorporateCareers",
        country_code=None,
    ),
)


class WorkdayAdapter:
    name = "workday"

    def __init__(
        self,
        fetcher: ScraplingClient,
        tenants: tuple[WorkdayTenant, ...] = DEFAULT_WORKDAY_TENANTS,
    ) -> None:
        self._fetcher = fetcher
        self._tenants = tenants

    def supports(self, target: ScrapeTarget) -> bool:
        if target.country_code is None:
            return True
        return any(
            t.country_code is None or t.country_code == target.country_code.upper()
            for t in self._tenants
        )

    async def fetch(self, target: ScrapeTarget | None = None) -> list[NormalizedVacancy]:
        raw_query = target.query.strip() if target else ""
        search_terms = self._resolve_search_terms(target, raw_query)
        collected: list[NormalizedVacancy] = []
        seen_ids: set[str] = set()

        for tenant in self._tenants:
            if target and target.country_code and tenant.country_code:
                if tenant.country_code.upper() != target.country_code.upper():
                    continue
            for term in search_terms:
                items = await self._fetch_tenant(tenant, term)
                for item in items:
                    if item.external_id not in seen_ids:
                        seen_ids.add(item.external_id)
                        collected.append(item)
        return collected

    @staticmethod
    def _resolve_search_terms(target: ScrapeTarget | None, raw_query: str) -> tuple[str, ...]:
        lower_q = raw_query.lower()
        if target is None:
            return ("Indonesia", "")
        if target.country_code and target.country_code.upper() == "ID":
            if "indonesia" not in lower_q and "jakarta" not in lower_q:
                if raw_query:
                    return (f"{raw_query} Indonesia", "Indonesia")
                return ("Indonesia",)
        return (raw_query,)

    async def _fetch_tenant(
        self, tenant: WorkdayTenant, search_text: str
    ) -> list[NormalizedVacancy]:
        endpoint = f"https://{tenant.host}/wday/cxs/{tenant.slug}/{tenant.site}/jobs"
        res = await self._fetcher.post_json(
            endpoint,
            payload={
                "appliedFacets": {},
                "limit": 20,
                "offset": 0,
                "searchText": search_text,
            },
        )
        if res.status_code >= 400:
            raise RuntimeError(f"Workday {tenant.slug} HTTP {res.status_code}")
        try:
            payload = res.json()
        except ValueError as exc:
            raise RuntimeError(
                f"Workday {tenant.slug} returned non-JSON response (HTTP {res.status_code})"
            ) from exc
        return parse_workday_payload(payload, tenant)


def parse_workday_payload(
    payload: Any, tenant: WorkdayTenant
) -> list[NormalizedVacancy]:
    if not isinstance(payload, dict):
        return []
    postings = payload.get("jobPostings")
    if not isinstance(postings, list):
        return []

    base_site = f"https://{tenant.host}/en-US/{tenant.site}"
    out: list[NormalizedVacancy] = []
    for item in postings:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        ext_path = str(item.get("externalPath") or "").strip()
        if not title or not ext_path:
            continue

        loc = str(item.get("locationsText") or "").strip() or (
            "Indonesia" if tenant.country_code == "ID" else "Global"
        )
        raw_url = urljoin(base_site + "/", ext_path.lstrip("/"))
        posted_on = str(item.get("postedOn") or "").strip() or None

        out.append(
            NormalizedVacancy(
                title=title,
                company=tenant.company,
                location=loc,
                posted_at=posted_on if posted_on and len(posted_on) == 10 else None,
                source_provider="workday",
                external_id=f"{tenant.slug}:{ext_path}",
                raw_url=raw_url,
                country_code=tenant.country_code,
            )
        )
    return out
