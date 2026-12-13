#!/usr/bin/env python3
"""
Core MCP Hub transport protocol, runtime state, and constants (`gateway/hub/transport.py`).

Pure Python 3.11+ stdlib leaf module (zero imports from gateway.context, gateway.routes,
gateway.mcp, or sibling transport implementations).
"""

from __future__ import annotations

import asyncio
import collections
from dataclasses import dataclass, field
import subprocess
import threading
from typing import Any, Protocol


SUBPROCESS_STREAM_LIMIT = 16 * 1024 * 1024  # 16 MiB asyncio StreamReader line limit
STDERR_RING_MAX_BYTES = 32 * 1024  # 32 KiB redacted stderr ring buffer
MAX_TOOLS_LIST_PAGES = 10
MIN_SECRET_REDACT_LEN = 8

DEFAULT_CALL_TIMEOUT_SEC = 300.0
DEFAULT_SYNC_GRACE_SEC = 25.0
MAX_HUB_CALL_TIMEOUT_SEC = 600.0
DEFAULT_PROBE_TIMEOUT_SEC = 30.0
DEFAULT_INIT_TIMEOUT_SEC = 20.0
DEFAULT_IDLE_TIMEOUT_SEC = 600.0
DEFAULT_REAP_INTERVAL_SEC = 30.0
DEFAULT_GRACE_SHUTDOWN_SEC = 1.5
TOOLS_CHANGED_DEBOUNCE_SEC = 0.25
DEFAULT_HUB_CACHE_TTL_SEC = 86400.0  # 24h SWR background revalidation (0 disables TTL refresh)
_LOCAL_SOURCE_SUFFIXES = (".py", ".js", ".mjs", ".cjs", ".ts", ".exe", ".bin", ".sh", ".cmd", ".bat")

CRASH_WINDOW_SEC = 300.0  # 5 minutes
MAX_RESTARTS_PER_WINDOW = 3

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


class HubAuthRequiredError(RuntimeError):
    """Raised when a remote MCP HTTP server responds with HTTP 401 and requires authentication."""

    def __init__(
        self,
        message: str,
        *,
        server_name: str = "",
        www_authenticate: str = "",
    ) -> None:
        super().__init__(message)
        self.server_name = server_name
        self.www_authenticate = www_authenticate


@dataclass
class _ServerRuntime:
    """Mutable per-server runtime state owned by McpHub and driven by its active BaseTransport."""

    name: str
    transport: str = "stdio"
    http_session_id: str = ""
    http_url: str = ""
    http_headers_snapshot: dict[str, str] = field(default_factory=dict)
    auth_required: bool = False
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    lifecycle_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    loop: asyncio.AbstractEventLoop | None = None
    process: asyncio.subprocess.Process | None = None
    pid: int | None = None
    pending: dict[int, asyncio.Future[dict[str, Any]]] = field(default_factory=dict)
    next_id: int = 1
    stdout_task: asyncio.Task[None] | None = None
    stderr_task: asyncio.Task[None] | None = None
    tools_refresh_task: asyncio.Task[None] | None = None
    tools_refresh_pending: bool = False
    active_calls: int = 0
    stderr_lines: collections.deque[str] = field(default_factory=collections.deque)
    stderr_bytes: int = 0
    stderr_lock: threading.Lock = field(default_factory=threading.Lock)
    last_used: float = 0.0
    started_at: float | None = None
    last_probe_at: float | None = None
    last_live_tool_count: int | None = None
    last_live_tools_at: float | None = None
    last_error: str = ""
    restart_timestamps: collections.deque[float] = field(default_factory=collections.deque)
    circuit_open_until: float = 0.0
    initialized: bool = False
    stopping: bool = False
    generation: int = 0
    crash_recorded_gen: int = 0
    config_fp: str = ""
    launch_fp: str = ""
    server_info: dict[str, Any] = field(default_factory=dict)
    protocol_version: str = ""

    def append_stderr(self, redacted_text: str) -> None:
        if not redacted_text:
            return
        encoded_len = len(redacted_text.encode("utf-8", errors="replace"))
        with self.stderr_lock:
            if encoded_len >= STDERR_RING_MAX_BYTES:
                tail = redacted_text.encode("utf-8", errors="replace")[-STDERR_RING_MAX_BYTES:].decode(
                    "utf-8", errors="replace"
                )
                self.stderr_lines.clear()
                self.stderr_lines.append(tail)
                self.stderr_bytes = len(tail.encode("utf-8", errors="replace"))
                return
            self.stderr_lines.append(redacted_text)
            self.stderr_bytes += encoded_len
            while self.stderr_bytes > STDERR_RING_MAX_BYTES and self.stderr_lines:
                oldest = self.stderr_lines.popleft()
                self.stderr_bytes -= len(oldest.encode("utf-8", errors="replace"))

    def get_stderr_tail(self) -> str:
        with self.stderr_lock:
            return "".join(self.stderr_lines)

    def is_running(self) -> bool:
        if self.transport == "http":
            return self.initialized
        return self.process is not None and self.process.returncode is None


class BaseTransport(Protocol):
    """Minimal transport interface decoupling McpHub control plane from stdio/HTTP wire details."""

    kind: str

    def is_running(self, rt: _ServerRuntime) -> bool:
        ...

    def should_stop_after_probe(self, cfg: dict[str, Any]) -> bool:
        ...

    def can_retry_stale_error(
        self,
        exc: BaseException,
        cfg: dict[str, Any],
        tool_def: dict[str, Any] | None,
    ) -> bool:
        ...

    async def start_and_handshake(
        self,
        rt: _ServerRuntime,
        cfg: dict[str, Any],
        *,
        gen: int,
        timeout_sec: float,
    ) -> None:
        ...

    async def send_rpc(
        self,
        rt: _ServerRuntime,
        cfg: dict[str, Any],
        method: str,
        params: dict[str, Any] | None,
        *,
        timeout_sec: float,
    ) -> dict[str, Any]:
        ...

    async def send_notification(
        self,
        rt: _ServerRuntime,
        cfg: dict[str, Any],
        method: str,
        params: dict[str, Any] | None = None,
    ) -> None:
        ...

    async def stop(self, rt: _ServerRuntime) -> None:
        ...

    async def close_all(self) -> None:
        ...
