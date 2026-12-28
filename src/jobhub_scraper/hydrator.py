from __future__ import annotations

import asyncio
import html as html_lib
import ipaddress
import json
import logging
import re
from collections.abc import Callable
from urllib.parse import urlparse

from .client import JobHubClient
from .extractors.jsonld import extract_job_postings_from_html
from .extractors.nextdata import extract_next_data
from .fetchers.scrapling_fetcher import ScraplingClient, make_selector
from .guardrails import BlockedSourceError
from .models import HydrationFailure, HydrationUpdate, UnhydratedVacancy

logger = logging.getLogger("jobhub_scraper")

_SCRIPT_STYLE_RE = re.compile(r"(?is)<(script|style)[^>]*>.*?</(script|style)>")
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_RSC_PUSH_RE = re.compile(r'self\.__next_f\.push\(\[1,"((?:\\.|[^"\\])*)"\]\)')
_SEEK_REDUX_RE = re.compile(r"window\.SEEK_REDUX_DATA\s*=\s*")
_WORKDAY_JOB_RE = re.compile(
    r"^https?://(?P<host>[a-z0-9.-]+\.myworkdayjobs\.com)(?:/[a-z]{2}-[A-Z]{2})?/(?P<site>[^/]+)(?P<path>/job/.+)$",
    re.IGNORECASE,
)
_PERMANENT_STATUS_CODES = (404, 410)
_DESC_KEYS: tuple[str, ...] = ("jobDescription", "description", "roleDescription", "content")
_SKIP_PARENT_KEYS: frozenset[str] = frozenset(
    {
        "company",
        "employer",
        "seo",
        "meta",
        "head",
        "similarjobs",
        "relatedjobs",
        "recommendedjobs",
        "recommendations",
        "footer",
        "header",
        "testimonials",
    }
)
_MIN_DESC_PLAIN_CHARS = 30


def extract_detail_description(
    provider: str, html: str, url: str, external_id: str = ""
) -> tuple[str | None, list[str]]:
    """Extract rich job description and requirements from a single detail page."""
    normalized_provider = provider.strip().lower()
    raw = html or ""
    if not raw.strip():
        return None, []

    if normalized_provider == "workday":
        found = _extract_workday_detail(raw)
        if found and _plain_length(found) >= _MIN_DESC_PLAIN_CHARS:
            return found, []

    if normalized_provider == "jobstreet":
        sel = make_selector(raw, url=url, adaptive=False)
        ad_nodes = sel.css('[data-automation="jobAdDetails"]')
        if ad_nodes:
            content = str(getattr(ad_nodes[0], "html_content", "") or str(ad_nodes[0])).strip()
            if _plain_length(content) >= _MIN_DESC_PLAIN_CHARS:
                return content, []
        redux_desc = _extract_jobstreet_redux_detail(raw)
        if redux_desc and _plain_length(redux_desc) >= _MIN_DESC_PLAIN_CHARS:
            return redux_desc, []

    jobs = extract_job_postings_from_html(raw, page_url=url, provider=normalized_provider or "detail")
    for job in jobs:
        if job.description and _plain_length(job.description) >= _MIN_DESC_PLAIN_CHARS:
            return job.description, list(job.requirements)

    if normalized_provider == "karirhub":
        rsc_desc = _extract_karirhub_rsc_detail(raw, external_id=external_id)
        if rsc_desc and _plain_length(rsc_desc) >= _MIN_DESC_PLAIN_CHARS:
            return rsc_desc, []

    if normalized_provider in ("glints", "dealls", "kalibrr"):
        next_data = extract_next_data(raw)
        if isinstance(next_data, dict):
            found = _find_description_field(
                next_data,
                ("jobDescription", "description", "roleDescription"),
                external_id=external_id,
            )
            if found and _plain_length(found) >= _MIN_DESC_PLAIN_CHARS:
                return found, []

    return None, []


def _workday_cxs_url(url: str) -> str | None:
    match = _WORKDAY_JOB_RE.match(url.strip())
    if not match:
        return None
    host = match.group("host")
    slug = (urlparse(f"https://{host}").hostname or "").split(".", 1)[0]
    if not slug:
        return None
    site = match.group("site")
    path = match.group("path").split("?", 1)[0]
    return f"https://{host}/wday/cxs/{slug}/{site}{path}"


