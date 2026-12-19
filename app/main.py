from __future__ import annotations

import asyncio
import hmac
import json
import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncGenerator, AsyncIterator, Callable, Coroutine

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from app.graph import build_graph, resume_graph
from app.model import ModelServiceError, OllamaStructuredModel
from app.policy import unsupported_stack_message, unsupported_stack_requested
from app.schemas import (
    CandidateReviewBody,
    PlanApprovalBody,
    RunAcceptedResponse,
    RunRequest,
    SUPPORTED_STACK,
)
from app.settings import Settings
from app.store import RunStore

logger = logging.getLogger("site_studio_orchestrator")
_TERMINAL_STATES = {"approved", "rejected", "failed", "cancelled"}


def _plain_state(graph_result: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in graph_result.items() if key != "__interrupt__"}


def create_app(
    settings: Settings | None = None,
    model: Any | None = None,
    store: RunStore | None = None,
) -> FastAPI:
    config = settings or Settings()
    state: dict[str, Any] = {"tasks": {}}

    async def verify_api_key(x_api_key: str | None = Header(default=None)) -> None:
        if config.api_key and not hmac.compare_digest(x_api_key or "", config.api_key):
            raise HTTPException(status_code=401, detail="Invalid or missing API key")

    async def progress(
        run_id: str,
        stage: str,
        status: str,
        message: str,
        metadata: dict[str, str | int | bool] | None = None,
    ) -> None:
        state["store"].append_event(run_id, stage, status, message, metadata)

    async def execute_initial(run_id: str, initial_state: dict[str, Any]) -> None:
        await execute_graph(run_id, initial_state=initial_state)

    async def execute_resume(run_id: str, decision: dict[str, Any]) -> None:
        await execute_graph(run_id, decision=decision)

    async def execute_graph(
        run_id: str,
        initial_state: dict[str, Any] | None = None,
        decision: dict[str, Any] | None = None,
        recover: bool = False,
    ) -> None:
        try:
            run = state["store"].get_run(run_id)
            if run is None:
                raise RuntimeError("Run record disappeared before graph execution")
            elapsed = (
                datetime.now(timezone.utc)
                - datetime.fromisoformat(run["created_at"])
            ).total_seconds()
            remaining_seconds = config.max_run_duration_seconds - elapsed
            if remaining_seconds <= 0:
                raise TimeoutError("Run time budget exhausted")
            if decision is not None:
                result = await asyncio.wait_for(
                    resume_graph(state["graph"], run_id, decision),
                    timeout=remaining_seconds,
                )
            elif recover:
                result = await asyncio.wait_for(
                    state["graph"].ainvoke(
                        None,
                        config={"configurable": {"thread_id": run_id}},
                    ),
                    timeout=remaining_seconds,
                )
            else:
                result = await asyncio.wait_for(
                    state["graph"].ainvoke(
                        initial_state,
                        config={"configurable": {"thread_id": run_id}},
                    ),
                    timeout=remaining_seconds,
                )
            result = _plain_state(result)
            run_status = result.get("status", "failed")
            state["store"].update_run(run_id, run_status, result)
            if run_status not in {"awaiting_plan", "awaiting_review"} | _TERMINAL_STATES:
                await progress(
                    run_id,
                    "run",
                    "failed",
                    "Run ended in an unexpected state and was stopped.",
                )
        except asyncio.CancelledError:
            await progress(run_id, "run", "cancelled", "Run cancellation was requested.")
            raise
        except TimeoutError:
            current = state["store"].get_run(run_id)
            run_state = current["state"] if current else {}
            run_state["error_category"] = "run_time_budget_exhausted"
            state["store"].update_run(run_id, "failed", run_state)
            await progress(run_id, "run", "failed", "Run time budget was exhausted.")
        except Exception as exc:
            if isinstance(exc, ModelServiceError):
                logger.error("Run %s failed (%s): %s", run_id, type(exc).__name__, exc)
            elif isinstance(exc, ValueError):
                logger.error("Run %s failed (ValueError): %s", run_id, exc)
            else:
                logger.error("Run %s failed (%s)", run_id, type(exc).__name__)
            current = state["store"].get_run(run_id)
            run_state = current["state"] if current else {}
            failure_message = "Run failed. Check model connectivity or service diagnostics."
            if isinstance(exc, (ModelServiceError, ValueError)):
                failure_message = str(exc)
                run_state["error_detail"] = failure_message
            run_state["error_category"] = (
                "model_unavailable" if isinstance(exc, ModelServiceError) else "orchestration_error"
            )
            state["store"].update_run(run_id, "failed", run_state)
            await progress(
                run_id,
                "run",
                "failed",
                failure_message,
            )
        finally:
            state["tasks"].pop(run_id, None)

    def launch(
        run_id: str,
        coroutine_factory: Callable[[], Coroutine[Any, Any, None]],
    ) -> None:
        current_task = state["tasks"].get(run_id)
        if current_task and not current_task.done():
            raise HTTPException(status_code=409, detail="This run is already processing")
        if len(state["tasks"]) >= config.max_runs_per_process:
            raise HTTPException(status_code=429, detail="Run capacity is currently full")
        task = asyncio.create_task(coroutine_factory())
        state["tasks"][run_id] = task

    async def launch_resume(run_id: str, decision: dict[str, Any]) -> None:
        current_task = state["tasks"].get(run_id)
        if current_task and not current_task.done():
            await current_task
        launch(run_id, lambda: execute_resume(run_id, decision))

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
        config.state_dir.mkdir(parents=True, exist_ok=True)
        if model is None:
            config.validate()
        elif config.app_env == "production" and not config.api_key:
            raise RuntimeError("API_KEY is required when APP_ENV=production")
        active_store = store or RunStore(config.database_path)
        active_model = model or OllamaStructuredModel(config)
        async with AsyncSqliteSaver.from_conn_string(str(config.checkpoint_path)) as checkpointer:
            state["store"] = active_store
            state["graph"] = build_graph(
                active_model,
                progress,
                config.max_repairs,
                checkpointer,
            )
            for recoverable in active_store.recoverable_runs():
                run_id = recoverable["run_id"]
                state["tasks"][run_id] = asyncio.create_task(
                    execute_graph(run_id, recover=True)
                )
            yield
            tasks = list(state["tasks"].values())
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    application = FastAPI(
        title="Site Studio Agent Orchestrator",
        version="0.1.0",
        description="Bounded six-agent orchestration for Vue.js + FastAPI prototypes.",
        lifespan=lifespan,
        dependencies=[Depends(verify_api_key)],
    )
    application.state.runtime = state
    application.state.settings = config
    application.mount(
        "/mock",
        StaticFiles(
            directory=Path(__file__).resolve().parent.parent / "static_mock",
            html=True,
        ),
        name="agent-mock",
    )
    
    @application.get("/healthz")
    async def healthz(response: Response) -> dict[str, str]:
        if not state.get("graph"):
            response.status_code = 503
            return {"status": "starting"}
        return {"status": "ok"}

    @application.post("/v1/runs", response_model=RunAcceptedResponse, status_code=202)
    async def create_run(
        payload: RunRequest,
        idempotency_key: str = Header(alias="Idempotency-Key", min_length=8, max_length=128),
    ) -> RunAcceptedResponse:
        if unsupported_stack_requested(payload.prompt):
            raise HTTPException(status_code=422, detail=unsupported_stack_message())
        initial_state = {
            "run_id": "",
            "project_id": payload.project_id,
            "base_revision": payload.base_revision,
            "prompt": payload.prompt,
            "stack": SUPPORTED_STACK,
            "status": "queued",
            "repair_count": 0,
            "plan_approved": False,
            "review_approved": False,
            "export_eligible": False,
        }
        run_id = str(uuid.uuid4())
        initial_state["run_id"] = run_id
        try:
            actual_run_id, replay = state["store"].create_run(
                run_id,
                payload.project_id,
                payload.base_revision,
                payload.model_dump(mode="json"),
                initial_state,
                idempotency_key,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        if not replay:
            try:
                launch(
                    actual_run_id,
                    lambda: execute_initial(actual_run_id, initial_state),
                )
            except HTTPException:
                await progress(
                    actual_run_id,
                    "run",
                    "failed",
                    "Run capacity is currently full; submit the request again with a new key.",
                )
                raise
        current = state["store"].get_run(actual_run_id)
        return RunAcceptedResponse(
            run_id=actual_run_id,
            status=current["status"] if current else "queued",
            idempotent_replay=replay,
        )

    @application.get("/v1/runs/{run_id}")
    async def get_run(run_id: str) -> dict[str, Any]:
        result = state["store"].get_run(run_id)
        if result is None:
            raise HTTPException(status_code=404, detail="Run not found")
        task = state["tasks"].get(run_id)
        if (
            result["status"] in {"awaiting_plan", "awaiting_review"}
            and task
            and not task.done()
        ):
            await task
            result = state["store"].get_run(run_id)
        if result is None:
            raise HTTPException(status_code=404, detail="Run not found")
        return result

    @application.get("/v1/runs/{run_id}/events")
    async def run_events(
        run_id: str,
        request: Request,
        after: int = 0,
    ) -> StreamingResponse:
        if state["store"].get_run(run_id) is None:
            raise HTTPException(status_code=404, detail="Run not found")

        async def event_stream() -> AsyncIterator[str]:
            cursor = after
            while not await request.is_disconnected():
                events = state["store"].get_events(run_id, cursor)
                for event in events:
                    cursor = event["sequence"]
                    yield f"id: {cursor}\nevent: progress\ndata: {json.dumps(event)}\n\n"
                run = state["store"].get_run(run_id)
                if run and run["status"] in _TERMINAL_STATES:
                    break
                if not events:
                    yield ": keep-alive\n\n"
                await asyncio.sleep(0.5)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @application.post("/v1/runs/{run_id}/plan-approval")
    async def approve_plan(run_id: str, payload: PlanApprovalBody) -> dict[str, str]:
        run = state["store"].get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        if run["status"] != "awaiting_plan":
            raise HTTPException(status_code=409, detail="Run is not waiting for plan approval")
        decision = payload.model_dump(mode="json")
        await launch_resume(run_id, decision)
        return {"run_id": run_id, "status": "resuming"}

    @application.post("/v1/runs/{run_id}/review")
    async def review_candidate(run_id: str, payload: CandidateReviewBody) -> dict[str, str]:
        run = state["store"].get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        if run["status"] != "awaiting_review":
            raise HTTPException(status_code=409, detail="Run is not waiting for candidate review")
        decision = payload.model_dump(mode="json")
        await launch_resume(run_id, decision)
        return {"run_id": run_id, "status": "resuming"}

    @application.post("/v1/runs/{run_id}/cancel")
    async def cancel_run(run_id: str) -> dict[str, str]:
        run = state["store"].get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        if run["status"] in _TERMINAL_STATES:
            raise HTTPException(status_code=409, detail="Run is already complete")
        task = state["tasks"].get(run_id)
        if task and not task.done():
            task.cancel()
        else:
            await progress(run_id, "run", "cancelled", "Run cancellation was requested.")
        return {"run_id": run_id, "status": "cancelling"}

    return application


app = create_app()
