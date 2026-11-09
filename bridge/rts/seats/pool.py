from __future__ import annotations

from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from bridge.rts.contracts import Role
from bridge.rts.seats.acp import ACPSeat, SeatReply, SubprocessACPTransport
from bridge.rts.seats.config import SEAT_CONFIGS, SLOW_ROLES


@dataclass(frozen=True, slots=True)
class SeatResult:
    role: Role
    ok: bool
    session_id: str | None = None
    text: str = ""
    stop_reason: str | None = None
    error: str | None = None


class SeatPool:
    def __init__(self, seats: Iterable[ACPSeat]) -> None:
        seat_list = list(seats)
        by_role = {seat.config.role: seat for seat in seat_list}
        if len(by_role) != len(seat_list) or set(by_role) != set(SLOW_ROLES):
            raise ValueError("seat pool requires exactly commander, land, build, air and navy")
        if len({id(seat.transport) for seat in seat_list}) != len(seat_list):
            raise ValueError("each seat requires an independent ACP transport")
        self.seats = by_role
        self._executor = ThreadPoolExecutor(max_workers=len(seat_list), thread_name_prefix="rts-seat")

    @classmethod
    def create(cls, cwd: str | Path) -> SeatPool:
        path = Path(cwd).resolve()
        seats = [
            ACPSeat(config, path, SubprocessACPTransport(path))
            for config in SEAT_CONFIGS.values()
        ]
        return cls(seats)

    def start_all(
        self,
        session_ids: Mapping[Role, str] | None = None,
        timeout_s: float | None = None,
    ) -> dict[Role, SeatResult]:
        ids = dict(session_ids or {})
        if set(ids) - set(SLOW_ROLES):
            raise ValueError("unknown slow-layer role")
        if any(not isinstance(session_id, str) or not session_id for session_id in ids.values()):
            raise ValueError("explicit session ids must be non-empty strings")
        if len(set(ids.values())) != len(ids):
            raise ValueError("slow-layer roles cannot resume a shared session")
        return self._run_all(
            self.seats.keys(),
            lambda role: self.seats[role].start(ids.get(role), timeout_s),
        )

    def prompt_all(
        self,
        prompts: Mapping[Role, str],
        timeout_s: float | None = None,
    ) -> dict[Role, SeatResult]:
        if not prompts or set(prompts) - set(SLOW_ROLES):
            raise ValueError("prompts must address at least one known slow-layer role")
        return self._run_all(
            prompts.keys(),
            lambda role: self.seats[role].prompt(prompts[role], timeout_s),
        )

    def close(self) -> None:
        try:
            for seat in self.seats.values():
                seat.close()
        finally:
            self._executor.shutdown(wait=True)

    def _run_all(
        self,
        roles: Iterable[Role],
        operation: Callable[[Role], str | SeatReply],
    ) -> dict[Role, SeatResult]:
        role_list = list(roles)
        futures = {role: self._executor.submit(self._capture, role, operation) for role in role_list}
        return {role: futures[role].result() for role in role_list}

    @staticmethod
    def _capture(
        role: Role,
        operation: Callable[[Role], str | SeatReply],
    ) -> SeatResult:
        try:
            result = operation(role)
            if isinstance(result, str):
                return SeatResult(role, True, session_id=result)
            return SeatResult(
                role,
                True,
                session_id=result.session_id,
                text=result.text,
                stop_reason=result.stop_reason,
            )
        except Exception as exc:
            return SeatResult(role, False, error=f"{type(exc).__name__}: {exc}")
