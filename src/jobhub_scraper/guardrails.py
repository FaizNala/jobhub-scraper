from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from urllib.parse import urlparse


class BlockedSourceError(RuntimeError):
    """Raised immediately on HTTP 403/429 or anti-bot/CAPTCHA challenge pages without bypass attempts."""

    def __init__(self, domain: str, status_code: int, reason: str) -> None:
        super().__init__(f"Blocked by {domain} (HTTP {status_code}): {reason}")
        self.domain = domain
        self.status_code = status_code
        self.reason = reason


CAPTCHA_MARKERS: tuple[str, ...] = (
    "cf-turnstile",
    "challenges.cloudflare.com",
    "just a moment...",
    "checking your browser before accessing",
    "g-recaptcha",
    "hcaptcha.com",
    "verify you are human",
    "captcha-delivery",
)


def detect_block_or_captcha(status_code: int, body: str) -> str | None:
    if status_code in (403, 429):
        return f"HTTP {status_code} rate-limit or access denied"

    lower = (body or "").lower()
    for marker in CAPTCHA_MARKERS:
        if marker in lower:
            return f"anti-bot challenge detected ({marker})"

    if status_code >= 500 and ("cloudflare" in lower or "ddos-guard" in lower):
        return f"upstream WAF protection ({status_code})"
    return None


def extract_domain(url: str) -> str:
    return (urlparse(url).hostname or "unknown").lower()


class DomainGuard:
    """Combines per-domain rate limiting with a fail-fast circuit breaker."""

    def __init__(
        self,
        rate_limit_rps: float = 0.5,
        cooldown_seconds: int = 21600,
        domain_rps_overrides: dict[str, float] | None = None,
    ) -> None:
        self._min_interval = 1.0 / max(0.05, rate_limit_rps)
        self._domain_min_intervals: dict[str, float] = {
            domain.strip().lower(): 1.0 / max(0.05, rps)
            for domain, rps in (domain_rps_overrides or {}).items()
            if domain.strip()
        }
        self._cooldown_seconds = max(60, cooldown_seconds)
        self._last_request: dict[str, float] = {}
        self._open_until: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    def is_open(self, domain: str, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else now
        until = self._open_until.get(domain.lower(), 0.0)
        return ts < until

    def trip(self, domain: str, reason: str, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        self._open_until[domain.lower()] = ts + self._cooldown_seconds

    async def acquire(self, url: str) -> str:
        domain = extract_domain(url)
        if self.is_open(domain):
            raise BlockedSourceError(domain, 429, "circuit breaker open")

        lock = self._locks[domain]
        async with lock:
            if self.is_open(domain):
                raise BlockedSourceError(domain, 429, "circuit breaker open")
            now = time.monotonic()
            prev = self._last_request.get(domain, 0.0)
            min_interval = self._domain_min_intervals.get(domain, self._min_interval)
            wait = min_interval - (now - prev)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_request[domain] = time.monotonic()
        return domain

    def inspect_response(self, url: str, status_code: int, body: str) -> None:
        reason = detect_block_or_captcha(status_code, body)
        if reason is not None:
            domain = extract_domain(url)
            self.trip(domain, reason)
            raise BlockedSourceError(domain, status_code, reason)
