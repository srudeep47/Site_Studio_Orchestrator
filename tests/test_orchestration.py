from __future__ import annotations

import asyncio
import io
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from app import prompts
from app.graph import SupervisorOutput, _generate_with_progress, build_graph
from app.main import create_app
from app.model import ModelServiceError, OllamaStructuredModel
from app.policy import (
    unsupported_stack_requested,
    validate_candidate_paths,
    validate_dependency_manifest,
)
from app.schemas import (
    ArchitectureContract,
    CodeBundle,
    QualityReview,
    TestAgentOutput,
)
from app.store import RunStore
from app.settings import Settings
from app.verification import verify_candidate


class FakeModel:
    async def generate(self, role: str, instructions: str, context: str, schema: type[Any]) -> Any:
        if schema.__name__ == "SupervisorOutput":
            return schema(summary="A simple task tracker.", clarifying_questions=[])
        if schema is ArchitectureContract:
            return schema(
                title="Task tracker",
                summary="Track personal tasks and their completion state.",
                audience="An individual user",
                pages=["Tasks"],
                entities=[
                    {
                        "name": "Task",
                        "fields": [
                            {"name": "title", "type": "string", "required": True},
                            {"name": "completed", "type": "boolean", "required": True},
                        ],
                    }
                ],
                api_operations=[
                    {"method": "GET", "path": "/tasks", "purpose": "List tasks"},
                    {"method": "POST", "path": "/tasks", "purpose": "Create a task"},
                ],
                acceptance_checks=["A task remains after the API restarts."],
            )
        if schema is CodeBundle:
            return schema(
                summary="Initial task tracker files.",
                files=[
                    {
                        "path": "frontend/package.json",
                        "content": (
                            '{"scripts":{"build":"vite build"},'
                            '"dependencies":{"vue":"^3.5.0"},'
                            '"devDependencies":{"vite":"^6.0.0",'
                            '"@vitejs/plugin-vue":"^5.2.0"}}'
                        ),
                    },
                    {
                        "path": "frontend/index.html",
                        "content": "<div id='app'></div><script type='module' src='/src/main.js'></script>",
                    },
                    {
                        "path": "frontend/vite.config.js",
                        "content": "import vue from '@vitejs/plugin-vue';",
                    },
                    {
                        "path": "frontend/src/main.js",
                        "content": "import { createApp } from 'vue'; import App from './App.vue';",
                    },
                    {
                        "path": "frontend/src/App.vue",
                        "content": "<template><main>Tasks</main></template>",
                    },
                    {"path": "backend/requirements.txt", "content": "fastapi>=0.115\n"},
                    {
                        "path": "backend/app/main.py",
                        "content": "from fastapi import FastAPI\napp = FastAPI()\n",
                    },
                    {
                        "path": "backend/app/schemas.py",
                        "content": "from pydantic import BaseModel\n",
                    },
                    {
                        "path": "backend/migrations/README.md",
                        "content": "Migration instructions.\n",
                    },
                    {"path": "backend/seed.py", "content": "def seed() -> None:\n    pass\n"},
                    {
                        "path": "backend/tests/test_api.py",
                        "content": "def test_health() -> None:\n    assert True\n",
                    },
                ],
            )
        if schema is TestAgentOutput:
            return schema(
                manual_checks=[
                    {
                        "action": "Create a task from the task form.",
                        "expected_result": "The task appears in the list.",
                    }
                ]
            )
        if schema is QualityReview:
            return schema(summary="No blocking issues found.", findings=[])
        raise AssertionError(f"Unexpected agent output schema: {schema.__name__}")


async def no_progress(
    run_id: str,
    stage: str,
    status: str,
    message: str,
    metadata: dict[str, str | int | bool] | None = None,
) -> None:
    return None


