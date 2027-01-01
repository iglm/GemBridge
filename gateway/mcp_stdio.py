#!/usr/bin/env python3
"""
Ultra-thin local IDE stdio MCP bridge, SEP-1865 MCP App host, and one-click
IDE MCP installer (`gembridge mcp run` / `gembridge mcp setup`).

Design principles:
- Pure Python 3.11+ standard library (zero extra dependencies, no Starlette/Uvicorn).
- UTF-8 binary stdin/stdout JSON-RPC 2.0 loop safe on Windows codepages.
- Loopback HTTP proxy to the running GemBridge gateway (`127.0.0.1:<port>/mcp`)
  using `urllib.request.ProxyHandler({})` so desktop HTTP proxies never hijack
  localhost calls.
- Fail-closed preset filtering (`ide` | `collab` | `full`) applied to BOTH
  `tools/list` and `tools/call`, keeping IDE agent context clean by hiding
  redundant local filesystem/shell tools in `ide` mode.
- Hosts the self-contained SEP-1865 Antigravity MCP App (`ui://gembridge/collab.html`)
  exclusively inside this stdio bridge so cloud `/mcp` schema budgets stay untouched.
- Never logs, prints, or writes `TASK_GATEWAY_TOKEN` into any IDE config file.
"""

from __future__ import annotations

import collections
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import tomllib
from typing import Any, BinaryIO
import urllib.error
import urllib.parse
import urllib.request

from gateway import __version__ as APP_VERSION
from gateway import collab_runner
from gateway import config as cfg

APP_RESOURCE_URI = "ui://gembridge/collab.html"
APP_MIME_TYPE = "text/html;profile=mcp-app"
APP_TOOL_NAME = "gembridge_cockpit"
APP_ACTION_TOOL_NAME = "gembridge_cockpit_action"
STATUS_TOOL_NAME = "gembridge_status"
CONTROL_TOOL_NAME = "gembridge_control"
DISPATCH_TOOL_NAME = "gembridge_dispatch"
DEFAULT_MCP_PROTOCOL_VERSION = "2025-06-18"

_DISPATCH_SENSITIVE_NAME_RE = re.compile(
    r"(^|/|\.)(env|pem|key|p12|pfx|jks|keystore|kdbx|ppk|id_rsa|id_ed25519|credentials|secrets?)($|\.)",
    re.IGNORECASE,
)

STDIO_PRESETS: dict[str, frozenset[str] | None] = {
    "ide": frozenset(
        {
            "collab_board",
            "memory_manage",
        }
    ),
    "hub": frozenset(
        {
            "collab_board",
            "memory_manage",
            "mcp_hub_search",
            "mcp_hub_call",
            "mcp_hub_call_ro",
        }
    ),
    "collab": frozenset({"collab_board"}),
    "full": None,
}

SETUP_TARGETS: tuple[str, ...] = (
    "antigravity",
    "claude-code",
    "codex",
    "cursor",
    "vscode",
    "opencode",
)

_OFFLINE_TOOL_STUBS: dict[str, dict[str, Any]] = {
    "collab_board": {
        "name": "collab_board",
        "description": (
            "Coordinate GemBridge Collab DAG workflows, isolated Git worktree tasks, "
            "and cross-agent handoffs with the local GemBridge gateway."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "Collab action (e.g. dag_list, dag_plan, dag_status, list, post)"},
            },
            "additionalProperties": True,
        },
    },
    "memory_manage": {
        "name": "memory_manage",
        "description": "Read, search, and store cross-client project memories managed by GemBridge.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "Memory action (list, search, upsert, delete)"},
            },
            "additionalProperties": True,
        },
    },
    "mcp_hub_search": {
        "name": "mcp_hub_search",
        "description": "Search tools exposed by downstream MCP servers connected to GemBridge Hub.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keyword query"},
            },
            "additionalProperties": True,
        },
    },
    "mcp_hub_call": {
        "name": "mcp_hub_call",
        "description": "Invoke one or more tools on downstream MCP servers via GemBridge Hub.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "server": {"type": "string"},
                "tool": {"type": "string"},
                "arguments": {"type": "object"},
            },
            "additionalProperties": True,
        },
    },
    "mcp_hub_call_ro": {
        "name": "mcp_hub_call_ro",
        "description": "Invoke a read-only tool on a downstream MCP server via GemBridge Hub.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "server": {"type": "string"},
                "tool": {"type": "string"},
                "arguments": {"type": "object"},
            },
            "additionalProperties": True,
        },
    },
}


def _status_tool_schema() -> dict[str, Any]:
    return {
        "name": STATUS_TOOL_NAME,
        "title": "GemBridge Status & Topology",
        "description": (
            "Inspect live local GemBridge gateway state: connected cloud OAuth clients "
            "(Gemini Web, Muse, Claude, etc.), connected local IDE clients, security profile, "
            "workspace mounts, tunnel status, and recent shared collab_board messages."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_hub": {
                    "type": "boolean",
                    "description": "Include downstream MCP Hub servers and tool counts (default false)",
                },
                "include_audit": {
                    "type": "boolean",
                    "description": "Include recent local gateway audit events (default false)",
                },
                "recent_posts": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 30,
                    "description": "Number of recent collab_board messages to include (default 10)",
                },
            },
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    }


def _control_tool_schema() -> dict[str, Any]:
    return {
        "name": CONTROL_TOOL_NAME,
        "title": "GemBridge Local Control",
        "description": (
            "Directly control the local GemBridge gateway over 127.0.0.1 loopback: "
            "switch security profile (readonly/standard/power), pause or resume writes, "
            "generate a 2-minute OAuth pairing code, manage connected cloud clients "
            "(set alias, cap permission, or revoke), switch workspace or hub-only mode, "
            "and toggle or refresh downstream MCP Hub servers."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "set_profile",
                        "pause_writes",
                        "resume_writes",
                        "set_workspace",
                        "set_hub_only",
                        "generate_pairing_code",
                        "set_grant_alias",
                        "set_grant_profile",
                        "revoke_grant",
                        "hub_toggle",
                        "hub_refresh",
                    ],
                },
                "profile": {
                    "type": "string",
                    "description": "Security profile: readonly, standard, power (or inherit for set_grant_profile)",
                },
                "workspace_root": {
                    "type": "string",
                    "description": "Absolute local directory path for set_workspace",
                },
                "hub_only": {
                    "type": "boolean",
                    "description": "Enable or disable hub-only mode for set_hub_only / set_workspace",
                },
                "client": {
                    "type": "string",
                    "description": "Target cloud client alias or family_id for grant actions (e.g. gemini-01, muse-0914)",
                },
                "family_id": {
                    "type": "string",
                    "description": "Explicit OAuth grant family_id (alternative to client)",
                },
                "alias": {
                    "type": "string",
                    "description": "New human-readable alias for set_grant_alias (blank clears alias)",
                },
                "server": {
                    "type": "string",
                    "description": "Downstream MCP Hub server name for hub_toggle / hub_refresh",
                },
                "enabled": {
                    "type": "boolean",
                    "description": "Enable or disable server for hub_toggle",
                },
                "read_only": {
                    "type": "boolean",
                    "description": "Set read-only restriction on server for hub_toggle",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    }


def _dispatch_tool_schema() -> dict[str, Any]:
    return {
        "name": DISPATCH_TOOL_NAME,
        "title": "GemBridge Pure Research & Multi-Peer Dispatch",
        "description": (
            "Dispatch pure Q&A (ask), parallel multi-peer cross-review (review), or Deep Research (research) "
            "to any provider-neutral worker plugged into <home_dir>/collab_workers.json (custom MCP workers) "
            "or installed local AI CLIs, without creating Git worktrees. Automatically logs handoffs & findings "
            "to collab_board so the live GemBridge Topology Map lights up real-time flow arrows."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["ask", "review", "research", "list", "status"],
                    "description": "ask = single Q&A, review = parallel multi-worker audit, research = deep research, list = show workers & jobs, status = poll async research job",
                },
                "prompt": {
                    "type": "string",
                    "description": "Question, review brief, or research topic (required for ask / review / research).",
                },
                "worker": {
                    "type": "string",
                    "description": "Single worker id or topology peer alias (e.g. web-gemini-1, gemini-01, codex, or auto).",
                },
                "workers": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Multiple worker ids or aliases for parallel mode='review' (up to 4).",
                },
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional non-sensitive local text file paths to bundle as context snippets (max 8 files, 32KB total).",
                },
                "wait": {
                    "type": "boolean",
                    "description": "Wait for completion (default true for ask/review; default false for research so long runs execute in background).",
                },
                "dispatch_id": {
                    "type": "string",
                    "description": "Background dispatch_id to query when mode='status'.",
                },
                "sync_board": {
                    "type": "boolean",
                    "description": "Sync handoff & reply summaries to collab_board to light up the Topology Map (default true).",
                },
                "timeout_sec": {
                    "type": "integer",
                    "minimum": 30,
                    "maximum": 1800,
                    "description": "Per-worker timeout seconds (default 240 for ask/review, 900 for research).",
                },
            },
            "required": ["mode"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
    }


def _cockpit_tool_schema() -> dict[str, Any]:
    return {
        "name": APP_TOOL_NAME,
        "title": "GemBridge Collab",
        "description": (
            "Open the live GemBridge Collab Cockpit showing active DAG tasks, "
            "isolated Git worktree diffs, and Multi-Judge AI cross-review verdicts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "batch_id": {
                    "type": "string",
                    "description": "Optional batch_id to inspect",
                },
                "status": {
                    "type": "string",
                    "description": "Optional status filter: active, all, or merged",
                },
            },
            "additionalProperties": False,
        },
        "_meta": {
            "ui": {
                "resourceUri": APP_RESOURCE_URI,
                "visibility": ["model", "app"],
            },
            "ui/resourceUri": APP_RESOURCE_URI,
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {
                        "type": "aux_pane",
                        "title": "GemBridge Collab",
                        "hideFloatingComposer": False,
                    },
                    {
                        "type": "global",
                        "title": "GemBridge Collab",
                    },
                ]
            },
        },
    }


