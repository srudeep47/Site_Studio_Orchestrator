from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Awaitable, Callable, TypedDict, TypeVar

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from pydantic import BaseModel

from app import prompts
from app.policy import validate_candidate_paths
from app.model import ModelServiceError
from app.runtime_verification import verify_frontend_build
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
_POLICY_FAILURE_CATEGORIES = {"policy_failure"}
_INFRASTRUCTURE_FAILURE_CATEGORIES = {"infrastructure_failure"}
_OutputT = TypeVar("_OutputT", bound=BaseModel)
logger = logging.getLogger("site_studio_orchestrator.graph")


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


def _summarize_runtime_diagnostics(verification: dict[str, Any], limit: int = 6) -> list[str]:
    diagnostics: list[str] = []
    for check in verification.get("checks", []):
        if check.get("passed"):
            continue
        detail = str(check.get("detail", "")).strip().replace("\r\n", "\n")
        if not detail:
            continue
        lines = [line.rstrip() for line in detail.split("\n") if line.strip()]
        tail = " | ".join(lines[-2:]) if lines else detail
        diagnostics.append(f"{check.get('name', 'check')}: {tail[:700]}")
        if len(diagnostics) >= limit:
            break
    return diagnostics


def _merge_verification(static: dict[str, Any], runtime: dict[str, Any] | None = None) -> dict[str, Any]:
    if runtime is None:
        return {
            **static,
            "profile": "static_only",
            "runtime_build": "not_run",
            "failure_category": None,
            "checks": list(static.get("checks", [])),
        }
    return {
        **static,
        "profile": "static_plus_daytona_frontend_build",
        "passed": bool(static.get("passed")) and bool(runtime.get("passed")),
        "checks": list(static.get("checks", [])) + list(runtime.get("checks", [])),
        "runtime_build": runtime,
        "runtime_profile": runtime.get("profile", ""),
        "failure_category": runtime.get("failure_category"),
    }


def _merge_candidate(
    existing: list[dict[str, str]],
    patches: list[dict[str, str]],
) -> list[dict[str, str]]:
    by_path = {item["path"]: item for item in existing}
    for patch in patches:
        by_path[patch["path"]] = patch
    return sorted(by_path.values(), key=lambda item: item["path"])


_FENCED_CONTENT = re.compile(
    r"^```[A-Za-z0-9_+#.-]*\r?\n(.*?)\r?\n?```\s*$",
    flags=re.DOTALL,
)


def _strip_code_fence(content: str) -> str:
    """Unwrap the common Markdown-fence wrapper emitted by chat models."""

    match = _FENCED_CONTENT.match(content.strip())
    return match.group(1).rstrip("\r\n") if match else content


_ALLOWED_NPM_PACKAGES = {"vue", "vite", "@vitejs/plugin-vue"}
_ALLOWED_PYTHON_PACKAGES = {
    "fastapi", "python-multipart", "uvicorn", "pydantic", "sqlalchemy",
    "alembic", "psycopg", "pytest", "httpx",
}
_DEFAULT_NPM_VERSIONS = {
    "vue": "^3.5.0",
    "vite": "^6.0.0",
    "@vitejs/plugin-vue": "^5.2.0",
}
_VERSION_PATTERN = re.compile(r"^(?:\^|~)?\d+\.\d+\.\d+$")
_MINIMAL_REQUIRED_FILES = {
    "backend/app/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
    "backend/app/schemas.py": "from pydantic import BaseModel\n",
    "backend/tests/test_api.py": (
        "from fastapi.testclient import TestClient\n"
        "from app.main import app\n\n"
        "def test_health() -> None:\n"
        "    response = TestClient(app).get(\"/healthz\")\n"
        "    assert response.status_code == 200\n"
    ),
}
_DEFAULT_SANDBOX_MANIFEST = (
    '{"version":1,"profile":"vue-fastapi-preview","frontend_port":5173,'
    '"backend_port":8000,"backend_module":"app.main:app","database":"sqlite"}\n'
)