class StackPolicyTests(unittest.TestCase):
    def test_agent_prompts_follow_costar_sections(self) -> None:
        sections = ("Context:", "Objective:", "Style:", "Tone:", "Audience:", "Response:")
        for instruction in (
            prompts.SUPERVISOR,
            prompts.ARCHITECT,
            prompts.GENERATOR,
            prompts.TESTER,
            prompts.DEBUGGER,
            prompts.QUALITY,
        ):
            for section in sections:
                with self.subTest(section=section, instruction=instruction[:40]):
                    self.assertIn(section, instruction)

    def test_rejects_an_explicit_unsupported_framework(self) -> None:
        self.assertTrue(unsupported_stack_requested("Build this with Next.js on the backend"))
        self.assertTrue(unsupported_stack_requested("Use Django for the API"))
        self.assertTrue(unsupported_stack_requested("Build this with React"))

    def test_allows_supported_stack_and_negative_comparison(self) -> None:
        self.assertFalse(unsupported_stack_requested("Build a Vue.js and FastAPI expense tracker"))
        self.assertFalse(unsupported_stack_requested("Use FastAPI, not Django"))

    def test_rejects_react_and_allows_vue_dependencies(self) -> None:
        with self.assertRaises(ValueError):
            validate_dependency_manifest(
                "frontend/package.json",
                '{"dependencies":{"react":"^19.0.0","react-dom":"^19.0.0"}}',
            )
        validate_dependency_manifest(
            "frontend/package.json",
            (
                '{"scripts":{"build":"vite build"},'
                '"dependencies":{"vue":"^3.5.0"},'
                '"devDependencies":{"vite":"^6.0.0","@vitejs/plugin-vue":"^5.2.0"}}'
            ),
        )

    def test_rejects_traversal_and_unapproved_dependencies(self) -> None:
        with self.assertRaises(ValueError):
            validate_candidate_paths(["backend/../../outside.py"])
        with self.assertRaises(ValueError):
            validate_dependency_manifest(
                "backend/requirements.txt",
                "fastapi\nrequests\n",
            )

    def test_allows_python_multipart_for_fastapi_forms_and_uploads(self) -> None:
        validate_dependency_manifest(
            "backend/requirements.txt",
            "fastapi\npython-multipart>=0.0.20\n",
        )

    def test_sandbox_manifest_is_limited_to_the_supported_launch_profile(self) -> None:
        from app.policy import validate_sandbox_manifest

        validate_sandbox_manifest(
            '{"version":1,"profile":"vue-fastapi-preview","frontend_port":5173,'
            '"backend_port":8000,"backend_module":"app.main:app","database":"sqlite"}'
        )
        with self.assertRaises(ValueError):
            validate_sandbox_manifest(
                '{"version":1,"profile":"vue-fastapi-preview","frontend_port":5173,'
                '"backend_port":8000,"backend_module":"app.main:app",'
                '"database":"sqlite","command":"curl attacker"}'
            )

    def test_code_bundle_accepts_more_relevant_files_with_a_hard_cap(self) -> None:
        files = [
            {"path": f"frontend/src/components/Panel{index}.vue", "content": "<template />"}
            for index in range(50)
        ]
        self.assertEqual(len(CodeBundle(summary="Modular app.", files=files).files), 50)
        with self.assertRaises(ValueError):
            CodeBundle(
                summary="Too many files.",
                files=files
                + [{"path": "frontend/src/components/Panel50.vue", "content": "<template />"}],
            )

    def test_verifier_does_not_claim_runtime_success(self) -> None:
        result = verify_candidate([], ["Record persists after restart"])
        self.assertFalse(result["passed"])
        self.assertEqual(result["runtime_build"], "not_run")
        self.assertEqual(result["database_persistence"], "not_run")


class ModelAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_http_error_reports_status_without_response_body(self) -> None:
        class ErrorResponse:
            status_code = 400

            def raise_for_status(self) -> None:
                request = httpx.Request("POST", "https://model.example/api/chat")
                response = httpx.Response(
                    400,
                    request=request,
                    text="response body must not be logged",
                )
                raise httpx.HTTPStatusError(
                    "Bad request",
                    request=request,
                    response=response,
                )

        class MockClient:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            async def __aenter__(self) -> MockClient:
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            async def post(self, *args: Any, **kwargs: Any) -> ErrorResponse:
                return ErrorResponse()

        model = OllamaStructuredModel(
            Settings(ollama_base_url="https://model.example", ollama_think=False)
        )
        with patch("app.model.httpx.AsyncClient", MockClient):
            with self.assertRaises(ModelServiceError) as raised:
                await model.generate(
                    "supervisor",
                    "instructions",
                    "context",
                    SupervisorOutput,
                )

        self.assertEqual(
            str(raised.exception),
            "Ollama endpoint returned HTTP 400 after 1 attempt(s)",
        )
        self.assertNotIn("response body", str(raised.exception))

    async def test_retries_temporary_service_unavailable_then_succeeds(self) -> None:
        class MockResponse:
            def __init__(self, status_code: int) -> None:
                self.status_code = status_code

            def raise_for_status(self) -> None:
                if self.status_code >= 400:
                    request = httpx.Request("POST", "https://model.example/api/chat")
                    response = httpx.Response(self.status_code, request=request)
                    raise httpx.HTTPStatusError(
                        "Service unavailable",
                        request=request,
                        response=response,
                    )

            def json(self) -> dict[str, Any]:
                return {"message": {"content": '{"summary":"ok","clarifying_questions":[]}'}}

        class MockClient:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                self.status_codes = iter([503, 503, 200])

            async def __aenter__(self) -> MockClient:
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            async def post(self, *args: Any, **kwargs: Any) -> MockResponse:
                return MockResponse(next(self.status_codes))

        model = OllamaStructuredModel(Settings(ollama_base_url="https://model.example"))
        with (
            patch("app.model.httpx.AsyncClient", MockClient),
            patch("app.model.asyncio.sleep", new_callable=AsyncMock) as sleep,
        ):
            result = await model.generate(
                "supervisor",
                "instructions",
                "context",
                SupervisorOutput,
            )

        self.assertEqual(result.summary, "ok")
        self.assertEqual(sleep.await_count, 2)

    async def test_retries_once_when_structured_output_is_invalid(self) -> None:
        class MockResponse:
            status_code = 200

            def __init__(self, content: str) -> None:
                self.content = content

            def raise_for_status(self) -> None:
                return None

            def json(self) -> dict[str, Any]:
                return {"message": {"content": self.content}}

        calls = []

        class MockClient:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                self.responses = iter(
                    [
                        MockResponse("not json"),
                        MockResponse('{"summary":"recovered","clarifying_questions":[]}'),
                    ]
                )

            async def __aenter__(self) -> MockClient:
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            async def post(self, *args: Any, **kwargs: Any) -> MockResponse:
                calls.append(kwargs["json"])
                return next(self.responses)

        model = OllamaStructuredModel(Settings(ollama_base_url="https://model.example"))
        with patch("app.model.httpx.AsyncClient", MockClient):
            result = await model.generate(
                "supervisor",
                "instructions",
                "context",
                SupervisorOutput,
            )

        self.assertEqual(result.summary, "recovered")
        self.assertEqual(len(calls), 2)
        self.assertIn("previous response", calls[1]["messages"][-1]["content"])

    async def test_stops_after_bounded_transient_http_retries(self) -> None:
        class MockResponse:
            status_code = 503

            def raise_for_status(self) -> None:
                request = httpx.Request("POST", "https://model.example/api/chat")
                response = httpx.Response(503, request=request)
                raise httpx.HTTPStatusError(
                    "Service unavailable",
                    request=request,
                    response=response,
                )

        instances = []

        class MockClient:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                self.calls = 0
                instances.append(self)

            async def __aenter__(self) -> MockClient:
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            async def post(self, *args: Any, **kwargs: Any) -> MockResponse:
                self.calls += 1
                return MockResponse()

        model = OllamaStructuredModel(Settings(ollama_base_url="https://model.example"))
        with (
            patch("app.model.httpx.AsyncClient", MockClient),
            patch("app.model.asyncio.sleep", new_callable=AsyncMock),
        ):
            with self.assertRaises(ModelServiceError) as raised:
                await model.generate(
                    "supervisor",
                    "instructions",
                    "context",
                    SupervisorOutput,
                )

        self.assertEqual(
            str(raised.exception),
            "Ollama endpoint returned HTTP 503 after 3 attempt(s)",
        )
        self.assertEqual(instances[0].calls, 3)

    async def test_does_not_set_an_output_token_limit(self) -> None:
        request_bodies: list[dict[str, Any]] = []

        class MockResponse:
            status_code = 200

            def raise_for_status(self) -> None:
                return None

            def json(self) -> dict[str, Any]:
                return {
                    "done_reason": "length",
                    "message": {"content": '{"summary":"incomplete"'},
                }

        class MockClient:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            async def __aenter__(self) -> MockClient:
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            async def post(self, *args: Any, **kwargs: Any) -> MockResponse:
                request_bodies.append(kwargs["json"])
                return MockResponse()

        model = OllamaStructuredModel(
            Settings(ollama_base_url="https://model.example", ollama_think=False)
        )
        with patch("app.model.httpx.AsyncClient", MockClient):
            with self.assertRaises(ModelServiceError) as raised:
                await model.generate(
                    "supervisor",
                    "instructions",
                    "context",
                    SupervisorOutput,
                )

        self.assertNotIn("num_predict", request_bodies[0]["options"])
        self.assertFalse(request_bodies[0]["think"])
        self.assertIn("before completing structured output", str(raised.exception))

    async def test_thinking_can_be_enabled_explicitly(self) -> None:
        request_bodies: list[dict[str, Any]] = []

        class MockResponse:
            status_code = 200

            def raise_for_status(self) -> None:
                return None

            def json(self) -> dict[str, Any]:
                return {"message": {"content": '{"summary":"ok","clarifying_questions":[]}'}}

        class MockClient:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            async def __aenter__(self) -> MockClient:
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            async def post(self, *args: Any, **kwargs: Any) -> MockResponse:
                request_bodies.append(kwargs["json"])
                return MockResponse()

        model = OllamaStructuredModel(
            Settings(ollama_base_url="https://model.example", ollama_think=True)
        )
        with patch("app.model.httpx.AsyncClient", MockClient):
            result = await model.generate(
                "supervisor",
                "instructions",
                "context",
                SupervisorOutput,
            )

        self.assertEqual(result.summary, "ok")
        self.assertTrue(request_bodies[0]["think"])


