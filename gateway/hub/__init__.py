#!/usr/bin/env python3
"""
Modular MCP Hub package (`gateway/hub/`).

Separates the control plane (`manager.py`), job promotion (`jobs.py`), transport
abstraction (`transport.py`), and pluggable transports (`stdio_transport.py`, ...).
"""

from __future__ import annotations

from .jobs import (
    HUB_JOB_MAX_ITEMS,
    HUB_JOB_RETENTION_SEC,
    MAX_CONCURRENT_HUB_JOBS,
    _HubJob,
    _extract_mcp_result_text,
)
from .manager import McpHub, _default_redact
from .stdio_transport import (
    _FALLBACK_SAFE_ENV_KEYS,
    StdioTransport,
    _default_kill_tree,
    _default_safe_env,
)
from .transport import (
    CRASH_WINDOW_SEC,
    CREATE_NEW_PROCESS_GROUP,
    CREATE_NO_WINDOW,
    DEFAULT_CALL_TIMEOUT_SEC,
    DEFAULT_GRACE_SHUTDOWN_SEC,
    DEFAULT_HUB_CACHE_TTL_SEC,
    DEFAULT_IDLE_TIMEOUT_SEC,
    DEFAULT_INIT_TIMEOUT_SEC,
    DEFAULT_PROBE_TIMEOUT_SEC,
    DEFAULT_REAP_INTERVAL_SEC,
    DEFAULT_SYNC_GRACE_SEC,
    MAX_HUB_CALL_TIMEOUT_SEC,
    MAX_RESTARTS_PER_WINDOW,
    MAX_TOOLS_LIST_PAGES,
    MIN_SECRET_REDACT_LEN,
    STDERR_RING_MAX_BYTES,
    SUBPROCESS_STREAM_LIMIT,
    TOOLS_CHANGED_DEBOUNCE_SEC,
    BaseTransport,
    HubAuthRequiredError,
    _LOCAL_SOURCE_SUFFIXES,
    _ServerRuntime,
)

__all__ = [
    "BaseTransport",
    "CRASH_WINDOW_SEC",
    "CREATE_NEW_PROCESS_GROUP",
    "CREATE_NO_WINDOW",
    "DEFAULT_CALL_TIMEOUT_SEC",
    "DEFAULT_GRACE_SHUTDOWN_SEC",
    "DEFAULT_HUB_CACHE_TTL_SEC",
    "DEFAULT_IDLE_TIMEOUT_SEC",
    "DEFAULT_INIT_TIMEOUT_SEC",
    "DEFAULT_PROBE_TIMEOUT_SEC",
    "DEFAULT_REAP_INTERVAL_SEC",
    "DEFAULT_SYNC_GRACE_SEC",
    "HUB_JOB_MAX_ITEMS",
    "HUB_JOB_RETENTION_SEC",
    "HubAuthRequiredError",
    "MAX_CONCURRENT_HUB_JOBS",
    "MAX_HUB_CALL_TIMEOUT_SEC",
    "MAX_RESTARTS_PER_WINDOW",
    "MAX_TOOLS_LIST_PAGES",
    "MIN_SECRET_REDACT_LEN",
    "McpHub",
    "STDERR_RING_MAX_BYTES",
    "SUBPROCESS_STREAM_LIMIT",
    "StdioTransport",
    "TOOLS_CHANGED_DEBOUNCE_SEC",
    "_FALLBACK_SAFE_ENV_KEYS",
    "_HubJob",
    "_LOCAL_SOURCE_SUFFIXES",
    "_ServerRuntime",
    "_default_kill_tree",
    "_default_redact",
    "_default_safe_env",
    "_extract_mcp_result_text",
]
