from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from daytona import Daytona, SessionExecuteRequest

from app.policy import validate_sandbox_manifest
from app.sandbox import DaytonaSandbox

PREVIEW_PORT = 5173
BACKEND_PORT = 8000
_SIGNED_URL_TTL_SECONDS = 3600


@dataclass
class PreviewSession:
    sandbox: Any
    sandbox_id: str
    session_id: str
    port: int = PREVIEW_PORT


class PreviewManager:
    """Keep a Daytona sandbox alive so a running Vite app can be previewed."""

    def __init__(self) -> None:
        self.client = Daytona()
        self._sessions: dict[str, PreviewSession] = {}

    def start(
        self,
        run_id: str,
        files: list[dict[str, str]],
        sandbox_id: str | None = None,
    ) -> dict[str, Any]:
        """Create (or reattach to) a sandbox serving the candidate on port 5173."""

        existing = self._sessions.get(run_id)
        if existing is not None:
            return self.metadata(existing)

        if sandbox_id:
            try:
                sandbox = self.client.get(sandbox_id)
                self._wait_for_port(sandbox, PREVIEW_PORT, attempts=1)
                self._wait_for_port(
                    sandbox,
                    BACKEND_PORT,
                    path="/healthz",
                    attempts=1,
                )
                session = PreviewSession(
                    sandbox=sandbox,
                    sandbox_id=sandbox_id,
                    session_id=f"site-studio-preview-{run_id[:8]}",
                )
                self._sessions[run_id] = session
                return self.metadata(session)
            except Exception:
                # The old sandbox is no longer usable; create a fresh one.
                pass

        sandbox_manifest = next(
            (file["content"] for file in files if file["path"] == "sandbox.json"),
            None,
        )
        if sandbox_manifest is not None:
            validate_sandbox_manifest(sandbox_manifest)

        sandbox = self.client.create()
        session_id = f"site-studio-preview-{uuid.uuid4().hex[:8]}"
        backend_session_id = f"{session_id}-api"
        try:
            runner = DaytonaSandbox()
            runner.sandbox = sandbox
            runner.upload_project(files)

            work_dir = sandbox.get_work_dir().rstrip("/")
            frontend = f"{work_dir}/site-studio/frontend"
            backend = f"{work_dir}/site-studio/backend"
            backend_install = runner.execute_result(
                "python -m pip install --disable-pip-version-check --no-input "
                "-r requirements.txt uvicorn",
                cwd=backend,
                timeout=180,
            )
            if not backend_install.passed:
                raise RuntimeError(f"Backend dependencies failed: {backend_install.output[-2000:]}")

            sandbox.process.create_session(backend_session_id)
            backend_started = sandbox.process.execute_session_command(
                backend_session_id,
                SessionExecuteRequest(
                    command=(
                        f"cd {backend} && DATABASE_URL=sqlite:///./site_studio_preview.db "
                        f"python -m uvicorn app.main:app --host 0.0.0.0 --port {BACKEND_PORT}"
                    ),
                    run_async=True,
                ),
            )
            try:
                self._wait_for_port(
                    sandbox,
                    BACKEND_PORT,
                    path="/healthz",
                )
            except RuntimeError as exc:
                logs = sandbox.process.get_session_command_logs(
                    backend_session_id, backend_started.cmd_id
                )
                raise RuntimeError(
                    f"{exc} stdout={logs.stdout} stderr={logs.stderr}"
                ) from exc

            install = runner.execute_result(
                "npm install --ignore-scripts --no-audit --no-fund",
                cwd=frontend,
                timeout=180,
            )
            if not install.passed:
                raise RuntimeError(f"npm install failed: {install.output[-2000:]}")

            sandbox.process.create_session(session_id)
            started = sandbox.process.execute_session_command(
                session_id,
                SessionExecuteRequest(
                    # The policy forbids unapproved npm scripts, so invoke the
                    # installed Vite binary from the frontend directory.
                    command=(
                        f"cd {frontend} && ./node_modules/.bin/vite "
                        f"--host 0.0.0.0 --port {PREVIEW_PORT}"
                    ),
                    run_async=True,
                ),
            )
            try:
                self._wait_for_port(sandbox, PREVIEW_PORT)
            except RuntimeError as exc:
                try:
                    logs = sandbox.process.get_session_command_logs(
                        session_id, started.cmd_id
                    )
                    raise RuntimeError(
                        f"{exc} stdout={logs.stdout} stderr={logs.stderr}"
                    ) from exc
                except Exception:
                    raise
        except Exception:
            try:
                self.client.delete(sandbox)
            except Exception:
                pass
            raise

        session = PreviewSession(
            sandbox=sandbox,
            sandbox_id=sandbox.id,
            session_id=session_id,
        )
        self._sessions[run_id] = session
        return self.metadata(session)

    def signed_url(self, run_id: str) -> str:
        session = self._sessions.get(run_id)
        if session is None:
            raise KeyError("No active preview for this run")
        preview = session.sandbox.create_signed_preview_url(
            session.port,
            expires_in_seconds=_SIGNED_URL_TTL_SECONDS,
        )
        return preview.url

    def stop(self, run_id: str) -> None:
        session = self._sessions.pop(run_id, None)
        if session is not None:
            self.client.delete(session.sandbox)

    def metadata(self, session: PreviewSession) -> dict[str, Any]:
        return {
            "status": "running",
            "sandbox_id": session.sandbox_id,
            "port": session.port,
            "expires_at": (
                datetime.now(timezone.utc) + timedelta(seconds=_SIGNED_URL_TTL_SECONDS)
            ).isoformat(),
        }

    def _wait_for_port(
        self,
        sandbox: Any,
        port: int,
        path: str = "/",
        attempts: int = 30,
    ) -> None:
        for attempt in range(attempts):
            result = sandbox.process.exec(
                f"curl -fsS http://127.0.0.1:{port}{path} >/dev/null",
                timeout=5,
            )
            if result.exit_code == 0:
                return
            if attempt + 1 < attempts:
                time.sleep(1)
        raise RuntimeError(f"Preview service did not respond on port {port}{path}")