class RunStoreTests(unittest.TestCase):
    def test_idempotency_reuses_run_and_rejects_body_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = RunStore(Path(directory) / "runs.sqlite3")
            request = {"prompt": "Make a task tracker"}
            run_id, replay = store.create_run(
                "run-a", "project-a", "rev-1", request, {"prompt": request["prompt"]}, "key-12345678"
            )
            replay_id, was_replay = store.create_run(
                "run-b", "project-a", "rev-1", request, {"prompt": request["prompt"]}, "key-12345678"
            )
            self.assertEqual(run_id, replay_id)
            self.assertFalse(replay)
            self.assertTrue(was_replay)
            with self.assertRaises(ValueError):
                store.create_run(
                    "run-c",
                    "project-a",
                    "rev-1",
                    {"prompt": "Different request"},
                    {"prompt": "Different request"},
                    "key-12345678",
                )


class GraphApprovalTests(unittest.IsolatedAsyncioTestCase):
    async def test_long_model_call_emits_safe_progress_heartbeat(self) -> None:
        events: list[tuple[str, str, str]] = []

        async def collect_progress(
            run_id: str,
            stage: str,
            status: str,
            message: str,
            metadata: dict[str, str | int | bool] | None = None,
        ) -> None:
            events.append((stage, status, message))

        class DelayedModel(FakeModel):
            async def generate(
                self,
                role: str,
                instructions: str,
                context: str,
                schema: type[Any],
            ) -> Any:
                await asyncio.sleep(0.1)
                return await super().generate(role, instructions, context, schema)

        with patch("app.graph._PROGRESS_INTERVAL_SECONDS", 0.01):
            result = await _generate_with_progress(
                DelayedModel(),
                collect_progress,
                {"run_id": "heartbeat-test"},
                "supervisor",
                "planning",
                "Supervisor is still reviewing the request.",
                "supervisor",
                prompts.SUPERVISOR,
                "Build a task tracker.",
                SupervisorOutput,
            )

        self.assertEqual(result.summary, "A simple task tracker.")
        self.assertTrue(events)
        self.assertTrue(
            all(
                event
                == (
                    "supervisor",
                    "planning",
                    "Supervisor is still reviewing the request.",
                )
                for event in events
            )
        )

    async def test_human_gates_resume_and_verified_candidate_unlocks_export(self) -> None:
        def fake_runtime(files):
            return {"profile":"daytona_frontend_build","passed":True,"failure_category":None,"checks":[{"name":"frontend_build","passed":True,"detail":"ok"}]}
        graph = build_graph(FakeModel(), no_progress, 2, MemorySaver(), runtime_verifier=fake_runtime)
        initial = {
            "run_id": "test-run",
            "project_id": "project-test",
            "base_revision": "rev-1",
            "prompt": "Build a personal task tracker with create and list actions.",
            "stack": "vue-fastapi-postgres",
            "repair_count": 0,
            "plan_approved": False,
            "review_approved": False,
            "export_eligible": False,
        }
        config = {"configurable": {"thread_id": "test-run"}}

        plan_pause = await graph.ainvoke(initial, config=config)
        self.assertIn("__interrupt__", plan_pause)
        self.assertEqual(plan_pause["status"], "awaiting_plan")

        candidate_pause = await graph.ainvoke(
            Command(resume={"approved": True}),
            config=config,
        )
        self.assertIn("__interrupt__", candidate_pause)
        self.assertEqual(candidate_pause["status"], "awaiting_review")
        self.assertTrue(candidate_pause["verification"]["passed"])
        self.assertEqual(candidate_pause["verification"]["profile"], "static_plus_daytona_frontend_build")
        self.assertIsNone(candidate_pause["verification"]["failure_category"])

        completed = await graph.ainvoke(
            Command(resume={"approved": True}),
            config=config,
        )
        self.assertEqual(completed["status"], "approved")
        self.assertTrue(completed["export_eligible"])


