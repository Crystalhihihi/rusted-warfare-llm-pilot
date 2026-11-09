from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from .contracts import Role


@dataclass(frozen=True, slots=True)
class ModelSettings:
    alias: str
    effort: str


@dataclass(frozen=True, slots=True)
class Settings:
    roles: tuple[Role, ...]
    models: dict[str, ModelSettings]
    fast_model: str
    fast_base_url: str
    fast_key_env: str
    fast_enabled: bool
    allow_multiplayer: bool
    allow_forced_interrupt: bool
    match_directory: Path


def load_settings(path: str | Path) -> Settings:
    config_path = Path(path)
    with config_path.open("rb") as handle:
        raw = tomllib.load(handle)
    runtime = raw["runtime"]
    roles = tuple(Role(role) for role in runtime["roles"])
    allowed = {Role.COMMANDER, Role.LAND, Role.BUILD, Role.AIR, Role.NAVY}
    if not roles or not set(roles) <= allowed or len(set(roles)) != len(roles):
        raise ValueError("select one or more distinct slow roles")
    models = {
        role.value: ModelSettings(raw["models"][role.value]["alias"], raw["models"][role.value]["effort"])
        for role in roles
    }
    if Role.COMMANDER in roles and models[Role.COMMANDER.value].effort != "high":
        raise ValueError("commander effort must be high")
    if any(models[role.value].effort != "max" for role in roles if role != Role.COMMANDER):
        raise ValueError("middle role effort must be max")
    fast = raw["models"]["fast"]
    if not fast.get("enable_thinking") is False:
        raise ValueError("fast model thinking must be disabled")
    match_dir = Path(runtime["match_directory"])
    if not match_dir.is_absolute():
        match_dir = config_path.parent / match_dir
    return Settings(
        roles=roles,
        models=models,
        fast_model=fast["model"],
        fast_base_url=fast["base_url"],
        fast_key_env=fast["api_key_env"],
        fast_enabled=bool(runtime["fast_enabled"]),
        allow_multiplayer=bool(runtime.get("allow_multiplayer", False)),
        allow_forced_interrupt=bool(runtime["allow_forced_interrupt"]),
        match_directory=match_dir,
    )