def _cockpit_action_tool_schema() -> dict[str, Any]:
    return {
        "name": APP_ACTION_TOOL_NAME,
        "title": "GemBridge Collab Action",
        "description": (
            "App-only action helper for the GemBridge Collab MCP App UI "
            "(trigger multi-judge panel review, quick dispatch, or approve tasks)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "op": {
                    "type": "string",
                    "enum": ["ai_review", "quick_dispatch", "approve", "save_panel_size"],
                },
                "task_id": {"type": "string"},
                "panel_size": {"type": "integer", "minimum": 1, "maximum": 3},
                "reviewer": {"type": "string"},
                "prompt": {"type": "string"},
                "repo_hint": {"type": "string"},
                "engine": {"type": "string"},
                "lang": {"type": "string"},
            },
            "required": ["op"],
            "additionalProperties": False,
        },
        "_meta": {
            "ui": {
                "visibility": ["app"],
            }
        },
    }


def _resource_meta() -> dict[str, Any]:
    return {
        "ui": {
            "prefersBorder": False,
            "csp": {
                "connectDomains": [],
                "resourceDomains": [],
            },
        },
        "com.google.antigravity/ui": {
            "scrollable": True,
        },
    }


def _load_app_html() -> str:
    env_override = os.environ.get("GEMBRIDGE_MCP_APP_HTML", "").strip()
    if env_override:
        p = Path(env_override).expanduser()
        try:
            if p.is_file() and not p.is_symlink():
                return p.read_text(encoding="utf-8")
        except OSError:
            pass
    asset_path = Path(__file__).resolve().parent / "ui_assets" / "mcp_app_collab.html"
    return asset_path.read_text(encoding="utf-8")