def _extract_workday_detail(raw: str) -> str | None:
    if not raw.lstrip().startswith("{"):
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    info = payload.get("jobPostingInfo")
    if isinstance(info, dict):
        desc = info.get("jobDescription")
        if isinstance(desc, str) and desc.strip():
            return desc.strip()
    return None


def _extract_jobstreet_redux_detail(html: str) -> str | None:
    match = _SEEK_REDUX_RE.search(html)
    if not match:
        return None
    start = match.end()
    try:
        payload, _ = json.JSONDecoder().raw_decode(html, start)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    jobdetails = payload.get("jobdetails")
    if isinstance(jobdetails, dict):
        result = jobdetails.get("result")
        if isinstance(result, dict):
            job = result.get("job")
            if isinstance(job, dict):
                content = job.get("content")
                if isinstance(content, str) and _plain_length(content) >= _MIN_DESC_PLAIN_CHARS:
                    return content.strip()
    return _find_description_field(payload, ("content", "jobDescription", "description"))


def _extract_karirhub_rsc_detail(html: str, external_id: str = "") -> str | None:
    chunks: list[str] = []
    for escaped in _RSC_PUSH_RE.findall(html):
        try:
            chunks.append(json.loads('"' + escaped + '"'))
        except json.JSONDecodeError:
            continue
    blob = "".join(chunks)
    if not blob:
        return None

    decoder = json.JSONDecoder()
    pos = 0
    best_fallback: str | None = None
    target_id = external_id.strip()

    while True:
        obj_idx = blob.find('{"', pos)
        if obj_idx == -1:
            break
        try:
            parsed, end_idx = decoder.raw_decode(blob, obj_idx)
        except json.JSONDecodeError:
            pos = obj_idx + 2
            continue
        pos = max(obj_idx + 2, end_idx)

        if target_id:
            matched = _find_matching_job_description(parsed, target_id, _DESC_KEYS[:3])
            if matched:
                return matched
        if best_fallback is None:
            candidate = _find_description_field(parsed, _DESC_KEYS[:3])
            if candidate:
                best_fallback = candidate

    return best_fallback


def _find_matching_job_description(
    node: object, external_id: str, keys: tuple[str, ...], depth: int = 0
) -> str | None:
    if depth > 14:
        return None
    if isinstance(node, dict):
        node_id = str(node.get("id") or node.get("jobId") or node.get("externalId") or "").strip()
        if node_id == external_id:
            for key in keys:
                val = node.get(key)
                if isinstance(val, str) and _plain_length(val) >= _MIN_DESC_PLAIN_CHARS:
                    return val.strip()
        for k, val in node.items():
            if k.lower() in _SKIP_PARENT_KEYS:
                continue
            found = _find_matching_job_description(val, external_id, keys, depth + 1)
            if found:
                return found
    elif isinstance(node, list):
        for item in node:
            found = _find_matching_job_description(item, external_id, keys, depth + 1)
            if found:
                return found
    return None


def _find_description_field(
    node: object,
    keys: tuple[str, ...],
    depth: int = 0,
    external_id: str = "",
) -> str | None:
    if depth == 0 and external_id.strip():
        matched = _find_matching_job_description(node, external_id.strip(), keys)
        if matched:
            return matched

    if depth > 14:
        return None
    if isinstance(node, dict):
        for key in keys:
            val = node.get(key)
            if isinstance(val, str) and _plain_length(val) >= _MIN_DESC_PLAIN_CHARS:
                return val.strip()
        for k, val in node.items():
            if k.lower() in _SKIP_PARENT_KEYS:
                continue
            found = _find_description_field(val, keys, depth + 1)
            if found:
                return found
    elif isinstance(node, list):
        for item in node:
            found = _find_description_field(item, keys, depth + 1)
            if found:
                return found
    return None


def _is_safe_public_url(raw_url: str) -> bool:
    """Reject non-HTTP(S), localhost, single-label Docker service names, and private/metadata IPs."""
    url = (raw_url or "").strip()
    if not url:
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or host == "localhost" or host.endswith((".local", ".internal", ".localhost")):
        return False
    try:
        ip = ipaddress.ip_address(host)
        return not (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        )
    except ValueError:
        # Domain names must contain at least one dot to block internal Docker service names.
        return "." in host


