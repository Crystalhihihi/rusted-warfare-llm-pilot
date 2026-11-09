from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Callable, Mapping, Protocol, runtime_checkable

from .contracts import Command, Receipt, ReceiptStage, Role, Task, TaskStatus


@runtime_checkable
class Transport(Protocol):
    def send(self, command: Command) -> Receipt | None: ...


class RecordingTransport:
    def __init__(self, responder: Callable[[Command], Receipt | None] | None = None) -> None:
        self._responder = responder
        self.commands: list[Command] = []

    def send(self, command: Command) -> Receipt | None:
        self.commands.append(command)
        if self._responder is not None:
            return self._responder(command)
        return Receipt(command.request_id, ReceiptStage.RECEIVED, command.created_game_s)


@dataclass(frozen=True, slots=True)
class _StoredRequest:
    command: Command


_FAST_VERBS = {"move", "attackmove", "stop", "hold", "attack", "guard", "defend"}
_UNIT_VERBS = _FAST_VERBS | {"build", "buildq", "recycle", "repair", "train", "produce", "upgrade"}
_STAGE_RANK = {
    ReceiptStage.RECEIVED: 0,
    ReceiptStage.ACCEPTED: 1,
    ReceiptStage.STARTED: 2,
    ReceiptStage.PARTIAL: 3,
    ReceiptStage.DONE: 4,
    ReceiptStage.FAILED: 4,
}


