from __future__ import annotations

import re
from pathlib import PurePosixPath

from app.schemas import UNSUPPORTED_STACK_MESSAGE

_UNSUPPORTED_STACKS = re.compile(
    r"\b("
    r"next(?:\.js)?|express(?:\.js)?|node(?:\.js)?|django|flask|angular|vue(?:\.js)?|"
    r"svelte(?:kit)?|rails|spring(?:\s+boot)?|asp\.net|laravel|nest(?:\.js)?|"
    r"ruby\s+on\s+rails|phoenix"
    r")\b",
    re.IGNORECASE,
)
_NEGATION = re.compile(r"\b(?:not|avoid|without|instead of|rather than|excluding)\s*$", re.I)
_ALLOWED_ROOTS = ("frontend/", "backend/", "tests/")
_ALLOWED_ROOT_FILES = {"README.md"}
_ALLOWED_NPM_DEPENDENCIES = {
    "react",
    "react-dom",
    "vite",
    "typescript",
    "@types/react",
    "@types/react-dom",
    "@vitejs/plugin-react",
}
_ALLOWED_PYTHON_DEPENDENCIES = {
    "fastapi",
    "uvicorn",
    "pydantic",
    "sqlalchemy",
    "alembic",
    "psycopg",
    "pytest",
    "httpx",
}


def unsupported_stack_requested(prompt: str) -> bool:
    for match in _UNSUPPORTED_STACKS.finditer(prompt):
        prefix = prompt[max(0, match.start() - 24):match.start()]
        if _NEGATION.search(prefix):
            continue
        return True
    return False


def validate_patch_path(path: str) -> str:
    if "\\" in path or "\x00" in path:
        raise ValueError("Patch paths must use normalized relative POSIX paths")
    candidate = PurePosixPath(path)
    if candidate.is_absolute() or any(part in {"", ".", ".."} for part in candidate.parts):
        raise ValueError("Absolute paths and path traversal are not allowed")
    normalized = candidate.as_posix()
    if normalized not in _ALLOWED_ROOT_FILES and not normalized.startswith(_ALLOWED_ROOTS):
        raise ValueError("Patch path is outside the authorized application folders")
    if candidate.suffix.lower() in {".env", ".pem", ".key", ".p12", ".pfx"}:
        raise ValueError("Credential and private-key files are not allowed")
    return normalized


def validate_candidate_paths(paths: list[str]) -> None:
    normalized = [validate_patch_path(path) for path in paths]
    if len(set(normalized)) != len(normalized):
        raise ValueError("Candidate contains duplicate normalized paths")


def validate_dependency_manifest(path: str, content: str) -> None:
    normalized = validate_patch_path(path)
    if normalized == "frontend/package.json":
        import json

        manifest = json.loads(content)
        dependencies = set(manifest.get("dependencies", {})) | set(
            manifest.get("devDependencies", {})
        )
        unexpected = dependencies - _ALLOWED_NPM_DEPENDENCIES
        if unexpected:
            raise ValueError(
                "Unapproved npm dependencies: " + ", ".join(sorted(unexpected))
            )
    elif normalized == "backend/requirements.txt":
        found: set[str] = set()
        for line in content.splitlines():
            dependency = line.strip()
            if not dependency or dependency.startswith("#"):
                continue
            package = re.split(r"[<=>!~;\[]", dependency, maxsplit=1)[0].strip()
            found.add(re.sub(r"[-_.]+", "-", package).lower())
        unexpected = found - _ALLOWED_PYTHON_DEPENDENCIES
        if unexpected:
            raise ValueError(
                "Unapproved Python dependencies: " + ", ".join(sorted(unexpected))
            )


def unsupported_stack_message() -> str:
    return UNSUPPORTED_STACK_MESSAGE