async def hydrate_single_url(
    fetcher: ScraplingClient,
    provider: str,
    raw_url: str,
    external_id: str = "",
    timeout: float = 3.0,
) -> tuple[str | None, list[str], bool]:
    """Fetch and parse a single vacancy detail page with a tight timeout.

    Returns (description, requirements, permanent_failure).
    """
    url = (raw_url or "").strip()
    if not _is_safe_public_url(url):
        logger.warning("Blocked unsafe hydration URL (%s): %s", provider, url)
        return None, [], True

    fetch_url = url
    if provider.strip().lower() == "workday":
        cxs_url = _workday_cxs_url(url)
        if cxs_url:
            fetch_url = cxs_url

    try:
        res = await fetcher.get(fetch_url, timeout=timeout)
        if res.status_code in _PERMANENT_STATUS_CODES:
            return None, [], True
        if res.status_code >= 400:
            return None, [], False

        desc, reqs = extract_detail_description(
            provider,
            res.text,
            fetch_url,
            external_id=external_id,
        )
        if desc and _plain_length(desc) >= _MIN_DESC_PLAIN_CHARS:
            return desc[:16_000], reqs, False
        return None, [], False
    except BlockedSourceError as exc:
        return None, [], exc.status_code in _PERMANENT_STATUS_CODES
    except Exception as exc:
        logger.warning("Single detail hydrate failed (%s) %s: %s", provider, fetch_url, exc)
        return None, [], False


async def hydrate_batch(
    fetcher: ScraplingClient,
    client: JobHubClient,
    limit: int = 50,
    concurrency: int = 4,
    ids: list[int] | None = None,
    is_busy: Callable[[], bool] | None = None,
) -> tuple[int, int, int]:
    """Fetch detail pages concurrently across domains and report successes or classified failures."""
    candidates = (
        await client.fetch_unhydrated(limit=limit, ids=ids)
        if ids
        else await client.fetch_unhydrated(limit=limit)
    )
    if not candidates:
        return 0, 0, 0

    sem = asyncio.Semaphore(max(1, min(8, concurrency)))

    async def _hydrate_one(
        cand: UnhydratedVacancy,
    ) -> tuple[HydrationUpdate | None, HydrationFailure | None, bool]:
        url = cand.raw_url.strip()
        if not _is_safe_public_url(url):
            logger.warning("Blocked unsafe hydration URL id=%d (%s): %s", cand.id, cand.source_provider, url)
            return None, HydrationFailure(id=cand.id, permanent=True), True

        fetch_url = url
        if cand.source_provider.strip().lower() == "workday":
            cxs_url = _workday_cxs_url(url)
            if cxs_url:
                fetch_url = cxs_url

        async with sem:
            if is_busy is not None:
                for _ in range(15):
                    if not is_busy():
                        break
                    await asyncio.sleep(0.5)
            try:
                res = await fetcher.get(fetch_url)
                if res.status_code in _PERMANENT_STATUS_CODES:
                    return None, HydrationFailure(id=cand.id, permanent=True), True
                if res.status_code >= 400:
                    return None, HydrationFailure(id=cand.id, permanent=False), True

                desc, reqs = extract_detail_description(
                    cand.source_provider,
                    res.text,
                    fetch_url,
                    external_id=cand.external_id,
                )
                if desc and _plain_length(desc) >= _MIN_DESC_PLAIN_CHARS:
                    return HydrationUpdate(id=cand.id, description=desc, requirements=reqs), None, False

                logger.warning(
                    "Empty detail parse for id=%d (%s) url=%s len=%d",
                    cand.id,
                    cand.source_provider,
                    fetch_url,
                    len(res.text or ""),
                )
                # Treat empty HTTP 200 parses as transient so backoff can retry instead of permanently burying jobs.
                return None, HydrationFailure(id=cand.id, permanent=False), False
            except BlockedSourceError as exc:
                # Only explicit 404/410 responses retire a job permanently; 403/429/circuit breaker retry after cooldown.
                permanent = exc.status_code in _PERMANENT_STATUS_CODES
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
    cleaned = _SCRIPT_STYLE_RE.sub(" ", raw or "")
    stripped = _TAG_STRIP_RE.sub(" ", cleaned)
    return len(" ".join(html_lib.unescape(stripped).split()))
