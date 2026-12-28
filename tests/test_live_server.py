from __future__ import annotations

import asyncio
import json
import time

from aiohttp.test_utils import TestClient, TestServer

from jobhub_scraper.adapters.jobstreet import _build_search_url as jobstreet_search_url
from jobhub_scraper.adapters.wwr import WeWorkRemotelyAdapter
from jobhub_scraper.client import sign_payload, verify_signature
from jobhub_scraper.config import ScraperSettings
from jobhub_scraper.guardrails import DomainGuard
from jobhub_scraper.hydrator import _is_safe_public_url
from jobhub_scraper.models import NormalizedVacancy, ScrapeTarget
from jobhub_scraper.server import LiveScoutCoordinator, ScoutBusyError, create_internal_app


def _make_vacancy(provider: str, ext_id: str, title: str = "Backend Engineer") -> NormalizedVacancy:
    return NormalizedVacancy(
        title=title,
        company="Test Corp",
        location="Jakarta, Indonesia",
        workplace_type="Hybrid",
        employment_type="Full-time",
        source_provider=provider,
        external_id=ext_id,
        raw_url=f"https://example.com/jobs/{ext_id}",
        country_code="ID",
    )


class _FastAdapter:
    name = "fast"

    def __init__(self, items: list[NormalizedVacancy], delay: float = 0.0) -> None:
        self.items = items
        self.delay = delay
        self.calls = 0

    def supports(self, target: ScrapeTarget) -> bool:
        return True

    async def fetch(self, target: ScrapeTarget | None = None, *, live: bool = False, request_timeout: float | None = None) -> list[NormalizedVacancy]:
        self.calls += 1
        if self.delay > 0:
            await asyncio.sleep(self.delay)
        return list(self.items)


class _DummyFetcher:
    async def aclose(self) -> None:
        return None


def test_verify_signature_checks_secret_skew_and_digest() -> None:
    now = 1_700_000_000
    body = b'{"query":"golang"}'
    ts = str(now)
    sig = sign_payload("top-secret", ts, body)

    assert verify_signature("top-secret", ts, sig, body, now=now)
    assert not verify_signature("", ts, sig, body, now=now)
    assert not verify_signature("wrong", ts, sig, body, now=now)
    assert not verify_signature("top-secret", str(now - 301), sig, body, now=now)
    assert not verify_signature("top-secret", "bad-ts", sig, body, now=now)


async def test_live_scout_salvages_partial_results_and_caches() -> None:
    settings = ScraperSettings(
        SCRAPER_LIVE_TIMEOUT_SECONDS=0.25,
        SCRAPER_LIVE_REQUEST_TIMEOUT_SECONDS=1.0,
        SCRAPER_LIVE_CACHE_TTL_SECONDS=60,
    )
    fast = _FastAdapter([_make_vacancy("kalibrr", "1", "Go Engineer")], delay=0.01)
    slow = _FastAdapter([_make_vacancy("glints", "2", "Slow Role")], delay=2.0)

    coord = LiveScoutCoordinator(
        settings=settings,
        guard=DomainGuard(),
        live_fetcher=_DummyFetcher(),  # type: ignore[arg-type]
        adapters=[fast, slow],
    )
    try:
        res1 = await coord.scout(query="go engineer", country_code="ID", limit=10)
        assert res1.status == "partial_timeout"
        assert res1.adapters_ok == 1
        assert res1.adapters_timed_out == 1
        assert [v.external_id for v in res1.vacancies] == ["1"]

        # Cached hit should avoid calling adapters again.
        res2 = await coord.scout(query="go engineer", country_code="ID", limit=10)
        assert len(res2.vacancies) == 1
        assert fast.calls == 1
    finally:
        await coord.close()


