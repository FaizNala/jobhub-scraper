from __future__ import annotations

import hashlib
import hmac
import json

import httpx
import pytest
import respx

from jobhub_scraper.client import JobHubAPIError, JobHubClient, sign_payload
from jobhub_scraper.models import HydrationFailure, HydrationUpdate, NormalizedVacancy


def test_sign_payload_matches_go_signature_algorithm() -> None:
    secret = "test-scraper-secret"
    ts = "1700000000"
    body = b'{"vacancies":[{"title":"Role"}]}'

    expected = "sha256=" + hmac.new(
        secret.encode("utf-8"),
        ts.encode("utf-8") + b"." + body,
        hashlib.sha256,
    ).hexdigest()
    assert sign_payload(secret, ts, body) == expected


@respx.mock
@pytest.mark.asyncio
async def test_client_fetch_chunked_push_retry_and_ack() -> None:
    secret = "unit-secret"
    base_url = "https://api.jobhub.local"

    respx.get(f"{base_url}/api/v1/internal/scraper/targets?limit=15").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": 7,
                        "query": "marketing",
                        "location": "Jakarta",
                        "country_code": "ID",
                        "category": "marketing",
                        "target_key": "marketing|ID||marketing",
                    }
                ]
            },
        )
    )

    webhook_route = respx.post(f"{base_url}/api/v1/internal/scraper/webhook").mock(
        side_effect=[
            httpx.Response(503, json={"message": "temporary unavailable"}),
            httpx.Response(200, json={"data": {"upserted": 50}}),
            httpx.Response(200, json={"data": {"upserted": 10}}),
        ]
    )
    ack_route = respx.post(f"{base_url}/api/v1/internal/scraper/targets/7/ack").mock(
        return_value=httpx.Response(200, json={"data": {"id": 7}})
    )

    items = [
        NormalizedVacancy(
            title=f"Role {i}",
            company="IndoTech",
            source_provider="kalibrr",
            external_id=f"kal-{i}",
            country_code="ID",
        )
        for i in range(60)
    ]

    async with JobHubClient(base_url=base_url, webhook_secret=secret) as client:
        targets = await client.fetch_due_targets(limit=15)
        assert len(targets) == 1
        assert targets[0].id == 7

        # Verify GET signature uses request URI
        get_req = respx.calls[0].request
        assert get_req.headers["X-JobHub-Signature"] == sign_payload(
            secret,
            get_req.headers["X-JobHub-Timestamp"],
            b"/api/v1/internal/scraper/targets?limit=15",
        )

        # 60 vacancies with batch_size=50 -> 2 webhook requests (plus 1 retry on initial 503)
        upserted = await client.push_vacancies(items, batch_size=50)
        assert upserted == 60
        assert webhook_route.call_count == 3

        await client.ack_target(7, upserted=60)
        assert ack_route.call_count == 1
        ack_req = ack_route.calls[0].request
        assert json.loads(ack_req.content) == {"upserted": 60, "error": ""}


@respx.mock
@pytest.mark.asyncio
async def test_client_does_not_retry_401_errors() -> None:
    base_url = "https://api.jobhub.local"
    route = respx.get(f"{base_url}/api/v1/internal/scraper/targets?limit=20").mock(
        return_value=httpx.Response(401, json={"message": "Unauthorized"})
    )

    async with JobHubClient(base_url=base_url, webhook_secret="bad-secret") as client:
        with pytest.raises(JobHubAPIError) as exc_info:
            await client.fetch_due_targets(limit=20)
        assert exc_info.value.status_code == 401
        assert route.call_count == 1


@respx.mock
@pytest.mark.asyncio
async def test_push_vacancies_splits_large_html_batches_by_byte_budget() -> None:
    base_url = "https://api.jobhub.local"
    route = respx.post(f"{base_url}/api/v1/internal/scraper/webhook").mock(
        return_value=httpx.Response(200, json={"data": {"upserted": 1}})
    )

    large_desc = "<p>" + ("x" * 1100) + "</p>"
    items = [
        NormalizedVacancy(
            title=f"Startup Engineer {i}",
            company="TechCo",
            source_provider="techinasia",
            external_id=f"tia-{i}",
            description=large_desc,
            country_code="ID",
        )
        for i in range(4)
    ]

    async with JobHubClient(base_url=base_url, webhook_secret="unit-secret") as client:
        upserted = await client.push_vacancies(items, batch_size=50, max_payload_bytes=2000)
        assert upserted == route.call_count
        assert route.call_count >= 3
        for call in route.calls:
            assert len(call.request.content) <= 2000


@respx.mock
@pytest.mark.asyncio
async def test_client_fetch_unhydrated_and_push_hydrations() -> None:
    secret = "unit-secret"
    base_url = "https://api.jobhub.local"

    respx.get(f"{base_url}/api/v1/internal/scraper/unhydrated?limit=20").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": 901,
                        "source_provider": "glints",
                        "external_id": "gl-1",
                        "raw_url": "https://glints.com/id/opportunities/jobs/kasir/gl-1",
                        "title": "Kasir",
                        "company": "UMKM Roti",
                    }
                ]
            },
        )
    )
    hydrate_route = respx.post(f"{base_url}/api/v1/internal/scraper/hydrate").mock(
        side_effect=[
            httpx.Response(200, json={"data": {"hydrated": 1, "failed_recorded": 0}}),
            httpx.Response(200, json={"data": {"hydrated": 0, "failed_recorded": 1}}),
        ]
    )

    async with JobHubClient(base_url=base_url, webhook_secret=secret) as client:
        candidates = await client.fetch_unhydrated(limit=20)
        assert len(candidates) == 1
        assert candidates[0].id == 901

        count = await client.push_hydrations(
            [
                HydrationUpdate(
                    id=901,
                    description="<p>Melayani transaksi kasir dan stok harian toko.</p>",
                    requirements=["Minimal lulusan SMA/SMK"],
                )
            ],
            failures=[HydrationFailure(id=902, permanent=True)],
        )
        assert count == 1
        assert hydrate_route.call_count == 2
        assert json.loads(hydrate_route.calls[0].request.content)["updates"][0]["id"] == 901
        assert json.loads(hydrate_route.calls[1].request.content)["failures"] == [
            {"id": 902, "permanent": True}
        ]