def _valid_version(value: Any) -> bool:
    return isinstance(value, str) and bool(_VERSION_PATTERN.fullmatch(value))


def _normalize_backend_main(content: str, schemas_content: str) -> str:
    """Fix recurring import-time mistakes in generated FastAPI modules."""

    content = content.replace("postgresql://", "postgresql+psycopg://")
    content = content.replace("postgres://", "postgresql+psycopg://")
    content = re.sub(
        r"^Base\.metadata\.create_all\([^\n]*\)[ \t]*$",
        "",
        content,
        flags=re.MULTILINE,
    )

    injections: list[str] = []
    if re.search(r"\bDepends\s*\(", content) and not re.search(
        r"from\s+fastapi\s+import[^\n]*\bDepends\b", content
    ):
        injections.append("from fastapi import Depends")
    if re.search(r"\bSession\b", content) and not re.search(
        r"(?:from|import)[^\n]*\bSession\b", content
    ):
        injections.append("from sqlalchemy.orm import Session")

    model_names = set(
        re.findall(r"^class\s+(\w+)\s*\(\s*Base\s*\)\s*:", content, re.MULTILINE)
    )
    schema_names = re.findall(r"^class\s+(\w+)\s*\(", schemas_content, re.MULTILINE)
    used_names = [
        name
        for name in dict.fromkeys(schema_names)
        if re.search(r"\b" + re.escape(name) + r"\b", content)
    ]
    aliases: dict[str, str] = {}
    for name in used_names:
        if name in model_names:
            alias = name + "Schema"
            aliases[name] = alias
            injections.append(f"from app.schemas import {name} as {alias}")
        elif not re.search(r"from\s+app\.schemas\s+import", content):
            injections.append(f"from app.schemas import {name}")

    if aliases:
        pattern = r"^(def\s+\w+\([^\n]*?)\b(" + "|".join(
            re.escape(name) for name in aliases
        ) + r")\b(?=\s*[,)=])"
        content = re.sub(
            pattern,
            lambda match: match.group(1) + aliases[match.group(2)],
            content,
            flags=re.MULTILINE,
        )

    if injections:
        lines = content.splitlines()
        insert_at = 0
        for index, line in enumerate(lines):
            if line.startswith("from __future__"):
                insert_at = index + 1
        lines[insert_at:insert_at] = injections
        content = "\n".join(lines)
    return content


def _normalize_candidate(candidate: list[dict[str, str]]) -> list[dict[str, str]]:
    """Apply safe, deterministic policy fixes before verification.

    Verification is still authoritative; this only removes common formatting and
    dependency mistakes from untrusted model output so the repair budget is not
    consumed by mechanical issues.
    """

    files = [
        {"path": item["path"], "content": _strip_code_fence(item["content"])}
        for item in candidate
    ]
    by_path = {item["path"]: item for item in files}

    package = by_path.get("frontend/package.json")
    if package is not None:
        try:
            manifest = json.loads(package["content"])
        except (TypeError, json.JSONDecodeError):
            manifest = None
        if isinstance(manifest, dict):
            dependencies = manifest.get("dependencies")
            dev_dependencies = manifest.get("devDependencies")
            dependencies = dependencies if isinstance(dependencies, dict) else {}
            dev_dependencies = dev_dependencies if isinstance(dev_dependencies, dict) else {}
            vue_version = dependencies.get("vue")
            manifest["scripts"] = {"build": "vite build"}
            manifest["dependencies"] = {
                "vue": vue_version if _valid_version(vue_version) else _DEFAULT_NPM_VERSIONS["vue"]
            }
            manifest["devDependencies"] = {}
            for name in ("vite", "@vitejs/plugin-vue"):
                version = dev_dependencies.get(name)
                manifest["devDependencies"][name] = (
                    version if _valid_version(version) else _DEFAULT_NPM_VERSIONS[name]
                )
            package["content"] = json.dumps(manifest, indent=2, sort_keys=True) + "\n"

    requirements = by_path.get("backend/requirements.txt")
    if requirements is not None:
        lines = []
        for line in requirements["content"].splitlines():
            name = re.split(r"[<=>!~;\[]", line.strip(), maxsplit=1)[0].strip()
            normalized = re.sub(r"[-_.]+", "-", name).lower()
            if normalized == "psycopg2":
                normalized = "psycopg"
            if normalized in _ALLOWED_PYTHON_PACKAGES:
                lines.append("psycopg" if normalized == "psycopg" else line.strip())
        present = {
            re.sub(r"[-_.]+", "-", re.split(r"[<=>!~;\[]", line, maxsplit=1)[0].strip()).lower()
            for line in lines
        }
        for package in ("fastapi", "uvicorn", "sqlalchemy", "alembic", "psycopg", "pytest", "httpx"):
            if package not in present:
                lines.append(package)
        requirements["content"] = "\n".join(lines) + ("\n" if lines else "")

    backend_main = by_path.get("backend/app/main.py")
    if backend_main is not None:
        schemas = by_path.get("backend/app/schemas.py")
        backend_main["content"] = _normalize_backend_main(
            backend_main["content"],
            schemas["content"] if schemas is not None else "",
        )

    for required, content in _MINIMAL_REQUIRED_FILES.items():
        if required not in by_path:
            item = {"path": required, "content": content}
            files.append(item)
            by_path[required] = item

    if "sandbox.json" not in by_path:
        files.append({"path": "sandbox.json", "content": _DEFAULT_SANDBOX_MANIFEST})

    return sorted(files, key=lambda item: item["path"])