async def test_live_scout_singleflight_and_busy_limit() -> None:
    settings = ScraperSettings(
        SCRAPER_LIVE_TIMEOUT_SECONDS=1.0,
        SCRAPER_LIVE_MAX_CONCURRENT=1,
    )
    adapter = _FastAdapter([_make_vacancy("dealls", "10", "Product Manager")], delay=0.08)
    coord = LiveScoutCoordinator(
        settings=settings,
        guard=DomainGuard(),
        live_fetcher=_DummyFetcher(),  # type: ignore[arg-type]
        adapters=[adapter],
    )
    try:
        task_a = asyncio.create_task(coord.scout(query="product manager", country_code="ID"))
        await asyncio.sleep(0.01)
        # Same query joins singleflight despite max_concurrent=1.
        task_b = asyncio.create_task(coord.scout(query="product manager", country_code="ID"))
        # Different query fails fast with ScoutBusyError.
        try:
            await coord.scout(query="data scientist", country_code="ID")
            assert False, "expected ScoutBusyError"
        except ScoutBusyError:
            pass

        # Cancelling caller A must not abort caller B.
        task_a.cancel()
        try:
            await task_a
        except asyncio.CancelledError:
            pass

        res_b = await task_b
        assert res_b.status == "ok"
        assert [v.external_id for v in res_b.vacancies] == ["10"]
        assert adapter.calls == 1
    finally:
        await coord.close()


async def test_internal_http_endpoints_auth_and_wake() -> None:
    secret = "test-secret"
    settings = ScraperSettings(SCRAPER_WEBHOOK_SECRET=secret)
    adapter = _FastAdapter([_make_vacancy("kalibrr", "77", "QA Engineer")])
    coord = LiveScoutCoordinator(
        settings=settings,
        guard=DomainGuard(),
        live_fetcher=_DummyFetcher(),  # type: ignore[arg-type]
        adapters=[adapter],
    )
    app = create_internal_app(coord, secret)

    async with TestClient(TestServer(app)) as client:
        h = await client.get("/healthz")
        assert h.status == 200

        # Unsigned request rejected.
        unauth = await client.post("/internal/scout", data=b'{"query":"qa"}')
        assert unauth.status == 401

        # Signed scout request succeeds.
        body = json.dumps({"query": "qa", "country_code": "ID", "limit": 5}).encode("utf-8")
        ts = str(int(time.time()))
        headers = {
            "X-JobHub-Timestamp": ts,
            "X-JobHub-Signature": sign_payload(secret, ts, body),
            "Content-Type": "application/json",
        }
        resp = await client.post("/internal/scout", data=body, headers=headers)
        assert resp.status == 200
        payload = await resp.json()
        assert payload["data"]["status"] == "ok"
        assert len(payload["data"]["vacancies"]) == 1

        # Signed wake queues hydrate IDs.
        wake_body = json.dumps({"reason": "hydrate", "vacancy_ids": [12, 34]}).encode("utf-8")
        wake_ts = str(int(time.time()))
        wake_headers = {
            "X-JobHub-Timestamp": wake_ts,
            "X-JobHub-Signature": sign_payload(secret, wake_ts, wake_body),
            "Content-Type": "application/json",
        }
        w_resp = await client.post("/internal/wake", data=wake_body, headers=wake_headers)
        assert w_resp.status == 202
        assert coord.wake_event.is_set()
        assert coord.pop_pending_hydrate_ids() == [12, 34]

    await coord.close()


async def test_live_scout_interleaves_adapters_and_keys_cache_by_location() -> None:
    settings = ScraperSettings(SCRAPER_LIVE_CACHE_TTL_SECONDS=60)
    a = _FastAdapter([_make_vacancy("kalibrr", f"k{i}") for i in range(4)])
    a.name = "kalibrr"
    b = _FastAdapter([_make_vacancy("dealls", f"d{i}") for i in range(4)])
    b.name = "dealls"

    coord = LiveScoutCoordinator(
        settings=settings,
        guard=DomainGuard(),
        live_fetcher=_DummyFetcher(),  # type: ignore[arg-type]
        adapters=[a, b],
    )
    try:
        res_jkt = await coord.scout(query="backend", location="Jakarta", country_code="ID", limit=4)
        assert [v.source_provider for v in res_jkt.vacancies] == [
            "dealls",
            "kalibrr",
            "dealls",
            "kalibrr",
        ]
        # Different city must not hit Jakarta cache.
        await coord.scout(query="backend", location="Surabaya", country_code="ID", limit=4)
        assert a.calls == 2
        assert b.calls == 2
    finally:
        await coord.close()


