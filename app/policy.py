from __future__ import annotations

import json
import re
from pathlib import PurePosixPath

from app.schemas import UNSUPPORTED_STACK_MESSAGE

_UNSUPPORTED_STACKS = re.compile(
    r"\b("
    r"react(?:\.js)?|next(?:\.js)?|express(?:\.js)?|node(?:\.js)?|django|flask|angular|"
    r"svelte(?:kit)?|rails|spring(?:\s+boot)?|asp\.net|laravel|nest(?:\.js)?|"
    r"ruby\s+on\s+rails|phoenix"
    r")\b",
    re.IGNORECASE,
)
_NEGATION = re.compile(r"\b(?:not|avoid|without|instead of|rather than|excluding)\s*$", re.I)
_ALLOWED_ROOTS = ("frontend/", "backend/", "tests/")
_ALLOWED_ROOT_FILES = {"README.md", "sandbox.json"}
_ALLOWED_NPM_DEPENDENCIES = {
    "vue",
    "vite",
    "@vitejs/plugin-vue",
}
_ALLOWED_PYTHON_DEPENDENCIES = {
    "fastapi",
    "python-multipart",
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


def validate_sandbox_manifest(content: str) -> None:
    """Accept only the fixed, command-free launch profile supported by preview."""

    try:
        manifest = json.loads(content)
    except json.JSONDecodeError as exc:
        raise ValueError(f"sandbox.json must contain valid JSON: {exc.msg}") from exc

    expected = {
        "version": 1,
        "profile": "vue-fastapi-preview",
        "frontend_port": 5173,
        "backend_port": 8000,
        "backend_module": "app.main:app",
        "database": "sqlite",
    }
    if not isinstance(manifest, dict) or set(manifest) != set(expected):
        raise ValueError(
            "sandbox.json must declare the supported Vue + FastAPI SQLite preview profile"
        )
    if (
        type(manifest["version"]) is not int
        or manifest["version"] != expected["version"]
        or any(
            manifest[key] != value
            for key, value in expected.items()
            if key != "version"
        )
    ):
        raise ValueError(
            "sandbox.json must declare the supported Vue + FastAPI SQLite preview profile"
        )


def validate_dependency_manifest(path: str, content: str) -> None:
    normalized = validate_patch_path(path)
    if normalized == "frontend/package.json":
        import json

        try:
            manifest = json.loads(content)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"{normalized} must contain valid JSON: {exc.msg}"
            ) from exc

        scripts = manifest.get("scripts", {})

        if not isinstance(scripts, dict):
            raise ValueError("package.json scripts must be an object")

        if scripts.get("build") != "vite build":
            raise ValueError(
                "Frontend build script must be exactly 'vite build'"
            )

        unexpected_scripts = set(scripts) - {"build"}

        if unexpected_scripts:
            raise ValueError(
                "Unapproved npm scripts: "
                + ", ".join(sorted(unexpected_scripts))
            )

        dependencies = set(manifest.get("dependencies", {})) | set(
            manifest.get("devDependencies", {})
        )

        allowed_version_pattern = re.compile(
            r"^(?:\^|~)?\d+\.\d+\.\d+$"
        )

        for section_name in ("dependencies", "devDependencies"):
            section = manifest.get(section_name, {})

            if not isinstance(section, dict):
                raise ValueError(
                    f"{section_name} must be a JSON object"
                )

            for package, version in section.items():
                if not isinstance(version, str):
                    raise ValueError(
                        f"Invalid version for {package}"
                    )

                if not allowed_version_pattern.fullmatch(version):
                    raise ValueError(
                        f"Unapproved dependency version: "
                        f"{package}@{version}"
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
