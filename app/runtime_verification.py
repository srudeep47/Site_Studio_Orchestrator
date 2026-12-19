from __future__ import annotations

import re
from typing import Any

from daytona import DaytonaProcessExecutionTimeoutError

from app.policy import (
    validate_candidate_paths,
    validate_dependency_manifest,
    validate_sandbox_manifest,
)
from app.sandbox import sandbox_session

# Registry/network failures are not attributable to generated source. They must
# stop the run as infrastructure failures instead of consuming a code repair.
_INFRA_INSTALL_ERROR = re.compile(
    r"ETIMEDOUT|ECONNRESET|ECONNREFUSED|ENOTFOUND|EAI_AGAIN|ERR_SOCKET_TIMEOUT|"
    r"ERR_NETWORK|temporary failure in name resolution|could not resolve host|"
    r"network is unreachable|connection timed out|failed to fetch",
    re.IGNORECASE,
)


def verify_frontend_build(
    files: list[dict[str, str]],
) -> dict[str, Any]:
    """Verify generated frontend and backend files inside one Daytona sandbox."""

    checks: list[dict[str, Any]] = []
    failure_category: str | None = None

    def add_check(name: str, passed: bool, detail: str) -> None:
        checks.append(
            {
                "name": name,
                "passed": passed,
                "detail": detail[-4000:],
            }
        )

    def set_failure(category: str) -> None:
        nonlocal failure_category
        if failure_category is None or category == "infrastructure_failure":
            failure_category = category

    def execute_step(
        runner: Any,
        name: str,
        command: str,
        cwd: str,
        timeout: int,
    ) -> Any | None:
        try:
            result = runner.execute_result(command, cwd=cwd, timeout=timeout)
        except DaytonaProcessExecutionTimeoutError:
            add_check(
                name,
                False,
                f"Daytona command timed out during {name} after {timeout} seconds.",
            )
            if name in {"npm_install", "python_dependencies"}:
                add_check(
                    "runtime_infrastructure",
                    False,
                    f"{name} timed out in Daytona; remaining sandbox checks were skipped.",
                )
                set_failure("infrastructure_failure")
            else:
                set_failure("test_failure" if name == "backend_tests" else "build_failure")
            return None
        add_check(name, result.passed, result.output)
        return result

    # Stage 1: Validate locally before creating a sandbox.
    try:
        validate_candidate_paths([file["path"] for file in files])

        manifest = next(
            (
                file["content"]
                for file in files
                if file["path"] == "frontend/package.json"
            ),
            None,
        )
        requirements = next(
            (
                file["content"]
                for file in files
                if file["path"] == "backend/requirements.txt"
            ),
            None,
        )
        if manifest is None:
            raise ValueError("Missing frontend/package.json")
        if requirements is None:
            raise ValueError("Missing backend/requirements.txt")

        validate_dependency_manifest("frontend/package.json", manifest)
        validate_dependency_manifest("backend/requirements.txt", requirements)
        sandbox_manifest = next(
            (file["content"] for file in files if file["path"] == "sandbox.json"),
            None,
        )
        if sandbox_manifest is not None:
            validate_sandbox_manifest(sandbox_manifest)
        add_check(
            "runtime_policy",
            True,
            "Candidate paths and dependency manifests validated.",
        )
    except (ValueError, TypeError, KeyError) as exc:
        add_check("runtime_policy", False, f"{type(exc).__name__}: {exc}")
        return {
            "profile": "daytona_frontend_build",
            "passed": False,
            "failure_category": "policy_failure",
            "checks": checks,
        }

    # Stage 2: Install and build the frontend, then import-smoke-test the
    # backend in the same disposable sandbox. Generated code never runs on the
    # orchestration host.
    try:
        with sandbox_session() as runner:
            runner.upload_project(files)

            work_dir = runner.sandbox.get_work_dir().rstrip("/")
            frontend = f"{work_dir}/site-studio/frontend"
            backend = f"{work_dir}/site-studio/backend"

            install = execute_step(
                runner,
                "npm_install",
                "npm install --ignore-scripts --no-audit --no-fund",
                frontend,
                300,
            )
            if install is None:
                pass
            elif not install.passed:
                if _INFRA_INSTALL_ERROR.search(install.output):
                    set_failure("infrastructure_failure")
                    add_check(
                        "runtime_infrastructure",
                        False,
                        "npm install failed with a registry/network error; "
                        "not attributable to generated source.",
                    )
                else:
                    set_failure("install_failure")
            else:
                build = execute_step(
                    runner,
                    "frontend_build",
                    "npm run build",
                    frontend,
                    120,
                )
                if build is not None and not build.passed:
                    set_failure("build_failure")

            if failure_category != "infrastructure_failure":
                python_deps = execute_step(
                    runner,
                    "python_dependencies",
                    "python -m pip install --disable-pip-version-check --no-input "
                    "-r requirements.txt",
                    backend,
                    300,
                )
                if python_deps is not None and not python_deps.passed:
                    if _INFRA_INSTALL_ERROR.search(python_deps.output):
                        set_failure("infrastructure_failure")
                        add_check(
                            "runtime_infrastructure",
                            False,
                            "pip install failed with a registry/network error; "
                            "not attributable to generated source.",
                        )
                    else:
                        set_failure("install_failure")
                elif python_deps is not None:
                    smoke = execute_step(
                        runner,
                        "backend_import",
                        'python -c "import app.main"',
                        backend,
                        120,
                    )
                    if smoke is not None and not smoke.passed:
                        set_failure("build_failure")
                    elif smoke is not None:
                        tests = execute_step(
                            runner,
                            "backend_tests",
                            "python -m pytest -q",
                            backend,
                            180,
                        )
                        if tests is not None and not tests.passed:
                            set_failure("test_failure")
    except Exception as exc:
        set_failure("infrastructure_failure")
        add_check(
            "runtime_infrastructure",
            False,
            f"{type(exc).__name__}: {exc}",
        )

    passed = (
        failure_category is None
        and any(check["name"] == "frontend_build" and check["passed"] for check in checks)
        and all(check["passed"] for check in checks)
    )
    return {
        "profile": "daytona_frontend_build",
        "passed": passed,
        "failure_category": failure_category,
        "checks": checks,
    }
