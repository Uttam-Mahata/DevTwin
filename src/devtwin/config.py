"""Configuration: process settings (env) + devtwin/team topology (YAML).

One process can host many devtwins. Each devtwin owns its identity, credentials, channels, repos and
governance policy; teams group devtwins and share a semantic (and optionally episodic) memory tier.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class PluginRef(BaseModel):
    """Points at a registered provider plus its free-form settings."""

    provider: str
    name: str = ""                      # instance name; defaults to provider
    settings: dict[str, Any] = Field(default_factory=dict)

    def instance_name(self) -> str:
        return self.name or self.provider


class RepoSpec(BaseModel):
    name: str
    url: str
    base_ref: str = "origin/main"
    codehost: str = ""                  # instance name of a codehost plugin
    protected_branches: list[str] = Field(default_factory=lambda: ["main", "master", "release/*"])


class Budgets(BaseModel):
    max_turns: int = 25
    max_budget_usd: float = 2.00
    timeout_ms: int = 300_000
    daily_budget_usd: float = 20.0
    max_concurrent_sandboxes: int = 2


class RetrievalPolicy(BaseModel):
    semantic_k: int = 4
    semantic_min_score: float = 0.78
    episodic_k: int = 3
    episodic_min_score: float = 0.75
    task_k: int = 5
    recent_tasks_k: int = 5
    stm_token_limit: int = 6_000
    stm_keep_last: int = 8


class GovernancePolicy(BaseModel):
    rollout_phase: int = 1              # 1 shadow, 2 low-risk autonomy, 3 selective space autonomy
    known_teammates: list[str] = Field(default_factory=list)
    autonomous_spaces: list[str] = Field(default_factory=list)
    autonomy_min_score: float = 0.85
    auto_footer: str = "[auto-drafted]"
    owned_services: list[str] = Field(default_factory=list)

    @field_validator("rollout_phase")
    @classmethod
    def _phase(cls, v: int) -> int:
        if v not in (1, 2, 3):
            raise ValueError("rollout_phase must be 1, 2 or 3")
        return v


class DevTwinProfile(BaseModel):
    id: str
    owner_email: str
    display_name: str = ""
    team: str | None = None
    command_channel: str = "gchat"      # channel instance hosting the owner's self-DM
    self_dm_target: str = ""            # e.g. spaces/AAAA… for Google Chat
    channels: list[PluginRef] = Field(default_factory=list)
    codehosts: list[PluginRef] = Field(default_factory=list)
    repos: list[RepoSpec] = Field(default_factory=list)
    budgets: Budgets = Field(default_factory=Budgets)
    retrieval: RetrievalPolicy = Field(default_factory=RetrievalPolicy)
    governance: GovernancePolicy = Field(default_factory=GovernancePolicy)
    worker_env: dict[str, str] = Field(default_factory=dict)  # extra env for this devtwin's worker
    claude_token_file: str = ""         # per-devtwin Claude credential; falls back to settings

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not v.replace("-", "").replace("_", "").isalnum() or "." in v:
            raise ValueError("devtwin id must be [A-Za-z0-9_-]")
        return v

    def repo(self, name: str) -> RepoSpec | None:
        return next((r for r in self.repos if r.name == name), None)


class TeamProfile(BaseModel):
    id: str
    shared_episodic: bool = True


class Topology(BaseModel):
    teams: list[TeamProfile] = Field(default_factory=list)
    devtwins: list[DevTwinProfile] = Field(default_factory=list)
    llm: PluginRef = Field(default_factory=lambda: PluginRef(provider="claude_worker"))
    embedder: PluginRef = Field(default_factory=lambda: PluginRef(provider="hashing"))
    sanitizer: PluginRef = Field(default_factory=lambda: PluginRef(provider="delimiter"))
    locks: PluginRef = Field(default_factory=lambda: PluginRef(provider="auto"))
    telemetry: PluginRef = Field(default_factory=lambda: PluginRef(provider="audit"))
    memory: PluginRef = Field(default_factory=lambda: PluginRef(provider="default"))

    def devtwin(self, devtwin_id: str) -> DevTwinProfile:
        for t in self.devtwins:
            if t.id == devtwin_id:
                return t
        raise KeyError(f"unknown devtwin {devtwin_id!r}")

    def team(self, team_id: str | None) -> TeamProfile | None:
        return next((t for t in self.teams if t.id == team_id), None) if team_id else None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DEVTWIN_", env_file=".env", extra="ignore")

    config_file: Path = Path("config/devtwins.yaml")
    database_url: str = ""              # empty => in-memory checkpointer/store (dev & tests)
    workspace: Path = Path("/workspace")
    worker_cmd: str = "node worker/src/index.mjs"
    claude_token_file: str = ""         # file containing CLAUDE_CODE_OAUTH_TOKEN
    stm_ttl_minutes: int = 30 * 24 * 60
    http_host: str = "0.0.0.0"
    http_port: int = 8080
    azdo_webhook_secret: str = ""       # basic-auth password configured on the service hook
    log_level: str = "INFO"
    # Engineering worker backend: "subprocess", "gvisor_pod", or "agent_sandbox".
    worker_backend: str = "subprocess"
    sandbox_image: str = ""
    sandbox_pvc: str = "devtwin-workspace-devtwin-orchestrator-0"
    sandbox_runtime_class: str = "gvisor"
    sandbox_node_name: str = ""         # set from the downward API (spec.nodeName) for RWO co-location
    sandbox_cpu: str = "1"
    sandbox_memory: str = "3Gi"
    sandbox_egress_proxy: str = ""      # optional L7 proxy URL; omits Claude token from sandbox when set
    sandbox_template: str = "devtwin-gvisor"


def _expand(obj: Any) -> Any:
    if isinstance(obj, str):
        return os.path.expandvars(obj)
    if isinstance(obj, list):
        return [_expand(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _expand(v) for k, v in obj.items()}
    return obj


def load_topology(path: Path) -> Topology:
    data = yaml.safe_load(Path(path).read_text()) or {}
    topo = Topology.model_validate(_expand(data))
    ids = [t.id for t in topo.devtwins]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate devtwin ids")
    return topo
