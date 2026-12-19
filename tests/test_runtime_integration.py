from __future__ import annotations

import threading
import time

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from daytona import DaytonaProcessExecutionTimeoutError
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from app.graph import _normalize_backend_main, _strip_code_fence, build_graph
from app.main import create_app
from app.model import ModelServiceError
from app.runtime_verification import verify_frontend_build
from app.sandbox import sandbox_session
from app.schemas import ArchitectureContract, CodeBundle, QualityReview, TestAgentOutput
from app.settings import Settings
from app.prompts import DEBUGGER, GENERATOR


def _base_state() -> dict[str, Any]:
    return {
        "run_id": "run-1",
        "project_id": "project-1",
        "base_revision": "rev-1",
        "prompt": "Build a personal task tracker with create and list actions.",
        "stack": "vue-fastapi-postgres",
        "repair_count": 0,
        "plan_approved": False,
        "review_approved": False,
        "export_eligible": False,
    }


class RuntimeModel:
    """Fake model that can repair after a runtime/build failure."""

    def __init__(self) -> None:
        self.debug_calls = 0
        self.test_calls = 0
        self.roles: list[str] = []
        self.debug_contexts: list[dict[str, Any]] = []

    async def generate(self, role: str, instructions: str, context: str, schema: type[Any]) -> Any:
        self.roles.append(role)
        if schema.__name__ == "SupervisorOutput":
            return schema(summary="A simple task tracker.", clarifying_questions=[])
        if schema is ArchitectureContract:
            return schema(
                title="Task tracker",
                summary="Track personal tasks and their completion state.",
                audience="An individual user",
                pages=["Tasks"],
                entities=[{"name": "Task", "fields": [{"name": "title", "type": "string", "required": True}]}],
                api_operations=[{"method": "GET", "path": "/tasks", "purpose": "List tasks"}],
                acceptance_checks=["A task remains after the API restarts."],
            )
        if schema is CodeBundle and role == "code_generation":
            return schema(
                summary="Initial candidate.",
                files=_candidate_files(broken=True),
            )
        if schema is CodeBundle and role == "debugging":
            self.debug_calls += 1
            payload = json.loads(context)
            self.debug_contexts.append(payload)
            assert payload["failure_category"] in {"build_failure", "install_failure", "policy_failure", "static_verification_failure"}
            assert payload["failed_check_names"]
            assert payload["runtime_diagnostics"] or payload["failed_static_checks"]
            assert payload["repair_attempt_count"] >= 1
            return schema(summary="Repair.", files=[{"path": "frontend/src/App.vue", "content": "<template><main>Fixed</main></template>"}])
        if schema is TestAgentOutput:
            self.test_calls += 1
            return schema(manual_checks=[{"action": "Open the app.", "expected_result": "It renders."}])
        if schema is QualityReview:
            return schema(summary="No blocking issues found.", findings=[])
        raise AssertionError((role, schema))


def _candidate_files(*, broken: bool) -> list[dict[str, str]]:
    app_content = "<template><main>{{ broken }}</main></template>" if broken else "<template><main>Fixed</main></template>"
    return [
        {"path": "frontend/package.json", "content": '{"scripts":{"build":"vite build"},"dependencies":{"vue":"^3.5.0"},"devDependencies":{"vite":"^6.0.0","@vitejs/plugin-vue":"^5.2.0"}}'},
        {"path": "frontend/index.html", "content": "<div id='app'></div><script type='module' src='/src/main.js'></script>"},
        {"path": "frontend/vite.config.js", "content": "import vue from '@vitejs/plugin-vue'; export default { plugins:[vue()] };"},
        {"path": "frontend/src/main.js", "content": "import { createApp } from 'vue'; import App from './App.vue'; createApp(App).mount('#app');"},
        {"path": "frontend/src/App.vue", "content": app_content},
        {"path": "backend/requirements.txt", "content": "fastapi>=0.115\n"},
        {"path": "backend/app/main.py", "content": "from fastapi import FastAPI\napp = FastAPI()\n"},
        {"path": "backend/app/schemas.py", "content": "from pydantic import BaseModel\n"},
        {"path": "backend/migrations/README.md", "content": "Migration instructions.\n"},
        {"path": "backend/seed.py", "content": "def seed() -> None:\n    pass\n"},
        {"path": "backend/tests/test_api.py", "content": "def test_health() -> None:\n    assert True\n"},
    ]