async def test_live_scout_global_remote_skips_id_only_adapters() -> None:
    settings = ScraperSettings(SCRAPER_LIVE_CACHE_TTL_SECONDS=60)
    id_adapter = _FastAdapter([_make_vacancy("kalibrr", "k1")])
    id_adapter.name = "kalibrr"
    wwr_adapter = _FastAdapter([_make_vacancy("wwr", "w1", "Remote Go Engineer")])
    wwr_adapter.name = "wwr"

    coord = LiveScoutCoordinator(
        settings=settings,
        guard=DomainGuard(),
        live_fetcher=_DummyFetcher(),  # type: ignore[arg-type]
        adapters=[id_adapter, wwr_adapter],
    )
    try:
        res = await coord.scout(query="golang", workplace_type="Remote", country_code=None, limit=10)
        assert [v.source_provider for v in res.vacancies] == ["wwr"]
        assert id_adapter.calls == 0
        assert wwr_adapter.calls == 1
    finally:
        await coord.close()


async def test_ssrf_guard_and_jobstreet_city_slug_and_wwr_word_boundary() -> None:
    assert not _is_safe_public_url("http://127.0.0.1:8000/internal")
    assert not _is_safe_public_url("http://169.254.169.254/latest/meta-data")
    assert not _is_safe_public_url("http://jobhub-api:8000/up")
    assert not _is_safe_public_url("http://service.internal/x")
    assert _is_safe_public_url("https://www.kalibrr.com/jobs/123")

    assert jobstreet_search_url("backend engineer", "Surabaya, Indonesia") == (
        "https://id.jobstreet.com/id/backend-engineer-jobs/in-surabaya"
    )
    assert jobstreet_search_url("backend engineer", "Indonesia") == (
        "https://id.jobstreet.com/id/backend-engineer-jobs"
    )

    rss_xml = """<rss><channel>
    <item><title>Good Vibes Manager</title><link>https://weworkremotely.com/1</link><description>Great team</description></item>
    <item><title>Senior Go Engineer</title><link>https://weworkremotely.com/2</link><description>Distributed systems</description></item>
    </channel></rss>"""

    class _StubRSSFetcher:
        async def get(self, url: str, timeout=None):
            from jobhub_scraper.fetchers.scrapling_fetcher import FetchResult
            return FetchResult(url=url, status_code=200, text=rss_xml)

    wwr = WeWorkRemotelyAdapter(_StubRSSFetcher())  # type: ignore[arg-type]
    assert not wwr.supports(ScrapeTarget(id=1, query="barista", location="Bandung"))
    assert wwr.supports(ScrapeTarget(id=2, query="golang", workplace_type="Remote"))
    hits = await wwr.fetch(ScrapeTarget(id=3, query="go", workplace_type="Remote"))
    assert [h.title for h in hits] == ["Senior Go Engineer"]


async def test_worldwide_location_skips_id_adapters_and_city_prioritization() -> None:
    settings = ScraperSettings(SCRAPER_LIVE_CACHE_TTL_SECONDS=60)
    id_adapter = _FastAdapter([_make_vacancy("kalibrr", "k1")])
    id_adapter.name = "kalibrr"
    wwr_adapter = _FastAdapter([_make_vacancy("wwr", "w1", "Remote Go Engineer")])
    wwr_adapter.name = "wwr"

    coord = LiveScoutCoordinator(
        settings=settings,
        guard=DomainGuard(),
        live_fetcher=_DummyFetcher(),  # type: ignore[arg-type]
        adapters=[id_adapter, wwr_adapter],
    )
    try:
        res = await coord.scout(query="golang", location="Worldwide", workplace_type=None, country_code=None)
        assert [v.source_provider for v in res.vacancies] == ["wwr"]
        assert id_adapter.calls == 0
    finally:
        await coord.close()

    # City prioritization must lift matching city rows above Jakarta rows before round-robin slicing.
    jkt_item = _make_vacancy("kalibrr", "jkt-1", "Backend JKT").model_copy(update={"location": "Jakarta"})
    jkt_item2 = _make_vacancy("kalibrr", "jkt-2", "Backend JKT 2").model_copy(update={"location": "Jakarta"})
    sby_item = _make_vacancy("kalibrr", "sby-1", "Backend SBY").model_copy(update={"location": "Surabaya"})
    city_adapter = _FastAdapter([jkt_item, jkt_item2, sby_item])
    city_adapter.name = "kalibrr"

    coord2 = LiveScoutCoordinator(
        settings=settings,
        guard=DomainGuard(),
        live_fetcher=_DummyFetcher(),  # type: ignore[arg-type]
        adapters=[city_adapter],
    )
    try:
        res_sby = await coord2.scout(query="backend", location="Kota Surabaya", country_code="ID", limit=2)
        assert res_sby.vacancies[0].external_id == "sby-1"
    finally:
        await coord2.close()


