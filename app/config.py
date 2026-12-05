"""Environment-driven settings. The API key is read here once and never exposed to the frontend."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Settings:
    openrouter_api_key: str = ""
    model: str = "anthropic/claude-sonnet-5.5"
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    sim_tick_seconds: float = 1.0
    otlp_endpoint: str = ""
    llm_timeout_seconds: float = 30.0
    llm_retry_backoff: float = 1.0  # seconds; doubles per attempt on 429/5xx/transport errors
    sim_autostart: bool = True  # start the synthetic telemetry loop with the app
    autopilot_autostart: bool = False  # AUTOPILOT=1 injects incidents automatically from startup
    mock_delay_seconds: float = 0.6  # simulated latency in mock mode so the live view looks real
    db_path: str = str(ROOT / "aiops.db")
    data_dir: Path = ROOT / "data"
    static_dir: Path = ROOT / "static"
    runbook_path: str = str(ROOT / "data" / "runbook.live.json")  # editable copy, seeded from data/runbook.json
    confirm_ticks: int = 3  # Observability re-checks the breach this many ticks later to dismiss false alarms
    verify_max_ticks: int = 15  # how long to wait for recovery after a fix
    cooldown_ticks: int = 8  # quiet period after an incident closes before a new one may open

    @property
    def mock_mode(self) -> bool:
        return not self.openrouter_api_key


def load_settings() -> Settings:
    load_dotenv(ROOT / ".env")
    return Settings(
        openrouter_api_key=os.getenv("OPENROUTER_API_KEY", "").strip(),
        model=os.getenv("OPENROUTER_MODEL", "anthropic/claude-sonnet-5.5").strip(),
        sim_tick_seconds=float(os.getenv("SIM_TICK_SECONDS", "1.0")),
        otlp_endpoint=os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip(),
        mock_delay_seconds=float(os.getenv("MOCK_LLM_DELAY_SECONDS", "0.6")),
        sim_autostart=os.getenv("SIM_AUTOSTART", "true").lower() not in ("0", "false", "no"),
        autopilot_autostart=os.getenv("AUTOPILOT", "false").lower() in ("1", "true", "yes"),
        db_path=os.getenv("AIOPS_DB_PATH", str(ROOT / "aiops.db")),
        runbook_path=os.getenv("RUNBOOK_PATH", str(ROOT / "data" / "runbook.live.json")),
    )
