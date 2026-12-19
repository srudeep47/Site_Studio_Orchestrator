from __future__ import annotations

import asyncio
import json
from typing import Any, Awaitable, Callable, TypedDict, TypeVar

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from pydantic import BaseModel

from app import prompts
from app.policy import validate_candidate_paths, validate_dependency_manifest
from app.schemas import (
    ArchitectureContract,
    CodeBundle,
    QualityReview,
    TestAgentOutput,
)
from app.verification import verify_candidate

ProgressCallback = Callable[
    [str, str, str, dict[str, str | int | bool] | None], Awaitable[None]
]
_PROGRESS_INTERVAL_SECONDS = 10
_OutputT = TypeVar("_OutputT", bound=BaseModel)


class AgentState(TypedDict, total=False):
    run_id: str
    project_id: str
    base_revision: str
    prompt: str
    stack: str
    status: str
    supervisor_summary: str
    clarifying_questions: list[str]
    plan: dict[str, Any]
    plan_approved: bool
    candidate: list[dict[str, str]]
    verification: dict[str, Any]
    manual_checks: list[dict[str, str]]
    quality_review: dict[str, Any]
    repair_count: int
    review_approved: bool
    feedback: str
    error_category: str
    export_eligible: bool


class SupervisorOutput(BaseModel):
    summary: str
    clarifying_questions: list[str]


async def _emit(
    callback: ProgressCallback,
    state: AgentState,
    stage: str,
    status: str,
    message: str,
    metadata: dict[str, str | int | bool] | None = None,
) -> None:
    await callback(state["run_id"], stage, status, message, metadata)


async def _generate_with_progress(
    model: Any,
    callback: ProgressCallback,
    state: AgentState,
    stage: str,
    status: str,
    message: str,
    role: str,
    instructions: str,
    context: str,
    schema: type[_OutputT],
) -> _OutputT:
    async def report_progress() -> None:
        while True:
            await asyncio.sleep(_PROGRESS_INTERVAL_SECONDS)
            await _emit(callback, state, stage, status, message)

    heartbeat = asyncio.create_task(report_progress())
    try:
        return await model.generate(role, instructions, context, schema)
    finally:
        heartbeat.cancel()
        try:
            await heartbeat
        except asyncio.CancelledError:
            pass


def _json_context(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), default=str)


def _merge_candidate(
    existing: list[dict[str, str]],
    patches: list[dict[str, str]],
) -> list[dict[str, str]]:
    by_path = {item["path"]: item for item in existing}
    for patch in patches:
        by_path[patch["path"]] = patch
    return sorted(by_path.values(), key=lambda item: item["path"])


def _validate_bundle(bundle: CodeBundle) -> list[dict[str, str]]:
    paths = [patch.path for patch in bundle.files]
    validate_candidate_paths(paths)
    for patch in bundle.files:
        validate_dependency_manifest(patch.path, patch.content)
    return [
        {"path": patch.path, "content": patch.content}
        for patch in bundle.files
    ]


