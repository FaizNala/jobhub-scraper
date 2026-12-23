from __future__ import annotations

import time

import pytest

from jobhub_scraper.guardrails import (
    BlockedSourceError,
    DomainGuard,
    detect_block_or_captcha,
)


def test_detects_http_blocks_and_captcha_markers_fail_fast() -> None:
    assert detect_block_or_captcha(403, "Forbidden") is not None
    assert detect_block_or_captcha(429, "Too Many Requests") is not None
    assert (
        detect_block_or_captcha(
            200, '<html><div class="cf-turnstile" data-sitekey="abc"></div></html>'
        )
        is not None
    )
    assert (
        detect_block_or_captcha(200, "<html>Please verify you are human via g-recaptcha</html>")
        is not None
    )
    # Normal app pages and JSON payloads mentioning captcha widgets must not false-positive.
    assert (
        detect_block_or_captcha(
            200,
            '<html><script id="__NEXT_DATA__">{"captcha":"g-recaptcha"}</script></html>',
        )
        is None
    )
    assert (
        detect_block_or_captcha(
            200,
            '{"message":"uses g-recaptcha on apply modal"}',
            content_type="application/json",
        )
        is None
    )
    assert detect_block_or_captcha(200, "<html><h1>Open Roles</h1></html>") is None


@pytest.mark.asyncio
async def test_circuit_breaker_opens_after_consecutive_blocks_and_resets_on_ok() -> None:
    guard = DomainGuard(rate_limit_rps=100.0, cooldown_seconds=3600, failure_threshold=2)
    url = "https://protected-portal.example/jobs"

    await guard.acquire(url)
    with pytest.raises(BlockedSourceError):
        guard.inspect_response(url, 403, "Cloudflare Access Denied")
    assert guard.is_open("protected-portal.example") is False

    # A clean response resets the consecutive failure counter.
    guard.inspect_response(url, 200, "<html><h1>Open Roles</h1></html>")

    with pytest.raises(BlockedSourceError):
        guard.inspect_response(url, 403, "Cloudflare Access Denied")
    assert guard.is_open("protected-portal.example") is False

    with pytest.raises(BlockedSourceError):
        guard.inspect_response(url, 403, "Cloudflare Access Denied")
    assert guard.is_open("protected-portal.example") is True

    # Next acquire must fail fast without hitting network.
    with pytest.raises(BlockedSourceError):
        await guard.acquire(url)


@pytest.mark.asyncio
async def test_domain_guard_respects_per_domain_rps_override() -> None:
    guard = DomainGuard(
        rate_limit_rps=100.0,
        cooldown_seconds=3600,
        domain_rps_overrides={"id.jobstreet.com": 10.0},
    )

    t0 = time.monotonic()
    await guard.acquire("https://id.jobstreet.com/id/jobs?page=1")
    await guard.acquire("https://id.jobstreet.com/id/jobs?page=2")
    slow_elapsed = time.monotonic() - t0
    assert slow_elapsed >= 0.08

    t1 = time.monotonic()
    await guard.acquire("https://api.sejutacita.id/v1/explore-job/job?page=1")
    await guard.acquire("https://api.sejutacita.id/v1/explore-job/job?page=2")
    fast_elapsed = time.monotonic() - t1
    assert fast_elapsed < 0.06