async def test_hydrate_one_fail_fast_at_capacity_and_singleflight(monkeypatch) -> None:
    import jobhub_scraper.server as server_mod

    gate = asyncio.Event()
    calls = 0

    async def fake_hydrate(fetcher, provider, raw_url, external_id="", timeout=3.0):
        nonlocal calls
        calls += 1
        await gate.wait()
        return ("Full description here", ["Go"], False)

    monkeypatch.setattr(server_mod, "hydrate_single_url", fake_hydrate)
    settings = ScraperSettings(SCRAPER_WEBHOOK_SECRET="sec")
    coord = LiveScoutCoordinator(
        settings=settings,
        guard=DomainGuard(),
        live_fetcher=_DummyFetcher(),  # type: ignore[arg-type]
        adapters=[],
    )
    try:
        t1 = asyncio.create_task(coord.hydrate_one("kalibrr", "https://example.com/1"))
        t2 = asyncio.create_task(coord.hydrate_one("kalibrr", "https://example.com/2"))
        t3 = asyncio.create_task(coord.hydrate_one("kalibrr", "https://example.com/3"))
        await asyncio.sleep(0.01)

        # Duplicate URL joins singleflight even when capacity (3) is full.
        t1_dup = asyncio.create_task(coord.hydrate_one("kalibrr", "https://example.com/1"))

        # 4th distinct URL must fail fast with ScoutBusyError.
        try:
            await coord.hydrate_one("kalibrr", "https://example.com/4")
            assert False, "expected ScoutBusyError when hydrate pool is full"
        except ScoutBusyError:
            pass

        gate.set()
        r1, r2, r3, r1_dup = await asyncio.gather(t1, t2, t3, t1_dup)
        assert r1 == r1_dup == ("Full description here", ["Go"], False)
        assert r2[0] == "Full description here"
        assert r3[0] == "Full description here"
        assert calls == 3
    finally:
        await coord.close()


async def test_wwr_multi_term_filtering_and_jobstreet_aliases_fallback() -> None:
    from jobhub_scraper.adapters.jobstreet import JobStreetAdapter
    from jobhub_scraper.fetchers.scrapling_fetcher import FetchResult

    assert jobstreet_search_url("backend engineer", "Kota Jogja") == (
        "https://id.jobstreet.com/id/backend-engineer-jobs/in-yogyakarta"
    )
    assert jobstreet_search_url("backend engineer", "Anywhere") == (
        "https://id.jobstreet.com/id/backend-engineer-jobs"
    )

    rss_xml = """<rss><channel>
    <item><title>Ruby Developer</title><link>https://weworkremotely.com/r1</link><description>Rails API developer</description></item>
    <item><title>Senior Golang Developer</title><link>https://weworkremotely.com/r2</link><description>Go microservices</description></item>
    <item><title>Backend Engineer</title><link>https://weworkremotely.com/r3</link><description>We use golang in production</description></item>
    </channel></rss>"""

    class _MultiRSSFetcher:
        async def get(self, url: str, timeout=None):
            return FetchResult(url=url, status_code=200, text=rss_xml)

    wwr = WeWorkRemotelyAdapter(_MultiRSSFetcher())  # type: ignore[arg-type]
    hits = await wwr.fetch(ScrapeTarget(id=1, query="golang developer", workplace_type="Remote"))
    assert [h.title for h in hits] == ["Senior Golang Developer"]

    # JobStreet falls back to nationwide URL when city URL returns 404.
    seen_urls: list[str] = []
    sample_html = (
        '<script>window.SEEK_REDUX_DATA = {"results":{"results":{"jobs":'
        '[{"id":"99","title":"Backend Engineer","companyName":"Nusa Tech",'
        '"jobLocation":{"label":"Jakarta"}}]}}};</script>'
    )

    class _FallbackJobStreetFetcher:
        async def get(self, url: str, params=None, timeout=None):
            seen_urls.append(url)
            if "/in-" in url:
                return FetchResult(url=url, status_code=404, text="")
            return FetchResult(url=url, status_code=200, text=sample_html)

    js = JobStreetAdapter(_FallbackJobStreetFetcher())  # type: ignore[arg-type]
    jobs = await js.fetch(ScrapeTarget(id=2, query="backend engineer", location="Kota Jogja"), live=True)
    assert len(jobs) == 1
    assert seen_urls == [
        "https://id.jobstreet.com/id/backend-engineer-jobs/in-yogyakarta",
        "https://id.jobstreet.com/id/backend-engineer-jobs",
    ]


