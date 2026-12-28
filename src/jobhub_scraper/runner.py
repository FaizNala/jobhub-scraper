from __future__ import annotations

import argparse
import asyncio
import logging
import time
from dataclasses import dataclass, field

from collections.abc import Callable

from aiohttp import web

from .adapters import (
    CareerJsonLdAdapter,
    DeallsAdapter,
    GlintsAdapter,
    JobAdapter,
    JobStreetAdapter,
    KalibrrAdapter,
    KarirhubAdapter,
    TechInAsiaAdapter,
    WeWorkRemotelyAdapter,
    WorkdayAdapter,
)
from .client import JobHubClient
from .config import ScraperSettings
from .fetchers import ScraplingClient
from .guardrails import BlockedSourceError, DomainGuard
from .hydrator import hydrate_batch
from .models import NormalizedVacancy
from .server import LiveScoutCoordinator, create_internal_app, is_global_remote_target

logger = logging.getLogger("jobhub_scraper")

_DEFAULT_DOMAIN_RPS_OVERRIDES: dict[str, float] = {"id.jobstreet.com": 0.4}
_BROAD_FEED_ADAPTERS: frozenset[str] = frozenset(
    {
        "kalibrr",
        "dealls",
        "glints",
        "techinasia",
        "jobstreet",
        "karirhub",
        "wwr",
        "career_jsonld",
        "workday",
    }
)


def should_run_feeds(
    include_feeds: bool, last_feed_run: float, now: float, feed_interval: int
) -> bool:
    """Return True when broad feed sweeps are enabled and past their cooldown interval."""
    if not include_feeds:
        return False
    if last_feed_run <= 0.0:
        return True
    return (now - last_feed_run) >= max(60, feed_interval)


@dataclass(slots=True)
class RunReport:
    targets_processed: int = 0
    vacancies_collected: int = 0
    vacancies_upserted: int = 0
    adapter_errors: list[str] = field(default_factory=list)


def build_adapters(
    settings: ScraperSettings,
    fetcher: ScraplingClient,
) -> list[JobAdapter]:
    # Keep Cloudflare-blocked portals (lokerid) inactive by default while preserving adapter module/tests.
    return [
        WorkdayAdapter(fetcher),
        KalibrrAdapter(fetcher),
        DeallsAdapter(fetcher),
        GlintsAdapter(fetcher),
        TechInAsiaAdapter(fetcher),
        JobStreetAdapter(fetcher),
        KarirhubAdapter(fetcher),
        WeWorkRemotelyAdapter(fetcher),
        CareerJsonLdAdapter(
            fetcher,
            career_urls=settings.career_urls,
        ),
    ]


async def run_once(
    settings: ScraperSettings,
    client: JobHubClient,
    adapters: list[JobAdapter],
    include_feeds: bool = False,
    is_busy: Callable[[], bool] | None = None,
) -> RunReport:
    report = RunReport()
    targets = await client.fetch_due_targets(limit=settings.target_limit)
    ran_adapters: set[str] = set()

    async def _yield_if_busy() -> None:
        if is_busy is None:
            return
        for _ in range(15):
            if not is_busy():
                return
            await asyncio.sleep(0.5)

    for target in targets:
        await _yield_if_busy()
        report.targets_processed += 1
        collected: list[NormalizedVacancy] = []
        errors: list[str] = []

        is_global_remote = is_global_remote_target(target)
        for adapter in adapters:
            if not adapter.supports(target):
                continue
            if is_global_remote and adapter.name in (
                "kalibrr",
                "dealls",
                "glints",
                "jobstreet",
                "techinasia",
                "karirhub",
                "workday",
            ):
                continue
            if adapter.name == "wwr":
                # WWR caches its RSS feed in memory and filters per-target, so only skip during broad feed sweeps.
                if include_feeds:
                    continue
            elif adapter.name in ("techinasia", "karirhub", "career_jsonld"):
                # Broad feed sweeps fetch these unfiltered once; outside feed mode only run once per cycle.
                if include_feeds or adapter.name in ran_adapters:
                    continue
            try:
                items = await adapter.fetch(target)
                collected.extend(items)
                ran_adapters.add(adapter.name)
            except BlockedSourceError as exc:
                msg = f"{adapter.name}: {exc}"
                logger.warning(msg)
                errors.append(msg)
            except Exception as exc:
                msg = f"{adapter.name}: {exc}"
                logger.exception("Adapter %s failed for target %s", adapter.name, target.id)
                errors.append(msg)

        deduped = _dedupe_vacancies(collected)
        report.vacancies_collected += len(deduped)

        upserted = 0
        if deduped:
            upserted = await client.push_vacancies(deduped, batch_size=settings.batch_size)
            report.vacancies_upserted += upserted

        err_summary = "; ".join(errors)[:400] if (errors and upserted == 0) else ""
        if errors:
            report.adapter_errors.extend(errors)
        await client.ack_target(target.id, upserted=upserted, error=err_summary)

    if include_feeds:
        feed_adapters = [
            adapter
            for adapter in adapters
            if adapter.name in _BROAD_FEED_ADAPTERS
            and (
                adapter.name in ("kalibrr", "dealls", "glints", "jobstreet", "karirhub", "wwr", "career_jsonld", "techinasia")
                or adapter.name not in ran_adapters
            )
        ]
        feed_sem = asyncio.Semaphore(4)

        async def _fetch_feed(adapter: JobAdapter) -> list[NormalizedVacancy]:
            async with feed_sem:
                await _yield_if_busy()
                try:
                    return await adapter.fetch(None)
                except Exception as exc:
                    msg = f"feed {adapter.name}: {exc}"
                    logger.warning(msg)
                    report.adapter_errors.append(msg)
                    return []

        feed_batches = await asyncio.gather(*(_fetch_feed(adapter) for adapter in feed_adapters))
        feed_items = [item for batch in feed_batches for item in batch]

        deduped_feed = _dedupe_vacancies(feed_items)
        report.vacancies_collected += len(deduped_feed)
        if deduped_feed:
            report.vacancies_upserted += await client.push_vacancies(
                deduped_feed, batch_size=settings.batch_size
            )

    return report