async def _no_progress(*args: Any, **kwargs: Any) -> None:
    return None


class RuntimeVerificationTests(unittest.TestCase):
    def test_policy_failure_skips_daytona(self) -> None:
        with patch("app.runtime_verification.sandbox_session") as session:
            result = verify_frontend_build([{"path": "frontend/package.json", "content": "{bad"}])
        self.assertFalse(result["passed"])
        self.assertEqual(result["failure_category"], "policy_failure")
        session.assert_not_called()

    def test_successful_runtime_build(self) -> None:
        class FakeRunner:
            def __init__(self) -> None:
                self.sandbox = Mock()
                self.sandbox.get_work_dir.return_value = "/workspace"
            def upload_project(self, files): return len(files)
            def execute_result(self, command, cwd=None, timeout=120):
                return Mock(command=command, exit_code=0, output="ok", passed=True)

        class FakeSession:
            def __enter__(self): return FakeRunner()
            def __exit__(self, exc_type, exc, tb): return False

        with patch("app.runtime_verification.sandbox_session", return_value=FakeSession()):
            result = verify_frontend_build(_candidate_files(broken=False))
        self.assertTrue(result["passed"])
        self.assertIsNone(result["failure_category"])
        self.assertEqual(
            [c["name"] for c in result["checks"]],
            [
                "runtime_policy",
                "npm_install",
                "frontend_build",
                "python_dependencies",
                "backend_import",
                "backend_tests",
            ],
        )

    def test_install_failure_is_classified(self) -> None:
        class FakeRunner:
            def __init__(self) -> None:
                self.sandbox = Mock()
                self.sandbox.get_work_dir.return_value = "/workspace"
            def upload_project(self, files): return len(files)
            def execute_result(self, command, cwd=None, timeout=120):
                if "npm install" in command:
                    return Mock(command=command, exit_code=1, output="npm ERR! missing dep", passed=False)
                return Mock(command=command, exit_code=0, output="ok", passed=True)

        class FakeSession:
            def __enter__(self): return FakeRunner()
            def __exit__(self, exc_type, exc, tb): return False

        with patch("app.runtime_verification.sandbox_session", return_value=FakeSession()):
            result = verify_frontend_build(_candidate_files(broken=False))
        self.assertFalse(result["passed"])
        self.assertEqual(result["failure_category"], "install_failure")

    def test_build_failure_is_classified(self) -> None:
        class FakeRunner:
            def __init__(self) -> None:
                self.sandbox = Mock()
                self.sandbox.get_work_dir.return_value = "/workspace"
            def upload_project(self, files): return len(files)
            def execute_result(self, command, cwd=None, timeout=120):
                if "npm run build" in command:
                    return Mock(command=command, exit_code=1, output="src/App.vue:1:1 error", passed=False)
                return Mock(command=command, exit_code=0, output="ok", passed=True)

        class FakeSession:
            def __enter__(self): return FakeRunner()
            def __exit__(self, exc_type, exc, tb): return False

        with patch("app.runtime_verification.sandbox_session", return_value=FakeSession()):
            result = verify_frontend_build(_candidate_files(broken=False))
        self.assertFalse(result["passed"])
        self.assertEqual(result["failure_category"], "build_failure")

    def test_infrastructure_failure_is_classified(self) -> None:
        with patch("app.runtime_verification.sandbox_session", side_effect=RuntimeError("daytona down")):
            result = verify_frontend_build(_candidate_files(broken=False))
        self.assertFalse(result["passed"])
        self.assertEqual(result["failure_category"], "infrastructure_failure")
        self.assertEqual(result["checks"][-1]["name"], "runtime_infrastructure")

    def test_network_install_failure_is_not_candidate_attributable(self) -> None:
        commands: list[str] = []

        class FakeRunner:
            def __init__(self) -> None:
                self.sandbox = Mock()
                self.sandbox.get_work_dir.return_value = "/workspace"
            def upload_project(self, files): return len(files)
            def execute_result(self, command, cwd=None, timeout=120):
                commands.append(command)
                if "npm install" in command:
                    return Mock(command=command, exit_code=1, output="npm ERR! network ETIMEDOUT", passed=False)
                return Mock(command=command, exit_code=0, output="ok", passed=True)

        class FakeSession:
            def __enter__(self): return FakeRunner()
            def __exit__(self, exc_type, exc, tb): return False

        with patch("app.runtime_verification.sandbox_session", return_value=FakeSession()):
            result = verify_frontend_build(_candidate_files(broken=False))
        self.assertFalse(result["passed"])
        self.assertEqual(result["failure_category"], "infrastructure_failure")
        self.assertTrue(any(check["name"] == "runtime_infrastructure" for check in result["checks"]))
        self.assertEqual(commands, ["npm install --ignore-scripts --no-audit --no-fund"])

    def test_install_timeouts_stop_later_sandbox_commands(self) -> None:
        for failed_command in ("npm install", "pip install"):
            with self.subTest(command=failed_command):
                executed: list[tuple[str, int]] = []

                class FakeRunner:
                    def __init__(self) -> None:
                        self.sandbox = Mock()
                        self.sandbox.get_work_dir.return_value = "/workspace"

                    def upload_project(self, files):
                        return len(files)

                    def execute_result(self, command, cwd=None, timeout=120):
                        executed.append((command, timeout))
                        if failed_command in command:
                            raise DaytonaProcessExecutionTimeoutError(
                                "command execution timeout"
                            )
                        return Mock(
                            command=command,
                            exit_code=0,
                            output="ok",
                            passed=True,
                        )

                class FakeSession:
                    def __enter__(self):
                        return FakeRunner()

                    def __exit__(self, exc_type, exc, tb):
                        return False

                with patch(
                    "app.runtime_verification.sandbox_session",
                    return_value=FakeSession(),
                ):
                    result = verify_frontend_build(_candidate_files(broken=False))

                self.assertFalse(result["passed"])
                self.assertEqual(result["failure_category"], "infrastructure_failure")
                self.assertEqual(len(executed), 1 if failed_command == "npm install" else 3)
                self.assertEqual(executed[0][1], 300)
                self.assertEqual(executed[-1][1], 300)
                timeout_stage = (
                    "npm_install"
                    if failed_command == "npm install"
                    else "python_dependencies"
                )
                self.assertTrue(
                    any(
                        check["name"] == "runtime_infrastructure"
                        and timeout_stage in check["detail"]
                        for check in result["checks"]
                    )
                )

    def test_pip_install_failure_is_classified(self) -> None:
        class FakeRunner:
            def __init__(self) -> None:
                self.sandbox = Mock()
                self.sandbox.get_work_dir.return_value = "/workspace"
            def upload_project(self, files): return len(files)
            def execute_result(self, command, cwd=None, timeout=120):
                if "pip install" in command:
                    return Mock(command=command, exit_code=1, output="ERROR: no matching distribution", passed=False)
                return Mock(command=command, exit_code=0, output="ok", passed=True)

        class FakeSession:
            def __enter__(self): return FakeRunner()
            def __exit__(self, exc_type, exc, tb): return False

        with patch("app.runtime_verification.sandbox_session", return_value=FakeSession()):
            result = verify_frontend_build(_candidate_files(broken=False))
        self.assertFalse(result["passed"])
        self.assertEqual(result["failure_category"], "install_failure")
        self.assertFalse(next(check for check in result["checks"] if check["name"] == "python_dependencies")["passed"])

    def test_backend_import_failure_is_classified(self) -> None:
        class FakeRunner:
            def __init__(self) -> None:
                self.sandbox = Mock()
                self.sandbox.get_work_dir.return_value = "/workspace"
            def upload_project(self, files): return len(files)
            def execute_result(self, command, cwd=None, timeout=120):
                if "import app.main" in command:
                    return Mock(command=command, exit_code=1, output="ModuleNotFoundError: No module named 'fastapi'", passed=False)
                return Mock(command=command, exit_code=0, output="ok", passed=True)

        class FakeSession:
            def __enter__(self): return FakeRunner()
            def __exit__(self, exc_type, exc, tb): return False

        with patch("app.runtime_verification.sandbox_session", return_value=FakeSession()):
            result = verify_frontend_build(_candidate_files(broken=False))
        self.assertFalse(result["passed"])
        self.assertEqual(result["failure_category"], "build_failure")
        self.assertFalse(next(check for check in result["checks"] if check["name"] == "backend_import")["passed"])

    def test_backend_test_failure_is_classified(self) -> None:
        class FakeRunner:
            def __init__(self) -> None:
                self.sandbox = Mock()
                self.sandbox.get_work_dir.return_value = "/workspace"
            def upload_project(self, files): return len(files)
            def execute_result(self, command, cwd=None, timeout=120):
                if "pytest -q" in command:
                    return Mock(command=command, exit_code=1, output="FAILED tests/test_api.py", passed=False)
                return Mock(command=command, exit_code=0, output="ok", passed=True)

        class FakeSession:
            def __enter__(self): return FakeRunner()
            def __exit__(self, exc_type, exc, tb): return False

        with patch("app.runtime_verification.sandbox_session", return_value=FakeSession()):
            result = verify_frontend_build(_candidate_files(broken=False))
        self.assertFalse(result["passed"])
        self.assertEqual(result["failure_category"], "test_failure")
        self.assertFalse(next(check for check in result["checks"] if check["name"] == "backend_tests")["passed"])

    def test_unapproved_backend_dependency_skips_daytona(self) -> None:
        files = _candidate_files(broken=False)
        for index, file in enumerate(files):
            if file["path"] == "backend/requirements.txt":
                files[index] = {"path": file["path"], "content": "requests>=2.0\n"}
        with patch("app.runtime_verification.sandbox_session") as session:
            result = verify_frontend_build(files)
        self.assertEqual(result["failure_category"], "policy_failure")
        session.assert_not_called()


