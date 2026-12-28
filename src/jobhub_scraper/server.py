from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from aiohttp import web

from .adapters import (
    DeallsAdapter,
    GlintsAdapter,
    JobStreetAdapter,
    KalibrrAdapter,
    WeWorkRemotelyAdapter,
)
from .client import verify_signature
from .config import ScraperSettings
from .fetchers import ScraplingClient
from .guardrails import DomainGuard
from .hydrator import hydrate_single_url
from .models import NormalizedVacancy, ScrapeTarget

logger = logging.getLogger("jobhub_scraper.server")

_MAX_BODY_BYTES = 16 * 1024
_MAX_CACHE_ENTRIES = 256
_MAX_PENDING_HYDRATE_IDS = 100
_MAX_DESCRIPTION_CHARS = 8_000
_TARGETS_DEBOUNCE_SECONDS = 3.0
_MAX_CONCURRENT_HYDRATES = 3
_GLOBAL_REMOTE_LOCATIONS = frozenset({
    "remote",
    "worldwide",
    "global",
    "anywhere",
    "remote / worldwide",
    "remote / flexible",
    "remote (global)",
})
_NON_CITY_LOCATIONS = frozenset({"", "indonesia", "id", "all"}) | _GLOBAL_REMOTE_LOCATIONS
_CITY_ALIASES = {
    "jogja": "yogyakarta",
    "jogjakarta": "yogyakarta",
    "sby": "surabaya",
    "bdg": "bandung",
    "jkt": "jakarta",
    "tangsel": "tangerang selatan",
    "south tangerang": "tangerang selatan",
    "jaksel": "jakarta selatan",
    "south jakarta": "jakarta selatan",
    "jakpus": "jakarta pusat",
    "central jakarta": "jakarta pusat",
    "jakbar": "jakarta barat",
    "west jakarta": "jakarta barat",
    "jaktim": "jakarta timur",
    "east jakarta": "jakarta timur",
    "jakut": "jakarta utara",
    "north jakarta": "jakarta utara",
    "surakarta": "solo",
}
_CITY_VARIANTS = {
    "jakarta selatan": ("jakarta selatan", "south jakarta"),
    "jakarta pusat": ("jakarta pusat", "central jakarta"),
    "jakarta barat": ("jakarta barat", "west jakarta"),
    "jakarta timur": ("jakarta timur", "east jakarta"),
    "jakarta utara": ("jakarta utara", "north jakarta"),
    "tangerang selatan": ("tangerang selatan", "south tangerang"),
    "solo": ("solo", "surakarta"),
    "yogyakarta": ("yogyakarta", "jogja"),
}


def is_global_remote_target(target: ScrapeTarget) -> bool:
    if target.country_code is not None:
        return False
    wp = (target.workplace_type or "").strip().lower()
    loc = (target.location or "").strip().lower()
    if wp in ("on-site", "onsite", "hybrid"):
        return False
    return loc in _GLOBAL_REMOTE_LOCATIONS or (wp == "remote" and loc in _NON_CITY_LOCATIONS)


def _normalize_city_token(location: str) -> str:
    raw = (location or "").strip().lower()
    if raw in _NON_CITY_LOCATIONS:
        return ""
    city = raw.split(",", 1)[0].strip()
    for prefix in ("kota ", "kab. ", "kabupaten "):
        if city.startswith(prefix):
            city = city[len(prefix) :].strip()
    if city in _NON_CITY_LOCATIONS:
        return ""
    return _CITY_ALIASES.get(city, city)


def _city_match_variants(city_token: str) -> tuple[str, ...]:
    if not city_token:
        return ()
    return _CITY_VARIANTS.get(city_token, (city_token,))


class ScoutBusyError(RuntimeError):
    """Raised immediately when live scout concurrency is saturated."""


@dataclass(slots=True)
class ScoutResult:
    status: str  # "ok" | "partial_timeout" | "empty"
    vacancies: list[NormalizedVacancy]
    adapters_ok: int
    adapters_failed: int
    adapters_timed_out: int


