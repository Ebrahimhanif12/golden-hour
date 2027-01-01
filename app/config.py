"""All settings. Only the environment changes between the Test Runner and the Evaluator."""
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# The banks of Byte City (the API's `bank` enum) and their public names.
BANKS = {
    "BCB": "Byte City Bank",
    "DOEL": "Doel Wallet",
    "NEON": "Neon Bank",
    "OHB": "Old Harbour Bank",
    "SKY": "Skyline Bank",
}
# How the account ids of each bank begin.
ACCOUNT_PREFIXES = {"BC": "BCB", "DW": "DOEL", "NB": "NEON", "OH": "OHB", "SK": "SKY"}
# City Notice 1: only the five banks and the City Banking Office can issue rules.
# This is checked in code, so a forged document can't talk the LLM into trusting it.
CITY_OFFICE = "CITY"
OFFICIAL_ISSUERS = frozenset(BANKS) | {CITY_OFFICE}

# USD per one million tokens: (input, cached input, output). Used for estimates only.
MODEL_PRICES = {
    "gpt-4.1": (2.00, 0.50, 8.00),
    "gpt-4.1-mini": (0.40, 0.10, 1.60),
    "gpt-4.1-nano": (0.10, 0.025, 0.40),
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8-sig", extra="ignore")

    city_url: str = "http://localhost:12027"
    city_key: str = ""
    env_label: str = "TEST"
    database_url: str = "sqlite:///./golden_hour.db"

    openai_api_key: str = ""
    model_smart: str = "gpt-4.1"
    model_fast: str = "gpt-4.1-mini"

    jwt_secret: str = ""
    admin_email: str = ""
    admin_password: str = ""

    # The city allows 10 requests a second per run. A little below leaves room for network jitter.
    city_requests_per_second: int = 8
    ingest_on_startup: bool = True

    @field_validator("city_url")
    @classmethod
    def _no_trailing_slash(cls, value: str) -> str:
        return value.strip().rstrip("/")

    @field_validator("database_url")
    @classmethod
    def _sqlalchemy_url(cls, value: str) -> str:
        """Render gives postgres://, SQLAlchemy wants the driver named. Empty means SQLite."""
        if not value.strip():
            return "sqlite:///./golden_hour.db"
        for prefix in ("postgres://", "postgresql://"):
            if value.startswith(prefix):
                return "postgresql+psycopg://" + value[len(prefix):]
        return value


settings = Settings()