class SandboxCleanupTests(unittest.TestCase):
    def test_context_manager_cleans_up_on_failure(self) -> None:
        runner = Mock()
        runner.create.return_value = "sbx-1"
        with patch("app.sandbox.DaytonaSandbox", return_value=runner):
            with self.assertRaises(RuntimeError):
                with sandbox_session():
                    raise RuntimeError("boom")
        runner.create.assert_called_once()
        runner.cleanup.assert_called_once()


class GraphRuntimeIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_static_failure_skips_daytona(self) -> None:
        calls = {"n": 0}
        def runtime(files):
            calls["n"] += 1
            return {"profile":"daytona_frontend_build","passed":True,"failure_category":None,"checks":[]}
        graph = build_graph(RuntimeModel(), _no_progress, 1, MemorySaver(), runtime_verifier=runtime)
        state = _base_state()
        state["prompt"] = "Build a task tracker"
        # force static failure by making generator output invalid through model? easier: patch verify_candidate
        with patch("app.graph.verify_candidate", return_value={"profile":"static_only","passed":False,"checks":[{"name":"python_syntax","passed":False,"detail":"bad"}],"acceptance_checks":[],"runtime_build":"not_run","database_persistence":"not_run","warning":"w"}):
            result = await graph.ainvoke(state, config={"configurable": {"thread_id": "t-static"}})
        self.assertEqual(calls["n"], 0)
        self.assertIn(result["status"], {"awaiting_plan", "failed", "repairing"})

    async def test_runtime_build_failure_routes_to_debugger_then_passes(self) -> None:
        calls = {"n": 0}
        def runtime(files):
            calls["n"] += 1
            broken = any("{{ broken }}" in f["content"] for f in files if f["path"] == "frontend/src/App.vue")
            if broken:
                return {"profile":"daytona_frontend_build","passed":False,"failure_category":"build_failure","checks":[{"name":"runtime_policy","passed":True,"detail":"ok"},{"name":"npm_install","passed":True,"detail":"ok"},{"name":"frontend_build","passed":False,"detail":"src/App.vue:1:1 error"}]}
            return {"profile":"daytona_frontend_build","passed":True,"failure_category":None,"checks":[{"name":"runtime_policy","passed":True,"detail":"ok"},{"name":"npm_install","passed":True,"detail":"ok"},{"name":"frontend_build","passed":True,"detail":"ok"}]}

        model = RuntimeModel()
        graph = build_graph(model, _no_progress, 1, MemorySaver(), runtime_verifier=runtime)
        config = {"configurable": {"thread_id": "t-repair"}}
        first = await graph.ainvoke(_base_state(), config=config)
        self.assertEqual(first["status"], "awaiting_plan")
        resumed = await graph.ainvoke(Command(resume={"approved": True}), config=config)
        self.assertEqual(resumed["status"], "awaiting_review")
        self.assertEqual(model.debug_calls, 1)
        self.assertGreaterEqual(calls["n"], 2)
        self.assertEqual(model.debug_contexts[0]["failure_category"], "build_failure")
        self.assertEqual(model.debug_contexts[0]["failed_check_names"], ["frontend_build"])
        self.assertIn("src/App.vue:1:1 error", model.debug_contexts[0]["runtime_diagnostics"][0])
        # Compiler output uses the sandbox-relative path; debugger context maps it
        # back to the generated candidate path.
        self.assertIn("frontend/src/App.vue", model.debug_contexts[0]["relevant_candidate_files"])
        self.assertEqual(resumed["verification"]["failure_category"], None)
        self.assertTrue(resumed["verification"]["passed"])

    async def test_install_failure_routes_to_debugger_then_passes(self) -> None:
        def runtime(files):
            broken = any("{{ broken }}" in f["content"] for f in files if f["path"] == "frontend/src/App.vue")
            if broken:
                return {"profile":"daytona_frontend_build","passed":False,"failure_category":"install_failure","checks":[{"name":"runtime_policy","passed":True,"detail":"ok"},{"name":"npm_install","passed":False,"detail":"npm ERR! missing dependency"}]}
            return {"profile":"daytona_frontend_build","passed":True,"failure_category":None,"checks":[{"name":"npm_install","passed":True,"detail":"ok"}]}

        model = RuntimeModel()
        graph = build_graph(model, _no_progress, 1, MemorySaver(), runtime_verifier=runtime)
        config = {"configurable": {"thread_id": "t-install"}}
        await graph.ainvoke(_base_state(), config=config)
        result = await graph.ainvoke(Command(resume={"approved": True}), config=config)
        self.assertEqual(result["status"], "awaiting_review")
        self.assertEqual(model.debug_calls, 1)
        self.assertEqual(model.debug_contexts[0]["failure_category"], "install_failure")

    async def test_infrastructure_failure_does_not_consume_repair(self) -> None:
        def runtime(files):
            return {"profile":"daytona_frontend_build","passed":False,"failure_category":"infrastructure_failure","checks":[{"name":"runtime_policy","passed":True,"detail":"ok"},{"name":"runtime_infrastructure","passed":False,"detail":"RuntimeError: daytona down"}]}
        model = RuntimeModel()
        graph = build_graph(model, _no_progress, 2, MemorySaver(), runtime_verifier=runtime)
        config = {"configurable": {"thread_id": "t-infra"}}
        await graph.ainvoke(_base_state(), config=config)
        result = await graph.ainvoke(Command(resume={"approved": True}), config=config)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_category"], "infrastructure_failure")
        self.assertEqual(result.get("repair_count", 0), 0)
        self.assertEqual(model.test_calls, 0)
        self.assertFalse(
            {"testing", "debugging", "code_quality"}.intersection(model.roles)
        )

    async def test_repair_budget_is_enforced(self) -> None:
        def runtime(files):
            return {"profile":"daytona_frontend_build","passed":False,"failure_category":"build_failure","checks":[{"name":"runtime_policy","passed":True,"detail":"ok"},{"name":"npm_install","passed":True,"detail":"ok"},{"name":"frontend_build","passed":False,"detail":"broken"}]}
        model = RuntimeModel()
        graph = build_graph(model, _no_progress, 1, MemorySaver(), runtime_verifier=runtime)
        config = {"configurable": {"thread_id": "t-budget"}}
        await graph.ainvoke(_base_state(), config=config)
        result = await graph.ainvoke(Command(resume={"approved": True}), config=config)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_category"], "build_failure")
        self.assertEqual(result.get("repair_count"), 1)

    async def test_blocking_quality_finding_does_not_fail_pipeline(self) -> None:
        class BlockingQualityModel(RuntimeModel):
            async def generate(self, role, instructions, context, schema):
                if schema is QualityReview:
                    return schema.model_validate(
                        {
                            "summary": "One advisory risk noted.",
                            "findings": [
                                {
                                    "severity": "blocking",
                                    "path": "frontend/src/App.vue",
                                    "line": 1,
                                    "finding": "Review the generated markup.",
                                }
                            ],
                        }
                    )
                return await super().generate(role, instructions, context, schema)

        def runtime(files):
            return {
                "profile": "daytona_frontend_build",
                "passed": True,
                "failure_category": None,
                "checks": [{"name": "frontend_build", "passed": True, "detail": "ok"}],
            }

        model = BlockingQualityModel()
        graph = build_graph(model, _no_progress, 1, MemorySaver(), runtime_verifier=runtime)
        config = {"configurable": {"thread_id": "t-quality"}}
        await graph.ainvoke(_base_state(), config=config)
        result = await graph.ainvoke(Command(resume={"approved": True}), config=config)
        self.assertEqual(result["status"], "awaiting_review")
        self.assertEqual(result["repair_count"], 0)
        self.assertEqual(result["quality_review"]["findings"][0]["severity"], "warning")

    async def test_quality_model_error_does_not_fail_pipeline(self) -> None:
        class FailingQualityModel(RuntimeModel):
            async def generate(self, role, instructions, context, schema):
                if schema is QualityReview:
                    raise RuntimeError("malformed quality review")
                return await super().generate(role, instructions, context, schema)

        def runtime(files):
            return {
                "profile": "daytona_frontend_build",
                "passed": True,
                "failure_category": None,
                "checks": [{"name": "frontend_build", "passed": True, "detail": "ok"}],
            }

        graph = build_graph(FailingQualityModel(), _no_progress, 1, MemorySaver(), runtime_verifier=runtime)
        config = {"configurable": {"thread_id": "t-quality-error"}}
        await graph.ainvoke(_base_state(), config=config)
        result = await graph.ainvoke(Command(resume={"approved": True}), config=config)
        self.assertEqual(result["status"], "awaiting_review")
        self.assertEqual(result["quality_review"]["findings"], [])
        self.assertIn("warning", result["quality_review"])

    async def test_testing_agent_failure_does_not_discard_real_verification(self) -> None:
        class FailingTestingModel(RuntimeModel):
            async def generate(self, role, instructions, context, schema):
                if schema is TestAgentOutput:
                    raise ModelServiceError("invalid test-agent output")
                return await super().generate(role, instructions, context, schema)

        def runtime(files):
            return {
                "profile": "daytona_frontend_build",
                "passed": True,
                "failure_category": None,
                "checks": [{"name": "backend_tests", "passed": True, "detail": "2 passed"}],
            }

        graph = build_graph(
            FailingTestingModel(),
            _no_progress,
            1,
            MemorySaver(),
            runtime_verifier=runtime,
        )
        config = {"configurable": {"thread_id": "t-testing-fallback"}}
        await graph.ainvoke(_base_state(), config=config)
        result = await graph.ainvoke(Command(resume={"approved": True}), config=config)
        self.assertEqual(result["status"], "awaiting_review")
        self.assertTrue(result["verification"]["passed"])
        self.assertTrue(result["verification"]["agent_warnings"])
        self.assertEqual(
            result["manual_checks"][0]["action"],
            "Complete the primary workflow in the preview and refresh the page.",
        )

    async def test_debugger_failure_is_reported_without_marking_candidate_verified(self) -> None:
        class FailingDebuggerModel(RuntimeModel):
            async def generate(self, role, instructions, context, schema):
                if role == "debugging":
                    raise ModelServiceError("invalid repair output")
                return await super().generate(role, instructions, context, schema)

        def runtime(files):
            return {
                "profile": "daytona_frontend_build",
                "passed": False,
                "failure_category": "build_failure",
                "checks": [{"name": "frontend_build", "passed": False, "detail": "broken"}],
            }

        graph = build_graph(
            FailingDebuggerModel(),
            _no_progress,
            1,
            MemorySaver(),
            runtime_verifier=runtime,
        )
        config = {"configurable": {"thread_id": "t-debugger-failure"}}
        await graph.ainvoke(_base_state(), config=config)
        result = await graph.ainvoke(Command(resume={"approved": True}), config=config)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_category"], "debugger_failure")
        self.assertFalse(result["verification"]["passed"])

    async def test_policy_failure_routes_to_repair_not_infra_stop(self) -> None:
        def runtime(files):
            return {"profile":"daytona_frontend_build","passed":False,"failure_category":"policy_failure","checks":[{"name":"runtime_policy","passed":False,"detail":"bad manifest"}]}
        model = RuntimeModel()
        graph = build_graph(model, _no_progress, 1, MemorySaver(), runtime_verifier=runtime)
        config = {"configurable": {"thread_id": "t-policy"}}
        await graph.ainvoke(_base_state(), config=config)
        result = await graph.ainvoke(Command(resume={"approved": True}), config=config)
        # policy failure is repairable by graph policy (debugger may fix manifest); budget applies
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_category"], "policy_failure")
        self.assertEqual(result.get("repair_count"), 1)

    async def test_runtime_verifier_runs_off_event_loop_thread(self) -> None:
        main_thread = threading.current_thread().name
        seen = {}
        def runtime(files):
            seen["thread"] = threading.current_thread().name
            return {"profile":"daytona_frontend_build","passed":True,"failure_category":None,"checks":[{"name":"frontend_build","passed":True,"detail":"ok"}]}
        graph = build_graph(RuntimeModel(), _no_progress, 1, MemorySaver(), runtime_verifier=runtime)
        config = {"configurable": {"thread_id": "t-thread"}}
        await graph.ainvoke(_base_state(), config=config)
        await graph.ainvoke(Command(resume={"approved": True}), config=config)
        self.assertTrue(seen["thread"])
        self.assertNotEqual(seen["thread"], main_thread)