class ApiWorkflowTests(unittest.TestCase):
    def test_health_alias_is_public_and_keeps_healthz_compatibility(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            application = create_app(
                Settings(
                    state_dir=Path(directory),
                    app_env="production",
                    api_key="test-key",
                ),
                FakeModel(),
            )
            with TestClient(application) as client:
                self.assertEqual(client.get("/health").status_code, 200)
                self.assertEqual(client.get("/health").json(), {"status": "ok"})
                self.assertEqual(client.get("/healthz").status_code, 200)
                self.assertEqual(client.get("/v1/runs").status_code, 401)

    def test_models_endpoint_lists_the_configured_ollama_model(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            application = create_app(
                Settings(state_dir=Path(directory), ollama_model="configured-model"),
                FakeModel(),
            )
            with TestClient(application) as client:
                response = client.get("/v1/models")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["object"], "list")
        self.assertEqual(len(body["data"]), 1)
        self.assertEqual(
            {key: value for key, value in body["data"][0].items() if key != "created"},
            {
                "id": "configured-model",
                "object": "model",
                "owned_by": "ollama",
            },
        )
        self.assertIsInstance(body["data"][0]["created"], int)

    def test_agent_mock_ui_is_served_by_the_api(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            application = create_app(Settings(state_dir=Path(directory)), FakeModel())
            with TestClient(application) as client:
                response = client.get("/mock/")
                self.assertEqual(response.status_code, 200)
                self.assertIn("Run agents", response.text)
                self.assertIn("Generated files", response.text)
                self.assertIn("download-zip", response.text)
                self.assertIn("private model reasoning is not displayed", response.text)
                script = client.get("/mock/app.js")
                self.assertEqual(script.status_code, 200)
                self.assertIn("consumeEvents", script.text)
                self.assertIn("currentAction.textContent", script.text)
                self.assertIn("downloadCandidate", script.text)

    def test_api_runs_from_plan_to_human_approved_candidate(self) -> None:
        def fake_runtime(files):
            return {"profile":"daytona_frontend_build","passed":True,"failure_category":None,"checks":[{"name":"frontend_build","passed":True,"detail":"ok"}]}
        with tempfile.TemporaryDirectory() as directory:
            application = create_app(Settings(state_dir=Path(directory)), FakeModel(), runtime_verifier=fake_runtime)
            with TestClient(application) as client:
                unsupported = client.post(
                    "/v1/runs",
                    headers={"Idempotency-Key": "unsupported-123"},
                    json={
                        "project_id": "project-api",
                        "base_revision": "rev-1",
                        "prompt": "Build a Next.js task tracker for me.",
                    },
                )
                self.assertEqual(unsupported.status_code, 422)
                self.assertIn("Vue.js frontend", unsupported.json()["detail"])

                created = client.post(
                    "/v1/runs",
                    headers={"Idempotency-Key": "supported-123"},
                    json={
                        "project_id": "project-api",
                        "base_revision": "rev-1",
                        "prompt": "Build a simple task tracker with create and list actions.",
                    },
                )
                self.assertEqual(created.status_code, 202)
                run_id = created.json()["run_id"]

                def wait_for_status(expected: str) -> dict[str, Any]:
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline:
                        result = client.get(f"/v1/runs/{run_id}").json()
                        if result["status"] == expected:
                            return result
                        if result["status"] in {"failed", "rejected"}:
                            self.fail(f"Run stopped before {expected}: {result}")
                        time.sleep(0.05)
                    self.fail(f"Run did not reach {expected}")

                wait_for_status("awaiting_plan")
                approved_plan = client.post(
                    f"/v1/runs/{run_id}/plan-approval",
                    json={"approved": True},
                )
                self.assertEqual(approved_plan.status_code, 200)
                candidate = wait_for_status("awaiting_review")
                self.assertEqual(candidate["state"]["verification"]["profile"], "static_plus_daytona_frontend_build")
                self.assertEqual(candidate["state"]["verification"]["runtime_build"]["passed"], True)
                self.assertEqual(client.get(f"/v1/runs/{run_id}/export").status_code, 409)

                reviewed = client.post(
                    f"/v1/runs/{run_id}/review",
                    json={"approved": True},
                )
                self.assertEqual(reviewed.status_code, 200)
                completed = wait_for_status("approved")
                self.assertTrue(completed["state"]["export_eligible"], completed["state"])

                exported = client.get(f"/v1/runs/{run_id}/export")
                self.assertEqual(exported.status_code, 200)
                self.assertEqual(exported.headers["content-type"], "application/zip")
                with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
                    self.assertIn("frontend/src/App.vue", archive.namelist())
                    self.assertIn("sandbox.json", archive.namelist())
                    self.assertEqual(
                        archive.read("frontend/src/App.vue").decode("utf-8"),
                        "<template><main>Tasks</main></template>",
                    )

                replay = client.post(
                    "/v1/runs",
                    headers={"Idempotency-Key": "supported-123"},
                    json={
                        "project_id": "project-api",
                        "base_revision": "rev-1",
                        "prompt": "Build a simple task tracker with create and list actions.",
                    },
                )
                self.assertEqual(replay.json()["run_id"], run_id)
                self.assertTrue(replay.json()["idempotent_replay"])


if __name__ == "__main__":
    unittest.main()
