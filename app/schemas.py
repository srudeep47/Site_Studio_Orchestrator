from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

SUPPORTED_STACK = "react-fastapi-postgres"
UNSUPPORTED_STACK_MESSAGE = (
    "I can currently generate projects using a React frontend and a FastAPI backend "
    "with PostgreSQL. Please submit a request for that stack."
)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RunRequest(StrictModel):
    project_id: str = Field(min_length=1, max_length=100)
    base_revision: str = Field(min_length=1, max_length=100)
    prompt: str = Field(min_length=10, max_length=12_000)


class ReviewDecision(StrictModel):
    approved: bool
    feedback: str | None = Field(default=None, max_length=2_000)


class EntityField(StrictModel):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,49}$")
    type: Literal["string", "integer", "number", "boolean", "date", "datetime", "email"]
    required: bool = True
    validation: str | None = Field(default=None, max_length=300)


class EntityContract(StrictModel):
    name: str = Field(pattern=r"^[A-Z][A-Za-z0-9]{0,49}$")
    fields: list[EntityField] = Field(min_length=1, max_length=30)


class ApiOperation(StrictModel):
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    path: str = Field(pattern=r"^/[A-Za-z0-9_/{}/-]*$")
    purpose: str = Field(min_length=3, max_length=300)


class ArchitectureContract(StrictModel):
    title: str = Field(min_length=3, max_length=120)
    summary: str = Field(min_length=10, max_length=1_000)
    audience: str = Field(min_length=3, max_length=300)
    pages: list[str] = Field(min_length=1, max_length=20)
    entities: list[EntityContract] = Field(min_length=1, max_length=20)
    api_operations: list[ApiOperation] = Field(min_length=1, max_length=60)
    acceptance_checks: list[str] = Field(min_length=1, max_length=30)
    assumptions: list[str] = Field(default_factory=list, max_length=20)
    clarifying_questions: list[str] = Field(default_factory=list, max_length=10)


class FilePatch(StrictModel):
    path: str = Field(min_length=1, max_length=240)
    operation: Literal["upsert"] = "upsert"
    content: str = Field(max_length=100_000)


class CodeBundle(StrictModel):
    files: list[FilePatch] = Field(min_length=1, max_length=30)
    summary: str = Field(min_length=3, max_length=1_000)

    @model_validator(mode="after")
    def validate_total_size_and_unique_paths(self) -> CodeBundle:
        if len({file.path for file in self.files}) != len(self.files):
            raise ValueError("A candidate cannot contain duplicate file paths")
        if sum(len(file.content.encode("utf-8")) for file in self.files) > 400_000:
            raise ValueError("Candidate content exceeds the 400 KB run limit")
        return self


class ManualCheck(StrictModel):
    action: str = Field(min_length=3, max_length=300)
    expected_result: str = Field(min_length=3, max_length=300)


class TestAgentOutput(StrictModel):
    manual_checks: list[ManualCheck] = Field(min_length=1, max_length=30)


class QualityFinding(StrictModel):
    severity: Literal["blocking", "warning", "info"]
    path: str
    line: int = Field(ge=1)
    finding: str = Field(min_length=3, max_length=500)


class QualityReview(StrictModel):
    findings: list[QualityFinding] = Field(default_factory=list, max_length=50)
    summary: str = Field(min_length=3, max_length=1_000)


class RunAcceptedResponse(StrictModel):
    run_id: str
    status: str
    idempotent_replay: bool = False


class EventRecord(StrictModel):
    run_id: str
    sequence: int
    stage: str
    state: str
    message: str
    timestamp: str
    metadata: dict[str, str | int | bool] = Field(default_factory=dict)


class PlanApprovalBody(StrictModel):
    approved: bool
    feedback: str | None = Field(default=None, max_length=2_000)
    edited_plan: ArchitectureContract | None = None


class CandidateReviewBody(StrictModel):
    approved: bool
    feedback: str | None = Field(default=None, max_length=2_000)
