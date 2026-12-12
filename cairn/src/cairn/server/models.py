from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator


# mcp_vars keys double as MCP-config placeholders ({key}); keep them to a safe
# identifier shape. `project_id` is reserved for a dispatcher-provided builtin.
MCP_VAR_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*$")
RESERVED_MCP_VAR_KEYS = frozenset({"project_id", "project_scratch_dir"})
MAX_MCP_VARS = 32
MAX_MCP_VAR_KEY_LEN = 64
MAX_MCP_VAR_VALUE_LEN = 1024


def validate_mcp_vars(value: dict[str, str]) -> dict[str, str]:
    if len(value) > MAX_MCP_VARS:
        raise ValueError(f"at most {MAX_MCP_VARS} mcp_vars allowed")
    cleaned: dict[str, str] = {}
    for key, raw in value.items():
        if not MCP_VAR_KEY_RE.match(key) or len(key) > MAX_MCP_VAR_KEY_LEN:
            raise ValueError(f"invalid mcp_vars key: {key!r} (use ^[a-z][a-z0-9_]*$)")
        if key in RESERVED_MCP_VAR_KEYS:
            raise ValueError(f"mcp_vars key {key!r} is reserved")
        if not isinstance(raw, str):
            raise ValueError(f"mcp_vars value for {key!r} must be a string")
        text = raw.strip()
        if not text:
            raise ValueError(f"mcp_vars value for {key!r} must not be empty")
        if len(text) > MAX_MCP_VAR_VALUE_LEN:
            raise ValueError(f"mcp_vars value for {key!r} is too long")
        cleaned[key] = text
    return cleaned


class Settings(BaseModel):
    intent_timeout: int = Field(ge=5)
    reason_timeout: int = Field(ge=5)
    complete_min_confidence: float = Field(default=0.0, ge=0.0, le=1.0)


class Fact(BaseModel):
    id: str
    description: str
    confidence: float | None = None


class Intent(BaseModel):
    id: str
    from_: list[str] = Field(alias="from")
    to: str | None = None
    description: str
    creator: str
    worker: str | None = None
    priority: float | None = None
    last_heartbeat_at: str | None = None
    created_at: str
    concluded_at: str | None = None

    model_config = {"populate_by_name": True}


class Hint(BaseModel):
    id: str
    content: str
    creator: str
    created_at: str


class ProjectReason(BaseModel):
    worker: str
    trigger: str
    started_at: str
    last_heartbeat_at: str


class ProjectMeta(BaseModel):
    id: str
    title: str
    status: Literal["active", "stopped", "completed"]
    bootstrap_enabled: bool
    created_at: str
    reason: ProjectReason | None = None
    # Per-project substitution values for worker MCP-server config placeholders
    # (e.g. {sample_path}). Consumed by the dispatcher, opaque to the server.
    mcp_vars: dict[str, str] = Field(default_factory=dict)


class ProjectSummary(ProjectMeta):
    fact_count: int
    intent_count: int
    working_intent_count: int
    unclaimed_intent_count: int
    hint_count: int


class ProjectDetail(BaseModel):
    project: ProjectMeta
    facts: list[Fact]
    intents: list[Intent]
    hints: list[Hint]


class CreateHintInline(BaseModel):
    content: str
    creator: str

    @field_validator("content", "creator")
    @classmethod
    def validate_non_empty_text(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("must not be empty")
        return text


class CreateProjectRequest(BaseModel):
    title: str
    origin: str
    goal: str
    bootstrap_enabled: bool = True
    hints: list[CreateHintInline] | None = None
    mcp_vars: dict[str, str] = Field(default_factory=dict)

    @field_validator("title", "origin", "goal")
    @classmethod
    def validate_non_empty_text(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("must not be empty")
        return text

    @field_validator("mcp_vars")
    @classmethod
    def validate_mcp_vars_field(cls, value: dict[str, str]) -> dict[str, str]:
        return validate_mcp_vars(value)


class CreateHintRequest(BaseModel):
    content: str
    creator: str

    @field_validator("content", "creator")
    @classmethod
    def validate_non_empty_text(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("must not be empty")
        return text


class CreateIntentRequest(BaseModel):
    from_: list[str] = Field(alias="from", min_length=1)
    description: str
    creator: str
    worker: str | None = None
    priority: float | None = None

    model_config = {"populate_by_name": True}

    @field_validator("description", "creator", "worker")
    @classmethod
    def validate_non_empty_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = value.strip()
        if not text:
            raise ValueError("must not be empty")
        return text

    @field_validator("priority")
    @classmethod
    def validate_priority(cls, value: float | None) -> float | None:
        if value is None:
            return None
        if not 0.0 <= value <= 1.0:
            raise ValueError("priority must be between 0.0 and 1.0")
        return float(value)

    @field_validator("from_")
    @classmethod
    def validate_fact_ids(cls, value: list[str]) -> list[str]:
        cleaned = []
        for item in value:
            text = item.strip()
            if not text:
                raise ValueError("fact ids must not be empty")
            cleaned.append(text)
        return cleaned


class HeartbeatRequest(BaseModel):
    worker: str

    @field_validator("worker")
    @classmethod
    def validate_non_empty_text(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("must not be empty")
        return text


class UpdateIntentPriorityRequest(BaseModel):
    priority: float | None = None

    @field_validator("priority")
    @classmethod
    def validate_priority(cls, value: float | None) -> float | None:
        if value is None:
            return None
        if not 0.0 <= value <= 1.0:
            raise ValueError("priority must be between 0.0 and 1.0")
        return float(value)


class ReasonClaimRequest(BaseModel):
    worker: str
    trigger: str

    @field_validator("worker", "trigger")
    @classmethod
    def validate_non_empty_text(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("must not be empty")
        return text


class ConcludeRequest(BaseModel):
    worker: str
    description: str
    confidence: float | None = None

    @field_validator("worker", "description")
    @classmethod
    def validate_non_empty_text(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("must not be empty")
        return text

    @field_validator("confidence")
    @classmethod
    def validate_confidence(cls, value: float | None) -> float | None:
        if value is None:
            return None
        if not 0.0 <= value <= 1.0:
            raise ValueError("confidence must be between 0.0 and 1.0")
        return float(value)


class CompleteRequest(BaseModel):
    from_: list[str] = Field(alias="from", min_length=1)
    description: str
    worker: str

    model_config = {"populate_by_name": True}

    @field_validator("description", "worker")
    @classmethod
    def validate_non_empty_text(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("must not be empty")
        return text

    @field_validator("from_")
    @classmethod
    def validate_fact_ids(cls, value: list[str]) -> list[str]:
        cleaned = []
        for item in value:
            text = item.strip()
            if not text:
                raise ValueError("fact ids must not be empty")
            cleaned.append(text)
        return cleaned


class ConcludeResponse(BaseModel):
    fact: Fact
    intent: Intent


class UpdateProjectStatusRequest(BaseModel):
    status: Literal["active", "stopped"]


class UpdateProjectTitleRequest(BaseModel):
    title: str

    @field_validator("title")
    @classmethod
    def validate_non_empty_text(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("must not be empty")
        return text


class ReopenRequest(BaseModel):
    description: str
    creator: str

    @field_validator("description", "creator")
    @classmethod
    def validate_non_empty_text(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("must not be empty")
        return text


class ReopenResponse(BaseModel):
    project: ProjectMeta
    fact: Fact
    intent: Intent