def _dedupe_vacancies(items: list[NormalizedVacancy]) -> list[NormalizedVacancy]:
    seen: set[tuple[str, str]] = set()
    unique: list[NormalizedVacancy] = []
    for item in items:
        key = (item.source_provider.lower().strip(), item.external_id.strip())
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


async def _run_cli_async(args: argparse.Namespace) -> int:
    settings = ScraperSettings()
    guard = DomainGuard(
        rate_limit_rps=settings.rate_limit_rps,
        cooldown_seconds=settings.circuit_cooldown_seconds,
        domain_rps_overrides=_DEFAULT_DOMAIN_RPS_OVERRIDES,
    )
    async with ScraplingClient(
        guard=guard,
        timeout=settings.timeout_seconds,
        adaptive_storage_path=settings.adaptive_storage_path,
    ) as fetcher:
        adapters = build_adapters(settings, fetcher)

        if args.command == "list-adapters":
            for adapter in adapters:
                print(adapter.name)
            return 0

        async with JobHubClient(
            base_url=settings.api_url,
            webhook_secret=settings.webhook_secret,
            timeout=settings.timeout_seconds,
        ) as client:
            if args.command == "run-once":
                report = await run_once(
                    settings, client, adapters, include_feeds=bool(args.include_feeds)
                )
                hydrated = 0
                if args.hydrate_limit > 0:
                    _, hydrated, hydrate_errors = await hydrate_batch(
                        fetcher,
                        client,
                        limit=int(args.hydrate_limit),
                        concurrency=int(args.concurrency),
                    )
                    if hydrate_errors:
                        logger.info("Hydration finished with %d skipped detail error(s)", hydrate_errors)
                print(
                    f"Processed {report.targets_processed} target(s), "
                    f"collected {report.vacancies_collected}, "
                    f"upserted {report.vacancies_upserted}, "
                    f"hydrated {hydrated}, "
                    f"errors {len(report.adapter_errors)}"
                )
                return 0

            if args.command == "hydrate":
                checked, hydrated, hydrate_errors = await hydrate_batch(
                    fetcher,
                    client,
                    limit=int(args.limit),
                    concurrency=int(args.concurrency),
                )
                print(
                    f"Checked {checked} candidate(s), "
                    f"hydrated {hydrated}, "
                    f"errors {hydrate_errors}"
                )
                return 0

            if args.command == "daemon":
                interval = max(60, int(args.interval))
                feed_interval = max(60, int(args.feed_interval))
                hydrate_limit = int(args.hydrate_limit)
                concurrency = int(args.concurrency)
                last_feed_run = 0.0
                next_cycle_at = time.monotonic()
                consecutive_failures = 0

                coordinator = LiveScoutCoordinator(settings=settings, guard=guard)
                runner: web.AppRunner | None = None
                if not getattr(args, "no_server", False):
                    is_prod = settings.scraper_env.strip().lower() == "production"
                    weak_secret = settings.webhook_secret.strip() in ("", "dev-webhook-secret")
                    if is_prod and weak_secret:
                        logger.error(
                            "Refusing to start internal live scout server in production with empty or default SCRAPER_WEBHOOK_SECRET"
                        )
                    else:
                        app = create_internal_app(coordinator, settings.webhook_secret)
                        runner = web.AppRunner(app)
                        await runner.setup()
                        site = web.TCPSite(runner, settings.server_host, settings.server_port)
                        await site.start()
                        logger.info(
                            "Live scout internal server listening on http://%s:%d",
                            settings.server_host,
                            settings.server_port,
                        )

                try:
                    while True:
                        # 1. Prioritize targeted hydration wakes ahead of broad cycles.
                        hydrate_ids = coordinator.pop_pending_hydrate_ids()
                        if hydrate_ids:
                            try:
                                checked, batch_hydrated, batch_errors = await hydrate_batch(
                                    fetcher,
                                    client,
                                    limit=len(hydrate_ids),
                                    concurrency=min(4, concurrency),
                                    ids=hydrate_ids,
                                    is_busy=coordinator.is_busy,
                                )
                                logger.info(
                                    "Targeted hydrate done: requested=%d checked=%d hydrated=%d errors=%d",
                                    len(hydrate_ids),
                                    checked,
                                    batch_hydrated,
                                    batch_errors,
                                )
                            except Exception:
                                logger.exception("Targeted hydration cycle failed")
                            continue

                        now_mono = time.monotonic()
                        targets_due_in = coordinator.targets_wake_due_in(now_mono)
                        due_regular = now_mono >= next_cycle_at
                        due_targets = targets_due_in is not None and targets_due_in <= 0.0

                        if due_regular or due_targets:
                            coordinator.consume_targets_wake()
                            run_feeds = due_regular and should_run_feeds(
                                bool(args.include_feeds),
                                last_feed_run,
                                now_mono,
                                feed_interval,
                            )
                            hydrate_rounds = 5 if due_regular else 1
                            try:
                                report = await run_once(
                                    settings,
                                    client,
                                    adapters,
                                    include_feeds=run_feeds,
                                    is_busy=coordinator.is_busy,
                                )
                                if run_feeds:
                                    last_feed_run = time.monotonic()
                                hydrated = 0
                                checked_total = 0
                                hydrate_errors_total = 0
                                if hydrate_limit > 0:
                                    for _ in range(hydrate_rounds):
                                        checked, batch_hydrated, batch_errors = await hydrate_batch(
                                            fetcher,
                                            client,
                                            limit=hydrate_limit,
                                            concurrency=concurrency,
                                            is_busy=coordinator.is_busy,
                                        )
                                        checked_total += checked
                                        hydrated += batch_hydrated
                                        hydrate_errors_total += batch_errors
                                        if checked < hydrate_limit or coordinator.has_pending_hydrate():
                                            break
                                consecutive_failures = 0
                                # Advance regular cycle timer only on regular runs so target wakes never starve broad feeds.
                                if due_regular:
                                    next_cycle_at = time.monotonic() + interval
                                logger.info(
                                    "Cycle done: targets=%d feeds=%s upserted=%d hydrate_checked=%d hydrated=%d hydrate_errors=%d errors=%d",
                                    report.targets_processed,
                                    run_feeds,
                                    report.vacancies_upserted,
                                    checked_total,
                                    hydrated,
                                    hydrate_errors_total,
                                    len(report.adapter_errors),
                                )
                            except Exception:
                                consecutive_failures += 1
                                # Short retry backoff avoids sleeping 30m after a cold-start boot race with jobhub-api.
                                backoff = (10, 30, 60)[min(consecutive_failures - 1, 2)]
                                next_cycle_at = time.monotonic() + backoff
                                logger.exception(
                                    "Scraper daemon cycle failed (attempt=%d); retrying in %ds",
                                    consecutive_failures,
                                    backoff,
                                )
                            continue

                        wait_timeout = max(0.5, next_cycle_at - now_mono)
                        if targets_due_in is not None:
                            wait_timeout = min(wait_timeout, max(0.1, targets_due_in))

                        coordinator.wake_event.clear()
                        if coordinator.has_pending_hydrate():
                            continue
                        try:
                            await asyncio.wait_for(
                                coordinator.wake_event.wait(), timeout=wait_timeout
                            )
                        except asyncio.TimeoutError:
                            pass
                finally:
                    if runner is not None:
                        await runner.cleanup()
                    await coordinator.close()

    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    parser = argparse.ArgumentParser(prog="jobhub-scraper")
    sub = parser.add_subparsers(dest="command", required=True)

    once_p = sub.add_parser("run-once", help="Process due targets once and exit")
    once_p.add_argument("--include-feeds", action="store_true")
    once_p.add_argument("--hydrate-limit", type=int, default=40)
    once_p.add_argument("--concurrency", type=int, default=4)

    hydrate_p = sub.add_parser("hydrate", help="Fetch missing detail descriptions for active vacancies")
    hydrate_p.add_argument("--limit", type=int, default=60)
    hydrate_p.add_argument("--concurrency", type=int, default=4)

    daemon_p = sub.add_parser("daemon", help="Continuously poll due targets on an interval")
    daemon_p.add_argument("--interval", type=int, default=1800)
    daemon_p.add_argument("--feed-interval", type=int, default=14400)
    daemon_p.add_argument("--include-feeds", action="store_true")
    daemon_p.add_argument("--hydrate-limit", type=int, default=40)
    daemon_p.add_argument("--concurrency", type=int, default=4)
    daemon_p.add_argument("--no-server", action="store_true")

    sub.add_parser("list-adapters", help="Print configured scraper adapters")

    parsed = parser.parse_args(argv)
    return asyncio.run(_run_cli_async(parsed))