class CommandExecutor:
    def __init__(
        self,
        tasks: Any,
        roster: Any,
        transport: Transport,
        *,
        base_seq: int | Callable[[], int] | None = None,
    ) -> None:
        self._tasks = tasks
        self._roster = roster
        self._transport = transport
        self._base_seq = base_seq
        self._requests: dict[str, _StoredRequest] = {}
        self._receipts: dict[str, Receipt] = {}
        self._history: dict[str, list[Receipt]] = {}
        self._errors: list[str] = []

    @property
    def receipts(self) -> Mapping[str, Receipt]:
        return MappingProxyType(self._receipts)

    @property
    def errors(self) -> tuple[str, ...]:
        return tuple(self._errors)

    def execute(self, command: Command, *, game_s: int, base_seq: int | None = None) -> Receipt:
        if not isinstance(command, Command):
            raise TypeError("command entry accepts only contracts.Command instances")
        if type(game_s) is not int or game_s < 0:
            raise ValueError("game_s must be a non-negative integer")
        previous = self._requests.get(command.request_id)
        if previous is not None:
            if previous.command != command:
                return self._failure(
                    command,
                    game_s,
                    "request_id_conflict",
                    "request_id was already used for a different command",
                    store=False,
                )
            return self._receipts[command.request_id]
        try:
            self._validate(command, game_s, base_seq)
        except (KeyError, PermissionError, TypeError, ValueError) as exc:
            code = str(exc).split(":", 1)[0].replace(" ", "_").strip("'\"") or "command_rejected"
            return self._failure(command, game_s, code, str(exc))
        self._requests[command.request_id] = _StoredRequest(command)
        received = Receipt(
            command.request_id,
            ReceiptStage.RECEIVED,
            game_s,
            detail={"task_id": command.task_id, "verb": command.verb},
        )
        self._receipts[command.request_id] = received
        self._history[command.request_id] = [received]
        try:
            result = self._transport.send(command)
        except Exception as exc:
            return self._failure(command, game_s, "transport_error", str(exc))
        if result is None:
            return self._receipts[command.request_id]
        if not isinstance(result, Receipt):
            return self._failure(command, game_s, "transport_protocol_error", "transport must return Receipt or None")
        if not self.record_receipt(result):
            return self._failure(command, game_s, "transport_protocol_error", "transport returned an uncorrelated or invalid receipt")
        return self._receipts[command.request_id]

    def submit(self, command: Command, *, game_s: int, base_seq: int | None = None) -> Receipt:
        return self.execute(command, game_s=game_s, base_seq=base_seq)

    def record_receipt(self, receipt: Receipt) -> bool:
        if not isinstance(receipt, Receipt):
            self._errors.append("receipt rejected: expected contracts.Receipt")
            return False
        stored = self._requests.get(receipt.request_id)
        if stored is None:
            self._errors.append(f"receipt rejected: unknown request_id {receipt.request_id}")
            return False
        command = stored.command
        current = self._receipts[receipt.request_id]
        if current == receipt:
            return True
        if not isinstance(receipt.detail, Mapping):
            return self._bad_receipt(receipt.request_id, "receipt detail must be an object")
        detail_task_id = receipt.detail.get("task_id")
        detail_request_id = receipt.detail.get("request_id")
        if detail_task_id is not None and detail_task_id != command.task_id:
            return self._bad_receipt(receipt.request_id, "task_id does not match the original command")
        if detail_request_id is not None and detail_request_id != receipt.request_id:
            return self._bad_receipt(receipt.request_id, "receipt detail request_id does not match")
        if receipt.game_s < command.created_game_s or receipt.game_s < current.game_s:
            return self._bad_receipt(receipt.request_id, "receipt time precedes the command or previous receipt")
        if current.stage.terminal or _STAGE_RANK[receipt.stage] < _STAGE_RANK[current.stage]:
            return self._bad_receipt(receipt.request_id, "receipt stage regresses or follows a terminal stage")
        if receipt.accepted_count < current.accepted_count:
            return self._bad_receipt(receipt.request_id, "accepted_count regresses")
        if receipt.stage is ReceiptStage.RECEIVED and current.stage is not ReceiptStage.RECEIVED:
            return self._bad_receipt(receipt.request_id, "received receipt follows execution progress")
        self._receipts[receipt.request_id] = receipt
        self._history[receipt.request_id].append(receipt)
        return True

    def apply_receipt(self, receipt: Receipt) -> bool:
        return self.record_receipt(receipt)

    def receipt_for(self, request_id: str) -> Receipt | None:
        return self._receipts.get(request_id)

    def history_for(self, request_id: str) -> tuple[Receipt, ...]:
        return tuple(self._history.get(request_id, ()))

    def command_for(self, request_id: str) -> Command | None:
        stored = self._requests.get(request_id)
        return stored.command if stored else None

    def _validate(self, command: Command, game_s: int, supplied_base_seq: int | None) -> None:
        if game_s < command.created_game_s:
            raise ValueError("command_not_yet_valid: command creation time is in the future")
        if command.expired(game_s):
            raise ValueError("command_expired: command validity has elapsed")
        current_base_seq = self._current_base_seq(supplied_base_seq)
        if command.base_seq > current_base_seq:
            raise ValueError(f"future_base_seq: current {current_base_seq}, got {command.base_seq}")
        if command.actor is Role.FAST and command.base_seq != current_base_seq:
            raise ValueError(f"stale_base_seq: fast commands require current base_seq {current_base_seq}, got {command.base_seq}")
        task = self._task(command.task_id)
        if task is None:
            raise KeyError("unknown_task: command task does not exist")
        if task.status is not TaskStatus.RUNNING:
            raise ValueError(f"task_not_running: task status is {task.status.value}")
        if game_s > task.due_game_s:
            raise ValueError("task_expired: task deadline has elapsed")
        expected_revision = command.payload.get("task_revision")
        if expected_revision is not None and expected_revision != task.revision:
            raise ValueError(f"stale_task_revision: expected {task.revision}, got {expected_revision}")
        if command.actor is Role.FAST:
            if command.verb not in _FAST_VERBS:
                raise PermissionError("fast_role_forbidden_verb: fast layer may only make simple field choices")
        elif command.actor is not task.assignee:
            raise PermissionError("actor_not_task_assignee: only the assignee or fast layer may execute this task")
        units = self._command_units(command)
        if command.verb == "upgrade":
            if command.actor is not Role.BUILD:
                raise PermissionError("upgrade_requires_build_role")
            target = command.payload.get("target_unit_id")
            if (
                isinstance(target, bool)
                or not isinstance(target, (int, str))
                or isinstance(target, int) and target <= 0
                or isinstance(target, str) and not target
            ):
                raise ValueError("upgrade_requires_explicit_target_unit_id")
        if command.verb in {"train", "produce"}:
            if len(units) != 1 or command.payload.get("factory") != units[0]:
                raise ValueError("production_requires_one_explicit_factory")
            squad_id = command.payload.get("squad_id")
            if squad_id not in task.squad_ids:
                raise PermissionError("production_output_squad_not_in_task")
            squad = self._roster.get_squad(squad_id)
            if squad is None or squad.task_id != task.task_id:
                raise PermissionError("production_output_squad_not_claimed_by_task")
            return
        if command.verb in _UNIT_VERBS and not units:
            raise ValueError("unit_ownership_unprovable: this verb requires explicit friendly unit ids")
        if command.actor is Role.FAST and not units:
            raise ValueError("unit_ownership_unprovable: fast commands require explicit unit ids")
        squads: set[str] = set()
        for unit_id in units:
            squad_id = self._roster.squad_of(unit_id)
            if squad_id is None or squad_id not in task.squad_ids:
                raise PermissionError(f"unit_not_in_task_squad: unit {unit_id} is not assigned to this task")
            squad = self._roster.get_squad(squad_id)
            if squad is None or squad.task_id != task.task_id:
                raise PermissionError(f"squad_not_claimed_by_task: squad {squad_id} is not active for this task")
            squads.add(squad_id)
        if command.actor is Role.FAST and len(squads) != 1:
            raise PermissionError("fast_multi_squad_forbidden: fast commands must address exactly one squad")
        payload_squad = command.payload.get("squad_id")
        if payload_squad is not None and payload_squad not in squads:
            raise PermissionError("squad_ownership_mismatch: payload squad does not own all addressed units")

    def _current_base_seq(self, supplied: int | None) -> int:
        value = supplied if supplied is not None else self._base_seq
        if callable(value):
            value = value()
        if type(value) is not int or value < 0:
            raise ValueError("current_base_seq_required: a non-negative current base_seq is required")
        return value

    def _task(self, task_id: str) -> Task | None:
        getter = getattr(self._tasks, "get", None)
        if getter is None:
            return None
        return getter(task_id)

    @staticmethod
    def _command_units(command: Command) -> tuple[int | str, ...]:
        values: list[Any] = []
        for key in ("units", "unit_ids", "builders"):
            if key in command.payload:
                raw = command.payload[key]
                if not isinstance(raw, (list, tuple)):
                    raise ValueError(f"invalid_unit_ids: {key} must be an array")
                values.extend(raw)
        for key in ("unit_id", "builder"):
            if key in command.payload:
                values.append(command.payload[key])
        result: list[int | str] = []
        for value in values:
            if isinstance(value, bool) or not isinstance(value, (int, str)):
                raise ValueError("invalid_unit_ids: unit ids must be integers or strings")
            if isinstance(value, int) and value <= 0 or isinstance(value, str) and not value:
                raise ValueError("invalid_unit_ids: integer unit ids must be positive and strings non-empty")
            if value in result:
                raise ValueError(f"invalid_unit_ids: duplicate unit id {value}")
            result.append(value)
        return tuple(result)

    def _failure(self, command: Command, game_s: int, code: str, message: str, *, store: bool = True) -> Receipt:
        receipt = Receipt(
            command.request_id,
            ReceiptStage.FAILED,
            game_s,
            detail={
                "error": code,
                "message": message,
                "task_id": command.task_id,
                "verb": command.verb,
            },
        )
        if store:
            self._requests[command.request_id] = _StoredRequest(command)
            self._receipts[command.request_id] = receipt
            self._history[command.request_id] = [receipt]
        return receipt

    def _bad_receipt(self, request_id: str, message: str) -> bool:
        self._errors.append(f"receipt rejected for {request_id}: {message}")
        return False


Executor = CommandExecutor
