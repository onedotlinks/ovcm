"""Allowlisted job handlers (the registry; implementations live in ``ovcm.handlers``).

Only handlers registered here can run. ``kind`` says where a handler executes:

* ``subprocess`` - in a child Python process on the worker, inside a per-job directory
* ``agent``      - inside the worker agent itself (it needs the agent's connection)
* ``master``     - expanded by the master; never sent to a worker
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from pydantic import BaseModel, ConfigDict, Field

from .handlers import cpu, io


class CpuParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    blocks: int = Field(64, ge=1, le=4096)
    rounds: int = Field(20000, ge=1, le=10_000_000)
    seed: int = 42


class IoParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    size_mib: int = Field(64, ge=1, le=2048)
    block_kib: int = Field(1024, ge=4, le=16384)


class NetworkParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    size_mib: int = Field(16, ge=1, le=256)
    pings: int = Field(5, ge=1, le=50)


class ProjectStepParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    argv: list[str] = Field(min_length=1)
    kind: str = "run"


class ShardParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    index: int = Field(ge=1)
    total: int = Field(ge=2, le=64)


class ProjectRunParams(BaseModel):
    """Filled in by the master from a registered project, never taken from a client."""
    model_config = ConfigDict(extra="forbid")
    project: str
    steps: list[ProjectStepParams] = Field(min_length=1)
    bundle: dict  # {"sha256", "size", "files", "bytes"}
    artifacts: list[str] = Field(default_factory=list)
    cache_key_files: list[str] = Field(default_factory=list)
    runtimes: dict[str, str] = Field(default_factory=dict)
    git: dict = Field(default_factory=dict)
    shard: ShardParams | None = None


class BatchMapParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    handler: str
    items: list[dict] = Field(min_length=1, max_length=10_000)


@dataclass(frozen=True)
class HandlerSpec:
    name: str
    version: int
    kind: str
    params_model: type[BaseModel]
    work_units: Callable[[dict], float]
    # Master-side check of a reported result: returns (ok, note).
    verify: Callable[[dict, dict], tuple[bool, str]] | None = None


HANDLERS: dict[str, HandlerSpec] = {
    "benchmark.cpu": HandlerSpec(
        "benchmark.cpu", 1, "subprocess", CpuParams,
        work_units=lambda p: p["blocks"] * p["rounds"],
        verify=cpu.verify,
    ),
    "benchmark.io": HandlerSpec(
        "benchmark.io", 1, "subprocess", IoParams,
        work_units=lambda p: p["size_mib"],
        verify=io.verify,
    ),
    "benchmark.network": HandlerSpec(
        "benchmark.network", 1, "agent", NetworkParams,
        work_units=lambda p: p["size_mib"],
    ),
    "project.run": HandlerSpec(
        "project.run", 1, "agent", ProjectRunParams,
        work_units=lambda p: len(p["steps"]),
    ),
    "batch.map": HandlerSpec(
        "batch.map", 1, "master", BatchMapParams,
        work_units=lambda p: len(p["items"]),
    ),
}

# Handlers that run the owner's project code; a worker must opt in (`ovcm projects on`).
OPT_IN = {"project.run"}


def worker_handlers(allow_projects: bool = False) -> list[dict]:
    """Handlers a worker agent of this version can execute."""
    return [{"name": h.name, "version": h.version} for h in HANDLERS.values()
            if h.kind != "master" and (allow_projects or h.name not in OPT_IN)]
