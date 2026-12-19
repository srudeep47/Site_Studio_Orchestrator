
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterator

from dotenv import load_dotenv
from daytona import Daytona

from app.policy import validate_candidate_paths


# Explicit path avoids dotenv's find_dotenv() stack inspection, which breaks
# when the caller is stdin (for example, `@' ... '@ | python -`).
load_dotenv(dotenv_path=Path(__file__).resolve().parent.parent / ".env")


@dataclass
class ExecutionResult:
    """Structured result from a sandbox command."""

    command: str
    exit_code: int
    output: str
    passed: bool


class DaytonaSandbox:
    """Manage isolated Daytona execution for Site-Studio."""

    DEFAULT_TIMEOUT = 120

    def __init__(self) -> None:
        self.client = Daytona()
        self.sandbox = None

    def create(self) -> str:
        """Create a new disposable sandbox."""

        if self.sandbox is not None:
            raise RuntimeError("Sandbox already created")

        self.sandbox = self.client.create()
        return self.sandbox.id

    def execute_result(
        self,
        command: str,
        timeout: int = DEFAULT_TIMEOUT,
        cwd: str | None = None,
    ) -> ExecutionResult:
        """Execute a command and return its exit status and output."""

        if self.sandbox is None:
            raise RuntimeError("No active sandbox")

        if not isinstance(timeout, int) or not 1 <= timeout <= 600:
            raise ValueError("Timeout must be between 1 and 600 seconds")

        result = self.sandbox.process.exec(
            command,
            cwd=cwd,
            timeout=timeout,
        )

        return ExecutionResult(
            command=command,
            exit_code=result.exit_code,
            output=result.result,
            passed=result.exit_code == 0,
        )

    def execute(
        self,
        command: str,
        timeout: int = DEFAULT_TIMEOUT,
        cwd: str | None = None,
    ) -> str:
        """Execute a command, raising on nonzero exit status."""

        result = self.execute_result(
            command,
            timeout=timeout,
            cwd=cwd,
        )

        if not result.passed:
            raise RuntimeError(
                f"Command failed (exit {result.exit_code}): "
                f"{result.output}"
            )

        return result.output

    def upload_project(
        self,
        files: list[dict[str, str]],
    ) -> int:
        """Upload validated project files to the sandbox."""

        if self.sandbox is None:
            raise RuntimeError("No active sandbox")

        if not files:
            raise ValueError("No project files supplied")

        paths = [file["path"] for file in files]
        validate_candidate_paths(paths)

        for path in paths:
            relative = PurePosixPath(path)

            if (
                not path
                or "\\" in path
                or relative.is_absolute()
                or any(part in (".", "..") for part in path.split("/"))
                or ":" in path
            ):
                raise ValueError(f"Unsafe project path: {path}")

        if len(paths) != len(set(paths)):
            raise ValueError("Duplicate project file paths")

        work_dir = self.sandbox.get_work_dir()
        root = f"{work_dir.rstrip('/')}/site-studio"

        self.sandbox.fs.create_folder(root, "755")
        created_dirs = {root}

        for file in files:
            relative = PurePosixPath(file["path"])
            destination = str(PurePosixPath(root) / relative)

            parent = PurePosixPath(destination).parent
            directories = []

            while str(parent) != root:
                directories.append(str(parent))
                parent = parent.parent

            for directory in reversed(directories):
                if directory not in created_dirs:
                    self.sandbox.fs.create_folder(
                        directory,
                        "755",
                    )
                    created_dirs.add(directory)

            content = file["content"]

            if not isinstance(content, str):
                raise TypeError(
                    f"File content must be text: {file['path']}"
                )

            self.sandbox.fs.upload_file(
                content.encode("utf-8"),
                destination,
            )

        return len(files)

    def cleanup(self) -> None:
        """Delete the active sandbox."""

        if self.sandbox is not None:
            sandbox = self.sandbox
            self.client.delete(sandbox)
            self.sandbox = None


@contextmanager
def sandbox_session() -> Iterator[DaytonaSandbox]:
    """Create a sandbox and clean it up on exit."""

    runner = DaytonaSandbox()

    try:
        runner.create()
        yield runner
    finally:
        runner.cleanup()
