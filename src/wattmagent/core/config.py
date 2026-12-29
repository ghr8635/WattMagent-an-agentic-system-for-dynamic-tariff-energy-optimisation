"""Typed configuration. Everything comes from environment variables (WATTMAGENT_*)."""

from __future__ import annotations

from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="WATTMAGENT_", env_file=".env", extra="ignore")

    # "rules": deterministic language handling, no network (the default).
    # "llm": use the model chain below, with the rules as the fallback.
    language_backend: str = "rules"

    # --- LLM via Hugging Face Inference Providers (OpenAI-compatible router)
    hf_token: SecretStr = SecretStr("")
    hf_base_url: str = "https://router.huggingface.co/v1"
    # Ordered fallback chain. Provider coverage changes: verify on the Hub.
    llm_models: str = "Qwen/Qwen2.5-7B-Instruct,meta-llama/Llama-3.1-8B-Instruct"
    max_output_tokens: int = 400
    request_timeout_s: float = 30.0
    daily_token_budget: int = 150_000  # our own cap, kept below free-tier limits
    cache_dir: Path = Path(".cache/llm")

    # --- API
    api_keys: str = ""  # comma-separated; the API refuses to start without one
    rate_limit_per_min: int = 20
    # --- accounts (docs/accounts.md): None keeps users in memory, lost on restart (dev only)
    accounts_file: Path | None = None
    allow_signup: bool = False  # open self-service sign-up; otherwise an admin key creates users
    session_ttl_h: int = 12
    max_login_failures: int = 5  # wrong passwords in a row before the account is locked
    login_lock_s: int = 900
    auth_attempts_per_min: int = 10  # sign-in and sign-up calls per client address
    idempotency_ttl_s: int = 86_400
    plan_ttl_s: int = 129_600  # how long a plan can be replanned (36 h)
    log_format: str = "text"  # "text" or "json" (one JSON object per line)
    log_level: str = "INFO"
    price_source: str = "csv"  # "csv": price_csv below; "smard": live SMARD day-ahead feed
    price_refresh_s: int = 900  # live source: fetch at most this often
    price_csv: Path | None = None  # hourly price file the API plans from (timestamp,price_eur_mwh)
    timezone: str = "Europe/Berlin"
    household_file: Path | None = None  # TOML household: enables appliance requests
    audit_log: Path | None = None  # JSON Lines audit file; None keeps decisions in memory only
    # SQLite file shared by workers on one host: idempotency keys, rate limit and plans then
    # survive restarts. None keeps them in memory, per process.
    state_file: Path | None = None
    # a line shown at the top of the web page, e.g. to label a demo as synthetic
    ui_banner: str = ""
    # measured consumption for the web page, read from Home Assistant history (read-only).
    # ha_energy_entity is a cumulative energy sensor, e.g. sensor.grid_import_energy.
    ha_url: str = ""
    ha_token: SecretStr = SecretStr("")
    ha_energy_entity: str = ""
    ha_energy_unit: str = "kWh"  # kWh or Wh

    @property
    def model_chain(self) -> list[str]:
        return [m.strip() for m in self.llm_models.split(",") if m.strip()]

    @property
    def api_key_set(self) -> frozenset[str]:
        return frozenset(k.strip() for k in self.api_keys.split(",") if k.strip())
