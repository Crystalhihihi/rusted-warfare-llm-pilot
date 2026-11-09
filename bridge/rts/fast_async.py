from __future__ import annotations

import threading
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass

from .contracts import Command
from .fast import FastDecision, FastLayer, FastRequest


@dataclass(frozen=True, slots=True)
class AsyncFastResult:
    request: FastRequest
    decision: FastDecision | None


class AsyncFastRunner:
    def __init__(self, layer: FastLayer, *, max_workers: int = 2) -> None:
        if max_workers < 1:
            raise ValueError("fast worker count must be positive")
        self._layer = layer
        self._max_workers = max_workers
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="rts-fast",
        )
        self._lock = threading.Lock()
        self._in_flight: dict[str, tuple[FastRequest, Future[FastDecision]]] = {}
        self._closed = False
        self._submitted = 0
        self._completed = 0
        self._failed = 0

    def submit(
        self,
        request: FastRequest,
        previous_command: Command | None = None,
    ) -> bool:
        with self._lock:
            if (
                self._closed
                or request.squad_id in self._in_flight
                or len(self._in_flight) >= self._max_workers
            ):
                return False
            future = self._executor.submit(
                self._layer.decide,
                request,
                previous_command,
            )
            self._in_flight[request.squad_id] = (request, future)
            self._submitted += 1
            return True

    def drain(self) -> tuple[AsyncFastResult, ...]:
        with self._lock:
            finished = [
                (squad_id, request, future)
                for squad_id, (request, future) in self._in_flight.items()
                if future.done()
            ]
            for squad_id, _, _ in finished:
                del self._in_flight[squad_id]
            self._completed += len(finished)
        results = []
        for _, request, future in finished:
            try:
                decision = future.result()
            except Exception:
                decision = None
                with self._lock:
                    self._failed += 1
            results.append(AsyncFastResult(request, decision))
        return tuple(results)

    def status(self) -> dict[str, int]:
        with self._lock:
            return {
                "submitted": self._submitted,
                "completed": self._completed,
                "failed": self._failed,
                "in_flight": len(self._in_flight),
            }

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._executor.shutdown(wait=True)
        with self._lock:
            self._in_flight.clear()
