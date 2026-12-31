from __future__ import annotations

import os
from enum import Enum
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, Field, SecretStr, model_validator


class HotelMode(str, Enum):
    SIMULATOR = "simulator"
    PRACTICE = "practice"
    FINAL = "final"


DEFAULT_HOTEL_API_BASE_URL = "https://ai-interview.azzurrohotels.com/api/hotel/v1"
DEFAULT_SIMULATOR_BASE_URL = "http://127.0.0.1:8010/api/hotel/v1"


def load_dotenv_if_present(env_path: Optional[Path] = None) -> None:
    """Load key=value pairs from .env into os.environ if not already set."""
    candidates = [env_path] if env_path else [Path.cwd() / ".env", Path(__file__).resolve().parents[4] / ".env"]
    for candidate in candidates:
        if candidate and candidate.is_file():
            for raw_line in candidate.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = value
            break


class Settings(BaseModel):
    hotel_mode: HotelMode = Field(default=HotelMode.SIMULATOR)
    hotel_api_base_url: str = Field(default=DEFAULT_HOTEL_API_BASE_URL)
    hotel_api_key: Optional[SecretStr] = Field(default=None)
    simulator_base_url: str = Field(default=DEFAULT_SIMULATOR_BASE_URL)

    run_id: str = Field(default="sim-run-1")
    hotel_db_path: str = Field(default="./data/hotel_ops.db")

    api_host: str = Field(default="127.0.0.1")
    api_port: int = Field(default=8000)
    web_host: str = Field(default="127.0.0.1")
    web_port: int = Field(default=3000)
    simulator_host: str = Field(default="127.0.0.1")
    simulator_port: int = Field(default=8010)

    allowed_hosts: list[str] = Field(default_factory=lambda: ["127.0.0.1", "localhost"])
    allowed_origins: list[str] = Field(
        default_factory=lambda: ["http://127.0.0.1:3000", "http://localhost:3000"]
    )

    worker_auto_engage: bool = Field(default=False)
    upstream_rate_limit_rps: float = Field(default=4.0)

    @model_validator(mode="after")
    def validate_mode_and_credentials(self) -> "Settings":
        if not self.run_id or not self.run_id.strip():
            raise ValueError("RUN_ID must not be empty.")
        if self.upstream_rate_limit_rps <= 0 or self.upstream_rate_limit_rps > 4.9:
            raise ValueError(
                "UPSTREAM_RATE_LIMIT_RPS must be > 0 and <= 4.9 to preserve headroom below 5 req/s."
            )
        if self.hotel_mode in (HotelMode.PRACTICE, HotelMode.FINAL):
            key_val = self.hotel_api_key.get_secret_value().strip() if self.hotel_api_key else ""
            if not key_val:
                raise ValueError(
                    f"HOTEL_API_KEY is required when HOTEL_MODE={self.hotel_mode.value}. "
                    "Set HOTEL_API_KEY in .env or use HOTEL_MODE=simulator."
                )
        return self

    @property
    def active_upstream_base_url(self) -> str:
        if self.hotel_mode == HotelMode.SIMULATOR:
            return self.simulator_base_url.rstrip("/")
        return self.hotel_api_base_url.rstrip("/")

    @classmethod
    def from_env(cls, env_path: Optional[Path] = None) -> "Settings":
        load_dotenv_if_present(env_path)
        raw_hosts = os.environ.get("ALLOWED_HOSTS", "127.0.0.1,localhost")
        raw_origins = os.environ.get(
            "ALLOWED_ORIGINS", "http://127.0.0.1:3000,http://localhost:3000"
        )
        raw_key = os.environ.get("HOTEL_API_KEY", "").strip()
        mode_raw = os.environ.get("HOTEL_MODE", "simulator").strip().lower()
        return cls(
            hotel_mode=HotelMode(mode_raw),
            hotel_api_base_url=os.environ.get("HOTEL_API_BASE_URL", DEFAULT_HOTEL_API_BASE_URL),
            hotel_api_key=SecretStr(raw_key) if raw_key else None,
            simulator_base_url=os.environ.get("SIMULATOR_BASE_URL", DEFAULT_SIMULATOR_BASE_URL),
            run_id=os.environ.get("RUN_ID", "sim-run-1"),
            hotel_db_path=os.environ.get("HOTEL_DB_PATH", "./data/hotel_ops.db"),
            api_host=os.environ.get("API_HOST", "127.0.0.1"),
            api_port=int(os.environ.get("API_PORT", "8000")),
            web_host=os.environ.get("WEB_HOST", "127.0.0.1"),
            web_port=int(os.environ.get("WEB_PORT", "3000")),
            simulator_host=os.environ.get("SIMULATOR_HOST", "127.0.0.1"),
            simulator_port=int(os.environ.get("SIMULATOR_PORT", "8010")),
            allowed_hosts=[h.strip() for h in raw_hosts.split(",") if h.strip()],
            allowed_origins=[o.strip() for o in raw_origins.split(",") if o.strip()],
            worker_auto_engage=os.environ.get("WORKER_AUTO_ENGAGE", "false").lower()
            in ("1", "true", "yes"),
            upstream_rate_limit_rps=float(os.environ.get("UPSTREAM_RATE_LIMIT_RPS", "4.0")),
        )
