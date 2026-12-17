from __future__ import annotations

import ast
import json
from typing import Any

from app.policy import validate_candidate_paths, validate_dependency_manifest

_REQUIRED_FILES = {
    "frontend/package.json",
    "frontend/index.html",
    "frontend/src/main.jsx",
    "backend/requirements.txt",
    "backend/app/main.py",
    "backend/app/schemas.py",
    "backend/migrations/README.md",
    "backend/seed.py",
    "backend/tests/test_api.py",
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
    try:
        package = json.loads(frontend) if frontend else {}
        dependencies = {
            **package.get("dependencies", {}),
            **package.get("devDependencies", {}),
        }
        has_react = "react" in dependencies and "react-dom" in dependencies
    except json.JSONDecodeError:
        has_react = False
    record(
        "react_target",
        has_react,
        "React and React DOM are declared."
        if has_react
        else "frontend/package.json must declare react and react-dom.",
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
            "This service does not execute generated code. A disposable isolated build and "
            "database verification service is required before claiming a working build or export."
        ),
    }
