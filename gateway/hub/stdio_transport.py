#!/usr/bin/env python3
"""
Local Stdio MCP Transport (`gateway/hub/stdio_transport.py`).

Manages child subprocess lifecycle, newline-delimited JSON-RPC 2.0 framing,
redacted stderr ring capture, `roots/list` & `ping` server-to-client responses,
`notifications/tools/list_changed` debounced refresh triggers, graceful stdin
close, and OS process-tree teardown.
"""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Sequence

from .. import config as cfg
from ..mcp_discovery import (
    HUB_CLIENT_NAME,
    HUB_CLIENT_VERSION,
    HUB_MCP_PROTOCOL_VERSION,
    is_forbidden_env_key,
    resolve_launch_argv,
)
from .transport import (
    CREATE_NEW_PROCESS_GROUP,
    CREATE_NO_WINDOW,
    SUBPROCESS_STREAM_LIMIT,
    _ServerRuntime,
)

log = logging.getLogger("gembridge.mcp_hub")

_FALLBACK_SAFE_ENV_KEYS = cfg.WINDOWS_CORE_ENV_KEYS | frozenset(
    {
        "TMPDIR",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TERM",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "NODE_PATH",
        "NPM_CONFIG_CACHE",
        "UV_CACHE_DIR",
        "PIP_CACHE_DIR",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "NODE_EXTRA_CA_CERTS",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "ALL_PROXY",
    }
)


def _default_safe_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if is_forbidden_env_key(ku):
            continue
        if ku in _FALLBACK_SAFE_ENV_KEYS:
            if ku in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY") and "@" in v:
                continue
            env[k] = v
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["NoDefaultCurrentDirectoryInExePath"] = "1"
    return env


def _default_kill_tree(pid: int) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=5,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception:
            pass
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001
_PR_SET_PDEATHSIG = 1

if os.name == "nt":
    from ctypes import wintypes

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]


