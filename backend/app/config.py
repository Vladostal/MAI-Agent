from functools import lru_cache
from secrets import token_urlsafe

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "MAI-Agent Backend"
    app_env: str = "development"
    database_url: str = Field(
        default="postgresql+psycopg://mai_backend_runtime:backend_dev@localhost:5432/mai_backend"
    )
    database_admin_url: str | None = None
    own_database_url: str | None = None
    fis_database_url: str | None = None
    own_db_password: SecretStr = SecretStr("agent_dev")
    fis_db_password: SecretStr = SecretStr("fis_dev")
    acp_transport: str = "stdio"
    hermes_base_url: str | None = None
    hermes_command: str = "hermes-acp"
    hermes_cwd: str = "."
    hermes_user: str | None = None
    hermes_home: str | None = None
    acp_startup_timeout_seconds: int = 60
    acp_prompt_timeout_seconds: int = 60
    token_dialog_limit: int = Field(default=512_000, ge=1)
    token_user_daily_limit: int = Field(default=1_000_000, ge=1)
    token_global_daily_limit: int = Field(default=10_000_000, ge=1)
    # Maximum total tokens per attempt, including context and answer.
    token_call_reserve: int = Field(default=128_000, ge=1)
    token_trusted_proxy: str | None = None
    hermes_max_processes: int = Field(default=8, ge=1)
    max_sessions_per_ip: int = Field(default=5, ge=1)
    session_creation_window_seconds: int = Field(default=600, ge=1)
    hermes_idle_timeout_seconds: int = Field(default=900, ge=1)
    mcp_public_url: str = "http://localhost:8000/mcp"
    mcp_api_key: SecretStr = Field(default_factory=lambda: SecretStr(token_urlsafe(32)))
    llm_base_url: str | None = Field(
        default=None, validation_alias=AliasChoices("LLM_BASE_URL", "QWEN_BASE_URL")
    )
    llm_api_key: str | None = Field(
        default=None, validation_alias=AliasChoices("LLM_API_KEY", "QWEN_API_KEY")
    )
    document_model: str | None = Field(
        default=None, validation_alias=AliasChoices("DOCUMENT_MODEL", "QWEN_MODEL")
    )
    ai_api_ca_bundle: str | None = None
    embedding_base_url: str | None = None
    embedding_api_key: str | None = None
    embedding_model: str = "bge-m3"
    max_upload_size_bytes: int = 10 * 1024 * 1024
    max_image_size_bytes: int = 10 * 1024 * 1024
    embedding_dimensions: int = 1024
    fis_calls_per_minute: int = Field(default=120, ge=1)
    own_db_calls_per_minute: int = Field(default=240, ge=1)
    telegram_calls_per_minute: int = Field(default=120, ge=1)
    embeddings_calls_per_minute: int = Field(default=120, ge=1)
    epgu_calls_per_minute: int = Field(default=60, ge=1)
    crm_calls_per_minute: int = Field(default=60, ge=1)
    semantic_cache_similarity_threshold: float | None = Field(default=None, ge=0, le=1)
    official_source_domains: str = "mai.ru,priem.mai.ru"
    official_source_root_urls: str = "https://mai.ru,https://priem.mai.ru"
    telegram_bot_token: str | None = None
    telegram_polling_timeout_seconds: int = 10
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore", env_ignore_empty=True)

    @field_validator("mcp_api_key", mode="before")
    @classmethod
    def generate_mcp_key_if_empty(cls, value):
        return value or token_urlsafe(32)

    @model_validator(mode="after")
    def validate_token_limits(self):
        if self.token_call_reserve > min(
            self.token_dialog_limit, self.token_user_daily_limit, self.token_global_daily_limit
        ):
            raise ValueError("TOKEN_CALL_RESERVE must fit in each token budget")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
