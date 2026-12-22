"""Application settings. Secrets come only from environment variables (see .env.example)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[4]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SHOPPILOT_", env_file=".env", extra="ignore")

    env: str = "dev"
    database_url: str = "postgresql+asyncpg://shoppilot:shoppilot@localhost:5432/shoppilot"
    redis_url: str = "redis://localhost:6379/0"

    # Keys. Dev defaults are deliberately obvious and refused when env == "prod".
    secret_key: SecretStr = SecretStr("dev-only-secret-key-change-me")
    # Fernet key (urlsafe base64, 32 bytes) for tokens and buyer PII at rest.
    encryption_key: SecretStr = SecretStr("Zm9yLWRldi1vbmx5LWNoYW5nZS1tZS0zMi1ieXRlcyE=")
    # Rotation: comma-separated old Fernet keys still accepted for decryption until scripts/rotate_encryption_key.py
    # has re-encrypted every row with encryption_key; then remove them.
    encryption_keys_previous: SecretStr = SecretStr("")

    session_ttl_seconds: int = 8 * 3600
    cookie_secure: bool = True
    login_max_attempts: int = 5
    login_window_seconds: int = 300

    draft_ttl_minutes: int = 15
    agent_max_steps: int = 6
    agent_max_tokens: int = 20_000
    agent_max_seconds: float = 60.0

    llm_config_path: Path = REPO_ROOT / "config" / "llm.yaml"
    prices_path: Path = REPO_ROOT / "config" / "prices.yaml"
    guardrails_path: Path = REPO_ROOT / "config" / "guardrails.yaml"
    llm_cache_enabled: bool = True
    openai_base_url: str = "http://localhost:11434/v1"
    openai_api_key: SecretStr = SecretStr("")
    embedding_backend: str = "fake"  # fake | sentence_transformers
    embedding_model: str = "BAAI/bge-m3"

    mock_marketplace_url: str = "http://localhost:8100"
    # Credentials for the mock marketplace apps. Real values only via env.
    shopee_partner_id: str = "100001"
    shopee_partner_key: SecretStr = SecretStr("mock-shopee-partner-key")
    tiktok_app_key: str = "mock-tiktok-app"
    tiktok_app_secret: SecretStr = SecretStr("mock-tiktok-app-secret")
    webhook_public_base: str = "http://localhost:8000"

    # Client-side budget per marketplace connection, shared by all workers through Redis. Real platforms publish
    # per-app/per-shop quotas; keep this below them. It caps sync throughput by design (see eval report).
    marketplace_rate_per_sec: float = 10.0
    marketplace_rate_burst: float = 20.0

    event_max_attempts: int = 5
    reconcile_overlap_seconds: int = 120
    reconcile_interval_seconds: int = 180
    cs_url_allowlist: list[str] = Field(default_factory=lambda: ["shopee.vn", "tiktok.com"])

    def assert_safe_for_env(self) -> None:
        if self.env == "prod" and "dev-only" in self.secret_key.get_secret_value():
            raise RuntimeError("SHOPPILOT_SECRET_KEY must be set in production")


@lru_cache
def get_settings() -> Settings:
    return Settings()
