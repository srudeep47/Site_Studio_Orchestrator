from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

# Explicit path: find_dotenv() inspects the caller's stack and fails when the
# caller is stdin (`python -`), so never rely on implicit discovery.
load_dotenv(dotenv_path=Path(__file__).resolve().parent.parent / ".env")


@dataclass(frozen=True)
class Settings:
    app_env: str = os.getenv("APP_ENV", "development")
    app_host: str = os.getenv("APP_HOST", "127.0.0.1")
    app_port: int = int(os.getenv("APP_PORT", "8000"))
    api_key: str = os.getenv("API_KEY", "")
    ollama_base_url: str = os.getenv(
        "OLLAMA_BASE_URL",
        "http://localhost:11434",
    ).rstrip("/")
    ollama_model: str = os.getenv("OLLAMA_MODEL", "qwen2.5-coder:7b")
    ollama_api_key: str = os.getenv("OLLAMA_API_KEY", "")
    ollama_think: bool = os.getenv("OLLAMA_THINK", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    model_timeout_seconds: float = float(os.getenv("MODEL_TIMEOUT_SECONDS", "180"))
    state_dir: Path = Path(os.getenv("SITE_STUDIO_STATE_DIR", "./state")).resolve()
    max_repairs: int = min(2, max(0, int(os.getenv("MAX_REPAIRS", "1"))))
    max_runs_per_process: int = max(1, int(os.getenv("MAX_RUNS_PER_PROCESS", "4")))
    max_run_duration_seconds: int = max(
        1,
        int(os.getenv("MAX_RUN_DURATION_SECONDS", "900")),
    )

    @property
    def database_path(self) -> Path:
        return self.state_dir / "orchestrator.sqlite3"

    @property
    def checkpoint_path(self) -> Path:
        return self.state_dir / "checkpoints.sqlite"

    def validate(self) -> None:
        if self.app_env == "production" and not self.api_key:
            raise RuntimeError("API_KEY is required when APP_ENV=production")
        if not self.ollama_base_url:
            raise RuntimeError("OLLAMA_BASE_URL must point to the Ollama server")
        if self.model_timeout_seconds <= 0:
            raise RuntimeError("Model timeout must be positive")
