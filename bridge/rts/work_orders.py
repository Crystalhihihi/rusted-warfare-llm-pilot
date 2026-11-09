from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any, Iterable, Mapping

from .contracts import Command, GridPoint, ReceiptStage, Role
from .executor import CommandExecutor


@dataclass(frozen=True, slots=True)
class Footprint:
    width: int
    height: int
    offsets: tuple[tuple[int, int], ...] | None = None

    def __post_init__(self) -> None:
        if type(self.width) is not int or type(self.height) is not int or self.width < 1 or self.height < 1:
            raise ValueError("footprint width and height must be positive integers")
        if self.offsets is None:
            normalized = tuple(
                (dx, dy)
                for dy in range(self.height)
                for dx in range(self.width)
            )
        else:
            if not isinstance(self.offsets, (list, tuple)) or not self.offsets:
                raise ValueError("footprint cells must be a non-empty array")
            cells: list[tuple[int, int]] = []
            for offset in self.offsets:
                if not isinstance(offset, (list, tuple)) or len(offset) != 2:
                    raise ValueError("footprint offsets must be [x, y] pairs")
                dx, dy = offset
                if (
                    type(dx) is not int
                    or type(dy) is not int
                    or not 0 <= dx < self.width
                    or not 0 <= dy < self.height
                ):
                    raise ValueError("footprint offsets must be non-negative integers inside its bounds")
                cells.append((dx, dy))
            if len(set(cells)) != len(cells):
                raise ValueError("footprint offsets must be unique")
            normalized = tuple(sorted(cells))
        object.__setattr__(self, "offsets", normalized)

    @property
    def rectangular(self) -> bool:
        return len(self.offsets or ()) == self.width * self.height

    def as_value(self) -> list[int] | dict[str, Any]:
        if self.rectangular:
            return [self.width, self.height]
        return {
            "width": self.width,
            "height": self.height,
            "cells": [list(offset) for offset in self.offsets or ()],
        }

    def cells(self, origin: GridPoint) -> frozenset[GridPoint]:
        return frozenset(
            GridPoint(origin.x + dx, origin.y + dy)
            for dx, dy in self.offsets or ()
        )

    @classmethod
    def from_value(cls, value: Any) -> Footprint:
        if isinstance(value, cls):
            return value
        if isinstance(value, (list, tuple)) and len(value) == 2:
            return cls(value[0], value[1])
        if isinstance(value, dict) and {"width", "height"} <= set(value) <= {"width", "height", "cells"}:
            if "cells" in value and not isinstance(value["cells"], (list, tuple)):
                raise ValueError("footprint cells must be an array")
            return cls(value["width"], value["height"], value.get("cells"))
        raise ValueError("footprint must define width, height and optional exact cells")


@dataclass(frozen=True, slots=True)
class WorkItem:
    item_id: str
    kind: str
    action: str
    building: str
    target: GridPoint
    footprint: Footprint
    target_unit_id: int | str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.item_id, str) or not self.item_id:
            raise ValueError("item_id must be a non-empty string")
        if self.kind not in {"build", "recycle", "upgrade"}:
            raise ValueError("work item kind must be build, recycle or upgrade")
        if not isinstance(self.action, str) or not self.action:
            raise ValueError("an explicit game action is required")
        if not isinstance(self.building, str) or not self.building:
            raise ValueError("an explicit building type is required")
        if self.kind == "build" and self.target_unit_id is not None:
            raise ValueError("build items cannot have a target_unit_id")
        if self.kind in {"recycle", "upgrade"}:
            if self.target_unit_id is None:
                raise ValueError(f"{self.kind} items require an explicit target_unit_id")
            _unit_id(self.target_unit_id)

    @property
    def cells(self) -> frozenset[GridPoint]:
        return self.footprint.cells(self.target)


