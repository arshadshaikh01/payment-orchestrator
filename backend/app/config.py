from functools import lru_cache
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/payment_orchestrator"
    test_database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/payment_orchestrator_test"
    app_env: str = "development"
    log_level: str = "INFO"
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    db_pool_size: int = 15
    db_max_overflow: int = 5

    risk_amount_threshold_minor: int = 5_000_000  # ₹50,000 in paise
    risk_velocity_max_count: int = 5
    risk_velocity_window_minutes: int = 10
    risk_failure_max_count: int = 3

    reconcile_stuck_minutes: int = 5

    model_config = SettingsConfigDict(
        env_file=str(ENV_FILE),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
