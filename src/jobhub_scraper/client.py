from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from typing import Iterable

import httpx

from .models import HydrationFailure, HydrationUpdate, NormalizedVacancy, ScrapeTarget, UnhydratedVacancy


_MAX_WEBHOOK_PAYLOAD_BYTES = 256 * 1024
_MAX_DESCRIPTION_CHARS = 16_000


def sign_payload(secret: str, timestamp: str, body: bytes) -> str:
    """Compute SHA-256 HMAC digest matching app/scraper/signature.go."""
    mac = hmac.new(secret.encode("utf-8"), digestmod=hashlib.sha256)
    mac.update(timestamp.encode("utf-8"))
    mac.update(b".")
    mac.update(body)
    return "sha256=" + mac.hexdigest()


def verify_signature(
    secret: str,
    timestamp: str,
    sig: str,
    body: bytes,
    now: float | None = None,
    max_skew: int = 300,
) -> bool:
    """Verify SHA-256 HMAC signature and timestamp window matching app/scraper/signature.go."""
    trimmed_secret = (secret or "").strip()
    ts_str = (timestamp or "").strip()
    sig_str = (sig or "").strip()
    if not trimmed_secret or not ts_str or not sig_str:
        return False
    try:
        unix_ts = int(ts_str)
    except ValueError:
        return False
    ref_now = time.time() if now is None else float(now)
    if abs(ref_now - unix_ts) > max_skew:
        return False
    expected = sign_payload(trimmed_secret, ts_str, body)
    return hmac.compare_digest(expected, sig_str)


class JobHubAPIError(RuntimeError):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"JobHub API HTTP {status_code}: {message}")
        self.status_code = status_code


