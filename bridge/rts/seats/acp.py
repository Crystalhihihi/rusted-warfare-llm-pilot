from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

from bridge.rts.seats.config import SeatConfig


class ACPError(RuntimeError):
    pass


class ACPTimeoutError(ACPError, TimeoutError):
    pass


class ACPProtocolError(ACPError):
    pass


class ACPConfigurationError(ACPError):
    pass


class ACPResponseError(ACPError):
    def __init__(self, code: int | None, message: str) -> None:
        super().__init__(f"ACP request failed ({code}): {message[:500]}")
        self.code = code


NotificationHandler = Callable[[str, dict[str, Any]], None]
RequestHandler = Callable[[str, dict[str, Any]], dict[str, Any]]


class ACPTransport(Protocol):
    def start(self) -> None: ...

    def request(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]: ...

    def notify(self, method: str, params: Mapping[str, Any] | None = None) -> None: ...

    def set_notification_handler(self, handler: NotificationHandler) -> None: ...

    def set_request_handler(self, handler: RequestHandler) -> None: ...

    def close(self) -> None: ...


class SubprocessACPTransport:
    def __init__(
        self,
        cwd: str | os.PathLike[str] | None = None,
        command: Sequence[str] = ("kimi", "acp"),
        popen_factory: Callable[..., Any] = subprocess.Popen,
    ) -> None:
        self._command = tuple(command)
        self._cwd = Path(cwd) if cwd is not None else None
        self._popen_factory = popen_factory
        self._process: Any = None
        self._reader: threading.Thread | None = None
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[Any, queue.Queue[Any]] = {}
        self._next_id = 0
        self._failure: BaseException | None = None
        self._notification_handler: NotificationHandler = lambda method, params: None
        self._request_handler: RequestHandler = self._reject_client_request

    @property
    def command(self) -> tuple[str, ...]:
        return self._command

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def set_notification_handler(self, handler: NotificationHandler) -> None:
        self._notification_handler = handler

    def set_request_handler(self, handler: RequestHandler) -> None:
        self._request_handler = handler

    def start(self) -> None:
        with self._write_lock:
            if self.running:
                return
            if self._process is not None:
                raise ACPError("ACP process has exited; create a new transport and explicitly resume")
            if self._command != ("kimi", "acp"):
                raise ValueError("ACP transport only launches the explicit 'kimi acp' command")
            try:
                self._process = self._popen_factory(
                    list(self._command),
                    cwd=str(self._cwd) if self._cwd is not None else None,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=None,
                    text=True,
                    encoding="utf-8",
                    bufsize=1,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except OSError as exc:
                raise ACPError(f"could not start Kimi Code ACP: {exc}") from None
            self._reader = threading.Thread(
                target=self._read_loop,
                name="rts-kimi-acp-reader",
                daemon=True,
            )
            self._reader.start()

    def request(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        if timeout_s is not None and timeout_s <= 0:
            raise ValueError("timeout must be positive")
        with self._write_lock:
            self._ensure_running()
            self._next_id += 1
            request_id = self._next_id
            response_queue: queue.Queue[Any] = queue.Queue(maxsize=1)
            with self._pending_lock:
                self._pending[request_id] = response_queue
            try:
                self._write({
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    "params": dict(params or {}),
                })
            except BaseException:
                with self._pending_lock:
                    self._pending.pop(request_id, None)
                raise
        try:
            response = response_queue.get(timeout=timeout_s)
        except queue.Empty:
            with self._pending_lock:
                self._pending.pop(request_id, None)
            raise ACPTimeoutError(f"ACP request timed out: {method}") from None
        if isinstance(response, BaseException):
            raise response
        if "error" in response:
            error = response["error"] or {}
            raise ACPResponseError(error.get("code"), str(error.get("message", "unknown error")))
        result = response.get("result")
        if not isinstance(result, dict):
            raise ACPProtocolError(f"ACP response has no object result: {method}")
        return result

    def notify(self, method: str, params: Mapping[str, Any] | None = None) -> None:
        with self._write_lock:
            self._ensure_running()
            self._write({
                "jsonrpc": "2.0",
                "method": method,
                "params": dict(params or {}),
            })

    def close(self) -> None:
        process = self._process
        if process is None:
            return
        try:
            if process.stdin is not None and not process.stdin.closed:
                process.stdin.close()
        except OSError:
            pass
        self._wait_for_exit(process, 2)
        if process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
            self._wait_for_exit(process, 1)
        if process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
            self._wait_for_exit(process, 1)
        if self._reader is not None:
            self._reader.join(timeout=1)

    @staticmethod
    def _wait_for_exit(process: Any, timeout_s: float) -> None:
        try:
            process.wait(timeout=timeout_s)
        except (subprocess.TimeoutExpired, OSError):
            pass

    def _ensure_running(self) -> None:
        if self._failure is not None:
            raise ACPError(str(self._failure)) from self._failure
        if not self.running:
            raise ACPError("Kimi Code ACP process is not running")

    def _write(self, payload: dict[str, Any]) -> None:
        try:
            line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            self._process.stdin.write(line + "\n")
            self._process.stdin.flush()
        except (OSError, ValueError) as exc:
            raise ACPError(f"could not write to Kimi Code ACP: {exc}") from None

    def _read_loop(self) -> None:
        try:
            for line in self._process.stdout:
                if not line.strip():
                    continue
                message = json.loads(line)
                if not isinstance(message, dict):
                    raise ACPProtocolError("ACP message must be an object")
                self._dispatch(message)
        except Exception as exc:
            self._fail(ACPProtocolError(f"invalid ACP stream: {exc}"))
        finally:
            self._fail(ACPError("Kimi Code ACP stream closed"))

    def _dispatch(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        message_id = message.get("id")
        if method is not None and message_id is not None:
            self._handle_client_request(str(method), message_id, message.get("params") or {})
            return
        if method is not None:
            self._notification_handler(str(method), message.get("params") or {})
            return
        with self._pending_lock:
            response_queue = self._pending.pop(message_id, None)
        if response_queue is not None:
            response_queue.put(message)

    def _handle_client_request(self, method: str, message_id: Any, params: dict[str, Any]) -> None:
        try:
            result = self._request_handler(method, params)
            response = {"jsonrpc": "2.0", "id": message_id, "result": result}
        except ACPError as exc:
            response = {
                "jsonrpc": "2.0",
                "id": message_id,
                "error": {"code": -32601, "message": str(exc)},
            }
        with self._write_lock:
            if self.running:
                self._write(response)

    @staticmethod
    def _reject_client_request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "session/request_permission":
            return {"outcome": {"outcome": "rejected"}}
        raise ACPProtocolError(f"unsupported ACP client request: {method}")

    def _fail(self, error: BaseException) -> None:
        if self._failure is not None:
            return
        self._failure = error
        with self._pending_lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for response_queue in pending:
            response_queue.put(error)


class ACPClient:
    def __init__(self, transport: ACPTransport) -> None:
        self.transport = transport
        self.transport.set_notification_handler(self._on_notification)
        self._chunks: dict[str, list[str]] = {}
        self._chunks_lock = threading.Lock()
        self._initialized = False
        self.agent_capabilities: dict[str, Any] = {}

    def initialize(self, timeout_s: float | None = None) -> dict[str, Any]:
        if self._initialized:
            return self.agent_capabilities
        self.transport.start()
        result = self.transport.request("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {
                "fs": {"readTextFile": False, "writeTextFile": False},
                "terminal": False,
            },
            "clientInfo": {"name": "rts-seat-client", "version": "1"},
        }, timeout_s)
        agent_info = result.get("agentInfo") or {}
        if agent_info.get("name") != "Kimi Code CLI":
            raise ACPProtocolError("ACP endpoint did not identify itself as Kimi Code CLI")
        capabilities = result.get("agentCapabilities")
        if not isinstance(capabilities, dict):
            raise ACPProtocolError("Kimi Code ACP returned no capabilities")
        self.agent_capabilities = capabilities
        self._initialized = True
        return capabilities

    def new_session(self, cwd: str | os.PathLike[str], timeout_s: float | None = None) -> dict[str, Any]:
        self.initialize(timeout_s)
        return self.transport.request("session/new", {
            "cwd": str(Path(cwd).resolve()),
            "mcpServers": [],
        }, timeout_s)

    def resume_session(
        self,
        session_id: str,
        cwd: str | os.PathLike[str],
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        if not session_id:
            raise ValueError("an explicit session id is required")
        self.initialize(timeout_s)
        return self.transport.request("session/resume", {
            "sessionId": session_id,
            "cwd": str(Path(cwd).resolve()),
            "mcpServers": [],
        }, timeout_s)

    def set_config_option(
        self,
        session_id: str,
        config_id: str,
        value: str,
        timeout_s: float | None = None,
    ) -> list[dict[str, Any]]:
        result = self.transport.request("session/set_config_option", {
            "sessionId": session_id,
            "configId": config_id,
            "value": value,
        }, timeout_s)
        return self._config_options(result)

    def prompt(
        self,
        session_id: str,
        text: str,
        timeout_s: float | None = None,
    ) -> tuple[str, str]:
        if not text:
            raise ValueError("prompt text is required")
        with self._chunks_lock:
            self._chunks[session_id] = []
        try:
            result = self.transport.request("session/prompt", {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": text}],
            }, timeout_s)
            stop_reason = result.get("stopReason")
            if not isinstance(stop_reason, str):
                raise ACPProtocolError("prompt response has no stop reason")
            with self._chunks_lock:
                chunks = self._chunks.get(session_id, [])
                return "".join(chunks), stop_reason
        finally:
            with self._chunks_lock:
                self._chunks.pop(session_id, None)

    def cancel(self, session_id: str) -> None:
        self.transport.notify("session/cancel", {"sessionId": session_id})

    def close_session(self, session_id: str, timeout_s: float | None = None) -> None:
        self.transport.request("session/close", {"sessionId": session_id}, timeout_s)

    def _on_notification(self, method: str, params: dict[str, Any]) -> None:
        if method != "session/update":
            return
        session_id = params.get("sessionId")
        update = params.get("update") or {}
        if update.get("sessionUpdate") != "agent_message_chunk":
            return
        content = update.get("content") or {}
        if content.get("type") != "text" or not isinstance(content.get("text"), str):
            return
        with self._chunks_lock:
            if session_id in self._chunks:
                self._chunks[session_id].append(content["text"])

    @staticmethod
    def _config_options(result: dict[str, Any]) -> list[dict[str, Any]]:
        options = result.get("configOptions")
        if not isinstance(options, list) or not all(isinstance(option, dict) for option in options):
            raise ACPConfigurationError("Kimi Code ACP returned no usable configOptions")
        return options


@dataclass(frozen=True, slots=True)
class SeatReply:
    session_id: str
    text: str
    stop_reason: str


class ACPSeat:
    def __init__(
        self,
        config: SeatConfig,
        cwd: str | os.PathLike[str],
        transport: ACPTransport,
        allow_force_abort: bool = False,
    ) -> None:
        self.config = config
        self.cwd = Path(cwd).resolve()
        self.transport = transport
        self.client = ACPClient(transport)
        self.allow_force_abort = allow_force_abort
        self._session_id: str | None = None
        self._started = False
        self._needs_resume = False
        self._prompt_lock = threading.Lock()

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def started(self) -> bool:
        return self._started

    def start(self, session_id: str | None = None, timeout_s: float | None = None) -> str:
        if self._started:
            if session_id is not None and session_id != self._session_id:
                raise ACPError("a seat cannot switch to another role session")
            return self._session_id or ""
        if self._session_id is not None and session_id is None:
            raise ACPError("resume this seat with its explicit session id")
        if session_id is None:
            result = self.client.new_session(self.cwd, timeout_s)
        else:
            result = self.client.resume_session(session_id, self.cwd, timeout_s)
        returned_id = result.get("sessionId", session_id)
        if not isinstance(returned_id, str) or not returned_id:
            raise ACPProtocolError("session setup returned no session id")
        if session_id is not None and returned_id != session_id:
            raise ACPProtocolError("Kimi Code resumed a different session id")
        self._session_id = returned_id
        self._configure(self.client._config_options(result), timeout_s)
        self._started = True
        self._needs_resume = False
        return returned_id

    def resume(self, timeout_s: float | None = None) -> str:
        if not self._session_id:
            raise ACPError("no explicit session id is available")
        result = self.client.resume_session(self._session_id, self.cwd, timeout_s)
        if result.get("sessionId", self._session_id) != self._session_id:
            raise ACPProtocolError("Kimi Code resumed a different session id")
        self._configure(self.client._config_options(result), timeout_s)
        self._started = True
        self._needs_resume = False
        return self._session_id

    def prompt(self, text: str, timeout_s: float | None = None) -> SeatReply:
        if not self._started or not self._session_id:
            raise ACPError("seat has not been started")
        if self._needs_resume:
            raise ACPError("previous prompt timed out; explicitly resume before prompting again")
        with self._prompt_lock:
            try:
                reply, stop_reason = self.client.prompt(self._session_id, text, timeout_s)
            except ACPTimeoutError:
                self._needs_resume = True
                raise
            return SeatReply(self._session_id, reply, stop_reason)

    def cancel(self) -> bool:
        if not self.allow_force_abort:
            return False
        if not self._session_id:
            raise ACPError("seat has no session")
        self.client.cancel(self._session_id)
        return True

    def close(self, timeout_s: float | None = None) -> None:
        try:
            if self._session_id and self._started:
                self.client.close_session(self._session_id, timeout_s)
        finally:
            self._started = False
            self.transport.close()

    def _configure(self, options: list[dict[str, Any]], timeout_s: float | None) -> None:
        model = self._find_option(options, "model", self.config.model_id)
        if model[0]["currentValue"] != model[1]:
            options = self.client.set_config_option(
                self._session_id or "", model[0]["id"], model[1], timeout_s,
            )
        thinking = self._find_option(options, "thought_level", self.config.thinking)
        if thinking[0]["currentValue"] != thinking[1]:
            options = self.client.set_config_option(
                self._session_id or "", thinking[0]["id"], thinking[1], timeout_s,
            )
        mode = self._find_option(options, "mode", self.config.mode)
        if mode[0]["currentValue"] != mode[1]:
            options = self.client.set_config_option(
                self._session_id or "", mode[0]["id"], mode[1], timeout_s,
            )
        self._verify_configuration(options)

    def _verify_configuration(self, options: list[dict[str, Any]]) -> None:
        model = self._find_option(options, "model", self.config.model_id)
        thinking = self._find_option(options, "thought_level", self.config.thinking)
        mode = self._find_option(options, "mode", self.config.mode)
        if model[0]["currentValue"] != model[1]:
            raise ACPConfigurationError(
                f"{self.config.role.value} session is not using {self.config.model_id}"
            )
        if thinking[0]["currentValue"] != thinking[1]:
            raise ACPConfigurationError(
                f"{self.config.role.value} session is not using {self.config.thinking} thinking"
            )
        if mode[0]["currentValue"] != mode[1]:
            raise ACPConfigurationError(
                f"{self.config.role.value} session is not using {self.config.mode} mode"
            )

    @staticmethod
    def _find_option(
        options: list[dict[str, Any]], category: str, value: str,
    ) -> tuple[dict[str, Any], str]:
        matches = [option for option in options if option.get("category") == category]
        if category == "model" and not matches:
            matches = [option for option in options if option.get("id") == "model"]
        if len(matches) != 1:
            raise ACPConfigurationError(f"Kimi Code did not advertise one {category} selector")
        option = matches[0]
        for choice in ACPSeat._choices(option.get("options") or []):
            if choice.get("value") == value:
                return option, value
        raise ACPConfigurationError(
            f"Kimi Code does not advertise required value {value!r} for {category}"
        )

    @staticmethod
    def _choices(options: list[Any]) -> list[dict[str, Any]]:
        choices: list[dict[str, Any]] = []
        for option in options:
            if not isinstance(option, dict):
                continue
            if "value" in option:
                choices.append(option)
            elif isinstance(option.get("options"), list):
                choices.extend(ACPSeat._choices(option["options"]))
        return choices
