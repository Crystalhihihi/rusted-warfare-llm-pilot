from __future__ import annotations

import socket


class ControlLock:
    def __init__(self, host: str = "127.0.0.1", port: int = 41235) -> None:
        self.host = host
        self.port = port
        self._socket: socket.socket | None = None

    def acquire(self) -> None:
        if self._socket is not None:
            return
        candidate = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                candidate.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            candidate.bind((self.host, self.port))
            candidate.listen(1)
        except OSError as exc:
            candidate.close()
            raise RuntimeError("another rebuilt controller is already running") from exc
        self._socket = candidate

    def release(self) -> None:
        if self._socket is not None:
            self._socket.close()
            self._socket = None

    def __enter__(self) -> ControlLock:
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
