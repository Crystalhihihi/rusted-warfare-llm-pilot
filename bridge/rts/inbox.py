from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, replace
from enum import Enum

from bridge.rts.contracts import GridPoint, InboxMessage, Role, Urgency


class MessageStatus(str, Enum):
    PENDING = "pending"
    READ = "read"
    EXPIRED = "expired"
    MERGED = "merged"


@dataclass(slots=True)
class _Record:
    message: InboxMessage
    category: str
    sequence: int
    status: MessageStatus = MessageStatus.PENDING
    updates: int = 0


class Inbox:
    ACTION_SUMMARY = "action_summary"
    DIRECT = "direct"

    def __init__(self, max_batch_size: int = 20) -> None:
        if max_batch_size < 1:
            raise ValueError("max batch size must be positive")
        self.max_batch_size = max_batch_size
        self._records: dict[str, _Record] = {}
        self._pending: dict[tuple[Role, Role, str, str], str] = {}
        self._sequence = 0
        self._lock = threading.RLock()

    def post(self, message: InboxMessage, category: str = DIRECT) -> bool:
        if not category:
            raise ValueError("message category is required")
        with self._lock:
            if message.message_id in self._records:
                return False
            key = (message.recipient, message.sender, message.task_id, category)
            previous_id = self._pending.get(key)
            previous = self._records.get(previous_id or "")
            self._sequence += 1
            if previous is None or previous.status != MessageStatus.PENDING or previous.message.urgency == Urgency.URGENT:
                self._records[message.message_id] = _Record(
                    message, category, self._sequence,
                )
            else:
                merged = replace(message, delivered=False)
                previous.status = MessageStatus.MERGED
                self._records[message.message_id] = _Record(
                    merged,
                    category,
                    self._sequence,
                    updates=previous.updates + 1,
                )
            self._pending[key] = message.message_id
            return True

    def read_next_round(
        self,
        recipient: Role,
        game_s: int,
        category: str | None = None,
        limit: int | None = None,
    ) -> list[InboxMessage]:
        return self._read(recipient, game_s, Urgency.NORMAL, False, category, limit)

    def read_urgent(
        self,
        recipient: Role,
        game_s: int,
        checkpoint_allowed: bool,
        category: str | None = None,
        limit: int | None = None,
    ) -> list[InboxMessage]:
        return self._read(
            recipient,
            game_s,
            Urgency.URGENT,
            checkpoint_allowed,
            category,
            limit,
        )

    def post_action_summary(
        self,
        actor: Role,
        task_id: str,
        game_s: int,
        valid_until_s: int,
        action: str,
        result: str,
        location: GridPoint | None = None,
        urgency: Urgency = Urgency.NORMAL,
        message_id: str | None = None,
    ) -> InboxMessage:
        if actor not in {Role.LAND, Role.BUILD, Role.AIR, Role.NAVY}:
            raise ValueError("action summaries must come from a middle-layer role")
        if not action or not result:
            raise ValueError("action and result are required")
        message = InboxMessage(
            message_id or f"summary-{uuid.uuid4().hex}",
            actor,
            Role.COMMANDER,
            task_id,
            game_s,
            valid_until_s,
            f"action: {action}\nresult: {result}",
            urgency,
            location,
        )
        self.post(message, self.ACTION_SUMMARY)
        return message

    def read_action_summaries(
        self,
        game_s: int,
        urgent_checkpoint: bool = False,
        limit: int | None = None,
    ) -> list[InboxMessage]:
        batch_size = self.max_batch_size if limit is None else limit
        messages = self._read(
            Role.COMMANDER,
            game_s,
            Urgency.NORMAL,
            False,
            self.ACTION_SUMMARY,
            batch_size,
        )
        remaining = batch_size - len(messages)
        if urgent_checkpoint and remaining > 0:
            messages.extend(self._read(
                Role.COMMANDER,
                game_s,
                Urgency.URGENT,
                True,
                self.ACTION_SUMMARY,
                remaining,
            ))
        return sorted(messages, key=lambda message: (message.game_s, message.message_id))

    def status(self, message_id: str, game_s: int | None = None) -> MessageStatus | None:
        with self._lock:
            if game_s is not None:
                self._expire_locked(game_s)
            record = self._records.get(message_id)
            return record.status if record is not None else None

    def pending(self, recipient: Role, game_s: int) -> list[InboxMessage]:
        with self._lock:
            self._expire_locked(game_s)
            records = [
                record for record in self._records.values()
                if record.message.recipient == recipient
                and record.status == MessageStatus.PENDING
            ]
            records.sort(key=lambda record: record.sequence)
            return [record.message for record in records]

    def expire(self, game_s: int) -> int:
        with self._lock:
            return self._expire_locked(game_s)

    def update_count(self, message_id: str) -> int:
        with self._lock:
            record = self._records.get(message_id)
            if record is None:
                raise KeyError(message_id)
            return record.updates

    def _read(
        self,
        recipient: Role,
        game_s: int,
        urgency: Urgency,
        checkpoint_allowed: bool,
        category: str | None,
        limit: int | None,
    ) -> list[InboxMessage]:
        if game_s < 0:
            raise ValueError("game time must be non-negative")
        batch_size = self.max_batch_size if limit is None else limit
        if batch_size < 1:
            raise ValueError("read limit must be positive")
        with self._lock:
            self._expire_locked(game_s)
            if urgency == Urgency.URGENT and not checkpoint_allowed:
                return []
            records = [
                record for record in self._records.values()
                if record.message.recipient == recipient
                and record.message.urgency == urgency
                and record.status == MessageStatus.PENDING
                and (category is None or record.category == category)
            ]
            records.sort(key=lambda record: record.sequence)
            selected = records[:batch_size]
            delivered: list[InboxMessage] = []
            for record in selected:
                message = replace(record.message, delivered=True)
                record.message = message
                record.status = MessageStatus.READ
                key = (message.recipient, message.sender, message.task_id, record.category)
                if self._pending.get(key) == message.message_id:
                    self._pending.pop(key, None)
                delivered.append(message)
            return delivered

    def _expire_locked(self, game_s: int) -> int:
        if game_s < 0:
            raise ValueError("game time must be non-negative")
        expired = 0
        for record in self._records.values():
            if record.status != MessageStatus.PENDING:
                continue
            if not record.message.expired(game_s):
                continue
            record.status = MessageStatus.EXPIRED
            key = (
                record.message.recipient,
                record.message.sender,
                record.message.task_id,
                record.category,
            )
            if self._pending.get(key) == record.message.message_id:
                self._pending.pop(key, None)
            expired += 1
        return expired
