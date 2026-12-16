from __future__ import annotations

import asyncio
import logging
import re

from .client import JobHubClient
from .extractors.jsonld import extract_job_postings_from_html
from .fetchers.scrapling_fetcher import ScraplingClient, make_selector
from .guardrails import BlockedSourceError
from .models import HydrationFailure, HydrationUpdate, UnhydratedVacancy

logger = logging.getLogger("jobhub_scraper")

_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_PERMANENT_STATUS_CODES = (403, 404, 410)
_PERMANENT_BLOCK_MARKERS = ("captcha", "turnstile", "cloudflare", "access denied", "circuit breaker")


def extract_detail_description(
    provider: str, html: str, url: str
) -> tuple[str | None, list[str]]:
    """Extract rich job description and requirements from a single detail page."""
    normalized_provider = provider.strip().lower()
    if normalized_provider == "jobstreet" and html:
        sel = make_selector(html, url=url, adaptive=False)
        ad_nodes = sel.css('[data-automation="jobAdDetails"]')
        if ad_nodes:
            content = str(getattr(ad_nodes[0], "html_content", "") or str(ad_nodes[0])).strip()
            if _plain_length(content) >= 30:
                return content, []

    jobs = extract_job_postings_from_html(html, page_url=url, provider=normalized_provider or "detail")
    for job in jobs:
        if job.description and _plain_length(job.description) >= 30:
            return job.description, list(job.requirements)
    return None, []


async def hydrate_batch(
    fetcher: ScraplingClient,
    client: JobHubClient,
    limit: int = 50,
    concurrency: int = 4,
) -> tuple[int, int, int]:
    """Fetch detail pages concurrently across domains and report successes or classified failures."""
    candidates = await client.fetch_unhydrated(limit=limit)
    if not candidates:
        return 0, 0, 0

    sem = asyncio.Semaphore(max(1, min(8, concurrency)))

    async def _hydrate_one(
        cand: UnhydratedVacancy,
    ) -> tuple[HydrationUpdate | None, HydrationFailure | None, bool]:
        url = cand.raw_url.strip()
        if not url.lower().startswith(("https://", "http://")):
            return None, HydrationFailure(id=cand.id, permanent=True), True

        async with sem:
            try:
                res = await fetcher.get(url)
                if res.status_code in _PERMANENT_STATUS_CODES:
                    return None, HydrationFailure(id=cand.id, permanent=True), True
                if res.status_code >= 400:
                    return None, HydrationFailure(id=cand.id, permanent=False), True

                desc, reqs = extract_detail_description(cand.source_provider, res.text, url)
                if desc and _plain_length(desc) >= 30:
                    return HydrationUpdate(id=cand.id, description=desc, requirements=reqs), None, False
                return None, HydrationFailure(id=cand.id, permanent=True), False
            except BlockedSourceError as exc:
                reason_lower = exc.reason.lower()
                permanent = exc.status_code in _PERMANENT_STATUS_CODES or any(
                    marker in reason_lower for marker in _PERMANENT_BLOCK_MARKERS
                )
                logger.warning("Detail hydrate blocked for id=%d (%s): %s", cand.id, cand.source_provider, exc)
                return None, HydrationFailure(id=cand.id, permanent=permanent), True
            except Exception as exc:
                logger.warning("Detail hydrate failed for id=%d (%s): %s", cand.id, cand.source_provider, exc)
                return None, HydrationFailure(id=cand.id, permanent=False), True

    results = await asyncio.gather(*(_hydrate_one(cand) for cand in candidates))

    updates: list[HydrationUpdate] = []
    failures: list[HydrationFailure] = []
    errors = 0
    for upd, fail, had_error in results:
        if upd is not None:
            updates.append(upd)
        if fail is not None:
            failures.append(fail)
        if had_error:
            errors += 1

    hydrated = 0
    if updates or failures:
        hydrated = await client.push_hydrations(updates, failures=failures)
    return len(candidates), hydrated, errors


def _plain_length(raw: str) -> int:
    stripped = _TAG_STRIP_RE.sub(" ", raw or "")
    return len(" ".join(stripped.split()))
