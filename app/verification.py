from __future__ import annotations

import ast
import json
from typing import Any

from app.policy import (
    validate_candidate_paths,
    validate_dependency_manifest,
    validate_sandbox_manifest,
)

_REQUIRED_FILES = {
    "frontend/package.json",
    "frontend/index.html",
    "frontend/vite.config.js",
    "frontend/src/main.js",
    "frontend/src/App.vue",
    "backend/requirements.txt",
    "backend/app/main.py",
    "backend/app/schemas.py",
    "backend/tests/test_api.py",
    "sandbox.json",
}


def verify_candidate(files: list[dict[str, Any]], acceptance_checks: list[str]) -> dict[str, Any]:
    by_path = {item["path"]: item["content"] for item in files}
    checks: list[dict[str, Any]] = []

    def record(name: str, passed: bool, detail: str) -> None:
        checks.append({"name": name, "passed": passed, "detail": detail})

    try:
        validate_candidate_paths(list(by_path))
        record("authorized_paths", True, "All candidate paths are within approved roots.")
    except ValueError as exc:
        record("authorized_paths", False, str(exc))

    missing = sorted(_REQUIRED_FILES - set(by_path))
    record(
        "required_files",
        not missing,
        "All required starter files are present."
        if not missing
        else "Missing required files: " + ", ".join(missing),
    )

    sandbox_manifest = by_path.get("sandbox.json")
    if sandbox_manifest is not None:
        try:
            validate_sandbox_manifest(sandbox_manifest)
            record("sandbox_config", True, "Sandbox manifest uses the supported launch profile.")
        except ValueError as exc:
            record("sandbox_config", False, str(exc))

    for manifest_path in ("frontend/package.json", "backend/requirements.txt"):
        if manifest_path not in by_path:
            continue
        try:
            validate_dependency_manifest(manifest_path, by_path[manifest_path])
            record(f"dependencies:{manifest_path}", True, "Manifest uses approved dependencies.")
        except (ValueError, json.JSONDecodeError) as exc:
            record(f"dependencies:{manifest_path}", False, str(exc))

    python_files = [
        (path, content)
        for path, content in by_path.items()
        if path.endswith(".py")
    ]
    syntax_errors = []
    for path, content in python_files:
        try:
            ast.parse(content, filename=path)
        except SyntaxError as exc:
            syntax_errors.append(f"{path}:{exc.lineno}: {exc.msg}")
    record(
        "python_syntax",
        not syntax_errors,
        "Python files parse successfully."
        if not syntax_errors
        else "Python syntax errors: " + "; ".join(syntax_errors),
    )

    frontend = by_path.get("frontend/package.json", "")
    vue_detail = "frontend/package.json must declare vue."
    try:
        package = json.loads(frontend) if frontend else {}
        if not isinstance(package, dict):
            raise ValueError("frontend/package.json must contain a JSON object")
        dependencies = {
            **(package.get("dependencies") or {}),
            **(package.get("devDependencies") or {}),
        }
        has_vue = "vue" in dependencies
    except (json.JSONDecodeError, ValueError) as exc:
        has_vue = False
        if isinstance(exc, json.JSONDecodeError):
            vue_detail = f"frontend/package.json must contain valid JSON: {exc.msg}"
        else:
            vue_detail = str(exc)
    record(
        "vue_target",
        has_vue,
        "Vue.js is declared." if has_vue else vue_detail,
    )

    result = all(check["passed"] for check in checks)
    return {
        "profile": "static_only",
        "passed": result,
        "checks": checks,
        "acceptance_checks": acceptance_checks,
        "runtime_build": "not_run",
        "database_persistence": "not_run",
        "warning": (
            "Static checks only. The graph runs a bounded frontend build and backend import "
            "smoke test plus the candidate pytest suite in a disposable Daytona sandbox after these pass; "
            "production database persistence, browser behavior, and untested API paths are not verified."
        ),
    }