def _make_loopback_opener() -> urllib.request.OpenerDirector:
    """Create a urllib opener that strictly bypasses all system HTTP/SOCKS proxies."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _read_gateway_env(home_dir: Path) -> dict[str, str]:
    for fname in ("gateway.env", "task_gateway.env"):
        candidate = home_dir / fname
        if candidate.is_file() and not candidate.is_symlink():
            try:
                return cfg.parse_env_file(candidate)
            except OSError:
                continue
    return {}


def _resolve_bridge_port(home_dir: Path, explicit_port: int = 0) -> int:
    if explicit_port and 1 <= int(explicit_port) <= 65535:
        return int(explicit_port)
    env_map = _read_gateway_env(home_dir)
    raw = str(env_map.get("TASK_GATEWAY_PORT") or os.environ.get("TASK_GATEWAY_PORT") or "").strip()
    if raw:
        try:
            val = int(raw)
            if 1 <= val <= 65535:
                return val
        except ValueError:
            pass
    try:
        return int(cfg.get_bind_port(home_dir))
    except Exception:
        return 8787


def _parse_mcp_http_body(raw_bytes: bytes, content_type: str) -> dict[str, Any]:
    text = raw_bytes.decode("utf-8", errors="replace").strip()
    if not text:
        return {}
    ct = (content_type or "").lower()
    if "text/event-stream" in ct or text.startswith("data:") or "\ndata:" in text:
        last_obj: dict[str, Any] = {}
        for line in text.splitlines():
            s = line.strip()
            if not s.startswith("data:"):
                continue
            payload = s[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                obj = json.loads(payload)
                if isinstance(obj, dict):
                    last_obj = obj
            except json.JSONDecodeError:
                continue
        if last_obj:
            return last_obj
    obj = json.loads(text)
    if isinstance(obj, dict):
        return obj
    return {}


def _read_offline_collab_snapshot(home_dir: Path, *, batch_id: str = "") -> dict[str, Any]:
    """Read-only SQLite fallback when the local GemBridge daemon is offline."""
    db_path = home_dir / "state" / "collab.db"
    if not db_path.is_file() or db_path.is_symlink():
        return {"batches": [], "active_batch": None, "tasks": [], "all_tasks": [], "runners": [], "prefs": {}}
    conn: sqlite3.Connection | None = None
    try:
        quoted_db = urllib.parse.quote(str(db_path.resolve()), safe=":/\\")
        uri = f"file:{quoted_db}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        batches = [
            dict(r)
            for r in conn.execute(
                "SELECT batch_id, title, repo_root, created_at, updated_at "
                "FROM collab_dag_batches ORDER BY updated_at DESC LIMIT 20"
            ).fetchall()
        ]
        active = None
        if batch_id:
            active = next((b for b in batches if b.get("batch_id") == batch_id), None)
        if active is None and batches:
            active = batches[0]
        rows = conn.execute(
            "SELECT task_id, batch_id, title, goal, status, assigned_agent, claimed_by, "
            "summary, evidence_json, verify_cmd, verify_exit_code, updated_at "
            "FROM collab_dag_tasks ORDER BY updated_at DESC LIMIT 40"
        ).fetchall()
        all_tasks: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            ev_raw = d.pop("evidence_json", None) or "{}"
            try:
                ev = json.loads(ev_raw) if isinstance(ev_raw, str) else {}
            except json.JSONDecodeError:
                ev = {}
            d["evidence"] = ev if isinstance(ev, dict) else {}
            changed = d["evidence"].get("changed_files")
            d["changed_count"] = len(changed) if isinstance(changed, list) else 0
            all_tasks.append(d)
        active_tasks = (
            [t for t in all_tasks if t.get("batch_id") == active.get("batch_id")]
            if active
            else all_tasks
        )
        return {
            "batches": batches,
            "active_batch": active,
            "tasks": active_tasks,
            "all_tasks": all_tasks,
            "runners": [],
            "prefs": {},
        }
    except Exception:
        return {"batches": [], "active_batch": None, "tasks": [], "all_tasks": [], "runners": [], "prefs": {}}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _compact_task_for_app(tk: dict[str, Any]) -> dict[str, Any]:
    ev = tk.get("evidence") if isinstance(tk.get("evidence"), dict) else {}
    ai_rev = ev.get("ai_review") if isinstance(ev.get("ai_review"), dict) else None
    compact_rev = None
    if ai_rev:
        raw_panel = ai_rev.get("panel") if isinstance(ai_rev.get("panel"), list) else []
        compact_panel = [
            {
                "reviewer": str(m.get("reviewer") or ""),
                "reviewer_label": str(m.get("reviewer_label") or m.get("reviewer") or ""),
                "verdict": str(m.get("verdict") or ""),
                "headline": str(m.get("headline") or "")[:240],
                "elapsed_sec": float(m.get("elapsed_sec") or 0.0),
                "error": str(m.get("error") or "")[:200],
            }
            for m in raw_panel[:4]
            if isinstance(m, dict)
        ]
        compact_rev = {
            "verdict": str(ai_rev.get("verdict") or "caution"),
            "reviewer": str(ai_rev.get("reviewer") or ""),
            "reviewer_label": str(ai_rev.get("reviewer_label") or ""),
            "cross_checked": bool(ai_rev.get("cross_checked", True)),
            "headline": str(ai_rev.get("headline") or "")[:320],
            "what_changed": [str(x)[:180] for x in (ai_rev.get("what_changed") or [])[:4]],
            "risks": [str(x)[:180] for x in (ai_rev.get("risks") or [])[:4]],
            "fix_prompt": str(ai_rev.get("fix_prompt") or "")[:320],
            "panel_size": int(ai_rev.get("panel_size") or (len(compact_panel) if compact_panel else 1)),
            "consensus": str(ai_rev.get("consensus") or "single"),
            "consensus_summary": str(ai_rev.get("consensus_summary") or "")[:240],
            "disagreements": [str(x)[:200] for x in (ai_rev.get("disagreements") or [])[:4]],
            "panel": compact_panel,
        }
    changed = ev.get("changed_files") if isinstance(ev.get("changed_files"), list) else []
    changed_paths = [
        str(f.get("path") if isinstance(f, dict) else f)
        for f in changed[:12]
    ]
    return {
        "task_id": str(tk.get("task_id") or ""),
        "batch_id": str(tk.get("batch_id") or ""),
        "title": str(tk.get("title") or "")[:160],
        "status": str(tk.get("status") or "queued"),
        "agent": str(tk.get("claimed_by") or tk.get("assigned_agent") or ""),
        "repo_root": str(tk.get("repo_root") or ""),
        "summary": str(tk.get("summary") or "")[:260],
        "changed_count": int(tk.get("changed_count") or len(changed)),
        "changed_files": changed_paths,
        "total_additions": int(ev.get("total_additions") or 0),
        "total_deletions": int(ev.get("total_deletions") or 0),
        "verify_exit_code": tk.get("verify_exit_code"),
        "ai_review": compact_rev,
        "updated_at": tk.get("updated_at"),
    }


class StdioMcpBridge:
    """Stateless-friendly JSON-RPC 2.0 stdio bridge to local GemBridge."""

    def __init__(
        self,
        *,
        preset: str = "ide",
        home_dir: Path | None = None,
        port: int = 0,
        enable_app: bool = False,
        timeout_sec: float = 180.0,
    ) -> None:
        if preset not in STDIO_PRESETS:
            raise ValueError(f"Unknown preset {preset!r}: expected one of {tuple(STDIO_PRESETS)}")
        self.preset = preset
        self.allowed_tools = STDIO_PRESETS[preset]
        self.home_dir = (home_dir or cfg.resolve_home()).expanduser().resolve()
        self.explicit_port = int(port or 0)
        self.enable_app = bool(enable_app)
        self.timeout_sec = max(5.0, float(timeout_sec))
        self._opener = _make_loopback_opener()
        self._mcp_session_id = ""
        self._ui_csrf = ""
        self._protocol_version = DEFAULT_MCP_PROTOCOL_VERSION
        self._client_name = ""
        self._dispatches_lock = threading.Lock()
        self._dispatches: collections.OrderedDict[str, dict[str, Any]] = collections.OrderedDict()

    @property
    def port(self) -> int:
        return _resolve_bridge_port(self.home_dir, self.explicit_port)

    def _get_token(self) -> str:
        env_map = _read_gateway_env(self.home_dir)
        tok = str(env_map.get("TASK_GATEWAY_TOKEN") or os.environ.get("TASK_GATEWAY_TOKEN") or "").strip()
        return tok

    def _loopback_mcp_request(
        self,
        payload: dict[str, Any],
        *,
        client_override: str = "",
        skip_presence: bool = False,
    ) -> tuple[dict[str, Any] | None, str]:
        url = f"http://127.0.0.1:{self.port}/mcp"
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": self._protocol_version,
            "X-GemBridge-Client": (client_override or self._client_name or f"local-stdio-{self.preset}"),
            "X-GemBridge-Transport": "stdio",
        }
        if skip_presence:
            headers["X-GemBridge-Skip-Presence"] = "1"
        tok = self._get_token()
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        if self._mcp_session_id and not client_override:
            headers["Mcp-Session-Id"] = self._mcp_session_id
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with self._opener.open(req, timeout=self.timeout_sec) as resp:
                sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
                if sid:
                    self._mcp_session_id = sid.strip()
                raw = resp.read()
                parsed = _parse_mcp_http_body(raw, resp.headers.get("Content-Type", ""))
                return parsed, ""
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                body = ""
            if exc.code == 401:
                return None, (
                    f"GemBridge local gateway rejected credentials (HTTP 401) at {url}. "
                    f"Verify {self.home_dir / 'gateway.env'} matches the running daemon."
                )
            return None, f"GemBridge local gateway returned HTTP {exc.code}: {body or exc.reason}"
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            return None, (
                f"GemBridge local gateway is not reachable on http://127.0.0.1:{self.port}. "
                f"Start it with 'gembridge up' ({exc})."
            )
        except json.JSONDecodeError as exc:
            return None, f"Invalid JSON response from local GemBridge gateway: {exc}"

    def _fetch_loopback_ui_csrf(self) -> str:
        url = f"http://127.0.0.1:{self.port}/ui"
        req = urllib.request.Request(
            url,
            headers={"Host": f"127.0.0.1:{self.port}", "Accept": "text/html"},
            method="GET",
        )
        try:
            with self._opener.open(req, timeout=5.0) as resp:
                # /ui bundles inline CSS + JS + 6 locales (>350 KB); read up to 4 MiB so UI_CSRF is never truncated.
                html_text = resp.read(4 * 1024 * 1024).decode("utf-8", errors="replace")
        except Exception:
            return ""
        m = re.search(r'const\s+UI_CSRF\s*=\s*"([^"]+)"', html_text)
        if m:
            self._ui_csrf = m.group(1).strip()
            return self._ui_csrf
        return ""

    def _loopback_local_api(
        self,
        path: str,
        *,
        method: str = "GET",
        body: dict[str, Any] | None = None,
        timeout_sec: float = 15.0,
    ) -> tuple[dict[str, Any] | None, str]:
        url = f"http://127.0.0.1:{self.port}{path}"
        is_post = method.upper() == "POST"
        if is_post and not self._ui_csrf:
            self._fetch_loopback_ui_csrf()

        tok = self._get_token() if is_post else ""
        for attempt in range(2 if is_post else 1):
            headers = {
                "Accept": "application/json",
                "Host": f"127.0.0.1:{self.port}",
            }
            data: bytes | None = None
            if is_post:
                headers["Origin"] = f"http://127.0.0.1:{self.port}"
                if self._ui_csrf:
                    headers["X-GemBridge-UI-CSRF"] = self._ui_csrf
                if tok:
                    headers["Authorization"] = f"Bearer {tok}"
            if body is not None:
                headers["Content-Type"] = "application/json"
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with self._opener.open(req, timeout=timeout_sec) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    parsed = json.loads(raw) if raw.strip() else {}
                    return (parsed if isinstance(parsed, dict) else {}), ""
            except urllib.error.HTTPError as exc:
                try:
                    err_txt = exc.read().decode("utf-8", errors="replace")[:260]
                except Exception:
                    err_txt = str(exc.reason)
                if is_post and exc.code == 403 and attempt == 0:
                    self._ui_csrf = ""
                    if self._fetch_loopback_ui_csrf():
                        continue
                return None, f"HTTP {exc.code}: {err_txt}"
            except (urllib.error.URLError, OSError, TimeoutError, json.JSONDecodeError) as exc:
                return None, str(exc)
        return None, "Loopback UI request failed"

    def _is_gateway_tool_allowed(self, tool_name: str) -> bool:
        if self.allowed_tools is None:
            return True
        return tool_name in self.allowed_tools

    def _is_control_enabled(self) -> bool:
        return self.preset in ("ide", "hub", "full")

    def _ensure_local_presence_ping(self) -> None:
        if self._mcp_session_id:
            return
        try:
            self._loopback_mcp_request({"jsonrpc": "2.0", "id": "presence", "method": "ping", "params": {}})
        except Exception:
            pass

    def _resolve_grant_family_id(self, ref: str) -> tuple[str, str]:
        q = str(ref or "").strip()
        if not q:
            return "", "Missing client alias or family_id."
        if q.startswith("fam_") and re.fullmatch(r"[A-Za-z0-9._-]{4,128}", q):
            return q, ""
        ov, err = self._loopback_local_api("/_local/api/overview", method="GET", timeout_sec=6.0)
        if err or not ov:
            return "", f"Failed to resolve client {q!r}: {err}"
        grants = ov.get("oauth_grants") or ((ov.get("oauth") or {}).get("grants") if isinstance(ov.get("oauth"), dict) else [])
        if not isinstance(grants, list):
            grants = []
        low = q.lower()
        for g in grants:
            if not isinstance(g, dict):
                continue
            fid = str(g.get("family_id") or "").strip()
            alias = str(g.get("alias") or "").strip()
            cname = str(g.get("client_name") or "").strip()
            if fid and (fid.lower() == low or alias.lower() == low):
                return fid, ""
            if fid and cname.lower() == low and len([x for x in grants if isinstance(x, dict) and str(x.get("client_name") or "").strip().lower() == low]) == 1:
                return fid, ""
        available = [
            str(g.get("alias") or g.get("family_id") or "")
            for g in grants
            if isinstance(g, dict) and (g.get("alias") or g.get("family_id"))
        ]
        return "", f"Unknown cloud client {q!r}. Connected grants: {', '.join(available) if available else '(none)'}."

    def _handle_status_call(self, req_id: Any, arguments: dict[str, Any]) -> dict[str, Any]:
        self._ensure_local_presence_ping()
        include_hub = bool(arguments.get("include_hub", False))
        include_audit = bool(arguments.get("include_audit", False))
        recent_limit = max(0, min(30, int(arguments.get("recent_posts", 10) if arguments.get("recent_posts") is not None else 10)))

        ov, err = self._loopback_local_api("/_local/api/overview", method="GET", timeout_sec=8.0)
        if err or not ov:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                f"GemBridge local gateway is not reachable on http://127.0.0.1:{self.port} ({err}). "
                                "Start it with 'gembridge up'."
                            ),
                        }
                    ],
                    "isError": True,
                },
            }

        raw_grants = ov.get("oauth_grants")
        if not isinstance(raw_grants, list):
            oc = ov.get("oauth") if isinstance(ov.get("oauth"), dict) else {}
            raw_grants = oc.get("grants") if isinstance(oc.get("grants"), list) else []
        cloud_clients = [
            {
                "family_id": str(g.get("family_id") or ""),
                "alias": str(g.get("alias") or ""),
                "client_name": str(g.get("client_name") or ""),
                "redirect_host": str(g.get("redirect_host") or ""),
                "max_profile": str(g.get("max_profile") or "inherit"),
                "active_tokens": int(g.get("active_tokens") or 0),
                "last_seen_at": g.get("last_seen_at") or g.get("created_at"),
            }
            for g in raw_grants
            if isinstance(g, dict)
        ]
        raw_local = ov.get("local_mcp_clients") if isinstance(ov.get("local_mcp_clients"), list) else []
        local_clients = [
            {
                "id": str(lc.get("id") or ""),
                "name": str(lc.get("name") or ""),
                "transport": str(lc.get("transport") or "http"),
                "endpoint": str(lc.get("endpoint") or "/mcp"),
                "call_count": int(lc.get("call_count") or 0),
                "last_seen_at": lc.get("last_seen_at"),
            }
            for lc in raw_local
            if isinstance(lc, dict)
        ]

        recent_posts: list[dict[str, Any]] = []
        active_leases: list[dict[str, Any]] = []
        if recent_limit > 0:
            col, _col_err = self._loopback_local_api(f"/_local/api/collab?limit={recent_limit}", method="GET", timeout_sec=6.0)
            if isinstance(col, dict):
                for p in (col.get("posts") or [])[:recent_limit]:
                    if not isinstance(p, dict):
                        continue
                    recent_posts.append(
                        {
                            "seq": int(p.get("seq") or 0),
                            "author": str(p.get("author") or p.get("principal_id") or ""),
                            "to_author": str(p.get("to_author") or ""),
                            "kind": str(p.get("kind") or "note"),
                            "thread_id": str(p.get("thread_id") or "default"),
                            "body": str(p.get("body") or "")[:320],
                            "created_at": p.get("created_at"),
                        }
                    )
                for ls in (col.get("leases") or [])[:12]:
                    if isinstance(ls, dict):
                        active_leases.append(
                            {
                                "lease_id": str(ls.get("lease_id") or ""),
                                "path_key": str(ls.get("path_key") or ""),
                                "owner": str(ls.get("owner_author") or ls.get("owner_principal") or ""),
                                "remaining_sec": int(ls.get("remaining_sec") or 0),
                            }
                        )

        structured: dict[str, Any] = {
            "gateway": {
                "online": True,
                "version": str(ov.get("version") or ""),
                "port": int(ov.get("port") or self.port),
                "ui_url": f"http://127.0.0.1:{int(ov.get('port') or self.port)}/ui",
                "public_url": str(ov.get("public_url") or ""),
                "tunnel_status": str(ov.get("tunnel_status") or ""),
                "security_profile": str(ov.get("security_profile") or ""),
                "writes_paused": bool(ov.get("writes_paused", False)),
                "hub_only": bool(ov.get("hub_only", False)),
                "workspace_root": str(ov.get("workspace_root") or ""),
                "extra_mounts": ov.get("extra_mounts") if isinstance(ov.get("extra_mounts"), list) else [],
                "memory_summary": ov.get("memory_summary") if isinstance(ov.get("memory_summary"), dict) else {},
            },
            "cloud_clients": cloud_clients,
            "local_clients": local_clients,
            "dispatch_workers": collab_runner.list_dispatch_workers(self.home_dir),
            "recent_board_posts": recent_posts,
            "active_leases": active_leases,
        }

        if include_hub:
            hub_obj = ov.get("mcp_hub") if isinstance(ov.get("mcp_hub"), dict) else {}
            raw_srvs = hub_obj.get("servers") if isinstance(hub_obj.get("servers"), list) else []
            structured["hub_servers"] = [
                {
                    "name": str(s.get("name") or ""),
                    "enabled": bool(s.get("enabled", True)),
                    "status": str(s.get("status") or ""),
                    "read_only": bool(s.get("read_only", False)),
                    "tool_count": int(s.get("tool_count") or 0),
                }
                for s in raw_srvs
                if isinstance(s, dict)
            ]
        if include_audit:
            raw_aud = ov.get("audit") if isinstance(ov.get("audit"), list) else []
            structured["recent_audit"] = raw_aud[:20]

        gw = structured["gateway"]
        lines = [
            f"GemBridge {gw['version']} online at {gw['ui_url']} "
            f"(profile={gw['security_profile']}, writes_paused={gw['writes_paused']}, hub_only={gw['hub_only']}).",
            f"Workspace: {gw['workspace_root'] or '(hub-only)'} | Public URL: {gw['public_url'] or '(local only)'}",
            f"Topology peers: {len(cloud_clients)} cloud client(s), {len(local_clients)} local MCP client(s).",
        ]
        if cloud_clients:
            c_names = ", ".join(
                f"{c['alias'] or c['client_name']}({c['max_profile']}, tok={c['active_tokens']})"
                for c in cloud_clients
            )
            lines.append(f"Cloud clients: {c_names}")
        if local_clients:
            l_names = ", ".join(f"{c['name']}({c['transport']})" for c in local_clients)
            lines.append(f"Local clients: {l_names}")
        if recent_posts:
            lines.append(f"Recent board posts ({len(recent_posts)}):")
            for p in recent_posts[:5]:
                arrow = f" -> {p['to_author']}" if p["to_author"] else ""
                lines.append(f"  #{p['seq']} [{p['kind']}] {p['author']}{arrow}: {p['body'][:120]}")

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": "\n".join(lines)}],
                "structuredContent": structured,
                "isError": False,
            },
        }

    def _handle_control_call(self, req_id: Any, arguments: dict[str, Any]) -> dict[str, Any]:
        action = str(arguments.get("action") or "").strip()

        def _err_resp(msg: str) -> dict[str, Any]:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": msg}], "isError": True},
            }

        def _ok_resp(summary: str, payload: dict[str, Any]) -> dict[str, Any]:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": summary}],
                    "structuredContent": payload,
                    "isError": False,
                },
            }

        if action == "set_profile":
            prof = str(arguments.get("profile") or "").strip().lower()
            if prof not in ("readonly", "standard", "power"):
                return _err_resp("set_profile requires profile in ('readonly', 'standard', 'power').")
            res, err = self._loopback_local_api("/_local/api/config", method="POST", body={"security_profile": prof})
            if err or not res or res.get("ok") is False:
                return _err_resp(f"Failed to set profile: {err or (res or {}).get('error')}")
            return _ok_resp(f"GemBridge security profile switched to {prof}.", {"ok": True, "action": action, "security_profile": prof})

        if action in ("pause_writes", "resume_writes"):
            paused = action == "pause_writes"
            res, err = self._loopback_local_api("/_local/api/pause", method="POST", body={"paused": paused})
            if err or not res or res.get("ok") is False:
                return _err_resp(f"Failed to update write pause state: {err or (res or {}).get('error')}")
            return _ok_resp(
                "GemBridge writes paused." if paused else "GemBridge writes resumed.",
                {"ok": True, "action": action, "writes_paused": paused},
            )

        if action == "set_workspace":
            ws = str(arguments.get("workspace_root") or "").strip()
            if not ws:
                return _err_resp("set_workspace requires non-empty workspace_root.")
            body: dict[str, Any] = {"workspace_root": ws}
            if "hub_only" in arguments and arguments.get("hub_only") is not None:
                body["hub_only"] = bool(arguments.get("hub_only"))
            res, err = self._loopback_local_api("/_local/api/config", method="POST", body=body)
            if err or not res or res.get("ok") is False:
                return _err_resp(f"Failed to switch workspace: {err or (res or {}).get('error')}")
            return _ok_resp(f"GemBridge workspace updated to {ws}.", {"ok": True, "action": action, "workspace_root": ws})

        if action == "set_hub_only":
            if "hub_only" not in arguments or arguments.get("hub_only") is None:
                return _err_resp("set_hub_only requires boolean hub_only.")
            ho = bool(arguments.get("hub_only"))
            res, err = self._loopback_local_api("/_local/api/config", method="POST", body={"hub_only": ho})
            if err or not res or res.get("ok") is False:
                return _err_resp(f"Failed to update hub_only: {err or (res or {}).get('error')}")
            return _ok_resp(f"GemBridge hub_only set to {ho}.", {"ok": True, "action": action, "hub_only": ho})

        if action == "generate_pairing_code":
            req_body: dict[str, Any] = {}
            alias_arg = str(arguments.get("alias") or "").strip()[:32]
            if alias_arg:
                req_body["alias"] = alias_arg
            prof_arg = str(arguments.get("profile") or "").strip().lower()
            if prof_arg:
                if prof_arg not in ("inherit", "readonly", "standard", "power"):
                    return _err_resp("Invalid profile. Expected one of: inherit, readonly, standard, power.")
                req_body["max_profile"] = prof_arg
            ref = str(arguments.get("family_id") or arguments.get("client") or "").strip()
            if ref:
                fid, rerr = self._resolve_grant_family_id(ref)
                if rerr or not fid:
                    return _err_resp(rerr or "Unable to resolve target cloud client to replace.")
                req_body["replace_family_id"] = fid
            res, err = self._loopback_local_api("/_local/api/oauth/pairing-code", method="POST", body=req_body)
            if err or not res or res.get("ok") is False:
                return _err_resp(f"Failed to generate pairing code: {err or (res or {}).get('error')}")
            code = str(res.get("code") or "")
            ttl = int(res.get("ttl_sec") or res.get("expires_in") or 120)
            rep_fid = str(res.get("replace_family_id") or "")
            rep_alias = str(res.get("replace_alias") or res.get("alias") or "")
            msg = f"Generated 2-minute OAuth pairing code: {code} (expires in {ttl}s)."
            if rep_fid:
                msg = (
                    f"Generated 2-minute reconnect pairing code: {code} (expires in {ttl}s). "
                    f"Will automatically replace {rep_alias or rep_fid} once authorized."
                )
            return _ok_resp(
                msg,
                {
                    "ok": True,
                    "action": action,
                    "code": code,
                    "expires_in": ttl,
                    "alias": str(res.get("alias") or ""),
                    "replace_family_id": rep_fid,
                    "replace_alias": rep_alias,
                },
            )

        if action in ("set_grant_alias", "set_grant_profile", "revoke_grant"):
            ref = str(arguments.get("family_id") or arguments.get("client") or "").strip()
            fid, rerr = self._resolve_grant_family_id(ref)
            if rerr or not fid:
                return _err_resp(rerr or "Unable to resolve target cloud client.")
            if not re.fullmatch(r"[A-Za-z0-9._-]{4,128}", fid):
                return _err_resp(f"Invalid family_id: {fid!r}")
            qfid = urllib.parse.quote(fid, safe="")

            if action == "set_grant_alias":
                alias = str(arguments.get("alias") or "").strip()[:32]
                res, err = self._loopback_local_api(
                    f"/_local/api/oauth/grants/{qfid}/alias", method="POST", body={"alias": alias}
                )
                if err or not res or res.get("ok") is False:
                    return _err_resp(f"Failed to set grant alias: {err or (res or {}).get('error')}")
                return _ok_resp(
                    f"Updated alias for {fid} to {alias or '(cleared)'}.",
                    {"ok": True, "action": action, "family_id": fid, "alias": alias},
                )

            if action == "set_grant_profile":
                prof = str(arguments.get("profile") or "").strip().lower()
                if prof not in ("inherit", "readonly", "standard", "power"):
                    return _err_resp("set_grant_profile requires profile in ('inherit', 'readonly', 'standard', 'power').")
                res, err = self._loopback_local_api(
                    f"/_local/api/oauth/grants/{qfid}/profile", method="POST", body={"max_profile": prof}
                )
                if err or not res or res.get("ok") is False:
                    return _err_resp(f"Failed to set grant profile: {err or (res or {}).get('error')}")
                return _ok_resp(
                    f"Set permission cap for {ref or fid} ({fid}) to {prof}.",
                    {"ok": True, "action": action, "family_id": fid, "max_profile": prof},
                )

            res, err = self._loopback_local_api(f"/_local/api/oauth/grants/{qfid}/revoke", method="POST", body={})
            if err or not res or res.get("ok") is False:
                return _err_resp(f"Failed to revoke grant: {err or (res or {}).get('error')}")
            return _ok_resp(
                f"Revoked OAuth grant {ref or fid} ({fid}).",
                {"ok": True, "action": action, "family_id": fid},
            )

        if action in ("hub_toggle", "hub_refresh"):
            srv = str(arguments.get("server") or "").strip()
            if not srv or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", srv):
                return _err_resp(f"Invalid downstream MCP Hub server name: {srv!r}")
            qsrv = urllib.parse.quote(srv, safe="")
            if action == "hub_toggle":
                body = {}
                if "enabled" in arguments and arguments.get("enabled") is not None:
                    body["enabled"] = bool(arguments.get("enabled"))
                if "read_only" in arguments and arguments.get("read_only") is not None:
                    body["read_only"] = bool(arguments.get("read_only"))
                if not body:
                    return _err_resp("hub_toggle requires at least one of 'enabled' or 'read_only'.")
                res, err = self._loopback_local_api(f"/_local/api/hub/{qsrv}/toggle", method="POST", body=body)
                if err or not res or res.get("ok") is False:
                    return _err_resp(f"Failed to toggle hub server {srv}: {err or (res or {}).get('error')}")
                return _ok_resp(
                    f"Updated MCP Hub server {srv}: {body}.",
                    {"ok": True, "action": action, "server": srv, **body},
                )
            res, err = self._loopback_local_api(f"/_local/api/hub/{qsrv}/refresh", method="POST", body={}, timeout_sec=30.0)
            if err or not res or res.get("ok") is False:
                return _err_resp(f"Failed to refresh hub server {srv}: {err or (res or {}).get('error')}")
            return _ok_resp(f"Refreshed MCP Hub server {srv}.", {"ok": True, "action": action, "server": srv})

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32602, "message": f"Unsupported gembridge_control action: {action!r}"},
        }

    def _pack_dispatch_files(self, raw_files: Any) -> tuple[str, list[str]]:
        if not isinstance(raw_files, list) or not raw_files:
            return "", []
        blocks: list[str] = []
        refs: list[str] = []
        used = 0
        max_total = 32_000
        for item in raw_files[:8]:
            raw_p = str(item or "").strip()
            if not raw_p:
                continue
            p = Path(raw_p).expanduser()
            try:
                if not p.is_file() or p.is_symlink():
                    continue
                norm_s = str(p).replace("\\", "/")
                if _DISPATCH_SENSITIVE_NAME_RE.search(p.name) or _DISPATCH_SENSITIVE_NAME_RE.search(norm_s):
                    continue
                raw_bytes = p.read_bytes()
                if b"\x00" in raw_bytes[:4096] or len(raw_bytes) > 128 * 1024:
                    continue
                txt = raw_bytes.decode("utf-8", errors="replace")
            except OSError:
                continue
            budget = max_total - used
            if budget < 400:
                break
            if len(txt) > min(10_000, budget - 80):
                txt = txt[: min(10_000, budget - 80)] + "\n... [truncated]"
            blocks.append(f"=== FILE: {p.name} ({norm_s}) ===\n{txt}\n=== END FILE ===")
            refs.append(p.name)
            used += len(blocks[-1])
        return ("\n\n".join(blocks), refs)

    def _post_board_sync(
        self,
        *,
        author: str,
        to_author: str,
        kind: str,
        thread_id: str,
        body: str,
        refs: list[str] | None = None,
        skip_presence: bool = False,
    ) -> None:
        args: dict[str, Any] = {
            "action": "post",
            "kind": kind,
            "thread_id": thread_id[:64],
            "to_author": to_author[:64],
            "body": body[:1800],
        }
        if refs:
            args["refs"] = [str(r)[:120] for r in refs[:8]]
        try:
            self._loopback_mcp_request(
                {
                    "jsonrpc": "2.0",
                    "id": f"sync_{secrets.token_hex(4)}",
                    "method": "tools/call",
                    "params": {"name": "collab_board", "arguments": args},
                },
                client_override=author,
                skip_presence=skip_presence,
            )
        except Exception:
            pass

    def _handle_dispatch_call(self, req_id: Any, arguments: dict[str, Any]) -> dict[str, Any]:
        mode = str(arguments.get("mode") or "").strip().lower()
        sender_name = self._client_name or "Antigravity"

        def _err(msg: str) -> dict[str, Any]:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": msg}], "isError": True},
            }

        if mode == "list":
            workers = collab_runner.list_dispatch_workers(self.home_dir)
            with self._dispatches_lock:
                jobs = [
                    {
                        "dispatch_id": k,
                        "mode": v.get("mode"),
                        "worker": v.get("worker"),
                        "topology_peer": v.get("topology_peer"),
                        "status": v.get("status"),
                        "elapsed_sec": v.get("elapsed_sec"),
                    }
                    for k, v in list(self._dispatches.items())[-10:]
                ]
            lines = [f"Available dispatch workers ({len(workers)}):"]
            for w in workers:
                caps = ",".join(w.get("capabilities") or [])
                lines.append(f"- {w['id']} ({w['label']}) | kind={w['kind']} | peer={w['topology_peer']} | caps={caps}")
            if jobs:
                lines.append(f"Recent background dispatches ({len(jobs)}):")
                for j in jobs:
                    lines.append(f"- {j['dispatch_id']}: [{j['status']}] {j['mode']} -> {j['worker']}")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": "\n".join(lines)}],
                    "structuredContent": {"ok": True, "workers": workers, "dispatches": jobs},
                    "isError": False,
                },
            }

        if mode == "status":
            did = str(arguments.get("dispatch_id") or "").strip()
            with self._dispatches_lock:
                if not did:
                    items = [dict(v) for v in list(self._dispatches.values())[-10:]]
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": f"{len(items)} recorded background dispatch(es)."}],
                            "structuredContent": {"ok": True, "dispatches": items},
                            "isError": False,
                        },
                    }
                rec = self._dispatches.get(did)
                snap = dict(rec) if rec is not None else None
            if snap is None:
                return _err(f"Unknown dispatch_id: {did!r}")
            st = snap.get("status", "unknown")
            if st == "running":
                elapsed = round(time.time() - float(snap.get("started_at") or time.time()), 1)
                snap["elapsed_sec"] = elapsed
                txt = f"Dispatch {did} ({snap.get('mode')} -> {snap.get('worker')}) is still running ({elapsed}s elapsed)."
            elif st == "completed":
                reply = str(snap.get("reply") or "")
                txt = f"Dispatch {did} completed via {snap.get('label')} ({snap.get('elapsed_sec')}s):\n\n{reply}"
            else:
                txt = f"Dispatch {did} failed: {snap.get('error') or 'unknown error'}"
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": txt}],
                    "structuredContent": snap,
                    "isError": st == "failed",
                },
            }

        if mode not in ("ask", "review", "research"):
            return _err(f"Unsupported mode {mode!r}. Expected one of: ask, review, research, list, status.")

        prompt = str(arguments.get("prompt") or "").strip()
        if not prompt:
            return _err(f"mode={mode!r} requires a non-empty prompt.")

        files_ctx, file_refs = self._pack_dispatch_files(arguments.get("files"))
        full_prompt = f"{prompt}\n\n{files_ctx}" if files_ctx else prompt
        sync_board = bool(arguments.get("sync_board", True))
        default_wait = mode != "research"
        wait = bool(arguments.get("wait", default_wait))
        timeout_sec = float(arguments.get("timeout_sec") or (900 if mode == "research" else 240))
        dispatch_id = f"dsp_{secrets.token_hex(5)}"
        thread_id = f"dispatch-{dispatch_id}"

        raw_workers = arguments.get("workers")
        if mode == "review" and isinstance(raw_workers, list) and len(raw_workers) >= 1:
            targets = [str(w).strip() for w in raw_workers if str(w).strip()][:4]
        else:
            single_w = str(arguments.get("worker") or "auto").strip()
            targets = [single_w]

        avail_workers = collab_runner.list_dispatch_workers(self.home_dir)
        peer_lookup: dict[str, str] = {}
        for w in avail_workers:
            peer_lookup[w["id"].lower()] = w["topology_peer"]
            peer_lookup[w["topology_peer"].lower()] = w["topology_peer"]

        def _guess_peer(w_ref: str) -> str:
            low = w_ref.lower()
            if low in peer_lookup:
                return peer_lookup[low]
            if low == "auto" and avail_workers:
                if mode == "research":
                    for w in avail_workers:
                        if w.get("has_research_tool"):
                            return w["topology_peer"]
                return avail_workers[0]["topology_peer"]
            return w_ref

        if mode == "research" and not wait:
            w_target = targets[0]
            peer_name = _guess_peer(w_target)
            if sync_board:
                self._post_board_sync(
                    author=sender_name,
                    to_author=peer_name,
                    kind="handoff",
                    thread_id=thread_id,
                    body=f"[Deep Research] {prompt[:400]}",
                    refs=file_refs,
                )
            rec_init: dict[str, Any] = {
                "ok": True,
                "dispatch_id": dispatch_id,
                "mode": mode,
                "worker": w_target,
                "topology_peer": peer_name,
                "thread_id": thread_id,
                "status": "running",
                "started_at": time.time(),
                "elapsed_sec": 0.0,
            }
            with self._dispatches_lock:
                self._dispatches[dispatch_id] = rec_init
                self._dispatches.move_to_end(dispatch_id)
                while len(self._dispatches) > 32:
                    self._dispatches.popitem(last=False)

            def _bg_run() -> None:
                try:
                    res = collab_runner.dispatch_text_to_worker(
                        self.home_dir,
                        worker_id=w_target,
                        prompt=full_prompt,
                        mode="research",
                        timeout_sec=timeout_sec,
                    )
                    fin_peer = str(res.get("topology_peer") or peer_name)
                    with self._dispatches_lock:
                        cur = self._dispatches.get(dispatch_id)
                        if cur is not None:
                            cur.update(
                                {
                                    "status": "completed",
                                    "worker": res.get("worker_id", w_target),
                                    "label": res.get("label", w_target),
                                    "topology_peer": fin_peer,
                                    "reply": res.get("reply", ""),
                                    "sources": res.get("sources", []),
                                    "meta": res.get("meta", {}),
                                    "elapsed_sec": res.get("elapsed_sec", 0.0),
                                }
                            )
                    if sync_board:
                        preview = str(res.get("reply") or "").replace("\n", " ").strip()[:360]
                        self._post_board_sync(
                            author=fin_peer,
                            to_author=sender_name,
                            kind="finding",
                            thread_id=thread_id,
                            body=f"[Research Complete ({res.get('elapsed_sec')}s)] {preview}",
                            skip_presence=True,
                        )
                except Exception as exc:
                    with self._dispatches_lock:
                        cur = self._dispatches.get(dispatch_id)
                        if cur is not None:
                            cur.update({"status": "failed", "error": str(exc)[:400]})
                    if sync_board:
                        self._post_board_sync(
                            author=peer_name,
                            to_author=sender_name,
                            kind="blocked",
                            thread_id=thread_id,
                            body=f"[Research Failed] {str(exc)[:300]}",
                            skip_presence=True,
                        )

            threading.Thread(target=_bg_run, name=f"gb-dsp-{dispatch_id}", daemon=True).start()
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                f"Started background Deep Research {dispatch_id} -> {w_target} (peer={peer_name}). "
                                f"Poll with gembridge_dispatch(mode='status', dispatch_id='{dispatch_id}')."
                            ),
                        }
                    ],
                    "structuredContent": rec_init,
                    "isError": False,
                },
            }

        # Synchronous ask / research(wait=True) / parallel multi-peer review
        if sync_board:
            for wt in targets:
                p_name = _guess_peer(wt)
                self._post_board_sync(
                    author=sender_name,
                    to_author=p_name,
                    kind="handoff",
                    thread_id=thread_id,
                    body=f"[{mode}] {prompt[:400]}",
                    refs=file_refs,
                )

        def _exec_one(wt: str) -> dict[str, Any]:
            try:
                res = collab_runner.dispatch_text_to_worker(
                    self.home_dir,
                    worker_id=wt,
                    prompt=full_prompt,
                    mode=mode,
                    timeout_sec=timeout_sec,
                )
                fin_peer = str(res.get("topology_peer") or _guess_peer(wt))
                if sync_board:
                    preview = str(res.get("reply") or "").replace("\n", " ").strip()[:360]
                    self._post_board_sync(
                        author=fin_peer,
                        to_author=sender_name,
                        kind="finding",
                        thread_id=thread_id,
                        body=f"[{mode} reply ({res.get('elapsed_sec')}s)] {preview}",
                        skip_presence=True,
                    )
                return res
            except Exception as exc:
                return {"ok": False, "worker_id": wt, "topology_peer": _guess_peer(wt), "error": str(exc)}

        if len(targets) == 1:
            one = _exec_one(targets[0])
            if not one.get("ok"):
                return _err(f"Dispatch to {targets[0]} failed: {one.get('error')}")
            srcs = one.get("sources") or []
            src_note = f"\n\nSources ({len(srcs)})." if srcs else ""
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": f"[{one.get('label') or one.get('worker_id')} · {one.get('elapsed_sec')}s]\n\n{one.get('reply', '')}{src_note}",
                        }
                    ],
                    "structuredContent": {"ok": True, "dispatch_id": dispatch_id, "thread_id": thread_id, **one},
                    "isError": False,
                },
            }

        results_by_idx: list[dict[str, Any] | None] = [None] * len(targets)
        with ThreadPoolExecutor(max_workers=len(targets), thread_name_prefix=f"gb-rev-{dispatch_id}") as pool:
            fut_map = {pool.submit(_exec_one, wt): i for i, wt in enumerate(targets)}
            for fut in as_completed(fut_map):
                results_by_idx[fut_map[fut]] = fut.result()
        ordered = [r for r in results_by_idx if r is not None]
        any_ok = any(r.get("ok") for r in ordered)
        md_sections: list[str] = [f"Parallel {mode} completed across {len(ordered)} worker(s):"]
        for r in ordered:
            hdr = r.get("label") or r.get("worker_id")
            if r.get("ok"):
                md_sections.append(f"\n### {hdr} ({r.get('elapsed_sec')}s)\n{r.get('reply', '')}")
            else:
                md_sections.append(f"\n### {hdr} (error)\n{r.get('error', 'unknown error')}")
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": "\n".join(md_sections)}],
                "structuredContent": {
                    "ok": any_ok,
                    "dispatch_id": dispatch_id,
                    "thread_id": thread_id,
                    "mode": mode,
                    "results": ordered,
                },
                "isError": not any_ok,
            },
        }

    def _handle_tools_list(self, req_id: Any) -> dict[str, Any]:
        upstream, _err = self._loopback_mcp_request(
            {"jsonrpc": "2.0", "id": req_id, "method": "tools/list", "params": {}}
        )
        tools: list[dict[str, Any]] = []
        if upstream and isinstance(upstream.get("result"), dict):
            raw_tools = upstream["result"].get("tools")
            if isinstance(raw_tools, list):
                for t in raw_tools:
                    if not isinstance(t, dict):
                        continue
                    name = str(t.get("name") or "").strip()
                    if not name:
                        continue
                    if self._is_gateway_tool_allowed(name):
                        tools.append(t)
        if not tools:
            # Offline graceful fallback so IDEs always see the preset tools
            stub_names = (
                sorted(self.allowed_tools)
                if self.allowed_tools is not None
                else sorted(_OFFLINE_TOOL_STUBS.keys())
            )
            for name in stub_names:
                if name in _OFFLINE_TOOL_STUBS:
                    tools.append(_OFFLINE_TOOL_STUBS[name])
        existing_names = {str(t.get("name") or "") for t in tools}
        if STATUS_TOOL_NAME not in existing_names:
            tools.append(_status_tool_schema())
        if self._is_control_enabled() and CONTROL_TOOL_NAME not in existing_names:
            tools.append(_control_tool_schema())
        if self._is_control_enabled() and DISPATCH_TOOL_NAME not in existing_names:
            tools.append(_dispatch_tool_schema())
        if self.enable_app:
            if APP_TOOL_NAME not in existing_names:
                tools.append(_cockpit_tool_schema())
            if APP_ACTION_TOOL_NAME not in existing_names:
                tools.append(_cockpit_action_tool_schema())
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}

    def _handle_cockpit_call(self, req_id: Any, arguments: dict[str, Any]) -> dict[str, Any]:
        batch_id = str(arguments.get("batch_id") or "").strip()
        status_filter = str(arguments.get("status") or "active").strip().lower()
        if status_filter not in ("active", "all", "merged"):
            status_filter = "active"
        qs = f"?batch_id={urllib.parse.quote(batch_id)}" if batch_id else ""
        live_data, live_err = self._loopback_local_api(f"/_local/api/collab/dag{qs}", method="GET", timeout_sec=6.0)
        gateway_online = live_data is not None and live_data.get("ok") is not False
        snap = live_data if gateway_online else _read_offline_collab_snapshot(self.home_dir, batch_id=batch_id)

        raw_tasks = snap.get("all_tasks") or snap.get("tasks") or []
        if not isinstance(raw_tasks, list):
            raw_tasks = []
        compact_tasks = [_compact_task_for_app(t) for t in raw_tasks if isinstance(t, dict)]
        if status_filter == "active":
            visible_tasks = [t for t in compact_tasks if t["status"] != "accepted"]
        elif status_filter == "merged":
            visible_tasks = [t for t in compact_tasks if t["status"] == "accepted"]
        else:
            visible_tasks = compact_tasks

        runners = [
            {
                "engine": str(r.get("engine") or ""),
                "label": str(r.get("label") or r.get("engine") or ""),
                "installed": bool(r.get("installed", False)),
            }
            for r in (snap.get("runners") or [])
            if isinstance(r, dict)
        ]
        prefs = snap.get("prefs") if isinstance(snap.get("prefs"), dict) else {}
        dirty = snap.get("active_repo_dirty") if isinstance(snap.get("active_repo_dirty"), dict) else {}
        ui_url = f"http://127.0.0.1:{self.port}/ui"
        installed_count = sum(1 for r in runners if r["installed"])
        review_count = sum(1 for t in compact_tasks if t["status"] == "review")
        running_count = sum(1 for t in compact_tasks if t["status"] == "running")

        structured: dict[str, Any] = {
            "gateway_online": gateway_online,
            "gateway_error": "" if gateway_online else live_err,
            "ui_url": ui_url,
            "port": self.port,
            "preset": self.preset,
            "status_filter": status_filter,
            "active_batch": snap.get("active_batch"),
            "batches": [
                {
                    "batch_id": str(b.get("batch_id") or ""),
                    "title": str(b.get("title") or "")[:120],
                    "status": str(b.get("status") or ""),
                    "total_tasks": int(b.get("total_tasks") or 0),
                    "accepted_tasks": int(b.get("accepted_tasks") or 0),
                }
                for b in (snap.get("batches") or [])[:12]
                if isinstance(b, dict)
            ],
            "tasks": visible_tasks[:25],
            "counts": {
                "total": len(compact_tasks),
                "review": review_count,
                "running": running_count,
                "installed_runners": installed_count,
            },
            "runners": runners,
            "prefs": {
                "auto_ai_review": bool(prefs.get("auto_ai_review", False)),
                "review_panel_size": int(prefs.get("review_panel_size") or 1),
                "default_engine": str(prefs.get("default_engine") or ""),
                "default_repo": str(prefs.get("default_repo") or ""),
            },
            "dirty": {
                "dirty_count": int(dirty.get("dirty_count") or 0),
                "dirty_files": [str(x) for x in (dirty.get("dirty_files") or [])[:8]],
            },
        }

        if gateway_online:
            summary_lines = [
                f"GemBridge Collab Cockpit online at {ui_url} (preset={self.preset}).",
                f"Tasks: {len(compact_tasks)} total, {review_count} ready to review, {running_count} running; {installed_count} local worker(s) detected.",
            ]
        else:
            summary_lines = [
                f"GemBridge local gateway is currently offline (port {self.port}). Start it with 'gembridge up'.",
                f"Offline snapshot loaded {len(compact_tasks)} cached task(s) from {self.home_dir / 'state' / 'collab.db'}.",
            ]
        for tk in visible_tasks[:6]:
            rev = tk.get("ai_review")
            rev_note = f" | judge={rev['verdict']}" if isinstance(rev, dict) and rev.get("verdict") else ""
            summary_lines.append(f"- [{tk['status']}] {tk['title']} ({tk['task_id']}){rev_note}")

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": "\n".join(summary_lines)}],
                "structuredContent": structured,
                "isError": False,
            },
        }

    def _handle_cockpit_action(self, req_id: Any, arguments: dict[str, Any]) -> dict[str, Any]:
        op = str(arguments.get("op") or "").strip()
        if op == "ai_review":
            tid = str(arguments.get("task_id") or "").strip()
            if not tid:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": "task_id is required for ai_review"}],
                        "isError": True,
                    },
                }
            payload = {
                "op": "ai_review",
                "reviewer": str(arguments.get("reviewer") or ""),
                "panel_size": max(1, min(3, int(arguments.get("panel_size") or 2))),
                "lang": str(arguments.get("lang") or "zh"),
            }
            data, err = self._loopback_local_api(
                f"/_local/api/collab/dag/tasks/{urllib.parse.quote(tid)}/action",
                method="POST",
                body=payload,
                timeout_sec=self.timeout_sec,
            )
            if err or not data:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"AI review failed: {err}"}],
                        "isError": True,
                    },
                }
            tk = data.get("task") if isinstance(data.get("task"), dict) else {}
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"AI review finished for {tid}"}],
                    "structuredContent": {"ok": True, "task": _compact_task_for_app(tk) if tk else None},
                    "isError": False,
                },
            }

        if op == "quick_dispatch":
            prompt = str(arguments.get("prompt") or "").strip()
            if not prompt:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": "prompt is required for quick_dispatch"}],
                        "isError": True,
                    },
                }
            payload = {
                "mode": "quick_dispatch",
                "prompt": prompt[:1600],
                "repo_hint": str(arguments.get("repo_hint") or ""),
                "engine": str(arguments.get("engine") or ""),
                "auto_run": True,
            }
            data, err = self._loopback_local_api(
                "/_local/api/collab/dag/batch",
                method="POST",
                body=payload,
                timeout_sec=30.0,
            )
            if err or not data:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Quick dispatch failed: {err}"}],
                        "isError": True,
                    },
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": "Task dispatched to GemBridge Collab."}],
                    "structuredContent": {"ok": True},
                    "isError": False,
                },
            }

        if op == "save_panel_size":
            sz = max(1, min(3, int(arguments.get("panel_size") or 1)))
            data, err = self._loopback_local_api(
                "/_local/api/collab/dag/batch",
                method="POST",
                body={"mode": "save_prefs", "review_panel_size": sz},
                timeout_sec=10.0,
            )
            if err or not data:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Failed to save panel size: {err}"}],
                        "isError": True,
                    },
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Saved review_panel_size={sz}"}],
                    "structuredContent": {"ok": True, "review_panel_size": sz},
                    "isError": False,
                },
            }

        if op == "approve":
            tid = str(arguments.get("task_id") or "").strip()
            if not tid:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": "task_id is required for approve"}],
                        "isError": True,
                    },
                }
            data, err = self._loopback_local_api(
                f"/_local/api/collab/dag/tasks/{urllib.parse.quote(tid)}/action",
                method="POST",
                body={"op": "approve"},
                timeout_sec=20.0,
            )
            if err or not data:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Approve failed: {err}"}],
                        "isError": True,
                    },
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Approved task {tid}"}],
                    "structuredContent": {"ok": True, "task_id": tid},
                    "isError": False,
                },
            }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32602, "message": f"Unsupported cockpit action: {op!r}"},
        }

    def _handle_tools_call(self, req_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        tool_name = str(params.get("name") or "").strip()
        raw_args = params.get("arguments")
        arguments = raw_args if isinstance(raw_args, dict) else {}

        if not tool_name:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Missing required parameter: name"},
            }

        if tool_name == STATUS_TOOL_NAME:
            return self._handle_status_call(req_id, arguments)
        if tool_name == CONTROL_TOOL_NAME:
            if not self._is_control_enabled():
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32602,
                        "message": f"Tool {CONTROL_TOOL_NAME!r} is disabled by preset {self.preset!r}.",
                    },
                }
            return self._handle_control_call(req_id, arguments)
        if tool_name == DISPATCH_TOOL_NAME:
            if not self._is_control_enabled():
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32602,
                        "message": f"Tool {DISPATCH_TOOL_NAME!r} is disabled by preset {self.preset!r}.",
                    },
                }
            return self._handle_dispatch_call(req_id, arguments)

        if self.enable_app and tool_name == APP_TOOL_NAME:
            return self._handle_cockpit_call(req_id, arguments)
        if self.enable_app and tool_name == APP_ACTION_TOOL_NAME:
            return self._handle_cockpit_action(req_id, arguments)

        if not self._is_gateway_tool_allowed(tool_name):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32602,
                    "message": (
                        f"Tool {tool_name!r} is disabled by GemBridge stdio preset {self.preset!r}. "
                        f"Use '--preset full' if you explicitly need workspace filesystem/shell tools over stdio."
                    ),
                },
            }

        upstream, err = self._loopback_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments},
            }
        )
        if err or upstream is None:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": err or "Local GemBridge gateway unavailable."}],
                    "isError": True,
                },
            }
        if "error" in upstream:
            return {"jsonrpc": "2.0", "id": req_id, "error": upstream["error"]}
        return {"jsonrpc": "2.0", "id": req_id, "result": upstream.get("result", {})}

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = str(msg.get("method") or "").strip()
        has_id = "id" in msg and msg.get("id") is not None
        req_id = msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        if not method:
            if not has_id:
                return None
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32600, "message": "Invalid Request: missing method"},
            }

        # Notifications do not receive responses
        if method.startswith("notifications/") or not has_id:
            return None

        if method == "initialize":
            client_ver = str(params.get("protocolVersion") or "").strip()
            if client_ver:
                self._protocol_version = client_ver
            cinfo = params.get("clientInfo")
            if isinstance(cinfo, dict):
                raw_cn = " ".join(str(cinfo.get("name") or "").split())
                raw_cn = "".join(ch for ch in raw_cn if 32 <= ord(ch) < 127).strip()[:60]
                pretty_map = {
                    "antigravity-client": "Antigravity",
                    "antigravity": "Antigravity",
                    "claude-code": "Claude Code",
                    "codex-cli": "Codex",
                }
                if raw_cn:
                    self._client_name = pretty_map.get(raw_cn.lower(), raw_cn)
            caps: dict[str, Any] = {"tools": {"listChanged": False}}
            if self.enable_app:
                caps["resources"] = {"subscribe": False, "listChanged": False}
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": self._protocol_version,
                    "capabilities": caps,
                    "serverInfo": {
                        "name": "gembridge-stdio",
                        "version": APP_VERSION,
                    },
                    "instructions": (
                        f"GemBridge local IDE stdio bridge (preset={self.preset}). "
                        "Use gembridge_status to inspect connected peers/workers, gembridge_control to manage gateway settings "
                        "and grants, gembridge_dispatch(mode='ask'|'review'|'research'|'list'|'status') for pure Q&A, "
                        "parallel multi-peer cross-review, and deep research with live Topology sync, collab_board for direct "
                        "cross-client handoffs, and memory_manage for shared project memory."
                    ),
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return self._handle_tools_list(req_id)

        if method == "tools/call":
            return self._handle_tools_call(req_id, params)

        if method == "resources/list":
            resources = []
            if self.enable_app:
                resources.append(
                    {
                        "uri": APP_RESOURCE_URI,
                        "name": "GemBridge Collab Cockpit",
                        "description": "Interactive SEP-1865 MCP App for GemBridge Collab DAG and Multi-Judge Panel",
                        "mimeType": APP_MIME_TYPE,
                        "_meta": _resource_meta(),
                    }
                )
            return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": resources}}

        if method == "resources/templates/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"resourceTemplates": []}}

        if method == "resources/read":
            uri = str(params.get("uri") or "").strip()
            if self.enable_app and uri == APP_RESOURCE_URI:
                try:
                    html_text = _load_app_html()
                except OSError as exc:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32603, "message": f"Failed to load MCP App asset: {exc}"},
                    }
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "contents": [
                            {
                                "uri": APP_RESOURCE_URI,
                                "mimeType": APP_MIME_TYPE,
                                "text": html_text,
                                "_meta": _resource_meta(),
                            }
                        ]
                    },
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32002, "message": f"Resource not found: {uri}"},
            }

        if method == "prompts/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}}

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def run_stdio_bridge(
    *,
    preset: str = "ide",
    home_dir: Path | None = None,
    port: int = 0,
    enable_app: bool = False,
    in_stream: BinaryIO | None = None,
    out_stream: BinaryIO | None = None,
) -> int:
    """Run the UTF-8 newline-delimited JSON-RPC 2.0 stdio bridge until EOF."""
    bridge = StdioMcpBridge(
        preset=preset,
        home_dir=home_dir,
        port=port,
        enable_app=enable_app,
    )
    reader = in_stream if in_stream is not None else sys.stdin.buffer
    writer = out_stream if out_stream is not None else sys.stdout.buffer

    while True:
        raw_line = reader.readline()
        if not raw_line:
            break
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            err_resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            writer.write((json.dumps(err_resp, ensure_ascii=False) + "\n").encode("utf-8"))
            writer.flush()
            continue

        if not isinstance(msg, dict):
            continue
        try:
            resp = bridge.handle_message(msg)
        except Exception as exc:
            sys.stderr.write(f"[gembridge-stdio] internal error: {exc}\n")
            sys.stderr.flush()
            if "id" in msg and msg.get("id") is not None:
                resp = {
                    "jsonrpc": "2.0",
                    "id": msg.get("id"),
                    "error": {"code": -32603, "message": f"Internal error: {exc}"},
                }
            else:
                resp = None
        if resp is not None:
            writer.write((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
            writer.flush()
    return 0


# ---------------------------------------------------------------------------
# One-click Idempotent IDE MCP Config Installer (`gembridge mcp setup`)
# ---------------------------------------------------------------------------

def _resolve_setup_command(
    *,
    preset: str = "ide",
    home_dir: Path | None = None,
    port: int = 0,
    enable_app: bool = False,
    command_mode: str = "python",
) -> tuple[str, list[str]]:
    extra_args = ["mcp", "run", "--preset", preset]
    if enable_app:
        extra_args.append("--with-app")
    if home_dir is not None:
        extra_args.extend(["--home", str(home_dir.expanduser().resolve())])
    if port and int(port) > 0:
        extra_args.extend(["--port", str(int(port))])

    if command_mode == "uvx":
        return "uvx", ["gembridge", *extra_args]
    return sys.executable, ["-m", "gateway.cli", *extra_args]


def _client_config_path(target: str, *, user_home: Path | None = None) -> Path:
    home = (user_home or Path.home()).expanduser().resolve()
    if target == "antigravity":
        return home / ".gemini" / "config" / "mcp_config.json"
    if target == "claude-code":
        return home / ".claude.json"
    if target == "codex":
        return home / ".codex" / "config.toml"
    if target == "cursor":
        return home / ".cursor" / "mcp.json"
    if target == "opencode":
        return home / ".config" / "opencode" / "opencode.json"
    if target == "vscode":
        if os.name == "nt":
            appdata = os.environ.get("APPDATA", "").strip()
            if appdata and user_home is None:
                return Path(appdata) / "Code" / "User" / "mcp.json"
            return home / "AppData" / "Roaming" / "Code" / "User" / "mcp.json"
        if sys.platform == "darwin":
            return home / "Library" / "Application Support" / "Code" / "User" / "mcp.json"
        xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        base = Path(xdg) if (xdg and user_home is None) else (home / ".config")
        return base / "Code" / "User" / "mcp.json"
    raise ValueError(f"Unsupported setup target: {target!r}")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _ensure_backup_once(path: Path) -> Path | None:
    if not path.is_file():
        return None
    backup = path.with_name(path.name + ".gembridge-backup")
    if not backup.exists():
        shutil.copy2(path, backup)
    return backup


def _toml_quote(s: str) -> str:
    return json.dumps(str(s), ensure_ascii=False)


def _upsert_codex_toml(existing_text: str, *, server_name: str, command: str, args: list[str], uninstall: bool) -> str:
    """Idempotently upsert or remove `[mcp_servers.<server_name>]` in Codex TOML config."""
    section_re = re.compile(
        rf"(?ms)^\[mcp_servers\.{re.escape(server_name)}\][^\n]*\n(?:(?!^\[).*\n?)*"
    )
    cleaned = section_re.sub("", existing_text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).rstrip()

    if uninstall:
        out = (cleaned + "\n") if cleaned else ""
    else:
        args_toml = ", ".join(_toml_quote(a) for a in args)
        block = (
            f"[mcp_servers.{server_name}]\n"
            f"command = {_toml_quote(command)}\n"
            f"args = [{args_toml}]\n"
        )
        out = (cleaned + "\n\n" + block) if cleaned else block

    # Validate final TOML before writing to disk
    if out.strip():
        tomllib.loads(out)
    return out


def setup_mcp_clients(
    *,
    target: str = "all",
    preset: str = "ide",
    home_dir: Path | None = None,
    port: int = 0,
    enable_app: bool = False,
    command_mode: str = "python",
    server_name: str = "gembridge",
    dry_run: bool = False,
    uninstall: bool = False,
    user_home: Path | None = None,
) -> list[dict[str, Any]]:
    """Idempotently install or uninstall GemBridge stdio MCP across local IDE clients."""
    if preset not in STDIO_PRESETS:
        raise ValueError(f"Unknown preset {preset!r}")
    if target == "all":
        targets = list(SETUP_TARGETS)
        auto_detect_only = True
    elif target in SETUP_TARGETS:
        targets = [target]
        auto_detect_only = False
    else:
        raise ValueError(f"Unknown target {target!r}: expected 'all' or one of {SETUP_TARGETS}")

    cmd, args = _resolve_setup_command(
        preset=preset,
        home_dir=home_dir,
        port=port,
        enable_app=enable_app,
        command_mode=command_mode,
    )
    results: list[dict[str, Any]] = []

    for tgt in targets:
        cfg_path = _client_config_path(tgt, user_home=user_home)
        if auto_detect_only and not cfg_path.exists() and not cfg_path.parent.exists():
            results.append(
                {
                    "target": tgt,
                    "path": str(cfg_path),
                    "status": "skipped_not_installed",
                    "backup": "",
                }
            )
            continue

        if tgt == "codex":
            existing_text = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
            if existing_text.strip():
                tomllib.loads(existing_text)
            updated_text = _upsert_codex_toml(
                existing_text,
                server_name=server_name,
                command=cmd,
                args=args,
                uninstall=uninstall,
            )
            if updated_text == existing_text:
                results.append(
                    {
                        "target": tgt,
                        "path": str(cfg_path),
                        "status": "unchanged",
                        "backup": "",
                    }
                )
                continue
            backup_path = ""
            if not dry_run:
                b = _ensure_backup_once(cfg_path)
                backup_path = str(b) if b else ""
                _atomic_write_text(cfg_path, updated_text)
            results.append(
                {
                    "target": tgt,
                    "path": str(cfg_path),
                    "status": ("would_remove" if uninstall else "would_write") if dry_run else ("removed" if uninstall else "written"),
                    "backup": backup_path,
                }
            )
            continue

        # JSON targets
        doc: dict[str, Any] = {}
        if cfg_path.is_file():
            raw_json = cfg_path.read_text(encoding="utf-8")
            parsed = json.loads(raw_json) if raw_json.strip() else {}
            if not isinstance(parsed, dict):
                raise ValueError(f"Existing JSON config is not an object: {cfg_path}")
            doc = parsed

        if tgt == "vscode":
            container_key = "servers"
            entry: dict[str, Any] = {"type": "stdio", "command": cmd, "args": args}
        elif tgt == "opencode":
            container_key = "mcp"
            entry = {"type": "local", "command": [cmd, *args], "enabled": True}
        else:
            container_key = "mcpServers"
            entry = {"command": cmd, "args": args}

        before_dump = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
        section = doc.get(container_key)
        if uninstall:
            if isinstance(section, dict) and server_name in section:
                del section[server_name]
        else:
            if not isinstance(section, dict):
                section = {}
                doc[container_key] = section
            section[server_name] = entry

        after_dump = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
        if cfg_path.is_file() and after_dump == before_dump:
            results.append(
                {
                    "target": tgt,
                    "path": str(cfg_path),
                    "status": "unchanged",
                    "backup": "",
                }
            )
            continue

        backup_path = ""
        if not dry_run:
            b = _ensure_backup_once(cfg_path)
            backup_path = str(b) if b else ""
            _atomic_write_text(cfg_path, after_dump)
        results.append(
            {
                "target": tgt,
                "path": str(cfg_path),
                "status": ("would_remove" if uninstall else "would_write") if dry_run else ("removed" if uninstall else "written"),
                "backup": backup_path,
            }
        )

    return results
