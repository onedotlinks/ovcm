"""Versioned job manifest (schema_version 1) and wire models."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .registry import HANDLERS


class Resources(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cpu_slots: int = Field(1, ge=1, le=64)
    memory_mib: int = Field(256, ge=16, le=1024 * 1024)
    scratch_mib: int = Field(64, ge=0, le=1024 * 1024)
    # Process-tree RSS that stops the job; defaults to memory_mib (the reservation).
    memory_limit_mib: int | None = Field(None, ge=16, le=1024 * 1024)


class Constraints(BaseModel):
    model_config = ConfigDict(extra="forbid")
    os: list[Literal["windows", "darwin", "linux"]] | None = None
    architecture: str | None = None
    # Restrict placement to these node ids or names (used by `ovcm benchmark`).
    nodes: list[str] | None = None
    # All placement is on the private LAN; kept for manifest compatibility.
    local_only: bool = True
    # Required runtimes on the worker, e.g. {"node": ">=24"}.
    runtimes: dict[str, str] | None = None


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    timeout_seconds: int = Field(300, ge=1, le=7 * 24 * 3600)
    max_attempts: int = Field(2, ge=1, le=5)
    idempotent: bool = True
    priority: int = Field(0, ge=-100, le=100)
    # Cancel the job if no worker has started it this long after submission (None: wait forever).
    start_within_s: int | None = Field(None, ge=60, le=7 * 24 * 3600)


class Validation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["sha256", "reference"] = "sha256"


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1] = 1
    handler: str
    parameters: dict = Field(default_factory=dict)
    resources: Resources = Field(default_factory=Resources)
    constraints: Constraints = Field(default_factory=Constraints)
    policy: Policy = Field(default_factory=Policy)
    validation: Validation = Field(default_factory=Validation)

    @field_validator("handler")
    @classmethod
    def _known_handler(cls, v: str) -> str:
        if v not in HANDLERS:
            raise ValueError(f"unknown handler {v!r}; allowed: {sorted(HANDLERS)}")
        return v

    def checked(self, allow_project_batch: bool = False) -> "Manifest":
        """Validate handler-specific parameters. Raises ValueError.

        ``allow_project_batch`` is only set by the master itself for a sharded project run.
        """
        spec = HANDLERS[self.handler]
        self.parameters = spec.params_model.model_validate(self.parameters).model_dump()
        if self.handler == "batch.map":
            inner = self.parameters["handler"]
            if inner not in HANDLERS or HANDLERS[inner].kind == "master" or (inner == "project.run" and not allow_project_batch):
                raise ValueError(f"batch.map cannot run handler {inner!r}")
            # Normalise each item so defaults reach the child jobs.
            self.parameters["items"] = [
                HANDLERS[inner].params_model.model_validate(item).model_dump()
                for item in self.parameters["items"]
            ]
        return self
