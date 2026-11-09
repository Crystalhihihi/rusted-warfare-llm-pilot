from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping

from bridge.rts.contracts import Role


COMMANDER_MODEL_ID = "kimi-code/k3.1-pro"
MIDDLE_MODEL_ID = "kimi-code/kimi-for-coding"


@dataclass(frozen=True, slots=True)
class SeatConfig:
    role: Role
    model_id: str
    thinking: str
    mode: str = "auto"

    def __post_init__(self) -> None:
        if self.role not in {Role.COMMANDER, Role.LAND, Role.BUILD, Role.AIR, Role.NAVY}:
            raise ValueError("not a slow-layer seat")
        if not self.model_id or self.thinking not in {"low", "high", "max"}:
            raise ValueError("invalid seat model configuration")
        if self.mode != "auto":
            raise ValueError("seat mode is fixed to auto")


def _middle_config(role: Role) -> SeatConfig:
    return SeatConfig(role, MIDDLE_MODEL_ID, "max")


SEAT_CONFIGS: Mapping[Role, SeatConfig] = MappingProxyType({
    Role.COMMANDER: SeatConfig(Role.COMMANDER, COMMANDER_MODEL_ID, "high"),
    Role.LAND: _middle_config(Role.LAND),
    Role.BUILD: _middle_config(Role.BUILD),
    Role.AIR: _middle_config(Role.AIR),
    Role.NAVY: _middle_config(Role.NAVY),
})

SLOW_ROLES = tuple(SEAT_CONFIGS)
