from __future__ import annotations

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ScraperSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    api_url: str = Field(default="http://localhost:8000", alias="JOBHUB_API_URL")
    webhook_secret: str = Field(default="dev-webhook-secret", alias="SCRAPER_WEBHOOK_SECRET")
    batch_size: int = Field(default=50, alias="SCRAPER_BATCH_SIZE")
    target_limit: int = Field(default=20, alias="SCRAPER_TARGET_LIMIT")
    rate_limit_rps: float = Field(default=1.0, alias="SCRAPER_RATE_LIMIT_RPS")
    circuit_cooldown_seconds: int = Field(default=21600, alias="SCRAPER_CIRCUIT_COOLDOWN_SECONDS")
    timeout_seconds: float = Field(default=15.0, alias="SCRAPER_TIMEOUT_SECONDS")
    adaptive_storage_path: str = Field(
        default="./data/adaptive.db", alias="SCRAPER_ADAPTIVE_STORAGE_PATH"
    )
    career_urls_raw: str = Field(default="", alias="SCRAPER_CAREER_URLS")
    scraper_env: str = Field(default="development", alias="SCRAPER_ENV")
    server_host: str = Field(default="0.0.0.0", alias="SCRAPER_SERVER_HOST")
    server_port: int = Field(default=8090, alias="SCRAPER_SERVER_PORT")
    live_timeout_seconds: float = Field(default=6.5, alias="SCRAPER_LIVE_TIMEOUT_SECONDS")
    live_request_timeout_seconds: float = Field(
        default=4.5, alias="SCRAPER_LIVE_REQUEST_TIMEOUT_SECONDS"
    )
    live_max_concurrent: int = Field(default=2, alias="SCRAPER_LIVE_MAX_CONCURRENT")
    live_cache_ttl_seconds: int = Field(default=600, alias="SCRAPER_LIVE_CACHE_TTL_SECONDS")

    @field_validator("api_url")
    @classmethod
    def _clean_api_url(cls, value: str) -> str:
        return value.strip().rstrip("/") or "http://localhost:8000"

    @field_validator("batch_size")
    @classmethod
    def _clamp_batch_size(cls, value: int) -> int:
        return max(1, min(100, int(value)))

    @field_validator("target_limit")
    @classmethod
    def _clamp_target_limit(cls, value: int) -> int:
        return max(1, min(100, int(value)))

    @field_validator("rate_limit_rps")
    @classmethod
    def _positive_rps(cls, value: float) -> float:
        return max(0.05, float(value))

    @property
    def career_urls(self) -> list[str]:
        return [
            item.strip()
            for item in self.career_urls_raw.split(",")
            if item.strip().lower().startswith(("http://", "https://"))
        ]