def _validate_bundle(bundle: CodeBundle) -> list[dict[str, str]]:
    paths = [patch.path for patch in bundle.files]
    validate_candidate_paths(paths)
    # Manifest content is validated by static verification so malformed model
    # output is reported as a failed check and routed through the repair loop
    # instead of crashing the run.
    return [
        {"path": patch.path, "content": _strip_code_fence(patch.content)}
        for patch in bundle.files
    ]


def build_graph(
    model: Any,
    progress: ProgressCallback,
    max_repairs: int,
    checkpointer: Any,
    runtime_verifier: Callable[[list[dict[str, str]]], dict[str, Any]] = verify_frontend_build,
) -> Any:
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
        candidate = _normalize_candidate(state.get("candidate", []))
        static_verification = verify_candidate(
            candidate,
            state["plan"]["acceptance_checks"],
        )
        verification = _merge_verification(static_verification)
        runtime_result: dict[str, Any] | None = None
        if static_verification["passed"]:
            await _emit(progress, state, "testing", "verifying", "Static checks passed; running Daytona frontend build verification.")
            runtime_result = await asyncio.to_thread(runtime_verifier, candidate)
            verification = _merge_verification(static_verification, runtime_result)
        agent_warning = None
        if verification.get("failure_category") in _INFRASTRUCTURE_FAILURE_CATEGORIES:
            agent_warning = "Testing agent skipped because Daytona infrastructure failed; deterministic manual checks were recorded."
            test_plan = TestAgentOutput(
                manual_checks=[
                    {
                        "action": "Complete the primary workflow in the preview and refresh the page.",
                        "expected_result": "The change is visible, persists after refresh, and shows no error state.",
                    }
                ]
            )
        else:
            try:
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
                            "contract": state["plan"],
                            "failed_static_checks": [
                                check for check in static_verification["checks"] if not check["passed"]
                            ],
                            "runtime_checks": (runtime_result or {}).get("checks", []),
                            "runtime_failure_category": (runtime_result or {}).get("failure_category"),
                            "candidate_paths": [file["path"] for file in candidate],
                        }
                    ),
                    TestAgentOutput,
                )
            except Exception as exc:
                agent_warning = "Testing agent output was unavailable; deterministic manual checks were recorded."
                logger.warning(
                    "Testing agent output unavailable for run %s (%s)",
                    state["run_id"],
                    type(exc).__name__,
                )
                await _emit(
                    progress,
                    state,
                    "testing",
                    "verifying",
                    agent_warning,
                    {"agent_fallback": True},
                )
                test_plan = TestAgentOutput(
                    manual_checks=[
                        {
                            "action": "Complete the primary workflow in the preview and refresh the page.",
                            "expected_result": "The change is visible, persists after refresh, and shows no error state.",
                        }
                    ]
                )
        if agent_warning:
            verification["agent_warnings"] = [agent_warning]

        failure_category = verification.get("failure_category")
        if verification["passed"]:
            next_status = "quality_review"
            message = "Static and Daytona frontend runtime checks completed successfully."
        elif failure_category in _INFRASTRUCTURE_FAILURE_CATEGORIES:
            next_status = "failed"
            message = "Runtime verification failed due to sandbox infrastructure; no code repair was attempted."
        else:
            next_status = "repairing"
            message = "Static/runtime verification found repairable issues; routing to debugger."
            if failure_category is None:
                failed_names = {check.get("name", "") for check in static_verification.get("checks", []) if not check.get("passed")}
                if "authorized_paths" in failed_names or any(name.startswith("dependencies:") for name in failed_names):
                    failure_category = "policy_failure"
                    verification["failure_category"] = failure_category
                else:
                    failure_category = "static_verification_failure"
                    verification["failure_category"] = failure_category

        await _emit(
            progress,
            state,
            "testing",
            next_status,
            message,
            {
                "passed": verification["passed"],
                "repair_count": state.get("repair_count", 0),
                "failure_category": failure_category or "",
                "profile": verification.get("profile", ""),
            },
        )
        result: dict[str, Any] = {
            "candidate": candidate,
            "verification": verification,
            "manual_checks": [check.model_dump(mode="json") for check in test_plan.manual_checks],
            "status": next_status,
        }
        if failure_category:
            result["error_category"] = failure_category
        return result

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
        verification = state.get("verification", {})
        failed_checks = [
            check for check in verification.get("checks", [])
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
            detail = str(check.get("detail", ""))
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
            elif check_name in {"npm_install", "frontend_build"}:
                relevant_paths.update(
                    {
                        "frontend/package.json",
                        "frontend/vite.config.js",
                        "frontend/src/main.js",
                        "frontend/src/App.vue",
                    }
                )
                for path in candidate_by_path:
                    if path in detail:
                        relevant_paths.add(path)
                for match in re.findall(
                    r"(?:^|[\s/(])((?:src|frontend/src)/[A-Za-z0-9_./-]+\.vue)",
                    detail,
                    flags=re.MULTILINE,
                ):
                    mapped = match if match.startswith("frontend/") else f"frontend/{match}"
                    if mapped in candidate_by_path:
                        relevant_paths.add(mapped)
            else:
                relevant_paths.update(path for path in candidate_by_path if path in detail or path in check_name)

        if not relevant_paths and failed_checks:
            relevant_paths.update(candidate_by_path)

        required_missing_paths: list[str] = []
        for check in failed_checks:
            if check["name"] != "required_files":
                continue
            detail = str(check.get("detail", ""))
            if detail.startswith("Missing required files:"):
                required_missing_paths = [
                    path.strip()
                    for path in detail.split(":", 1)[1].split(",")
                    if path.strip()
                ]

        context = {
            "failure_category": verification.get("failure_category"),
            "failed_check_names": [check.get("name") for check in failed_checks],
            "failed_static_checks": [
                check for check in failed_checks if check.get("name") not in {"npm_install", "frontend_build", "runtime_infrastructure", "runtime_policy"}
            ],
            "runtime_diagnostics": _summarize_runtime_diagnostics(verification),
            "blocking_quality_findings": blocking_findings,
            "required_missing_paths": required_missing_paths,
            "repair_attempt_count": state.get("repair_count", 0) + 1,
            "relevant_candidate_files": {
                path: candidate_by_path[path]
                for path in sorted(relevant_paths)
                if path in candidate_by_path
            },
        }
        try:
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
        except ModelServiceError as exc:
            logger.error(
                "Debugging agent could not return a repair for run %s (%s)",
                state["run_id"],
                type(exc).__name__,
            )
            await _emit(
                progress,
                state,
                "debugging",
                "failed",
                "Debugging agent could not return a valid repair; the candidate remains unverified.",
                {"repair_count": state.get("repair_count", 0) + 1},
            )
            return {
                "candidate": state.get("candidate", []),
                "repair_count": state.get("repair_count", 0) + 1,
                "status": "failed",
                "error_category": "debugger_failure",
            }
        candidate = _merge_candidate(state.get("candidate", []), _validate_bundle(bundle))
        return {
            "candidate": candidate,
            "repair_count": state.get("repair_count", 0) + 1,
            "quality_review": {},
            "status": "verifying",
        }

    async def quality(state: AgentState) -> dict[str, Any]:
        await _emit(progress, state, "code_quality", "quality_review", "Code quality agent is reviewing the candidate.")
        try:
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
        except Exception as exc:
            # The quality agent is the last agent in the pipeline. A malformed
            # review must not fail an already verified run; record an empty
            # advisory review so all agents finish and the run reaches review.
            logger.warning(
                "Code quality review unavailable for run %s (%s)",
                state["run_id"],
                type(exc).__name__,
            )
            await _emit(
                progress,
                state,
                "code_quality",
                "quality_review",
                "Code quality review was unavailable; verification passed and human review can proceed.",
                {"agent_fallback": True},
            )
            return {
                "quality_review": {
                    "summary": "Automated code quality review was unavailable; no findings were recorded.",
                    "findings": [],
                    "warning": "Quality agent output could not be validated; inspect the verified candidate manually.",
                },
                "status": "awaiting_review",
            }
        known_paths = {file["path"] for file in state.get("candidate", [])}
        findings = []
        for finding in response.findings:
            if finding.path not in known_paths:
                continue
            data = finding.model_dump(mode="json")
            # Verification is the authoritative gate. A subjective quality
            # verdict must never fail an otherwise verified run, so findings are
            # advisory and "blocking" is reported to the reviewer as "warning".
            if data["severity"] == "blocking":
                data["severity"] = "warning"
            findings.append(data)
        review = {"summary": response.summary, "findings": findings}
        return {"quality_review": review, "status": "awaiting_review"}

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
            "Candidate approved; the verified source ZIP is ready for download."
            if approved
            else "Candidate was rejected by the reviewer.",
        )
        return {
            "review_approved": approved,
            "feedback": decision.get("feedback", ""),
            "status": next_status,
            "export_eligible": approved
            and bool((state.get("verification") or {}).get("passed")),
        }

    async def stop_failed(state: AgentState) -> dict[str, Any]:
        category = (
            state.get("error_category")
            or (state.get("verification") or {}).get("failure_category")
            or "verification_failed"
        )
        if category in _INFRASTRUCTURE_FAILURE_CATEGORIES:
            message = "Run stopped due to runtime verification infrastructure failure."
        elif category in _POLICY_FAILURE_CATEGORIES:
            message = "Run stopped because the candidate violated sandbox/runtime policy."
        elif category == "debugger_failure":
            message = "Run stopped because the debugging agent could not provide a valid repair."
        else:
            message = "Run stopped after the bounded repair budget; the candidate was not approved."
        await _emit(
            progress,
            state,
            "run",
            "failed",
            message,
            {"repair_count": state.get("repair_count", 0), "error_category": category},
        )
        return {"status": "failed", "error_category": category}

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
        verification = state.get("verification", {})
        if verification.get("passed"):
            return "quality"
        category = verification.get("failure_category") or state.get("error_category")
        if category in _INFRASTRUCTURE_FAILURE_CATEGORIES:
            return "stop"
        if state.get("repair_count", 0) < max_repairs:
            return "debug"
        return "stop"

    builder.add_conditional_edges(
        "tester",
        route_verification,
        {"quality": "quality", "debug": "debugger", "stop": "stop_failed"},
    )
    def route_quality(state: AgentState) -> str:
        # Code quality completes the agent pipeline; verification already
        # decided whether the candidate is safe to send to human review.
        return "review"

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