def build_live_adapters(fetcher: ScraplingClient) -> list[Any]:
    """Return fast single-page search adapters for synchronous live scouting."""
    return [
        KalibrrAdapter(fetcher),
        DeallsAdapter(fetcher),
        GlintsAdapter(fetcher),
        JobStreetAdapter(fetcher),
        WeWorkRemotelyAdapter(fetcher),
    ]


class LiveScoutCoordinator:
    """Coordinates bounded, singleflight live scouting, on-demand hydration, and daemon wake signals."""

    def __init__(
        self,
        settings: ScraperSettings,
        guard: DomainGuard,
        live_fetcher: ScraplingClient | None = None,
        adapters: list[Any] | None = None,
    ) -> None:
        self.settings = settings
        self.live_fetcher = live_fetcher or ScraplingClient(
            guard=guard,
            timeout=settings.live_request_timeout_seconds,
            adaptive_storage_path=None,
        )
        self._adapters = adapters if adapters is not None else build_live_adapters(self.live_fetcher)
        self._cache: OrderedDict[str, tuple[float, ScoutResult]] = OrderedDict()
        self._in_flight: dict[str, asyncio.Task[ScoutResult]] = {}
        self._in_flight_hydrates: dict[str, asyncio.Task[tuple[str | None, list[str], bool]]] = {}
        self._active_hydrates: int = 0
        self.active_scouts: int = 0
        self.wake_event = asyncio.Event()
        self._pending_hydrate_ids: list[int] = []
        self._pending_hydrate_set: set[int] = set()
        self._targets_wake_at: float | None = None

    def is_busy(self) -> bool:
        return self.active_scouts > 0

    def enqueue_wake(self, reason: str, vacancy_ids: list[int] | None = None) -> None:
        normalized = (reason or "targets").strip().lower()
        if normalized == "hydrate" and vacancy_ids:
            for raw_id in vacancy_ids:
                try:
                    vid = int(raw_id)
                except (TypeError, ValueError):
                    continue
                if vid > 0 and vid not in self._pending_hydrate_set:
                    if len(self._pending_hydrate_ids) >= _MAX_PENDING_HYDRATE_IDS:
                        break
                    self._pending_hydrate_ids.append(vid)
                    self._pending_hydrate_set.add(vid)
            self.wake_event.set()
            return

        if self._targets_wake_at is None:
            self._targets_wake_at = time.monotonic() + _TARGETS_DEBOUNCE_SECONDS
        self.wake_event.set()

    def pop_pending_hydrate_ids(self) -> list[int]:
        if not self._pending_hydrate_ids:
            return []
        ids = list(self._pending_hydrate_ids)
        self._pending_hydrate_ids.clear()
        self._pending_hydrate_set.clear()
        return ids

    def has_pending_hydrate(self) -> bool:
        return bool(self._pending_hydrate_ids)

    def targets_wake_due_in(self, now: float | None = None) -> float | None:
        if self._targets_wake_at is None:
            return None
        ref = time.monotonic() if now is None else now
        return max(0.0, self._targets_wake_at - ref)

    def consume_targets_wake(self) -> None:
        self._targets_wake_at = None

    async def close(self) -> None:
        tasks: list[asyncio.Task[Any]] = [
            *self._in_flight.values(),
            *self._in_flight_hydrates.values(),
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.live_fetcher.aclose()

    def _cache_key(self, target: ScrapeTarget) -> str:
        query = " ".join(target.query.lower().split())
        loc = " ".join(target.location.lower().split())
        cc = (target.country_code or "").upper().strip()
        wp = (target.workplace_type or "").lower().strip()
        return f"{query}|{loc}|{cc}|{wp}"

    def _get_cached(self, key: str) -> ScoutResult | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        expires_at, result = entry
        if time.monotonic() >= expires_at:
            self._cache.pop(key, None)
            return None
        self._cache.move_to_end(key)
        return result

    def _set_cached(self, key: str, result: ScoutResult) -> None:
        if result.status == "partial_timeout" and not result.vacancies:
            return
        if result.adapters_ok == 0 and not result.vacancies:
            return
        ttl = max(30, int(self.settings.live_cache_ttl_seconds))
        self._cache[key] = (time.monotonic() + ttl, result)
        self._cache.move_to_end(key)
        while len(self._cache) > _MAX_CACHE_ENTRIES:
            self._cache.popitem(last=False)

    @staticmethod
    def _consume_task_exception(task: asyncio.Task[Any]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning("Detached live task failed: %s", exc)

    async def scout(
        self,
        *,
        query: str,
        location: str = "",
        country_code: str | None = None,
        workplace_type: str | None = None,
        category: str | None = None,
        limit: int = 30,
    ) -> ScoutResult:
        safe_limit = max(1, min(50, int(limit or 30)))
        clean_cc = (
            country_code.strip().upper()
            if isinstance(country_code, str) and country_code.strip()
            else None
        )
        clean_wp = (
            workplace_type.strip()
            if isinstance(workplace_type, str) and workplace_type.strip()
            else None
        )
        clean_cat = (
            category.strip()
            if isinstance(category, str) and category.strip()
            else None
        )
        target = ScrapeTarget(
            id=0,
            query=query.strip(),
            location=location.strip(),
            country_code=clean_cc,
            workplace_type=clean_wp,
            category=clean_cat,
        )
        key = self._cache_key(target)

        # 1. Cache lookup before concurrency gate so cached hits never return 503.
        cached = self._get_cached(key)
        if cached is not None:
            return ScoutResult(
                status=cached.status,
                vacancies=cached.vacancies[:safe_limit],
                adapters_ok=cached.adapters_ok,
                adapters_failed=cached.adapters_failed,
                adapters_timed_out=cached.adapters_timed_out,
            )

        # 2. Singleflight lookup before concurrency gate; shield so one caller disconnect won't cancel siblings.
        existing = self._in_flight.get(key)
        if existing is not None:
            shared = await asyncio.shield(existing)
            return ScoutResult(
                status=shared.status,
                vacancies=shared.vacancies[:safe_limit],
                adapters_ok=shared.adapters_ok,
                adapters_failed=shared.adapters_failed,
                adapters_timed_out=shared.adapters_timed_out,
            )

        # 3. Fail-fast saturation check + synchronous increment BEFORE scheduling task to avoid race.
        max_conc = max(1, int(self.settings.live_max_concurrent))
        if self.active_scouts >= max_conc:
            raise ScoutBusyError("Live scout capacity reached")

        self.active_scouts += 1
        task = asyncio.create_task(self._execute_scout(target, safe_limit, key))
        task.add_done_callback(self._consume_task_exception)
        self._in_flight[key] = task
        try:
            res = await asyncio.shield(task)
            return ScoutResult(
                status=res.status,
                vacancies=res.vacancies[:safe_limit],
                adapters_ok=res.adapters_ok,
                adapters_failed=res.adapters_failed,
                adapters_timed_out=res.adapters_timed_out,
            )
        finally:
            if task.done() and self._in_flight.get(key) is task:
                self._in_flight.pop(key, None)

    def _select_live_adapters(self, target: ScrapeTarget) -> list[Any]:
        is_global_remote = is_global_remote_target(target)
        selected: list[Any] = []
        for adapter in self._adapters:
            if not adapter.supports(target):
                continue
            # Keep Global Remote scouts focused on remote-capable adapters rather than ID on-site portals.
            if is_global_remote and getattr(adapter, "name", "") in (
                "kalibrr",
                "dealls",
                "glints",
                "jobstreet",
            ):
                continue
            selected.append(adapter)
        return selected

    async def _execute_scout(
        self, target: ScrapeTarget, safe_limit: int, cache_key: str
    ) -> ScoutResult:
        try:
            supported = self._select_live_adapters(target)
            if not supported:
                return ScoutResult(
                    status="empty",
                    vacancies=[],
                    adapters_ok=0,
                    adapters_failed=0,
                    adapters_timed_out=0,
                )

            req_timeout = max(1.0, float(self.settings.live_request_timeout_seconds))
            deadline = max(1.5, float(self.settings.live_timeout_seconds))
            task_to_name: dict[asyncio.Task[Any], str] = {}
            for adapter in supported:
                t = asyncio.create_task(
                    adapter.fetch(target, live=True, request_timeout=req_timeout)
                )
                task_to_name[t] = str(getattr(adapter, "name", "adapter"))

            done, pending = await asyncio.wait(list(task_to_name.keys()), timeout=deadline)
            for p_task in pending:
                p_task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

            ok_count = 0
            fail_count = 0
            timeout_count = len(pending)
            buckets: list[tuple[str, list[NormalizedVacancy]]] = []

            for d_task in done:
                exc = d_task.exception()
                if exc is not None:
                    fail_count += 1
                    logger.warning("Live scout adapter error for %r: %s", target.query, exc)
                    continue
                ok_count += 1
                items = list(d_task.result() or [])
                if items:
                    buckets.append((task_to_name.get(d_task, ""), items))

            # Prioritize matching workplace_type and city variants inside each adapter bucket before round-robin slicing.
            desired_wp = (target.workplace_type or "").strip().lower()
            city_variants = _city_match_variants(_normalize_city_token(target.location))
            if desired_wp or city_variants:
                prioritized_buckets: list[tuple[str, list[NormalizedVacancy]]] = []
                for name, items in buckets:
                    def _priority_key(it: NormalizedVacancy) -> tuple[int, int]:
                        wp_rank = 0
                        if desired_wp:
                            wp_rank = 0 if (it.workplace_type or "").strip().lower() == desired_wp else 1
                        city_rank = 0
                        if city_variants:
                            loc_lower = (it.location or "").lower()
                            city_rank = 0 if any(v in loc_lower for v in city_variants) else 1
                        return (wp_rank, city_rank)

                    ordered = sorted(items, key=_priority_key)
                    prioritized_buckets.append((name, ordered))
                buckets = prioritized_buckets

            # Round-robin interleave across adapters so one fast portal never crowds out all others.
            buckets.sort(key=lambda pair: pair[0])
            collected: list[NormalizedVacancy] = []
            seen: set[tuple[str, str]] = set()
            idx = 0
            while len(collected) < 50:
                progressed = False
                for _, items in buckets:
                    if idx >= len(items):
                        continue
                    progressed = True
                    item = items[idx]
                    dedupe_key = (item.source_provider.lower().strip(), item.external_id.strip())
                    if dedupe_key in seen:
                        continue
                    seen.add(dedupe_key)
                    if item.description and len(item.description) > _MAX_DESCRIPTION_CHARS:
                        item = item.model_copy(
                            update={"description": item.description[:_MAX_DESCRIPTION_CHARS]}
                        )
                    collected.append(item)
                    if len(collected) >= 50:
                        break
                if not progressed:
                    break
                idx += 1

            if timeout_count > 0:
                status = "partial_timeout"
            elif collected:
                status = "ok"
            else:
                status = "empty"

            result = ScoutResult(
                status=status,
                vacancies=collected[:50],
                adapters_ok=ok_count,
                adapters_failed=fail_count,
                adapters_timed_out=timeout_count,
            )
            self._set_cached(cache_key, result)
            return result
        finally:
            self.active_scouts = max(0, self.active_scouts - 1)
            self._in_flight.pop(cache_key, None)

    async def hydrate_one(
        self,
        provider: str,
        raw_url: str,
        external_id: str = "",
        timeout: float = 3.0,
    ) -> tuple[str | None, list[str], bool]:
        key = f"{provider.strip().lower()}|{raw_url.strip()}"
        existing = self._in_flight_hydrates.get(key)
        if existing is not None:
            return await asyncio.shield(existing)

        if self._active_hydrates >= _MAX_CONCURRENT_HYDRATES:
            raise ScoutBusyError("Hydrate capacity reached")

        self._active_hydrates += 1

        async def _run() -> tuple[str | None, list[str], bool]:
            try:
                return await asyncio.wait_for(
                    hydrate_single_url(
                        self.live_fetcher,
                        provider=provider,
                        raw_url=raw_url,
                        external_id=external_id,
                        timeout=timeout,
                    ),
                    timeout=timeout + 0.5,
                )
            except asyncio.TimeoutError:
                return None, [], False
            finally:
                self._active_hydrates = max(0, self._active_hydrates - 1)
                self._in_flight_hydrates.pop(key, None)

        task = asyncio.create_task(_run())
        task.add_done_callback(self._consume_task_exception)
        self._in_flight_hydrates[key] = task
        return await asyncio.shield(task)


def _read_and_verify_json(
    webhook_secret: str, request: web.Request, raw_body: bytes
) -> tuple[dict[str, Any] | None, web.Response | None]:
    if len(raw_body) > _MAX_BODY_BYTES:
        return None, web.json_response({"message": "Payload too large."}, status=413)
    ts = request.headers.get("X-JobHub-Timestamp", "")
    sig = request.headers.get("X-JobHub-Signature", "")
    if not verify_signature(webhook_secret, ts, sig, raw_body):
        return None, web.json_response({"message": "Invalid or expired signature."}, status=401)
    if not raw_body:
        return {}, None
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, web.json_response({"message": "Malformed JSON body."}, status=400)
    if not isinstance(parsed, dict):
        return None, web.json_response({"message": "JSON object expected."}, status=400)
    return parsed, None


def create_internal_app(
    coordinator: LiveScoutCoordinator, webhook_secret: str
) -> web.Application:
    app = web.Application(client_max_size=_MAX_BODY_BYTES + 1024)

    async def healthz(_: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "active_scouts": coordinator.active_scouts})

    async def handle_scout(request: web.Request) -> web.Response:
        raw_body = await request.read()
        payload, err_resp = _read_and_verify_json(webhook_secret, request, raw_body)
        if err_resp is not None or payload is None:
            return err_resp or web.json_response({"message": "Unauthorized."}, status=401)

        query = str(payload.get("query") or "").strip()
        if not query:
            return web.json_response({"message": "query is required."}, status=422)

        try:
            result = await coordinator.scout(
                query=query,
                location=str(payload.get("location") or ""),
                country_code=payload.get("country_code"),
                workplace_type=payload.get("workplace_type"),
                category=payload.get("category"),
                limit=int(payload.get("limit") or 30),
            )
        except ScoutBusyError:
            return web.json_response({"message": "Live scout busy."}, status=503)

        return web.json_response(
            {
                "data": {
                    "status": result.status,
                    "adapters_ok": result.adapters_ok,
                    "adapters_failed": result.adapters_failed,
                    "adapters_timed_out": result.adapters_timed_out,
                    "vacancies": [
                        v.model_dump(exclude_none=True) for v in result.vacancies
                    ],
                }
            }
        )

    async def handle_hydrate_one(request: web.Request) -> web.Response:
        raw_body = await request.read()
        payload, err_resp = _read_and_verify_json(webhook_secret, request, raw_body)
        if err_resp is not None or payload is None:
            return err_resp or web.json_response({"message": "Unauthorized."}, status=401)

        provider = str(payload.get("source_provider") or payload.get("provider") or "").strip()
        raw_url = str(payload.get("raw_url") or "").strip()
        external_id = str(payload.get("external_id") or "").strip()
        if not provider or not raw_url:
            return web.json_response(
                {"message": "source_provider and raw_url are required."}, status=422
            )

        try:
            desc, reqs, permanent = await coordinator.hydrate_one(
                provider=provider,
                raw_url=raw_url,
                external_id=external_id,
                timeout=3.0,
            )
        except ScoutBusyError:
            return web.json_response({"message": "Hydrate capacity reached"}, status=503)
        return web.json_response(
            {
                "data": {
                    "description": desc,
                    "requirements": reqs,
                    "permanent": permanent,
                }
            }
        )

    async def handle_wake(request: web.Request) -> web.Response:
        raw_body = await request.read()
        payload, err_resp = _read_and_verify_json(webhook_secret, request, raw_body)
        if err_resp is not None or payload is None:
            return err_resp or web.json_response({"message": "Unauthorized."}, status=401)

        reason = str(payload.get("reason") or "targets")
        raw_ids = payload.get("vacancy_ids")
        ids = raw_ids if isinstance(raw_ids, list) else None
        coordinator.enqueue_wake(reason=reason, vacancy_ids=ids)
        return web.json_response({"data": {"accepted": True, "reason": reason}}, status=202)

    app.router.add_get("/healthz", healthz)
    app.router.add_post("/internal/scout", handle_scout)
    app.router.add_post("/internal/hydrate-one", handle_hydrate_one)
    app.router.add_post("/internal/wake", handle_wake)
    return app
