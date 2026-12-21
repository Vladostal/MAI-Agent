from functools import lru_cache

from pydantic import AliasChoices, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "MAI-Agent Backend"
    app_env: str = "development"
    database_url: str = Field(
        default="postgresql+psycopg://mai_agent:***@localhost:5432/mai_backend"
    )
    acp_transport: str = "stdio"
    hermes_base_url: str | None = None
    hermes_command: str = "hermes-acp"
    hermes_cwd: str = "."
    acp_startup_timeout_seconds: int = 60
    acp_prompt_timeout_seconds: int = 60
    token_dialog_limit: int = Field(default=512_000, ge=1)
    token_user_daily_limit: int = Field(default=1_000_000, ge=1)
    token_global_daily_limit: int = Field(default=10_000_000, ge=1)
    # Maximum total tokens per attempt, including context and answer.
    token_call_reserve: int = Field(default=128_000, ge=1)
    token_trusted_proxy: str | None = None
    hermes_max_processes: int = Field(default=8, ge=1)
    hermes_idle_timeout_seconds: int = Field(default=900, ge=1)
    mcp_public_url: str = "http://localhost:8000/mcp"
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
    official_source_domains: str = "mai.ru,priem.mai.ru"
    official_source_root_urls: str = "https://mai.ru,https://priem.mai.ru"
    telegram_bot_token: str | None = None
    telegram_polling_timeout_seconds: int = 10
    # Data architecture: three independent databases on the same Postgres
    # server. The Backend service DB (database_url above) stores only
    # operational data (agent_sessions, telegram_checkpoints, token_usage). The agent's
    # own database (applicants, applications, ege_scores, ratings,
    # knowledge_*) is reachable through the sql_query MCP tool, and the
    # synthetic ФИС ГИА database (EGE results source) through the ФИС MCP
    # tools. The names below are swapped into the database_url path.
    own_db_name: str = "mai_agent"
    fis_db_name: str = "mai_fis_gia"

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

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