class JobHubClient:
    def __init__(
        self,
        base_url: str,
        webhook_secret: str,
        timeout: float = 15.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.webhook_secret = webhook_secret.strip()
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout,
        )

    async def __aenter__(self) -> JobHubClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _headers(self, payload: bytes) -> dict[str, str]:
        ts = str(int(time.time()))
        sig = sign_payload(self.webhook_secret, ts, payload)
        return {
            "X-JobHub-Timestamp": ts,
            "X-JobHub-Signature": sig,
            "Accept": "application/json",
        }

    async def fetch_due_targets(self, limit: int = 20) -> list[ScrapeTarget]:
        safe_limit = max(1, min(100, limit))
        path = f"/api/v1/internal/scraper/targets?limit={safe_limit}"
        res = await self._request_with_retry("GET", path, sign_bytes=path.encode("utf-8"))
        payload = res.json()
        raw_items = payload.get("data") or []
        return [ScrapeTarget.model_validate(item) for item in raw_items]

    async def push_vacancies(
        self,
        vacancies: Iterable[NormalizedVacancy],
        batch_size: int = 50,
        max_payload_bytes: int = _MAX_WEBHOOK_PAYLOAD_BYTES,
    ) -> int:
        items = list(vacancies)
        if not items:
            return 0

        chunk_size = max(1, min(100, batch_size))
        byte_budget = max(512, int(max_payload_bytes))
        total_upserted = 0

        for body in self._iter_payload_chunks(items, chunk_size, byte_budget):
            res = await self._request_with_retry(
                "POST",
                "/api/v1/internal/scraper/webhook",
                sign_bytes=body,
                content=body,
            )
            data = res.json().get("data") or {}
            total_upserted += int(data.get("upserted", 0))
        return total_upserted

    @staticmethod
    def _iter_payload_chunks(
        items: list[NormalizedVacancy],
        chunk_size: int,
        byte_budget: int,
    ) -> Iterable[bytes]:
        current_items: list[dict[str, object]] = []
        current_bytes = len(b'{"vacancies":[]}')

        for vacancy in items:
            raw_obj = vacancy.model_dump(exclude_none=True)
            desc = raw_obj.get("description")
            if isinstance(desc, str) and len(desc) > _MAX_DESCRIPTION_CHARS:
                raw_obj["description"] = desc[:_MAX_DESCRIPTION_CHARS]

            item_bytes = json.dumps(raw_obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            comma_bytes = 1 if current_items else 0
            if current_items and (
                len(current_items) >= chunk_size
                or current_bytes + comma_bytes + len(item_bytes) > byte_budget
            ):
                yield json.dumps(
                    {"vacancies": current_items},
                    separators=(",", ":"),
                    ensure_ascii=False,
                ).encode("utf-8")
                current_items = []
                current_bytes = len(b'{"vacancies":[]}')
                comma_bytes = 0

            current_items.append(raw_obj)
            current_bytes += comma_bytes + len(item_bytes)

        if current_items:
            yield json.dumps(
                {"vacancies": current_items},
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")

    async def ack_target(self, target_id: int, upserted: int = 0, error: str = "") -> None:
        path = f"/api/v1/internal/scraper/targets/{target_id}/ack"
        body = json.dumps(
            {"upserted": upserted, "error": error},
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        await self._request_with_retry("POST", path, sign_bytes=body, content=body)

    async def fetch_unhydrated(
        self, limit: int = 50, ids: list[int] | None = None
    ) -> list[UnhydratedVacancy]:
        safe_limit = max(1, min(200, limit))
        path = f"/api/v1/internal/scraper/unhydrated?limit={safe_limit}"
        if ids:
            clean_ids: list[str] = []
            seen: set[int] = set()
            for raw_id in ids:
                if raw_id > 0 and raw_id not in seen:
                    seen.add(raw_id)
                    clean_ids.append(str(raw_id))
                    if len(clean_ids) >= 100:
                        break
            if clean_ids:
                path = f"{path}&ids={','.join(clean_ids)}"
        res = await self._request_with_retry("GET", path, sign_bytes=path.encode("utf-8"))
        payload = res.json()
        raw_items = payload.get("data") or []
        return [UnhydratedVacancy.model_validate(item) for item in raw_items]

    async def push_hydrations(
        self,
        updates: Iterable[HydrationUpdate],
        failures: Iterable[HydrationFailure] = (),
        batch_size: int = 25,
        max_payload_bytes: int = _MAX_WEBHOOK_PAYLOAD_BYTES,
    ) -> int:
        update_items = list(updates)
        failure_items = list(failures)
        if not update_items and not failure_items:
            return 0

        chunk_size = max(1, min(100, batch_size))
        byte_budget = max(512, int(max_payload_bytes))
        total_hydrated = 0
        first_err: Exception | None = None

        for body in self._iter_wrapped_chunks("updates", update_items, chunk_size, byte_budget):
            try:
                res = await self._request_with_retry(
                    "POST",
                    "/api/v1/internal/scraper/hydrate",
                    sign_bytes=body,
                    content=body,
                )
                data = res.json().get("data") or {}
                total_hydrated += int(data.get("hydrated", 0))
            except Exception as exc:
                if first_err is None:
                    first_err = exc

        # Flush failure classifications even if an updates batch failed so retry backoff still advances.
        for body in self._iter_wrapped_chunks("failures", failure_items, 100, byte_budget):
            try:
                await self._request_with_retry(
                    "POST",
                    "/api/v1/internal/scraper/hydrate",
                    sign_bytes=body,
                    content=body,
                )
            except Exception as exc:
                if first_err is None:
                    first_err = exc

        if first_err is not None:
            raise first_err
        return total_hydrated

    def _iter_wrapped_chunks(
        self,
        wrapper_key: str,
        items: Iterable[NormalizedVacancy | HydrationUpdate | HydrationFailure],
        chunk_size: int,
        byte_budget: int,
    ) -> Iterable[bytes]:
        empty_wrapper = f'{{"{wrapper_key}":[]}}'.encode("utf-8")
        current_items: list[dict[str, object]] = []
        current_bytes = len(empty_wrapper)

        for entry in items:
            raw_obj = entry.model_dump(exclude_none=True)
            desc = raw_obj.get("description")
            if isinstance(desc, str) and len(desc) > _MAX_DESCRIPTION_CHARS:
                raw_obj["description"] = desc[:_MAX_DESCRIPTION_CHARS]

            item_bytes = json.dumps(raw_obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            comma_bytes = 1 if current_items else 0
            if current_items and (
                len(current_items) >= chunk_size
                or current_bytes + comma_bytes + len(item_bytes) > byte_budget
            ):
                yield json.dumps(
                    {wrapper_key: current_items},
                    separators=(",", ":"),
                    ensure_ascii=False,
                ).encode("utf-8")
                current_items = []
                current_bytes = len(empty_wrapper)
                comma_bytes = 0

            current_items.append(raw_obj)
            current_bytes += comma_bytes + len(item_bytes)

        if current_items:
            yield json.dumps(
                {wrapper_key: current_items},
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")

    async def _request_with_retry(
        self,
        method: str,
        path: str,
        sign_bytes: bytes,
        content: bytes | None = None,
        max_attempts: int = 3,
    ) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(max_attempts):
            headers = self._headers(sign_bytes)
            if content is not None:
                headers["Content-Type"] = "application/json"

            try:
                res = await self._client.request(method, path, headers=headers, content=content)
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt < max_attempts - 1:
                    await asyncio.sleep(0.25 * (2**attempt))
                    continue
                raise

            if res.status_code < 400:
                return res

            # Never retry 4xx errors (auth mismatch, validation error, missing target).
            if 400 <= res.status_code < 500:
                raise JobHubAPIError(res.status_code, res.text[:300])

            last_exc = JobHubAPIError(res.status_code, res.text[:300])
            if attempt < max_attempts - 1:
                await asyncio.sleep(0.25 * (2**attempt))

        assert last_exc is not None
        raise last_exc
