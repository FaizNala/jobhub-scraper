from __future__ import annotations

import pytest

from jobhub_scraper.config import ScraperSettings
from jobhub_scraper.guardrails import BlockedSourceError
from jobhub_scraper.models import NormalizedVacancy, ScrapeTarget
from jobhub_scraper.runner import run_once, should_run_feeds


class _FakeClient:
    def __init__(self, targets: list[ScrapeTarget]) -> None:
        self._targets = targets
        self.pushed: list[NormalizedVacancy] = []
        self.acks: list[tuple[int, int, str]] = []

    async def fetch_due_targets(self, limit: int = 20) -> list[ScrapeTarget]:
        return self._targets[:limit]

    async def push_vacancies(self, vacancies, batch_size: int = 50) -> int:
        batch = list(vacancies)
        self.pushed.extend(batch)
        return len(batch)

    async def ack_target(self, target_id: int, upserted: int = 0, error: str = "") -> None:
        self.acks.append((target_id, upserted, error))


class _BlockedAdapter:
    name = "blocked_portal"

    def supports(self, target: ScrapeTarget) -> bool:
        return True

    async def fetch(self, target: ScrapeTarget | None = None) -> list[NormalizedVacancy]:
        raise BlockedSourceError("blocked.example", 403, "cf-turnstile")


class _HealthyAdapter:
    name = "healthy_portal"

    def supports(self, target: ScrapeTarget) -> bool:
        return True

    async def fetch(self, target: ScrapeTarget | None = None) -> list[NormalizedVacancy]:
        return [
            NormalizedVacancy(
                title="Marketing Lead",
                company="Nusantara",
                location="Jakarta",
                source_provider="kalibrr",
                external_id="dup-1",
                country_code="ID",
            ),
            NormalizedVacancy(
                title="Marketing Lead",
                company="Nusantara",
                location="Jakarta",
                source_provider="kalibrr",
                external_id="dup-1",
                country_code="ID",
            ),
        ]


@pytest.mark.asyncio
async def test_runner_isolates_blocked_adapter_dedupes_and_acks() -> None:
    target = ScrapeTarget(
        id=42,
        query="marketing",
        location="Jakarta",
        country_code="ID",
        category="marketing",
    )
    client = _FakeClient([target])
    settings = ScraperSettings()

    report = await run_once(
        settings=settings,
        client=client,  # type: ignore[arg-type]
        adapters=[_BlockedAdapter(), _HealthyAdapter()],
    )

    assert report.targets_processed == 1
    assert report.vacancies_collected == 1
    assert report.vacancies_upserted == 1
    assert len(report.adapter_errors) == 1
    assert len(client.pushed) == 1
    assert client.acks == [(42, 1, "")]


class _CountingFeedAdapter:
    name = "wwr"

    def __init__(self) -> None:
        self.calls = 0

    def supports(self, target: ScrapeTarget) -> bool:
        return True

    async def fetch(self, target: ScrapeTarget | None = None) -> list[NormalizedVacancy]:
        self.calls += 1
        return [
            NormalizedVacancy(
                title="Remote Engineer",
                company="GlobalCo",
                location="Worldwide",
                workplace_type="Remote",
                source_provider="wwr",
                external_id=f"wwr-{self.calls}",
            )
        ]


@pytest.mark.asyncio
async def test_run_once_skips_double_fetch_when_include_feeds_enabled() -> None:
    targets = [
        ScrapeTarget(id=1, query="engineer", location="Worldwide", workplace_type="Remote"),
        ScrapeTarget(id=2, query="backend", location="Worldwide", workplace_type="Remote"),
    ]
    client = _FakeClient(targets)
    counting_wwr = _CountingFeedAdapter()

    report = await run_once(
        settings=ScraperSettings(),
        client=client,  # type: ignore[arg-type]
        adapters=[counting_wwr],  # type: ignore[list-item]
        include_feeds=True,
    )

    assert counting_wwr.calls == 1
    assert report.targets_processed == 2
    assert report.vacancies_upserted == 1


def test_should_run_feeds_respects_feed_interval() -> None:
    assert should_run_feeds(False, 0.0, 1000.0, 14400) is False
    assert should_run_feeds(True, 0.0, 1000.0, 14400) is True
    assert should_run_feeds(True, 1000.0, 2800.0, 14400) is False
    assert should_run_feeds(True, 1000.0, 15400.0, 14400) is True


@pytest.mark.asyncio
async def test_run_once_skips_id_only_adapters_for_global_remote_target() -> None:
    calls: list[str] = []

    class _NamedAdapter:
        def __init__(self, name: str) -> None:
            self.name = name

        def supports(self, target: ScrapeTarget) -> bool:
            return True

        async def fetch(self, target: ScrapeTarget | None = None) -> list[NormalizedVacancy]:
            calls.append(self.name)
            return []

    target = ScrapeTarget(
        id=99,
        query="golang",
        location="Worldwide",
        country_code=None,
        workplace_type="Remote",
    )
    client = _FakeClient([target])
    adapters = [
        _NamedAdapter(n)
        for n in ("kalibrr", "dealls", "glints", "jobstreet", "techinasia", "karirhub", "workday", "wwr")
    ]
    await run_once(settings=ScraperSettings(), client=client, adapters=adapters)  # type: ignore[arg-type]
    assert calls == ["wwr"]
