#!/usr/bin/env python3
"""
Modular MCP Hub package (`gateway/hub/`).

Separates the control plane (`manager.py`), job promotion (`jobs.py`), DNS-pinned
network guard (`net_guard.py`), OAuth 2.1 PKCE client (`oauth_client.py`), transport
abstraction (`transport.py`), and pluggable transports (`stdio_transport.py`,
`http_transport.py`). Uses PEP 562 lazy attribute loading so leaf submodules like
`gateway.hub.net_guard` can be imported without triggering circular imports.
"""

from __future__ import annotations

import importlib
from typing import Any

_EXPORT_MAP: dict[str, str] = {
    # http_transport
    "HttpRpcResult": ".http_transport",
    "HttpTransport": ".http_transport",
    "parse_sse_jsonrpc": ".http_transport",
    "send_http_delete_session": ".http_transport",
    "send_http_jsonrpc": ".http_transport",
    # jobs
    "HUB_JOB_MAX_ITEMS": ".jobs",
    "HUB_JOB_RETENTION_SEC": ".jobs",
    "MAX_CONCURRENT_HUB_JOBS": ".jobs",
    "_HubJob": ".jobs",
    "_extract_mcp_result_text": ".jobs",
    # manager
    "McpHub": ".manager",
    "_default_redact": ".manager",
    # net_guard
    "MAX_HTTP_HEADERS": ".net_guard",
    "MAX_HTTP_RESPONSE_BYTES": ".net_guard",
    "MAX_HTTP_URL_CHARS": ".net_guard",
    "PinnedHTTPConnection": ".net_guard",
    "PinnedHTTPSConnection": ".net_guard",
    "REDACTED_PLACEHOLDER": ".net_guard",
    "VALID_TRANSPORTS": ".net_guard",
    "classify_host_literal": ".net_guard",
    "classify_ip": ".net_guard",
    "is_loopback_url": ".net_guard",
    "is_private_lan_http_url": ".net_guard",
    "redact_url_secrets": ".net_guard",
    "resolve_and_pin_host": ".net_guard",
    "restore_redacted_url_secrets": ".net_guard",
    "strip_url_query_fragment": ".net_guard",
    "unwrap_ip": ".net_guard",
    "url_origin": ".net_guard",
    "validate_http_headers": ".net_guard",
    "validate_http_url": ".net_guard",
    "validate_oauth_endpoint_url": ".net_guard",
    # oauth_client
    "DEFAULT_OAUTH_TIMEOUT_SEC": ".oauth_client",
    "REMOTE_OAUTH_FILENAME": ".oauth_client",
    "RemoteOAuthStore": ".oauth_client",
    "discover_oauth_metadata": ".oauth_client",
    "parse_www_authenticate": ".oauth_client",
    # stdio_transport
    "StdioTransport": ".stdio_transport",
    "_FALLBACK_SAFE_ENV_KEYS": ".stdio_transport",
    "_default_kill_tree": ".stdio_transport",
    "_default_safe_env": ".stdio_transport",
    # transport
    "BaseTransport": ".transport",
    "CRASH_WINDOW_SEC": ".transport",
    "CREATE_NEW_PROCESS_GROUP": ".transport",
    "CREATE_NO_WINDOW": ".transport",
    "DEFAULT_CALL_TIMEOUT_SEC": ".transport",
    "DEFAULT_GRACE_SHUTDOWN_SEC": ".transport",
    "DEFAULT_HUB_CACHE_TTL_SEC": ".transport",
    "DEFAULT_IDLE_TIMEOUT_SEC": ".transport",
    "DEFAULT_INIT_TIMEOUT_SEC": ".transport",
    "DEFAULT_PROBE_TIMEOUT_SEC": ".transport",
    "DEFAULT_REAP_INTERVAL_SEC": ".transport",
    "DEFAULT_SYNC_GRACE_SEC": ".transport",
    "HubAuthRequiredError": ".transport",
    "MAX_HUB_CALL_TIMEOUT_SEC": ".transport",
    "MAX_RESTARTS_PER_WINDOW": ".transport",
    "MAX_TOOLS_LIST_PAGES": ".transport",
    "MIN_SECRET_REDACT_LEN": ".transport",
    "STDERR_RING_MAX_BYTES": ".transport",
    "SUBPROCESS_STREAM_LIMIT": ".transport",
    "TOOLS_CHANGED_DEBOUNCE_SEC": ".transport",
    "_LOCAL_SOURCE_SUFFIXES": ".transport",
    "_ServerRuntime": ".transport",
}

__all__ = sorted(_EXPORT_MAP.keys())


def __getattr__(name: str) -> Any:
    mod_rel = _EXPORT_MAP.get(name)
    if mod_rel is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod = importlib.import_module(mod_rel, __name__)
    val = getattr(mod, name)
    globals()[name] = val
    return val
