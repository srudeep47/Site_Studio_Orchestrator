from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from app.main import create_app
from app.policy import validate_candidate_paths, validate_dependency_manifest
from app.preview import PreviewManager
from app.settings import Settings
from app.store import RunStore
from scripts.start_demo_preview import demo_candidate_files


class FakePreviewManager:
    def __init__(self) -> None:
        self.started: list[tuple[str, list[dict[str, str]], str | None]] = []
        self.stopped: list[str] = []
        self.url = "https://preview.example.test/signed"

    def start(self, run_id: str, files: list[dict[str, str]], sandbox_id: str | None = None) -> dict[str, Any]:
        self.started.append((run_id, files, sandbox_id))
        return {"status": "running", "sandbox_id": "sbx-1", "port": 5173, "expires_at": "later"}

    def signed_url(self, run_id: str) -> str:
        return self.url

    def stop(self, run_id: str) -> None:
        self.stopped.append(run_id)


def _run_state(run_id: str, *, verified: bool = True) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "status": "awaiting_review",
        "candidate": [{"path": "frontend/src/App.vue", "content": "<template>ok</template>"}],
        "verification": {"passed": verified},
        "preview": {"status": "not_started"},
        "repair_count": 0,
        "export_eligible": False,
    }


class PreviewApiTests(unittest.TestCase):
    def test_preview_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = RunStore(Path(directory) / "store.sqlite3")
            store.create_run(
                "run-preview", "p", "r", {"prompt": "test"},
                _run_state("run-preview"), "key-12345678",
            )
            store.update_run("run-preview", "awaiting_review", _run_state("run-preview"))
            manager = FakePreviewManager()
            app = create_app(
                Settings(state_dir=Path(directory)),
                model=object(),
                store=store,
                preview_manager=manager,
            )
            with TestClient(app) as client:
                started = client.post("/v1/runs/run-preview/preview")
                self.assertEqual(started.status_code, 200)
                self.assertEqual(started.json()["status"], "running")
                self.assertEqual(len(manager.started), 1)

                metadata = client.get("/v1/runs/run-preview/preview").json()
                self.assertEqual(metadata["status"], "running")
                self.assertEqual(store.get_run("run-preview")["status"], "awaiting_review")

                frame = client.get("/v1/runs/run-preview/preview/frame", follow_redirects=False)
                self.assertEqual(frame.status_code, 307)
                self.assertEqual(frame.headers["location"], manager.url)

                # Starting again is idempotent.
                client.post("/v1/runs/run-preview/preview")
                self.assertEqual(len(manager.started), 1)

                stopped = client.post("/v1/runs/run-preview/preview/stop")
                self.assertEqual(stopped.status_code, 200)
                self.assertEqual(manager.stopped, ["run-preview"])
                self.assertEqual(client.get("/v1/runs/run-preview/preview").json()["status"], "stopped")

    def test_preview_requires_verification(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = RunStore(Path(directory) / "store.sqlite3")
            store.create_run(
                "run-unverified", "p", "r", {"prompt": "test"},
                _run_state("run-unverified", verified=False), "key-87654321",
            )
            manager = FakePreviewManager()
            app = create_app(
                Settings(state_dir=Path(directory)),
                model=object(),
                store=store,
                preview_manager=manager,
            )
            with TestClient(app) as client:
                response = client.post("/v1/runs/run-unverified/preview")
                self.assertEqual(response.status_code, 409)
                self.assertEqual(manager.started, [])


class DemoCandidateTests(unittest.TestCase):
    def test_demo_candidate_passes_policy(self) -> None:
        files = demo_candidate_files()
        validate_candidate_paths([item["path"] for item in files])
        for item in files:
            if item["path"] in {"frontend/package.json", "backend/requirements.txt"}:
                validate_dependency_manifest(item["path"], item["content"])


class PreviewManagerTests(unittest.TestCase):
    def _sandbox(self, *, install_ok: bool = True) -> Mock:
        sandbox = Mock()
        sandbox.id = "sbx-live"
        sandbox.get_work_dir.return_value = "/workspace"
        sandbox.process.exec.return_value = Mock(exit_code=0)
        install = Mock(passed=install_ok, output="install done")
        sandbox.process.exec.return_value = Mock(exit_code=0, result="ok")
        sandbox.fs.create_folder.return_value = None
        sandbox.fs.upload_file.return_value = None
        sandbox.create_signed_preview_url.return_value = Mock(url="https://preview.example.test/live")
        sandbox._install = install
        return sandbox

    def test_start_uploads_installs_and_starts_vite(self) -> None:
        sandbox = self._sandbox()
        client = Mock()
        client.create.return_value = sandbox
        runner = Mock()
        runner.execute_result.return_value = sandbox._install

        with patch("app.preview.Daytona", return_value=client), patch(
            "app.preview.DaytonaSandbox", return_value=runner
        ), patch("app.preview.time.sleep"):
            manager = PreviewManager()
            metadata = manager.start(
                "run-1",
                [{"path": "frontend/package.json", "content": "{}"}],
            )

        self.assertEqual(metadata["status"], "running")
        self.assertEqual(metadata["sandbox_id"], "sbx-live")
        self.assertEqual(metadata["port"], 5173)
        runner.upload_project.assert_called_once()
        self.assertEqual(runner.execute_result.call_count, 2)
        self.assertEqual(
            [call.kwargs["cwd"] for call in runner.execute_result.call_args_list],
            ["/workspace/site-studio/backend", "/workspace/site-studio/frontend"],
        )
        self.assertEqual(sandbox.process.create_session.call_count, 2)
        requests = [
            call.args[1]
            for call in sandbox.process.execute_session_command.call_args_list
        ]
        self.assertTrue(all(request.run_async for request in requests))
        self.assertIn("uvicorn app.main:app", requests[0].command)
        self.assertIn("DATABASE_URL=sqlite:///", requests[0].command)
        self.assertIn("--port 5173", requests[1].command)
        self.assertEqual(manager.signed_url("run-1"), "https://preview.example.test/live")
        sandbox.create_signed_preview_url.assert_called_once_with(5173, expires_in_seconds=3600)

        manager.stop("run-1")
        client.delete.assert_called_once_with(sandbox)

    def test_install_failure_deletes_sandbox(self) -> None:
        sandbox = self._sandbox()
        client = Mock()
        client.create.return_value = sandbox
        runner = Mock()
        runner.execute_result.return_value = Mock(passed=False, output="missing dep")

        with patch("app.preview.Daytona", return_value=client), patch(
            "app.preview.DaytonaSandbox", return_value=runner
        ):
            manager = PreviewManager()
            with self.assertRaises(RuntimeError):
                manager.start("run-2", [{"path": "frontend/package.json", "content": "{}"}])

        client.delete.assert_called_once_with(sandbox)

    def test_invalid_sandbox_profile_is_rejected_before_creation(self) -> None:
        client = Mock()
        with patch("app.preview.Daytona", return_value=client):
            manager = PreviewManager()
            with self.assertRaises(ValueError):
                manager.start(
                    "run-invalid-profile",
                    [
                        {
                            "path": "sandbox.json",
                            "content": '{"version":1,"command":"run arbitrary code"}',
                        }
                    ],
                )
        client.create.assert_not_called()

    def test_reattaches_to_existing_sandbox(self) -> None:
        sandbox = self._sandbox()
        client = Mock()
        client.get.return_value = sandbox

        with patch("app.preview.Daytona", return_value=client), patch("app.preview.time.sleep"):
            manager = PreviewManager()
            metadata = manager.start(
                "run-3",
                [{"path": "frontend/package.json", "content": "{}"}],
                sandbox_id="sbx-live",
            )

        self.assertEqual(metadata["sandbox_id"], "sbx-live")
        client.get.assert_called_once_with("sbx-live")
        client.create.assert_not_called()
