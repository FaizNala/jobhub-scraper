from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class ScrapeTarget(BaseModel):
    id: int
    query: str
    location: str = ""
    country_code: str | None = None
    workplace_type: str | None = None
    category: str | None = None
    target_key: str = ""
    is_baseline: bool = False
    demand_count: int = 1


class NormalizedVacancy(BaseModel):
    """Exact payload contract accepted by POST /api/v1/internal/scraper/webhook."""

    title: str
    company: str
    company_initial: str = ""
    location: str = "Worldwide"
    workplace_type: str = ""
    employment_type: str = ""
    salary: str = ""
    category: str = ""
    tags: list[str] = Field(default_factory=list)
    description: str | None = None
    requirements: list[str] = Field(default_factory=list)
    posted_at: str | None = None
    source_provider: str
    external_id: str
    raw_url: str | None = None
    country_code: str | None = None
    salary_min: int | None = None
    salary_max: int | None = None
    salary_currency: str | None = None
    salary_period: Literal["monthly", "yearly", "hourly"] | None = None
    apply_email: str | None = None


class UnhydratedVacancy(BaseModel):
    """Candidate record returned by GET /api/v1/internal/scraper/unhydrated."""

    id: int
    source_provider: str
    external_id: str
    raw_url: str
    title: str = ""
    company: str = ""


class HydrationUpdate(BaseModel):
    """Hydrated description/requirements payload accepted by POST /api/v1/internal/scraper/hydrate."""

    id: int
    description: str
    requirements: list[str] = Field(default_factory=list)


class HydrationFailure(BaseModel):
    """Failure classification sent back so permanent blocks retire immediately."""

    id: int
    permanent: bool = False
