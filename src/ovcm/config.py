"""Local configuration: where OVCM keeps its files and what role this machine plays.

Everything lives under one *home* directory so that install, upgrade and uninstall
touch a single, user-owned location. The home defaults to the platform's per-user
data directory and can be overridden with ``--home`` or ``OVCM_HOME`` (tests use this).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Literal

import platformdirs
from pydantic import BaseModel, Field, model_validator

from .security import write_private

CONFIG_FILE = "config.json"


def default_home() -> Path:
    env = os.environ.get("OVCM_HOME")
    if env:
        return Path(env).expanduser().resolve()
    return Path(platformdirs.user_data_dir("ovcm", appauthor=False)).resolve()


class MasterConfig(BaseModel):
    # Every address the master can be reached at, on every network it is used on
    # (e.g. the home Wi-Fi IP and the office Wi-Fi IP, optionally a hostname). All are
    # in the server certificate and offered to workers. The worker listener binds to
    # each listed IP that this machine currently has, and follows network changes.
    advertise: list[str]
    # Optional human labels per address, e.g. {"192.168.1.10": "home"}.
    labels: dict[str, str] = Field(default_factory=dict)
    # Registered projects (Gate 5): reviewed command templates, see ovcm.projects.
    projects: dict[str, dict] = Field(default_factory=dict)
    # How often the running master re-checks which advertised addresses are present.
    network_poll_s: float = 10.0
    port: int = 8443
    # Loopback-only listener for the dashboard and the admin API.
    admin_port: int = 8444
    data_dir: str
    heartbeat_interval_s: float = 5.0
    heartbeat_timeout_s: float = 30.0
    lease_seconds: float = 60.0
    scheduler_interval_s: float = 1.0
    # Memory each worker must keep free beyond any reservation.
    headroom_mib: int = 1024
    # Per-worker override by node name, e.g. {"laptop1": 512} for a spare laptop nobody works on.
    node_headroom_mib: dict[str, int] = Field(default_factory=dict)
    # Seconds between two job starts on the same worker (0: no staggering).
    start_stagger_s: float = 60.0
    max_artifact_bytes: int = 64 * 1024 * 1024
    # Disk pool (ovcm.master.pool): the master's own share, e.g. "<drive>:\ovcm-pool" on a
    # larger drive (None: the master holds no pool data itself). Quotas are defaults for new holders;
    # each holder's quota is then changed from the dashboard or `ovcm pool quota`.
    pool_dir: str | None = None
    pool_replicas: int = Field(2, ge=1, le=5)
    pool_master_quota_mib: int = 100 * 1024
    pool_worker_quota_mib: int = 20 * 1024
    # Holding area on the master for chunks not yet copied anywhere (used while pool_dir is absent).
    pool_staging_mib: int = 2048
    max_attempt_artifact_bytes: int = 256 * 1024 * 1024

    @model_validator(mode="after")
    def _lease_outlives_heartbeat_timeout(self) -> "MasterConfig":
        # Otherwise a lost job can be requeued and handed back to the dead worker
        # before that worker's heartbeat counts as stale.
        if self.lease_seconds <= self.heartbeat_timeout_s:
            raise ValueError("lease_seconds must be greater than heartbeat_timeout_s")
        return self


class WorkerConfig(BaseModel):
    # The master address that worked most recently (tried first).
    master_url: str
    # Every known address of the master (home, office, ...). The agent fails over
    # between them and refreshes this list from the master's heartbeat replies.
    master_urls: list[str] = Field(default_factory=list)
    data_dir: str
    # Upper scheduling budgets advertised to the master. Real free memory is still
    # checked at admission time; these never act as guarantees.
    cpu_slots: int
    memory_mib: int
    scratch_mib: int = 4096
    # Set when this agent runs on the master's own machine. The scheduler penalises
    # such a node unless the owner opted in on the master.
    is_master_host: bool = False
    node_id: str | None = None
    scratch_retention_s: int = 24 * 3600
    # Accept releases pushed by the master (`ovcm autoupdate off` to refuse them).
    auto_update: bool = True
    # Run registered project code (builds/tests) sent by the master: off until the owner opts in.
    allow_projects: bool = False
    # Give disk space to the master's disk pool (`ovcm pool off` refuses new data; what is
    # already here is first copied elsewhere by the master, then deleted).
    pool_enabled: bool = True
    # Where pool chunks are kept (default: <data_dir>/pool).
    pool_dir: str | None = None
    # The master's addresses in its order of preference (first = preferred, e.g. a LAN cable),
    # as last sent by the master. Every prefer_check_s the agent moves to the first of them that
    # answers, so it returns to the cable by itself after a Wi-Fi failover. 0 = off.
    preferred_urls: list[str] = Field(default_factory=list)
    prefer_check_s: float = 60.0

    def all_urls(self) -> list[str]:
        """Known master URLs, most recently working first, without duplicates."""
        return list(dict.fromkeys([self.master_url, *self.master_urls]))


class Config(BaseModel):
    role: Literal["master", "worker"]
    name: str
    master: MasterConfig | None = None
    worker: WorkerConfig | None = None
    extra: dict = Field(default_factory=dict)


class Home:
    """Resolved layout of one OVCM home directory."""

    def __init__(self, root: Path | None = None):
        self.root = (root or default_home()).resolve()

    @property
    def config_path(self) -> Path:
        return self.root / CONFIG_FILE

    @property
    def secrets(self) -> Path:
        return self.root / "secrets"

    @property
    def run(self) -> Path:
        return self.root / "run"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    def exists(self) -> bool:
        return self.config_path.exists()

    def load(self) -> Config:
        if not self.config_path.exists():
            raise FileNotFoundError(
                f"No OVCM configuration at {self.config_path}. Run `ovcm init` first."
            )
        return Config.model_validate_json(self.config_path.read_text(encoding="utf-8"))

    def save(self, cfg: Config) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(cfg.model_dump_json(indent=2), encoding="utf-8")
        os.replace(tmp, self.config_path)

    def ensure_dirs(self) -> None:
        for d in (self.root, self.secrets, self.run, self.logs):
            d.mkdir(parents=True, exist_ok=True)

    # Secrets are small JSON/PEM files readable only by the current user.
    def write_secret(self, name: str, data: str | bytes) -> Path:
        self.secrets.mkdir(parents=True, exist_ok=True)
        path = self.secrets / name
        write_private(path, data)
        return path

    def read_secret(self, name: str) -> str:
        return (self.secrets / name).read_text(encoding="utf-8")

    def read_secret_json(self, name: str) -> dict:
        return json.loads(self.read_secret(name))