@dataclass(frozen=True, slots=True)
class WorkOrder:
    order_id: str
    request_id: str
    task_id: str
    issuer: Role
    created_game_s: int
    valid_until_s: int
    base_seq: int
    items: tuple[WorkItem, ...]
    layout_version: int = 1
    confirmed_layout_version: int | None = None
    large: bool = False
    revision: int = 1

    def __post_init__(self) -> None:
        for name in ("order_id", "request_id", "task_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"{name} must be a non-empty string")
        if self.issuer is not Role.BUILD:
            raise ValueError("work orders must be issued by the build middle layer")
        for name in ("created_game_s", "valid_until_s", "base_seq"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if self.valid_until_s < self.created_game_s:
            raise ValueError("invalid work order validity window")
        if type(self.layout_version) is not int or self.layout_version < 1:
            raise ValueError("layout_version must be a positive integer")
        if self.confirmed_layout_version is not None and (
            type(self.confirmed_layout_version) is not int or self.confirmed_layout_version < 1
        ):
            raise ValueError("confirmed_layout_version must be a positive integer")
        if type(self.large) is not bool:
            raise ValueError("large must be boolean")
        if type(self.revision) is not int or self.revision < 1:
            raise ValueError("revision must be a positive integer")
        if not self.items:
            raise ValueError("x0 work orders must fail: at least one item is required")
        ids = [item.item_id for item in self.items]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate work item ids")


@dataclass(frozen=True, slots=True)
class WorkItemResult:
    item_id: str
    stage: ReceiptStage
    accepted_count: int = 0
    request_id: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class WorkOrderResult:
    order_id: str
    request_id: str
    stage: ReceiptStage
    items: tuple[WorkItemResult, ...] = ()
    accepted_count: int = 0
    error: str | None = None
    layout_hash: str | None = None

    @property
    def ok(self) -> bool:
        return self.stage is ReceiptStage.DONE


@dataclass(slots=True)
class _ItemState:
    item: WorkItem
    stage: ReceiptStage = ReceiptStage.RECEIVED
    accepted_count: int = 0
    error: str | None = None
    builders: tuple[int | str, ...] = ()
    target_seen: bool = False


@dataclass(slots=True)
class _OrderState:
    order: WorkOrder
    items: list[_ItemState]
    layout_hash: str
    current_index: int = 0


@dataclass(frozen=True, slots=True)
class _ObservedBuilding:
    unit_id: int | str | None
    building: str
    cells: frozenset[GridPoint]
    complete: bool


_ORDER_FIELDS = {
    "order_id",
    "request_id",
    "task_id",
    "issuer",
    "created_game_s",
    "valid_until_s",
    "base_seq",
    "items",
    "layout_version",
    "confirmed_layout_version",
    "large",
    "revision",
}
_ITEM_FIELDS = {
    "item_id",
    "kind",
    "action",
    "building",
    "target",
    "footprint",
    "width",
    "height",
    "target_unit_id",
}


def _unit_id(value: Any) -> int | str:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("unit id must be an integer or string")
    if isinstance(value, int) and value < 0 or isinstance(value, str) and not value:
        raise ValueError("unit id must be non-negative and non-empty")
    return value


def _point(value: Any) -> GridPoint:
    if isinstance(value, GridPoint):
        return value
    if isinstance(value, dict) and set(value) == {"x", "y"}:
        return GridPoint(value["x"], value["y"])
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return GridPoint(value[0], value[1])
    raise ValueError("target must be exact [x, y] grid coordinates")


def parse_work_item(value: Any) -> WorkItem:
    if not isinstance(value, dict):
        raise ValueError("work item must be an object")
    unknown = set(value) - _ITEM_FIELDS
    if unknown:
        raise ValueError(f"unknown work item fields: {', '.join(sorted(unknown))}")
    required = {"item_id", "kind", "action", "building", "target"}
    missing = required - set(value)
    if missing:
        raise ValueError(f"missing work item fields: {', '.join(sorted(missing))}")
    if "footprint" in value and ({"width", "height"} & set(value)):
        raise ValueError("use either footprint or width/height, not both")
    if "footprint" in value:
        footprint = Footprint.from_value(value["footprint"])
    elif set(value) >= {"width", "height"}:
        footprint = Footprint(value["width"], value["height"])
    else:
        raise ValueError("an exact building footprint is required")
    return WorkItem(
        value["item_id"],
        value["kind"],
        value["action"],
        value["building"],
        _point(value["target"]),
        footprint,
        value.get("target_unit_id"),
    )


def parse_work_order(value: Any) -> WorkOrder:
    if not isinstance(value, dict):
        raise ValueError("work order must be an object")
    unknown = set(value) - _ORDER_FIELDS
    if unknown:
        raise ValueError(f"unknown work order fields: {', '.join(sorted(unknown))}")
    required = {
        "order_id",
        "request_id",
        "task_id",
        "issuer",
        "created_game_s",
        "valid_until_s",
        "base_seq",
        "items",
    }
    missing = required - set(value)
    if missing:
        raise ValueError(f"missing work order fields: {', '.join(sorted(missing))}")
    if not isinstance(value["items"], list):
        raise ValueError("work order items must be an ordered array")
    issuer = value["issuer"] if isinstance(value["issuer"], Role) else Role(value["issuer"])
    return WorkOrder(
        value["order_id"],
        value["request_id"],
        value["task_id"],
        issuer,
        value["created_game_s"],
        value["valid_until_s"],
        value["base_seq"],
        tuple(parse_work_item(item) for item in value["items"]),
        value.get("layout_version", 1),
        value.get("confirmed_layout_version"),
        value.get("large", False),
        value.get("revision", 1),
    )


class WorkOrderManager:
    def __init__(self, executor: CommandExecutor, *, large_layout_threshold: int = 8) -> None:
        if type(large_layout_threshold) is not int or large_layout_threshold < 1:
            raise ValueError("large_layout_threshold must be a positive integer")
        self._executor = executor
        self._large_layout_threshold = large_layout_threshold
        self._orders: dict[str, _OrderState] = {}
        self._request_orders: dict[str, str] = {}
        self._reservations: dict[GridPoint, tuple[str, str]] = {}
        self._builder_orders: dict[int | str, str] = {}

    def load(self, payload: Any) -> WorkOrderResult:
        try:
            if isinstance(payload, bytes):
                payload = payload.decode("utf-8")
            if isinstance(payload, str):
                payload = json.loads(payload)
            order = parse_work_order(payload)
        except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            order_id = payload.get("order_id", "<invalid>") if isinstance(payload, dict) else "<invalid>"
            request_id = payload.get("request_id", "<invalid>") if isinstance(payload, dict) else "<invalid>"
            return WorkOrderResult(
                str(order_id),
                str(request_id),
                ReceiptStage.FAILED,
                accepted_count=0,
                error=str(exc),
            )
        return self.submit(order)

    def load_many(self, payload: Any) -> tuple[WorkOrderResult, ...]:
        try:
            if isinstance(payload, bytes):
                payload = payload.decode("utf-8")
            if isinstance(payload, str):
                payload = json.loads(payload)
            if isinstance(payload, dict) and "orders" in payload:
                if set(payload) != {"orders"} or not isinstance(payload["orders"], list):
                    raise ValueError("work order collection must contain only an orders array")
                values = payload["orders"]
            elif isinstance(payload, list):
                values = payload
            else:
                values = [payload]
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
            return (WorkOrderResult("<invalid>", "<invalid>", ReceiptStage.FAILED, error=str(exc)),)
        if not values:
            return (WorkOrderResult(
                "<invalid>",
                "<invalid>",
                ReceiptStage.FAILED,
                error="x0 work order batch must fail",
            ),)
        results: list[WorkOrderResult] = []
        for value in values:
            try:
                results.append(self.submit(parse_work_order(value)))
            except (KeyError, TypeError, ValueError) as exc:
                order_id = value.get("order_id", "<invalid>") if isinstance(value, dict) else "<invalid>"
                request_id = value.get("request_id", "<invalid>") if isinstance(value, dict) else "<invalid>"
                results.append(
                    WorkOrderResult(str(order_id), str(request_id), ReceiptStage.FAILED, error=str(exc))
                )
        return tuple(results)

    def submit(self, order: WorkOrder) -> WorkOrderResult:
        if not isinstance(order, WorkOrder):
            raise TypeError("submit expects a WorkOrder; use load for raw model data")
        existing = self._orders.get(order.order_id)
        request_owner = self._request_orders.get(order.request_id)
        if request_owner is not None and request_owner != order.order_id:
            return WorkOrderResult(
                order.order_id,
                order.request_id,
                ReceiptStage.FAILED,
                error="request_id already belongs to another work order",
            )
        if existing is not None:
            if existing.order == order:
                return self._result(existing)
            if order.revision <= existing.order.revision:
                return WorkOrderResult(
                    order.order_id,
                    order.request_id,
                    ReceiptStage.FAILED,
                    error="work order update must increase revision",
                )
            if any(item.stage is not ReceiptStage.RECEIVED or item.accepted_count for item in existing.items):
                return WorkOrderResult(
                    order.order_id,
                    order.request_id,
                    ReceiptStage.FAILED,
                    error="a dispatched work order cannot be replaced",
                )
        layout_hash = self._layout_hash(order)
        items = [_ItemState(item) for item in order.items]
        state = _OrderState(order, items, layout_hash)
        conflicts = self._conflicts(order)
        if conflicts:
            return WorkOrderResult(
                order.order_id,
                order.request_id,
                ReceiptStage.FAILED,
                error=conflicts,
                layout_hash=layout_hash,
            )
        if existing is not None:
            self._release_reservations(existing)
        self._reserve(state)
        self._orders[order.order_id] = state
        self._request_orders[order.request_id] = order.order_id
        return self._result(state)

    def confirm_layout(
        self,
        order_id: str,
        *,
        actor: Role,
        layout_version: int,
        layout_hash: str | None = None,
    ) -> WorkOrderResult:
        state = self._orders.get(order_id)
        if state is None:
            raise KeyError(f"unknown work order: {order_id}")
        if actor is not state.order.issuer:
            raise PermissionError("only the work order issuer may confirm its layout")
        if layout_version != state.order.layout_version:
            raise ValueError(f"stale layout version: expected {state.order.layout_version}, got {layout_version}")
        if layout_hash is not None and layout_hash != state.layout_hash:
            raise ValueError("layout footprint hash does not match the reviewed cells")
        state.order = replace(state.order, confirmed_layout_version=layout_version)
        return self._result(state)

    def start(
        self,
        order_id: str,
        *,
        builders: Iterable[int | str],
        game_s: int,
        base_seq: int | None = None,
        world: Any = None,
        current_layout_version: int | None = None,
    ) -> WorkOrderResult:
        state = self._orders.get(order_id)
        if state is None:
            raise KeyError(f"unknown work order: {order_id}")
        self._sync_receipt(state)
        aggregate = self._result(state)
        if aggregate.stage in {ReceiptStage.DONE, ReceiptStage.FAILED, ReceiptStage.PARTIAL} and self._has_failure(state):
            return aggregate
        if state.current_index >= len(state.items):
            return aggregate
        blocked = self._layout_block(state, current_layout_version)
        if blocked:
            return self._with_error(state, blocked)
        try:
            builder_ids = tuple(_unit_id(builder) for builder in builders)
            if len(set(builder_ids)) != len(builder_ids):
                raise ValueError("duplicate builders in work order dispatch")
            for builder in builder_ids:
                owner = self._builder_orders.get(builder)
                if owner is not None and owner != order_id:
                    raise ValueError(f"builder {builder} is already assigned to work order {owner}")
            observations = _observed_buildings(world)
            item_state = state.items[state.current_index]
            if item_state.stage is not ReceiptStage.RECEIVED or item_state.accepted_count:
                return self._result(state)
            if not builder_ids:
                return self._fail_item(state, item_state, "x0 builders: no builder was accepted")
            if item_state.item.kind == "build":
                conflict = _site_conflict(item_state.item, observations)
                if conflict:
                    return self._fail_item(state, item_state, conflict)
            elif item_state.item.kind == "upgrade":
                target = _find_upgrade_target(item_state.item, observations)
                if target is None:
                    return self._fail_item(
                        state,
                        item_state,
                        "explicit upgrade target is absent, incomplete, already upgraded, or does not match",
                    )
                item_state.target_seen = True
            else:
                target = _find_target(item_state.item, observations)
                if target is None:
                    return self._fail_item(state, item_state, "explicit recycle target is absent or does not match")
                item_state.target_seen = True
            command = self._command(state, item_state, builder_ids)
            receipt = self._executor.execute(command, game_s=game_s, base_seq=base_seq)
            self._apply_receipt(item_state, receipt)
            item_state.builders = builder_ids
            for builder in builder_ids:
                self._builder_orders[builder] = order_id
            if item_state.stage is ReceiptStage.FAILED:
                return self._fail_item(state, item_state, item_state.error or "command failed")
            return self._result(state)
        except (KeyError, TypeError, ValueError) as exc:
            return self._with_error(state, str(exc))

    def observe(
        self,
        order_id: str,
        *,
        world: Any = None,
        builders: Iterable[int | str] | None = None,
    ) -> WorkOrderResult:
        state = self._orders.get(order_id)
        if state is None:
            raise KeyError(f"unknown work order: {order_id}")
        self._sync_receipt(state)
        if state.current_index >= len(state.items):
            return self._result(state)
        item_state = state.items[state.current_index]
        if item_state.stage is ReceiptStage.FAILED:
            return self._result(state)
        if item_state.stage is ReceiptStage.RECEIVED and not item_state.accepted_count:
            return self._result(state)
        try:
            observations = _observed_buildings(world)
            done = self._observed_done(item_state, observations) if world is not None else False
            receipt = self._executor.receipt_for(self._item_request_id(state, item_state))
            if receipt is not None and receipt.stage is ReceiptStage.DONE:
                if world is None:
                    return self._with_error(state, "observation_required: done receipt cannot complete an item without an observable world")
                if not done:
                    return self._fail_item(state, item_state, "done receipt is not confirmed by observable building state")
            if not done and builders is not None:
                alive = set(builders)
                if any(builder not in alive for builder in item_state.builders):
                    return self._fail_item(state, item_state, "assigned builder is dead or unavailable; no automatic replacement")
            if done:
                item_state.stage = ReceiptStage.DONE
                item_state.error = None
                state.current_index += 1
                if state.current_index >= len(state.items):
                    self._release_builders(state)
            return self._result(state)
        except (TypeError, ValueError) as exc:
            return self._fail_item(state, item_state, f"invalid observation: {exc}")

    def tick(
        self,
        order_id: str,
        *,
        builders: Iterable[int | str],
        game_s: int,
        base_seq: int | None = None,
        world: Any = None,
        current_layout_version: int | None = None,
    ) -> WorkOrderResult:
        builder_ids = tuple(builders)
        observed = self.observe(order_id, world=world, builders=builder_ids)
        if observed.stage is ReceiptStage.FAILED or self._has_failure(self._orders[order_id]):
            return observed
        return self.start(
            order_id,
            builders=builder_ids,
            game_s=game_s,
            base_seq=base_seq,
            world=world,
            current_layout_version=current_layout_version,
        )

    def finish_task(self, task_id: str, *, success: bool) -> None:
        for state in self._orders.values():
            if state.order.task_id != task_id:
                continue
            if not success and state.current_index < len(state.items):
                item_state = state.items[state.current_index]
                if item_state.stage is not ReceiptStage.DONE:
                    item_state.stage = ReceiptStage.FAILED
                    item_state.error = "task ended before the work order completed"
            self._release_reservations(state)
            self._release_builders(state)

    def result(self, order_id: str) -> WorkOrderResult:
        state = self._orders.get(order_id)
        if state is None:
            raise KeyError(f"unknown work order: {order_id}")
        self._sync_receipt(state)
        return self._result(state)

    def upgrade_targets_for_order(self, order_id: str) -> tuple[int | str, ...]:
        state = self._orders.get(order_id)
        if state is None:
            raise KeyError(f"unknown work order: {order_id}")
        return tuple(
            item_state.item.target_unit_id
            for item_state in state.items
            if item_state.item.kind == "upgrade"
        )

    def layout_cells(self, order_id: str) -> Mapping[str, frozenset[GridPoint]]:
        state = self._orders.get(order_id)
        if state is None:
            raise KeyError(f"unknown work order: {order_id}")
        return MappingProxyType({item.item.item_id: item.item.cells for item in state.items})

    def _layout_block(self, state: _OrderState, current_layout_version: int | None) -> str | None:
        order = state.order
        large = order.large or len(order.items) >= self._large_layout_threshold
        if not large:
            return None
        if order.confirmed_layout_version != order.layout_version:
            return "layout_confirmation_required: large layout has not been confirmed at this version"
        if current_layout_version != order.layout_version:
            return "stale_layout_version: current layout version does not match the confirmed version"
        return None

    def _command(self, state: _OrderState, item_state: _ItemState, builders: tuple[int | str, ...]) -> Command:
        order = state.order
        item = item_state.item
        payload = {
            "builders": list(builders),
            "action": item.action,
            "building": item.building,
            "target": item.target.as_list(),
            "footprint": item.footprint.as_value(),
            "footprint_cells": sorted(cell.as_list() for cell in item.cells),
            "order_id": order.order_id,
            "item_id": item.item_id,
            "layout_version": order.layout_version,
        }
        if item.kind == "upgrade":
            payload["target_unit_id"] = item.target_unit_id
        elif item.kind == "recycle":
            payload["recycle_target"] = item.target_unit_id
        return Command(
            self._item_request_id(state, item_state),
            order.task_id,
            order.issuer,
            item.kind,
            order.created_game_s,
            order.valid_until_s,
            order.base_seq,
            payload,
        )

    def _apply_receipt(self, item_state: _ItemState, receipt: Any) -> None:
        item_state.stage = ReceiptStage.STARTED if receipt.stage is ReceiptStage.DONE else receipt.stage
        item_state.accepted_count = receipt.accepted_count
        if receipt.stage is ReceiptStage.FAILED:
            item_state.error = str(receipt.detail.get("error") or receipt.detail.get("message") or "command failed")
        elif receipt.stage is ReceiptStage.PARTIAL:
            item_state.error = (
                "upgrade action queue acceptance was partial"
                if item_state.item.kind == "upgrade"
                else "only part of the builder batch was accepted"
            )

    def _sync_receipt(self, state: _OrderState) -> None:
        if state.current_index >= len(state.items):
            return
        item_state = state.items[state.current_index]
        receipt = self._executor.receipt_for(self._item_request_id(state, item_state))
        if receipt is not None:
            self._apply_receipt(item_state, receipt)

    def _observed_done(self, item_state: _ItemState, observations: tuple[_ObservedBuilding, ...]) -> bool:
        item = item_state.item
        if item.kind == "build":
            for observed in observations:
                if observed.cells & item.cells and observed.building != item.building:
                    raise ValueError("a different building occupies the explicit footprint")
                if observed.building == item.building and observed.cells & item.cells and observed.cells != item.cells:
                    raise ValueError("building position or footprint differs from the work item")
            return any(
                observed.building == item.building
                and observed.cells == item.cells
                and observed.complete
                for observed in observations
            )
        if item.kind == "upgrade":
            return any(
                observed.unit_id == item.target_unit_id
                and observed.building == item.building
                and observed.cells == item.cells
                and observed.complete
                for observed in observations
            )
        if not item_state.target_seen:
            target = _find_target(item, observations)
            if target is not None:
                item_state.target_seen = True
            else:
                raise ValueError("recycle target was never observed before completion")
        return all(observed.unit_id != item.target_unit_id for observed in observations)

    def _fail_item(self, state: _OrderState, item_state: _ItemState, message: str) -> WorkOrderResult:
        item_state.stage = ReceiptStage.FAILED
        item_state.error = message
        self._release_item_reservation(state, item_state)
        self._release_builders(state)
        return self._result(state)

    def _result(self, state: _OrderState) -> WorkOrderResult:
        item_results = tuple(
            WorkItemResult(
                item.item.item_id,
                item.stage,
                item.accepted_count,
                self._item_request_id(state, item),
                item.error,
            )
            for item in state.items
        )
        stages = [item.stage for item in state.items]
        accepted = sum(item.accepted_count for item in state.items)
        failed = any(stage is ReceiptStage.FAILED for stage in stages)
        done_count = sum(stage is ReceiptStage.DONE for stage in stages)
        if not state.items:
            stage = ReceiptStage.FAILED
        elif failed:
            stage = ReceiptStage.PARTIAL if accepted or done_count else ReceiptStage.FAILED
        elif done_count == len(stages):
            stage = ReceiptStage.DONE
        elif done_count or any(stage is ReceiptStage.PARTIAL for stage in stages):
            stage = ReceiptStage.PARTIAL
        elif any(stage is ReceiptStage.STARTED for stage in stages):
            stage = ReceiptStage.STARTED
        elif any(stage is ReceiptStage.ACCEPTED for stage in stages):
            stage = ReceiptStage.ACCEPTED
        else:
            stage = ReceiptStage.RECEIVED
        error = next((item.error for item in state.items if item.error), None)
        large = state.order.large or len(state.order.items) >= self._large_layout_threshold
        if large and error is None:
            error = self._layout_block(state, state.order.layout_version if state.order.confirmed_layout_version else None)
        return WorkOrderResult(
            state.order.order_id,
            state.order.request_id,
            stage,
            item_results,
            accepted,
            error,
            state.layout_hash,
        )

    def _with_error(self, state: _OrderState, message: str) -> WorkOrderResult:
        result = self._result(state)
        return replace(result, error=message)

    @staticmethod
    def _has_failure(state: _OrderState) -> bool:
        return any(item.stage is ReceiptStage.FAILED for item in state.items)

    def _conflicts(self, order: WorkOrder) -> str | None:
        seen: dict[GridPoint, str] = {}
        for item in order.items:
            if item.kind != "build":
                continue
            for cell in item.cells:
                if cell in seen:
                    return f"footprint collision inside work order at {cell.as_list()} with {seen[cell]}"
                owner = self._reservations.get(cell)
                if owner is not None and owner[0] != order.order_id:
                    return f"footprint already reserved by {owner[0]}/{owner[1]} at {cell.as_list()}"
                seen[cell] = item.item_id
        return None

    def _reserve(self, state: _OrderState) -> None:
        for item_state in state.items:
            if item_state.item.kind == "build":
                for cell in item_state.item.cells:
                    self._reservations[cell] = (state.order.order_id, item_state.item.item_id)

    def _release_reservations(self, state: _OrderState) -> None:
        for item_state in state.items:
            self._release_item_reservation(state, item_state)

    def _release_item_reservation(self, state: _OrderState, item_state: _ItemState) -> None:
        for cell in item_state.item.cells:
            if self._reservations.get(cell) == (state.order.order_id, item_state.item.item_id):
                del self._reservations[cell]

    def _release_builders(self, state: _OrderState) -> None:
        for builder, order_id in list(self._builder_orders.items()):
            if order_id == state.order.order_id:
                del self._builder_orders[builder]

    @staticmethod
    def _item_request_id(state: _OrderState, item_state: _ItemState) -> str:
        return f"{state.order.request_id}:{item_state.item.item_id}"

    @staticmethod
    def _layout_hash(order: WorkOrder) -> str:
        value = [
            {
                "item_id": item.item_id,
                "kind": item.kind,
                "action": item.action,
                "building": item.building,
                "target": item.target.as_list(),
                "cells": sorted(cell.as_list() for cell in item.cells),
                "target_unit_id": item.target_unit_id,
            }
            for item in order.items
        ]
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        return hashlib.sha256(encoded).hexdigest()


def _observed_buildings(world: Any) -> tuple[_ObservedBuilding, ...]:
    if world is None:
        return ()
    if isinstance(world, dict):
        values = world.get("buildings")
        if values is None:
            own = world.get("own", [])
            if not isinstance(own, (list, tuple)) or any(not isinstance(value, dict) for value in own):
                raise ValueError("own units must be an array of objects")
            values = [value for value in own if value.get("bld")]
    elif isinstance(world, (list, tuple)):
        values = world
    else:
        raise ValueError("world must contain observable buildings")
    if not isinstance(values, (list, tuple)):
        raise ValueError("buildings must be an array")
    result: list[_ObservedBuilding] = []
    for value in values:
        if not isinstance(value, dict):
            raise ValueError("observed building must be an object")
        unit_id = value.get("id", value.get("unit_id"))
        if unit_id is not None:
            _unit_id(unit_id)
        building = value.get("building", value.get("type", value.get("t")))
        if not isinstance(building, str) or not building:
            raise ValueError("observed building type is required")
        if "target" in value or "at" in value:
            origin = _point(value.get("target", value.get("at")))
        else:
            origin = _point([value.get("x"), value.get("y")])
        if "footprint" in value:
            raw_footprint = value["footprint"]
            if raw_footprint == "unknown":
                raise ValueError("observed building footprint is unknown")
            if isinstance(raw_footprint, dict) and set(raw_footprint) == {"w", "h", "ox", "oy"}:
                if any(type(raw_footprint[key]) is not int for key in ("w", "h", "ox", "oy")):
                    raise ValueError("observed footprint dimensions and offsets must be integers")
                footprint = Footprint(raw_footprint["w"], raw_footprint["h"])
                origin = GridPoint(origin.x + raw_footprint["ox"], origin.y + raw_footprint["oy"])
            else:
                footprint = Footprint.from_value(raw_footprint)
        elif "width" in value or "height" in value:
            footprint = Footprint(value.get("width"), value.get("height"))
        elif "w" in value or "h" in value:
            footprint = Footprint(value.get("w"), value.get("h"))
        else:
            raise ValueError("observed building footprint is required")
        if "complete" in value:
            if type(value["complete"]) is not bool:
                raise ValueError("observed complete flag must be boolean")
            complete = value["complete"]
        else:
            progress = value.get("prog", 1)
            if isinstance(progress, bool) or not isinstance(progress, (int, float)):
                raise ValueError("observed building progress must be numeric")
            complete = progress >= 1
        result.append(_ObservedBuilding(unit_id, building, footprint.cells(origin), complete))
    return tuple(result)


def _site_conflict(item: WorkItem, observations: tuple[_ObservedBuilding, ...]) -> str | None:
    for observed in observations:
        if observed.cells & item.cells:
            return f"explicit build footprint is occupied by {observed.building}; relocation is forbidden"
    return None


def _find_upgrade_target(item: WorkItem, observations: tuple[_ObservedBuilding, ...]) -> _ObservedBuilding | None:
    for observed in observations:
        if (
            observed.unit_id == item.target_unit_id
            and observed.building != item.building
            and observed.cells == item.cells
            and observed.complete
        ):
            return observed
    return None


def _find_target(item: WorkItem, observations: tuple[_ObservedBuilding, ...]) -> _ObservedBuilding | None:
    for observed in observations:
        if (
            observed.unit_id == item.target_unit_id
            and observed.building == item.building
            and observed.cells == item.cells
        ):
            return observed
    return None


BuildWorkOrder = WorkOrder
WorkOrderExecutor = WorkOrderManager