async def test_workplace_and_bilingual_city_prioritization_and_onboarding_global() -> None:
    from jobhub_scraper.adapters.glints import _normalize_glints_location

    assert _normalize_glints_location("Kota Jogja") == "Yogyakarta"
    assert _normalize_glints_location("Remote / Worldwide") == "All Cities/Provinces"
    assert _normalize_glints_location("Remote / Flexible") == "All Cities/Provinces"

    settings = ScraperSettings(SCRAPER_LIVE_CACHE_TTL_SECONDS=60)
    onsite = _make_vacancy("kalibrr", "o1", "Backend OnSite").model_copy(
        update={"workplace_type": "On-Site", "location": "Central Jakarta"}
    )
    remote = _make_vacancy("kalibrr", "r1", "Backend Remote ID").model_copy(
        update={"workplace_type": "Remote", "location": "Jakarta"}
    )
    adapter = _FastAdapter([onsite, remote])
    adapter.name = "kalibrr"
    coord = LiveScoutCoordinator(
        settings=settings,
        guard=DomainGuard(),
        live_fetcher=_DummyFetcher(),  # type: ignore[arg-type]
        adapters=[adapter],
    )
    try:
        res_wp = await coord.scout(
            query="backend", location="Indonesia", country_code="ID", workplace_type="Remote", limit=1
        )
        assert [v.external_id for v in res_wp.vacancies] == ["r1"]
    finally:
        await coord.close()

    # Bilingual city variant: Jakarta Selatan lifts South Jakarta item to front.
    other = _make_vacancy("kalibrr", "o2", "Role North").model_copy(update={"location": "North Jakarta"})
    south = _make_vacancy("kalibrr", "s2", "Role South").model_copy(update={"location": "South Jakarta"})
    adapter2 = _FastAdapter([other, south])
    adapter2.name = "kalibrr"
    coord2 = LiveScoutCoordinator(
        settings=settings,
        guard=DomainGuard(),
        live_fetcher=_DummyFetcher(),  # type: ignore[arg-type]
        adapters=[adapter2],
    )
    try:
        res_city = await coord2.scout(
            query="backend", location="Jakarta Selatan", country_code="ID", limit=2
        )
        assert res_city.vacancies[0].external_id == "s2"
    finally:
        await coord2.close()

    # Onboarding "Remote / Worldwide" skips ID-only adapters when country_code is None.
    id_only = _FastAdapter([_make_vacancy("kalibrr", "k1")])
    id_only.name = "kalibrr"
    wwr = _FastAdapter([_make_vacancy("wwr", "w1", "Global Role")])
    wwr.name = "wwr"
    coord3 = LiveScoutCoordinator(
        settings=settings,
        guard=DomainGuard(),
        live_fetcher=_DummyFetcher(),  # type: ignore[arg-type]
        adapters=[id_only, wwr],
    )
    try:
        res_onb = await coord3.scout(query="design", location="Remote / Worldwide", country_code=None)
        assert [v.source_provider for v in res_onb.vacancies] == ["wwr"]
        assert id_only.calls == 0
    finally:
        await coord3.close()


async def test_wwr_raises_on_http_error_without_caching_empty() -> None:
    from jobhub_scraper.fetchers.scrapling_fetcher import FetchResult

    calls = 0

    class _FlakyWWFetcher:
        async def get(self, url: str, timeout=None):
            nonlocal calls
            calls += 1
            if calls == 1:
                return FetchResult(url=url, status_code=503, text="Service Unavailable")
            return FetchResult(
                url=url,
                status_code=200,
                text='<rss><channel><item><title>Go Engineer</title><link>https://weworkremotely.com/1</link><description>Go APIs</description></item></channel></rss>',
            )

    wwr = WeWorkRemotelyAdapter(_FlakyWWFetcher())  # type: ignore[arg-type]
    assert wwr.supports(ScrapeTarget(id=1, query="go", location="Remote / Worldwide"))
    try:
        await wwr.fetch(ScrapeTarget(id=2, query="go", workplace_type="Remote"))
        assert False, "expected RuntimeError on WWR HTTP 503"
    except RuntimeError as exc:
        assert "503" in str(exc)

    # Second call must NOT hit poisoned empty cache and should succeed.
    hits = await wwr.fetch(ScrapeTarget(id=2, query="go", workplace_type="Remote"))
    assert [h.title for h in hits] == ["Go Engineer"]
    assert calls == 2


