"""Application settings loaded from repo-root .env via pydantic-settings."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[3]
ENV_FILE = REPO_ROOT / ".env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ENV_FILE) if ENV_FILE.exists() else None,
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    # LLM Gateway
    llm_base_url: str = Field(default="http://127.0.0.1:3425/v1", alias="LLM_BASE_URL")
    llm_api_key: str = Field(default="", alias="LLM_API_KEY")
    llm_model_main: str = Field(default="amd/Qwen4-35B-A3B", alias="LLM_MODEL_MAIN")
    llm_model_fast: str = Field(default="amd/Qwen3.8-Flash-Next", alias="LLM_MODEL_FAST")
    llm_effort_main: str = Field(default="low", alias="LLM_EFFORT_MAIN")
    llm_effort_retry: str = Field(default="high", alias="LLM_EFFORT_RETRY")
    llm_effort_fast: str = Field(default="low", alias="LLM_EFFORT_FAST")
    llm_effort_fast_retry: str = Field(default="medium", alias="LLM_EFFORT_FAST_RETRY")
    llm_timeout_s: float = Field(default=60.0, alias="LLM_TIMEOUT_S")
    llm_mode: Literal["real", "fake"] = Field(default="real", alias="LLM_MODE")
    llm_cache_enabled: bool = Field(default=False, alias="LLM_CACHE_ENABLED")

    # Embedding
    embedding_url: str = Field(default="http://127.0.0.1:8090", alias="EMBEDDING_URL")
    embedding_device: str = Field(default="cuda", alias="EMBEDDING_DEVICE")
    embedding_batch_size: int = Field(default=32, alias="EMBEDDING_BATCH_SIZE")
    embedding_max_length: int = Field(default=512, alias="EMBEDDING_MAX_LENGTH")

    # Service & Storage
    api_host: str = Field(default="0.0.0.0", alias="API_HOST")
    api_port: int = Field(default=8001, alias="API_PORT")
    storage_dir: str = Field(default="./data/storage", alias="STORAGE_DIR")
    database_url: str = Field(
        default="postgresql+asyncpg://app:app@127.0.0.1:5433/chatbi",
        alias="DATABASE_URL",
    )
    database_url_sync: str = Field(
        default="postgresql+psycopg://app:app@127.0.0.1:5433/chatbi",
        alias="DATABASE_URL_SYNC",
    )
    agent_ro_url: str = Field(
        default="postgresql+psycopg://agent_ro:agent_ro@127.0.0.1:5433/chatbi",
        alias="AGENT_RO_URL",
    )
    agent_ro_pool_size: int = Field(default=4, alias="AGENT_RO_POOL_SIZE")
    agent_ro_max_overflow: int = Field(default=2, alias="AGENT_RO_MAX_OVERFLOW")
    redis_url: str = Field(default="redis://127.0.0.1:6380/0", alias="REDIS_URL")

    # Security & Business
    jwt_secret: str = Field(default="change-me-at-least-32-bytes", alias="JWT_SECRET")
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 30
    refresh_token_expire_days: int = 7
    sim_clock_default: str = Field(default="2018-08-31", alias="SIM_CLOCK_DEFAULT")
    webhook_allow_local_mock: bool = Field(default=False, alias="WEBHOOK_ALLOW_LOCAL_MOCK")
    webhook_local_mock_allowlist: str = Field(
        default="127.0.0.1:18080",
        alias="WEBHOOK_LOCAL_MOCK_ALLOWLIST",
    )

    # Feishu Bot SDK (lark-oapi)
    feishu_app_id: str = Field(default="", alias="FEISHU_APP_ID")
    feishu_app_secret: str = Field(default="", alias="FEISHU_APP_SECRET")
    feishu_encrypt_key: str = Field(default="", alias="FEISHU_ENCRYPT_KEY")
    feishu_verification_token: str = Field(default="", alias="FEISHU_VERIFICATION_TOKEN")
    feishu_domain: str = Field(default="https://open.feishu.cn", alias="FEISHU_DOMAIN")
    feishu_bot_default_user_id: int = Field(default=1, alias="FEISHU_BOT_DEFAULT_USER_ID")
    feishu_bot_default_role: str = Field(default="admin", alias="FEISHU_BOT_DEFAULT_ROLE")

    cors_origins: list[str] = Field(
        default=[
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:8001",
            "http://127.0.0.1:8001",
        ]
    )

    @field_validator("jwt_secret")
    @classmethod
    def _validate_jwt_secret(cls, v: str) -> str:
        if len(v.encode("utf-8")) < 16:
            raise ValueError("JWT_SECRET must be at least 16 bytes")
        return v

    @property
    def storage_path(self) -> Path:
        path = Path(self.storage_dir)
        if not path.is_absolute():
            path = (REPO_ROOT / path).resolve()
        return path

    @property
    def psycopg_dsn(self) -> str:
        return self.database_url_sync.replace("postgresql+psycopg://", "postgresql://")

    @property
    def webhook_local_allowlist_set(self) -> set[str]:
        return {
            item.strip().lower()
            for item in self.webhook_local_mock_allowlist.split(",")
            if item.strip()
        }


@lru_cache
def get_settings() -> Settings:
    return Settings()