class ApiRuntimeStatusTests(unittest.TestCase):
    def test_api_exposes_runtime_failure_category(self) -> None:
        def runtime(files):
            return {"profile":"daytona_frontend_build","passed":False,"failure_category":"infrastructure_failure","checks":[{"name":"runtime_infrastructure","passed":False,"detail":"down"}]}
        with tempfile.TemporaryDirectory() as directory:
            app = create_app(Settings(state_dir=Path(directory)), RuntimeModel(), runtime_verifier=runtime)
            from fastapi.testclient import TestClient
            with TestClient(app) as client:
                created = client.post('/v1/runs', headers={'Idempotency-Key':'k-12345678'}, json={"project_id":"p","base_revision":"r","prompt":"Build a simple task tracker with create and list actions."})
                run_id = created.json()['run_id']
                # wait for awaiting_plan
                for _ in range(100):
                    run = client.get(f'/v1/runs/{run_id}').json()
                    if run['status'] == 'awaiting_plan':
                        break
                    time.sleep(0.05)
                client.post(f'/v1/runs/{run_id}/plan-approval', json={'approved':True})
                for _ in range(100):
                    run = client.get(f'/v1/runs/{run_id}').json()
                    if run['status'] == 'failed':
                        break
                    time.sleep(0.05)
                self.assertEqual(run['status'], 'failed')
                self.assertEqual(run['state']['error_category'], 'infrastructure_failure')
                self.assertEqual(run['state']['verification']['failure_category'], 'infrastructure_failure')

    def test_api_lists_runs_for_preview_auto_load(self) -> None:
        def runtime(files):
            return {"profile":"daytona_frontend_build","passed":True,"failure_category":None,"checks":[{"name":"frontend_build","passed":True,"detail":"ok"}]}
        with tempfile.TemporaryDirectory() as directory:
            app = create_app(Settings(state_dir=Path(directory)), RuntimeModel(), runtime_verifier=runtime)
            from fastapi.testclient import TestClient
            from app.store import RunStore
            store = RunStore(Path(directory) / "orchestrator.sqlite3")
            store.create_run(
                "manual-preview-run",
                "p",
                "r",
                {},
                {
                    "status": "queued",
                    "verification": {"passed": True},
                    "preview": {"status": "running", "port": 5173},
                },
                "k-manual-001",
            )
            store.update_run(
                "manual-preview-run",
                "approved",
                {
                    "status": "approved",
                    "verification": {"passed": True},
                    "preview": {"status": "running", "port": 5173},
                },
            )
            with TestClient(app) as client:
                runs = client.get('/v1/runs').json()
            summary = next(item for item in runs if item["run_id"] == "manual-preview-run")
            self.assertEqual(summary["status"], "approved")
            self.assertTrue(summary["verification_passed"])
            self.assertEqual(summary["preview_status"], "running")