def test_global_remote_target_guard_wwr_workplace_and_jobstreet_en_aliases() -> None:
    from jobhub_scraper.server import is_global_remote_target

    # Unrecognized ID city with Remote + country_code=None must NOT be treated as global remote.
    assert not is_global_remote_target(
        ScrapeTarget(id=1, query="backend", location="Sleman", workplace_type="Remote", country_code=None)
    )
    assert is_global_remote_target(
        ScrapeTarget(id=2, query="backend", location="Worldwide", workplace_type=None, country_code=None)
    )
    assert not is_global_remote_target(
        ScrapeTarget(id=3, query="barista", location="Remote / Flexible", workplace_type="On-Site", country_code=None)
    )

    wwr = WeWorkRemotelyAdapter(_DummyFetcher())  # type: ignore[arg-type]
    assert not wwr.supports(
        ScrapeTarget(id=4, query="barista", location="Remote / Flexible", workplace_type="On-Site")
    )
    assert not wwr.supports(
        ScrapeTarget(id=5, query="admin", location="Remote / Worldwide", workplace_type="Hybrid")
    )

    assert jobstreet_search_url("backend", "South Jakarta") == (
        "https://id.jobstreet.com/id/backend-jobs/in-jakarta-selatan"
    )
    assert jobstreet_search_url("backend", "Surakarta") == (
        "https://id.jobstreet.com/id/backend-jobs/in-solo"
    )
    assert jobstreet_search_url("backend", "South Tangerang") == (
        "https://id.jobstreet.com/id/backend-jobs/in-tangerang-selatan"
    )
    assert jobstreet_search_url("backend", "Remote (Global)") == (
        "https://id.jobstreet.com/id/backend-jobs"
    )

    from jobhub_scraper.adapters.glints import _normalize_glints_location

    assert _normalize_glints_location("Remote (Global)") == "All Cities/Provinces"
    assert is_global_remote_target(
        ScrapeTarget(id=6, query="design", location="Remote (Global)", workplace_type=None, country_code=None)
    )
    assert wwr.supports(
        ScrapeTarget(id=7, query="design", location="Remote (Global)", workplace_type=None)
    )


async def test_workday_adapter_scopes_to_indonesia_and_remote() -> None:
    import json
    from jobhub_scraper.adapters.workday import WorkdayAdapter, WorkdayTenant
    from jobhub_scraper.fetchers.scrapling_fetcher import FetchResult

    seen_search_texts: list[str] = []

    class _StubWorkdayFetcher:
        async def post_json(self, url: str, payload: dict):
            seen_search_texts.append(str(payload.get("searchText")))
            body = {
                "jobPostings": [
                    {"title": "Brand Manager", "externalPath": "/job/id-1", "locationsText": "Jakarta, Indonesia"},
                    {"title": "Global SRE", "externalPath": "/job/rem-1", "locationsText": "Remote - Worldwide"},
                    {"title": "US Analyst", "externalPath": "/job/us-1", "locationsText": "Purchase, NY"},
                    {"title": "EU Lead", "externalPath": "/job/eu-1", "locationsText": "Rotterdam"},
                ]
            }
            return FetchResult(url=url, status_code=200, text=json.dumps(body))

    tenant = WorkdayTenant(
        slug="unilever",
        company="Unilever",
        host="unilever.wd3.myworkdayjobs.com",
        site="Unilever_Experienced_Professionals",
        country_code=None,
    )
    adapter = WorkdayAdapter(_StubWorkdayFetcher(), tenants=(tenant,))  # type: ignore[arg-type]
    items = await adapter.fetch(None)
    assert seen_search_texts == ["Indonesia"]
    assert [(i.title, i.country_code, i.workplace_type) for i in items] == [
        ("Brand Manager", "ID", "On-Site"),
        ("Global SRE", None, "Remote"),
    ]
