from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    telegram_bot_token: str

    check_interval_minutes: int = 30
    log_level: str = "INFO"
    lot_cache_ttl_seconds: int = 300
    lot_fetch_concurrency: int = 3
    source_retry_attempts: int = 3
    source_retry_base_seconds: float = 1.0
    source_retry_max_seconds: float = 12.0
    source_backoff_base_seconds: int = 60
    source_backoff_max_seconds: int = 1800


def load_config() -> Settings:
    return Settings()