class ModelOutputNormalizationTests(unittest.TestCase):
    def test_markdown_fences_are_stripped(self) -> None:
        self.assertEqual(
            _strip_code_fence("```js\ncreateApp(App).mount('#app');\n```"),
            "createApp(App).mount('#app');",
        )
        self.assertEqual(
            _strip_code_fence("```\nfastapi>=0.115\n```\n"),
            "fastapi>=0.115",
        )
        self.assertEqual(_strip_code_fence("plain file"), "plain file")

    def test_prompts_state_policy_requirements(self) -> None:
        for required in (
            "backend/app/main.py",
            "backend/app/schemas.py",
            "backend/tests/test_api.py",
            "build",
            "psycopg",
        ):
            self.assertIn(required, GENERATOR)
        for required in (
            "required_missing_paths",
            "tortoise-orm",
            "Markdown fences",
            "postgresql+psycopg://",
            "Base.metadata.create_all",
        ):
            self.assertIn(required, DEBUGGER)

    def test_generated_backend_import_errors_are_normalized(self) -> None:
        main = """from fastapi import FastAPI, HTTPException
from sqlalchemy import create_engine, Column, Integer
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
DATABASE_URL = "postgresql://user:password@localhost/dbname"
engine = create_engine(DATABASE_URL)
SessionLocal = sessionmaker(bind=engine)
Base = declarative_base()
class Task(Base):
    __tablename__ = "tasks"
    id = Column(Integer, primary_key=True)
Base.metadata.create_all(bind=engine)
def get_db():
    db = SessionLocal()
    return db
@app.get("/tasks")
def read_tasks(db: Session = Depends(get_db)):
    return db.query(Task).all()
@app.post("/tasks")
def create_task(task: TaskCreate, db: Session = Depends(get_db)):
    return task
"""
        schemas = "from pydantic import BaseModel\nclass TaskCreate(BaseModel):\n    title: str\n"
        normalized = _normalize_backend_main(main, schemas)
        self.assertIn("postgresql+psycopg://", normalized)
        self.assertNotIn("Base.metadata.create_all", normalized)
        self.assertIn("from fastapi import Depends", normalized)
        self.assertIn("from sqlalchemy.orm import Session", normalized)
        self.assertIn("from app.schemas import TaskCreate", normalized)
        compile(normalized, "<normalized>", "exec")