def build_graph(model: Any, progress: ProgressCallback, max_repairs: int, checkpointer: Any) -> Any:
    async def supervisor(state: AgentState) -> dict[str, Any]:
        await _emit(progress, state, "supervisor", "planning", "Supervisor is reviewing the request.")
        result = await _generate_with_progress(
            model,
            progress,
            state,
            "supervisor",
            "planning",
            "Supervisor is still reviewing the request.",
            "supervisor",
            prompts.SUPERVISOR,
            state["prompt"],
            SupervisorOutput,
        )
        return {
            "supervisor_summary": result.summary,
            "clarifying_questions": result.clarifying_questions,
            "status": "planning",
        }

    async def architect(state: AgentState) -> dict[str, Any]:
        await _emit(progress, state, "architecture", "planning", "Architecture contract is being prepared.")
        plan = await _generate_with_progress(
            model,
            progress,
            state,
            "architecture",
            "planning",
            "Architecture agent is still preparing the contract.",
            "architecture",
            prompts.ARCHITECT,
            _json_context(
                {
                    "prompt": state["prompt"],
                    "supervisor_summary": state.get("supervisor_summary", ""),
                    "clarifying_questions": state.get("clarifying_questions", []),
                    "target": state["stack"],
                }
            ),
            ArchitectureContract,
        )
        plan_data = plan.model_dump(mode="json")
        if state.get("clarifying_questions"):
            plan_data["clarifying_questions"] = list(
                dict.fromkeys(
                    plan_data["clarifying_questions"] + state["clarifying_questions"]
                )
            )
        return {"plan": plan_data, "status": "awaiting_plan"}

    async def plan_approval(state: AgentState) -> dict[str, Any]:
        await _emit(progress, state, "plan_approval", "awaiting_plan", "Plan is ready for human review.")
        decision = interrupt({"kind": "plan_approval", "plan": state["plan"]})
        if not decision.get("approved", False):
            await _emit(progress, state, "plan_approval", "rejected", "Plan was rejected by the reviewer.")
            return {
                "plan_approved": False,
                "feedback": decision.get("feedback", ""),
                "status": "rejected",
            }
        edited_plan = decision.get("edited_plan")
        plan = (
            ArchitectureContract.model_validate(edited_plan).model_dump(mode="json")
            if edited_plan
            else state["plan"]
        )
        await _emit(progress, state, "plan_approval", "generating", "Plan approved; candidate generation started.")
        return {
            "plan": plan,
            "plan_approved": True,
            "feedback": decision.get("feedback", ""),
            "status": "generating",
        }

    async def generator(state: AgentState) -> dict[str, Any]:
        await _emit(progress, state, "code_generation", "generating", "Code-generation agent is preparing bounded file patches.")
        bundle = await _generate_with_progress(
            model,
            progress,
            state,
            "code_generation",
            "generating",
            "Code-generation agent is still preparing bounded file patches.",
            "code_generation",
            prompts.GENERATOR,
            _json_context(
                {
                    "contract": state["plan"],
                    "previous_candidate": state.get("candidate", []),
                    "review_feedback": state.get("feedback", ""),
                    "return_only_changed_files": True,
                }
            ),
            CodeBundle,
        )
        candidate = _merge_candidate(state.get("candidate", []), _validate_bundle(bundle))
        validate_candidate_paths([file["path"] for file in candidate])
        return {"candidate": candidate, "status": "verifying", "feedback": ""}

    async def tester(state: AgentState) -> dict[str, Any]:
        await _emit(progress, state, "testing", "verifying", "Testing agent is preparing checks; static verification is running.")
        verification = verify_candidate(
            state.get("candidate", []),
            state["plan"]["acceptance_checks"],
        )
        test_plan = await _generate_with_progress(
            model,
            progress,
            state,
            "testing",
            "verifying",
            "Testing agent is still preparing checks.",
            "testing",
            prompts.TESTER,
            _json_context(
                {
                    "failed_static_checks": [
                        check for check in verification["checks"] if not check["passed"]
                    ],
                    "candidate_paths": [
                        file["path"] for file in state.get("candidate", [])
                    ],
                }
            ),
            TestAgentOutput,
        )
        await _emit(
            progress,
            state,
            "testing",
            "repairing" if not verification["passed"] else "quality_review",
            "Static checks completed; generated code was not executed.",
            {"passed": verification["passed"], "repair_count": state.get("repair_count", 0)},
        )
        return {
            "verification": verification,
            "manual_checks": [check.model_dump(mode="json") for check in test_plan.manual_checks],
            "status": "quality_review" if verification["passed"] else "repairing",
        }

    async def debugger(state: AgentState) -> dict[str, Any]:
        await _emit(
            progress,
            state,
            "debugging",
            "repairing",
            "Debugging agent is addressing the smallest set of reported findings.",
            {"repair_count": state.get("repair_count", 0) + 1},
        )
        candidate_by_path = {file["path"]: file["content"] for file in state.get("candidate", [])}
        failed_checks = [
            check for check in state.get("verification", {}).get("checks", [])
            if not check["passed"]
        ]
        blocking_findings = [
            finding for finding in state.get("quality_review", {}).get("findings", [])
            if finding["severity"] == "blocking"
        ]
        relevant_paths = {
            finding["path"]
            for finding in blocking_findings
            if finding.get("path") in candidate_by_path
        }
        for check in failed_checks:
            check_name = check["name"]
            if check_name.startswith("dependencies:"):
                relevant_paths.add(check_name.split(":", 1)[1])
            elif check_name == "vue_target":
                relevant_paths.update(
                    {
                        "frontend/package.json",
                        "frontend/vite.config.js",
                        "frontend/src/main.js",
                        "frontend/src/App.vue",
                    }
                )
            else:
                relevant_paths.update(
                    path for path in candidate_by_path if path in str(check)
                )
        context = {
            "failed_static_checks": failed_checks,
            "blocking_quality_findings": blocking_findings,
            "relevant_candidate_files": {
                path: candidate_by_path[path]
                for path in sorted(relevant_paths)
                if path in candidate_by_path
            },
        }
        bundle = await _generate_with_progress(
            model,
            progress,
            state,
            "debugging",
            "repairing",
            "Debugging agent is still addressing reported findings.",
            "debugging",
            prompts.DEBUGGER,
            _json_context(context),
            CodeBundle,
        )
        candidate = _merge_candidate(state.get("candidate", []), _validate_bundle(bundle))
        return {
            "candidate": candidate,
            "repair_count": state.get("repair_count", 0) + 1,
            "quality_review": {},
            "status": "verifying",
        }

    async def quality(state: AgentState) -> dict[str, Any]:
        await _emit(progress, state, "code_quality", "quality_review", "Code quality agent is reviewing the candidate.")
        response = await _generate_with_progress(
            model,
            progress,
            state,
            "code_quality",
            "quality_review",
            "Code quality agent is still reviewing the candidate.",
            "code_quality",
            prompts.QUALITY,
            _json_context(
                {
                    "contract": state["plan"],
                    "candidate_files": state.get("candidate", []),
                    "static_verification": state.get("verification", {}),
                }
            ),
            QualityReview,
        )
        known_paths = {file["path"] for file in state.get("candidate", [])}
        findings = [
            finding.model_dump(mode="json")
            for finding in response.findings
            if finding.path in known_paths
        ]
        review = {"summary": response.summary, "findings": findings}
        blocking = any(item["severity"] == "blocking" for item in findings)
        return {
            "quality_review": review,
            "status": "repairing" if blocking else "awaiting_review",
        }

    async def candidate_review(state: AgentState) -> dict[str, Any]:
        await _emit(progress, state, "human_review", "awaiting_review", "Verified candidate is ready for human review.")
        decision = interrupt(
            {
                "kind": "candidate_review",
                "candidate_files": [file["path"] for file in state.get("candidate", [])],
                "verification": state.get("verification", {}),
                "quality_review": state.get("quality_review", {}),
            }
        )
        approved = bool(decision.get("approved", False))
        next_status = "approved" if approved else "rejected"
        await _emit(
            progress,
            state,
            "human_review",
            next_status,
            "Candidate approved; export remains gated on isolated build verification."
            if approved
            else "Candidate was rejected by the reviewer.",
        )
        return {
            "review_approved": approved,
            "feedback": decision.get("feedback", ""),
            "status": next_status,
            "export_eligible": False,
        }

    async def stop_failed(state: AgentState) -> dict[str, Any]:
        await _emit(
            progress,
            state,
            "run",
            "failed",
            "Run stopped after the bounded repair budget; the candidate was not approved.",
            {"repair_count": state.get("repair_count", 0)},
        )
        return {"status": "failed", "error_category": "verification_failed"}

    builder = StateGraph(AgentState)
    builder.add_node("supervisor", supervisor)
    builder.add_node("architect", architect)
    builder.add_node("plan_approval", plan_approval)
    builder.add_node("generator", generator)
    builder.add_node("tester", tester)
    builder.add_node("debugger", debugger)
    builder.add_node("quality", quality)
    builder.add_node("candidate_review", candidate_review)
    builder.add_node("stop_failed", stop_failed)

    builder.add_edge(START, "supervisor")
    builder.add_edge("supervisor", "architect")
    builder.add_edge("architect", "plan_approval")
    builder.add_conditional_edges(
        "plan_approval",
        lambda state: "generate" if state.get("plan_approved") else "stop",
        {"generate": "generator", "stop": END},
    )
    builder.add_edge("generator", "tester")

    def route_verification(state: AgentState) -> str:
        if state.get("verification", {}).get("passed"):
            return "quality"
        if state.get("repair_count", 0) < max_repairs:
            return "debug"
        return "stop"

    builder.add_conditional_edges(
        "tester",
        route_verification,
        {"quality": "quality", "debug": "debugger", "stop": "stop_failed"},
    )
    def route_quality(state: AgentState) -> str:
        blocking = any(
            finding["severity"] == "blocking"
            for finding in state.get("quality_review", {}).get("findings", [])
        )
        if not blocking:
            return "review"
        if state.get("repair_count", 0) < max_repairs:
            return "debug"
        return "stop"

    builder.add_conditional_edges(
        "quality",
        route_quality,
        {"review": "candidate_review", "debug": "debugger", "stop": "stop_failed"},
    )
    builder.add_conditional_edges(
        "debugger",
        lambda state: "tester" if state.get("status") != "failed" else "stop",
        {"tester": "tester", "stop": END},
    )
    builder.add_conditional_edges(
        "candidate_review",
        lambda state: "done" if state.get("review_approved") is not None else "stop",
        {"done": END, "stop": END},
    )
    builder.add_edge("stop_failed", END)
    return builder.compile(checkpointer=checkpointer)


async def resume_graph(graph: Any, run_id: str, decision: dict[str, Any]) -> dict[str, Any]:
    return await graph.ainvoke(
        Command(resume=decision),
        config={"configurable": {"thread_id": run_id}},
    )