class _WindowsProcessJob:
    """Windows Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) ensuring 0 orphan children on crash."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._handle: int | None = None
        self._disabled = False
        self._kernel32: Any = None

    def _get_kernel32(self) -> Any:
        if self._kernel32 is not None:
            return self._kernel32
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        k32.SetInformationJobObject.restype = wintypes.BOOL
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        self._kernel32 = k32
        return k32

    def _ensure_job_locked(self) -> int | None:
        if os.name != "nt" or self._disabled:
            return None
        if self._handle:
            return self._handle
        try:
            k32 = self._get_kernel32()
            h_job = k32.CreateJobObjectW(None, None)
            if not h_job:
                err = ctypes.get_last_error()
                log.debug("CreateJobObjectW failed (winerror=%s); falling back without Job Object", err)
                self._disabled = True
                return None
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = k32.SetInformationJobObject(
                h_job,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                err = ctypes.get_last_error()
                log.debug("SetInformationJobObject(KILL_ON_JOB_CLOSE) failed (winerror=%s)", err)
                k32.CloseHandle(h_job)
                self._disabled = True
                return None
            self._handle = int(h_job)
            return self._handle
        except Exception as exc:
            log.debug("Windows Job Object init failed (fail-open): %s", exc)
            self._disabled = True
            return None

    def assign_pid(self, pid: int) -> bool:
        """Attach `pid` to the auto-kill Job Object; fails open with debug log if restricted."""
        if os.name != "nt" or pid <= 0:
            return False
        with self._lock:
            h_job = self._ensure_job_locked()
            if not h_job:
                return False
            k32 = self._kernel32
        h_proc = None
        try:
            h_proc = k32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, int(pid))
            if not h_proc:
                err = ctypes.get_last_error()
                log.debug("OpenProcess(pid=%s) for Job Object failed (winerror=%s)", pid, err)
                return False
            ok = k32.AssignProcessToJobObject(h_job, h_proc)
            if not ok:
                err = ctypes.get_last_error()
                log.debug(
                    "AssignProcessToJobObject(pid=%s) failed (winerror=%s; possibly restricted outer job)",
                    pid,
                    err,
                )
                return False
            return True
        except Exception as exc:
            log.debug("Windows Job Object assign_pid(%s) failed (fail-open): %s", pid, exc)
            return False
        finally:
            if h_proc:
                try:
                    k32.CloseHandle(h_proc)
                except Exception:
                    pass

    def close(self) -> None:
        if os.name != "nt":
            return
        with self._lock:
            h_job = self._handle
            self._handle = None
            k32 = self._kernel32
        if h_job and k32 is not None:
            try:
                k32.CloseHandle(h_job)
            except Exception:
                pass


_LINUX_PRCTL_FUNC: Any = None
if sys.platform.startswith("linux"):
    try:
        _libc = ctypes.CDLL(None, use_errno=True)
        _prctl = getattr(_libc, "prctl", None)
        if _prctl is not None:
            _prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
            _prctl.restype = ctypes.c_int
            _LINUX_PRCTL_FUNC = _prctl
    except Exception:
        _LINUX_PRCTL_FUNC = None


def _make_linux_pdeathsig_preexec() -> Callable[[], None] | None:
    """Build a fork-safe preexec_fn setting PR_SET_PDEATHSIG(SIGTERM) on Linux."""
    prctl_fn = _LINUX_PRCTL_FUNC
    if prctl_fn is None:
        return None
    parent_pid = os.getpid()
    sig_val = int(signal.SIGTERM)

    def _preexec() -> None:
        try:
            prctl_fn(_PR_SET_PDEATHSIG, sig_val, 0, 0, 0)
            if os.getppid() != parent_pid:
                os.kill(os.getpid(), sig_val)
        except Exception:
            pass

    return _preexec


class StdioTransport:
    """Asyncio subprocess stdio MCP transport implementing BaseTransport."""

    kind = "stdio"

    def __init__(
        self,
        *,
        home_dir: Path,
        resolve_workspace_root: Callable[[], Path | None],
        safe_env_fn: Callable[[], dict[str, str]],
        kill_tree_fn: Callable[[int], None],
        grace_shutdown_sec: float,
        get_server_cfg: Callable[[str], dict[str, Any] | None],
        collect_secret_values: Callable[[str | None], tuple[str, ...]],
        redact_text: Callable[[str, Sequence[str]], str],
        record_crash: Callable[[_ServerRuntime, int, str], None],
        schedule_tools_refresh: Callable[[_ServerRuntime, int], None],
        ensure_reaper_running: Callable[[], None],
    ) -> None:
        self._home_dir = home_dir
        self._resolve_workspace_root = resolve_workspace_root
        self._safe_env_fn = safe_env_fn
        self._kill_tree_fn = kill_tree_fn
        self._grace_shutdown_sec = grace_shutdown_sec
        self._get_server_cfg = get_server_cfg
        self._collect_secret_values = collect_secret_values
        self._redact_text = redact_text
        self._record_crash = record_crash
        self._schedule_tools_refresh = schedule_tools_refresh
        self._ensure_reaper_running = ensure_reaper_running
        self._win_job: _WindowsProcessJob | None = _WindowsProcessJob() if os.name == "nt" else None

    def is_running(self, rt: _ServerRuntime) -> bool:
        return rt.process is not None and rt.process.returncode is None

    def should_stop_after_probe(self, cfg: dict[str, Any]) -> bool:
        return not bool(cfg.get("keep_alive", False))

    @staticmethod
    def is_stale_child_error(exc: BaseException) -> bool:
        """Return True when an error indicates a reused idle child died before/during stdin write or EOF."""
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, EOFError)):
            return True
        if isinstance(exc, OSError):
            if getattr(exc, "errno", None) in (22, 32, 104):
                return True
            if getattr(exc, "winerror", None) in (109, 232):
                return True
        if isinstance(exc, RuntimeError):
            msg = str(exc).lower()
            if any(
                tok in msg
                for tok in ("stdin is closed", "is not running", "exited unexpectedly", "broken pipe")
            ):
                return True
        return False

    def can_retry_stale_error(
        self,
        exc: BaseException,
        cfg: dict[str, Any],
        tool_def: dict[str, Any] | None,
    ) -> bool:
        _ = (cfg, tool_def)
        return self.is_stale_child_error(exc)

    def build_child_env(self, server_cfg: dict[str, Any]) -> dict[str, str]:
        base = dict(self._safe_env_fn() or {})
        for k, v in server_cfg.get("env", {}).items():
            base[str(k)] = str(v)
        # HARD-STRIP forbidden gateway secret keys (case-insensitive)
        return {k: v for k, v in base.items() if not is_forbidden_env_key(k)}

    def resolve_child_cwd(self, server_cfg: dict[str, Any]) -> str:
        raw_cwd = str(server_cfg.get("cwd") or "").strip()
        if raw_cwd:
            p = Path(raw_cwd).expanduser().resolve()
            if not p.is_dir():
                raise ValueError(f"Configured cwd does not exist or is not a directory: {raw_cwd}")
            return str(p)
        ws = self._resolve_workspace_root()
        if ws is not None and ws.is_dir():
            return str(ws)
        self._home_dir.mkdir(parents=True, exist_ok=True)
        return str(self._home_dir)

    def compute_launch_fingerprint(self, server_cfg: dict[str, Any]) -> str:
        """Hash live `(effective_cwd, workspace_root, safe_env_digest)` to detect stale warm children."""
        try:
            eff_cwd = self.resolve_child_cwd(server_cfg)
        except ValueError:
            eff_cwd = str(server_cfg.get("cwd") or "").strip()
        ws = self._resolve_workspace_root()
        ws_str = str(ws) if (ws is not None and ws.is_dir()) else ""
        child_env = self.build_child_env(server_cfg)
        env_hasher = hashlib.sha256()
        for k, v in sorted(child_env.items()):
            env_hasher.update(k.encode("utf-8", errors="replace"))
            env_hasher.update(b"=")
            env_hasher.update(v.encode("utf-8", errors="replace"))
            env_hasher.update(b"\x00")
        raw = f"{eff_cwd}\x00{ws_str}\x00{env_hasher.hexdigest()}".encode("utf-8", errors="replace")
        return hashlib.sha256(raw).hexdigest()

    def build_roots_list(self, server_name: str) -> list[dict[str, str]]:
        """Build MCP `roots/list` entries for a child stdio server (workspace root first, never plugin install cwd)."""
        root_path: Path | None = None
        ws = self._resolve_workspace_root()
        if ws is not None and ws.is_dir():
            root_path = ws.resolve(strict=False)
        if root_path is None:
            entry = self._get_server_cfg(server_name)
            raw_cwd = str(entry.get("cwd") or "").strip() if isinstance(entry, dict) else ""
            if raw_cwd:
                cand = Path(raw_cwd).expanduser().resolve(strict=False)
                if cand.is_dir():
                    root_path = cand
        if root_path is None:
            root_path = self._home_dir.resolve(strict=False)
        try:
            uri = root_path.as_uri()
        except ValueError:
            return []
        return [{"uri": uri, "name": root_path.name or str(root_path)}]

    async def _write_json_line(
        self,
        rt: _ServerRuntime,
        proc: asyncio.subprocess.Process,
        payload: dict[str, Any],
    ) -> None:
        if proc.stdin is None or proc.returncode is not None:
            raise RuntimeError(f"MCP server '{rt.name}' stdin is closed")
        line = (json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
        async with rt.write_lock:
            if proc.stdin is None or proc.returncode is not None:
                raise RuntimeError(f"MCP server '{rt.name}' stdin is closed")
            proc.stdin.write(line)
            await proc.stdin.drain()

    async def _stdout_reader(self, rt: _ServerRuntime, proc: asyncio.subprocess.Process, gen: int) -> None:
        assert proc.stdout is not None
        try:
            while True:
                try:
                    raw_line = await proc.stdout.readline()
                except ValueError as exc:
                    # Single pathological line exceeding 16 MiB limit; discard remainder safely
                    log.warning("Oversized stdout line from MCP server %s: %s", rt.name, exc)
                    continue
                if not raw_line:
                    break
                text = raw_line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    # Ignore non-JSON startup banners / debug lines cleanly
                    continue
                if not isinstance(msg, dict):
                    continue

                if "id" in msg and ("result" in msg or "error" in msg):
                    req_id = msg["id"]
                    fut = rt.pending.pop(req_id, None)
                    if fut is None and isinstance(req_id, str) and req_id.isdigit():
                        fut = rt.pending.pop(int(req_id), None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
                elif "method" in msg and "id" in msg and msg.get("id") is not None:
                    method = str(msg.get("method") or "")
                    req_id = msg["id"]
                    if method == "ping":
                        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "result": {}}
                    elif method == "roots/list":
                        reply = {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {"roots": self.build_roots_list(rt.name)},
                        }
                    else:
                        reply = {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {"code": -32601, "message": f"Method not supported by hub: {method}"},
                        }
                    try:
                        await self._write_json_line(rt, proc, reply)
                    except Exception:
                        pass
                elif "method" in msg and ("id" not in msg or msg.get("id") is None):
                    method = str(msg.get("method") or "")
                    if method == "notifications/tools/list_changed":
                        self._schedule_tools_refresh(rt, gen)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            log.debug("stdout reader error for %s: %s", rt.name, exc)
        finally:
            if rt.generation == gen and not rt.stopping:
                rc: int | None = proc.returncode
                if rc is None:
                    try:
                        rc = await asyncio.wait_for(proc.wait(), timeout=1.0)
                    except Exception:
                        rc = proc.returncode
                if not rt.stopping and proc.returncode is None:
                    # Child closed stdout without exiting: kill process tree before clearing handle
                    if proc.pid:
                        try:
                            await asyncio.to_thread(self._kill_tree_fn, proc.pid)
                        except Exception:
                            pass
                    if proc.returncode is None:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                    try:
                        rc = await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except Exception:
                        rc = proc.returncode
                if rt.generation == gen and not rt.stopping:
                    stderr_hint = rt.get_stderr_tail().strip()[-300:]
                    err_msg = f"MCP server '{rt.name}' exited unexpectedly (rc={rc})"
                    if stderr_hint:
                        err_msg += f": {stderr_hint}"
                    self._record_crash(rt, gen, err_msg)
                    rt.initialized = False
                    if rt.process is proc:
                        rt.process = None
                        rt.pid = None
                        rt.loop = None
                    for req_id, fut in list(rt.pending.items()):
                        if not fut.done():
                            fut.set_exception(RuntimeError(rt.last_error or err_msg))
                        rt.pending.pop(req_id, None)

    async def _stderr_reader(self, rt: _ServerRuntime, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr is not None
        pending_buf = ""
        try:
            while True:
                chunk = await proc.stderr.read(8192)
                if not chunk:
                    break
                text = pending_buf + chunk.decode("utf-8", errors="replace")
                if "\n" in text:
                    head, pending_buf = text.rsplit("\n", 1)
                    to_emit = head + "\n"
                elif len(text) >= 4096:
                    to_emit = text
                    pending_buf = ""
                else:
                    pending_buf = text
                    continue
                extra_secrets = self._collect_secret_values(rt.name)
                rt.append_stderr(self._redact_text(to_emit, extra_secrets))
            if pending_buf:
                extra_secrets = self._collect_secret_values(rt.name)
                rt.append_stderr(self._redact_text(pending_buf, extra_secrets))
        except asyncio.CancelledError:
            return
        except Exception:
            return

    async def start_and_handshake(
        self,
        rt: _ServerRuntime,
        cfg: dict[str, Any],
        *,
        gen: int,
        timeout_sec: float,
    ) -> None:
        loop = asyncio.get_running_loop()
        if rt.restart_timestamps:
            backoff = min(1.5, 0.25 * (2 ** (len(rt.restart_timestamps) - 1)))
            await asyncio.sleep(backoff)

        child_env = self.build_child_env(cfg)
        cwd = self.resolve_child_cwd(cfg)
        argv = resolve_launch_argv(cfg["command"], cfg["args"], env=child_env)

        spawn_kwargs: dict[str, Any] = {
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "limit": SUBPROCESS_STREAM_LIMIT,
            "cwd": cwd,
            "env": child_env,
        }
        if os.name == "nt":
            spawn_kwargs["creationflags"] = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        else:
            spawn_kwargs["start_new_session"] = True
            pdeath_preexec = _make_linux_pdeathsig_preexec()
            if pdeath_preexec is not None:
                spawn_kwargs["preexec_fn"] = pdeath_preexec

        try:
            proc = await asyncio.create_subprocess_exec(*argv, **spawn_kwargs)
        except Exception as exc:
            self._record_crash(rt, gen, f"Failed to spawn '{rt.name}': {exc}")
            raise

        if os.name == "nt" and self._win_job is not None and proc.pid:
            self._win_job.assign_pid(proc.pid)

        rt.process = proc
        rt.pid = proc.pid
        rt.loop = loop
        rt.started_at = time.time()
        rt.last_used = time.monotonic()

        rt.stdout_task = loop.create_task(self._stdout_reader(rt, proc, gen), name=f"mcp-hub-out-{rt.name}")
        rt.stderr_task = loop.create_task(self._stderr_reader(rt, proc), name=f"mcp-hub-err-{rt.name}")
        self._ensure_reaper_running()

        # MCP handshake: initialize -> notifications/initialized
        # Package-runner cold starts (npx / uvx) on Windows often need >20s on first fetch;
        # extend the default 20s budget to 35s without overriding explicit custom timeouts.
        cmd_stem = Path(str(cfg.get("command") or "")).name.lower()
        init_budget = float(timeout_sec)
        if init_budget == 20.0 and cmd_stem in ("npx", "npx.cmd", "npx.exe", "uvx", "uvx.exe"):
            init_budget = 35.0
        try:
            init_resp = await self.send_rpc(
                rt,
                cfg,
                "initialize",
                {
                    "protocolVersion": HUB_MCP_PROTOCOL_VERSION,
                    "capabilities": {"roots": {"listChanged": False}},
                    "clientInfo": {"name": HUB_CLIENT_NAME, "version": HUB_CLIENT_VERSION},
                },
                timeout_sec=init_budget,
            )
            if "error" in init_resp:
                err_obj = init_resp["error"]
                err_msg = err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj)
                raise RuntimeError(f"MCP initialize error: {err_msg}")
            res = init_resp.get("result") if isinstance(init_resp.get("result"), dict) else {}
            rt.server_info = res.get("serverInfo") if isinstance(res.get("serverInfo"), dict) else {}
            rt.protocol_version = str(res.get("protocolVersion") or HUB_MCP_PROTOCOL_VERSION)
            await self.send_notification(rt, cfg, "notifications/initialized")
            rt.initialized = True
            rt.last_used = time.monotonic()
        except Exception as exc:
            self._record_crash(rt, gen, f"Handshake failed: {exc}")
            await self.stop(rt)
            raise

    async def send_rpc(
        self,
        rt: _ServerRuntime,
        cfg: dict[str, Any],
        method: str,
        params: dict[str, Any] | None,
        *,
        timeout_sec: float,
    ) -> dict[str, Any]:
        _ = cfg
        proc = rt.process
        if proc is None or proc.returncode is not None:
            raise RuntimeError(f"MCP server '{rt.name}' is not running")

        loop = asyncio.get_running_loop()
        req_id = rt.next_id
        rt.next_id += 1
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        rt.pending[req_id] = fut

        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params

        try:
            await self._write_json_line(rt, proc, msg)
            rt.last_used = time.monotonic()
            resp = await asyncio.wait_for(fut, timeout=timeout_sec)
            rt.last_used = time.monotonic()
            return resp
        except asyncio.TimeoutError:
            rt.pending.pop(req_id, None)
            try:
                await self._write_json_line(
                    rt,
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "method": "notifications/cancelled",
                        "params": {"requestId": req_id, "reason": "Hub request timeout"},
                    },
                )
            except Exception:
                pass
            raise TimeoutError(f"MCP server '{rt.name}' method '{method}' timed out after {timeout_sec:.1f}s")
        except asyncio.CancelledError:
            rt.pending.pop(req_id, None)
            try:
                if proc.returncode is None and proc.stdin is not None:
                    cancel_line = (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "method": "notifications/cancelled",
                                "params": {"requestId": req_id, "reason": "Hub job cancelled"},
                            },
                            separators=(",", ":"),
                            ensure_ascii=False,
                        ).encode("utf-8")
                        + b"\n"
                    )
                    proc.stdin.write(cancel_line)
            except Exception:
                pass
            raise
        except Exception:
            rt.pending.pop(req_id, None)
            raise

    async def send_notification(
        self,
        rt: _ServerRuntime,
        cfg: dict[str, Any],
        method: str,
        params: dict[str, Any] | None = None,
    ) -> None:
        _ = cfg
        proc = rt.process
        if proc is None or proc.returncode is not None:
            return
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        await self._write_json_line(rt, proc, msg)

    async def stop(self, rt: _ServerRuntime) -> None:
        """Close stdin (grace period), then kill_tree_fn(pid) and reap stdio reader tasks cleanly."""
        proc = rt.process
        pid = rt.pid
        stdout_task = rt.stdout_task
        stderr_task = rt.stderr_task
        refresh_task = rt.tools_refresh_task

        rt.stopping = True
        rt.initialized = False
        rt.tools_refresh_pending = False
        rt.process = None
        rt.pid = None
        rt.loop = None
        rt.stdout_task = None
        rt.stderr_task = None
        rt.tools_refresh_task = None

        try:
            for req_id, fut in list(rt.pending.items()):
                if not fut.done():
                    fut.set_exception(RuntimeError(f"MCP server '{rt.name}' stopped"))
                rt.pending.pop(req_id, None)

            if proc is not None:
                if proc.stdin is not None and proc.returncode is None and not proc.stdin.is_closing():
                    try:
                        proc.stdin.close()
                    except Exception:
                        pass
                    try:
                        await asyncio.wait_for(proc.stdin.wait_closed(), timeout=0.3)
                    except Exception:
                        pass

                if proc.returncode is None:
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=self._grace_shutdown_sec)
                    except asyncio.TimeoutError:
                        if pid:
                            try:
                                await asyncio.to_thread(self._kill_tree_fn, pid)
                            except Exception:
                                pass
                        if proc.returncode is None:
                            try:
                                proc.kill()
                            except Exception:
                                pass
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=2.0)
                        except Exception:
                            pass

            cur_task = asyncio.current_task()
            tasks_to_await: list[asyncio.Task[Any]] = []
            for task in (stdout_task, stderr_task, refresh_task):
                if task is None or task is cur_task:
                    continue
                if not task.done():
                    task.cancel()
                tasks_to_await.append(task)
            if tasks_to_await:
                await asyncio.gather(*tasks_to_await, return_exceptions=True)
        except asyncio.CancelledError:
            if proc is not None and proc.returncode is None:
                if pid:
                    try:
                        self._kill_tree_fn(pid)
                    except Exception:
                        pass
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            raise
        finally:
            rt.stopping = False

    async def close_all(self) -> None:
        if self._win_job is not None:
            self._win_job.close()
        return None
