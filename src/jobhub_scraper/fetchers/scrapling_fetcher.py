from __future__ import annotations

import json
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scrapling import Selector

from ..guardrails import DomainGuard


@dataclass(slots=True)
class FetchResult:
    url: str
    status_code: int
    text: str

    def json(self) -> Any:
        return json.loads(self.text)


def make_selector(
    html: str,
    url: str = "",
    adaptive: bool = True,
    storage_file: str | None = None,
) -> Selector:
    """Create a Scrapling Selector configured for resilient adaptive DOM parsing."""
    kwargs: dict[str, Any] = {
        "content": html,
        "url": url,
        "adaptive": adaptive,
    }
    if adaptive:
        resolved_storage = storage_file or str(Path(tempfile.gettempdir()) / "jobhub_adaptive.db")
        Path(resolved_storage).parent.mkdir(parents=True, exist_ok=True)
        kwargs["storage_args"] = {"storage_file": resolved_storage}
    try:
        return Selector(**kwargs)
    except TypeError:
        kwargs.pop("storage_args", None)
        return Selector(**kwargs)


class ScraplingClient:
    """Tier 1 fetcher reusing a curl_cffi Chrome session with rate limit and block/CAPTCHA fail-fast."""

    def __init__(
        self,
        guard: DomainGuard | None = None,
        timeout: float = 15.0,
        adaptive_storage_path: str | None = None,
    ) -> None:
        self.guard = guard or DomainGuard()
        self.timeout = max(1, int(round(timeout)))
        self.adaptive_storage_path = adaptive_storage_path
        self._session: Any | None = None

    async def __aenter__(self) -> ScraplingClient:
        self._ensure_session()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    def _ensure_session(self) -> Any:
        if self._session is None:
            from curl_cffi.requests import AsyncSession

            self._session = AsyncSession(impersonate="chrome")
        return self._session

    async def aclose(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def get(
        self,
        url: str,
        params: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> FetchResult:
        await self.guard.acquire(url)
        headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,id;q=0.8",
        }
        req_timeout = max(1, int(round(timeout))) if timeout is not None else self.timeout
        session = self._ensure_session()
        res = await session.get(
            url,
            params=params,
            headers=headers,
            timeout=req_timeout,
            allow_redirects=True,
        )
        return self._inspect_and_wrap(url, res)

    async def post_json(
        self,
        url: str,
        payload: dict[str, Any],
        timeout: float | None = None,
    ) -> FetchResult:
        await self.guard.acquire(url)
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Accept-Language": "en-US,en;q=0.9",
        }
        req_timeout = max(1, int(round(timeout))) if timeout is not None else self.timeout
        session = self._ensure_session()
        res = await session.post(
            url,
            json=payload,
            headers=headers,
            timeout=req_timeout,
            allow_redirects=True,
        )
        return self._inspect_and_wrap(url, res)

    def _inspect_and_wrap(self, url: str, res: Any) -> FetchResult:
        raw_status = getattr(res, "status_code", None)
        status = int(raw_status) if raw_status is not None else 0
        text = getattr(res, "text", None)
        if not isinstance(text, str):
            raw_body = getattr(res, "content", b"")
            if isinstance(raw_body, (bytes, bytearray)):
                text = raw_body.decode("utf-8", errors="replace")
            else:
                text = str(raw_body or "")

        content_type = ""
        headers = getattr(res, "headers", None)
        if headers is not None and hasattr(headers, "get"):
            content_type = str(headers.get("content-type") or headers.get("Content-Type") or "")

        final_url = str(getattr(res, "url", "") or url)
        # Inspect post-redirect domain so third-party redirects do not trip the origin breaker.
        self.guard.inspect_response(final_url, status, text, content_type=content_type)
        return FetchResult(url=final_url, status_code=status, text=text)
