"""Tests for P0 file-ops/routes offloading + P1 macro-intent in-place upgrades:
- files_search_batch heterogeneous read ops (list, read w/ symbol & known_etag, read-only git + 403 mutating git)
- files_patch create_if_missing=true + content (single & multi-file) with all 4 red-team safeguards
- files_patch multi-check verify[] (pass, short-circuit fail + rollback/unlink, pre-validation)
- workspace_spec(include='docs') bounded AGENTS.md/CLAUDE.md excerpt excluding huge README.md
- exec_jobs auto-compact exempt regex, 12k threshold, failing stderr preservation, and 499 disconnect
- _python_search_files open-fd fstat hardlink safety when Windows DirEntry.stat().st_nlink == 0
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
from typing import Any
import unittest
from unittest.mock import patch

from starlette.applications import Starlette

from gateway import file_ops, task_gateway
from gateway.routes import exec_jobs as exec_jobs_routes


def _close_ctx(app: Starlette) -> None:
    ctx = getattr(getattr(app, "state", None), "ctx", None)
    if ctx is None:
        return
    ctx.shutdown_event.set()
    with ctx.jobs_lock:
        running_items = list(ctx.running_procs.items())
    for _jid, proc in running_items:
        try:
            proc.terminate()
        except Exception:
            pass
    for _jid, proc in running_items:
        try:
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass
    ctx.notify_hub.close_all()
    ctx.procs.close_all()
    if ctx.memory is not None:
        ctx.memory.close()
    if ctx.collab is not None:
        ctx.collab.close()
    ctx.close_loggers()


async def _asgi_req(
    app: Starlette,
    method: str,
    path: str,
    *,
    token: str = "",
    query: str = "",
    payload: dict[str, Any] | None = None,
    disconnect_after_body: bool = False,
) -> tuple[int, dict[str, Any]]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else b""
    headers: list[tuple[bytes, bytes]] = [(b"host", b"127.0.0.1:8787")]
    if token:
        headers.append((b"authorization", f"Bearer {token}".encode("ascii")))
    if payload is not None:
        headers.append((b"content-type", b"application/json"))
        headers.append((b"content-length", str(len(body)).encode("ascii")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": query.encode("utf-8"),
        "headers": headers,
        "client": ("127.0.0.1", 54321),
        "server": ("127.0.0.1", 8787),
    }
    recv_calls = 0
    status_code = 500
    chunks: list[bytes] = []

    async def _recv() -> dict[str, Any]:
        nonlocal recv_calls
        recv_calls += 1
        if recv_calls == 1:
            return {"type": "http.request", "body": body, "more_body": False}
        if disconnect_after_body:
            return {"type": "http.disconnect"}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def _send(msg: dict[str, Any]) -> None:
        nonlocal status_code
        if msg["type"] == "http.response.start":
            status_code = int(msg["status"])
        elif msg["type"] == "http.response.body":
            chunks.append(bytes(msg.get("body") or b""))

    await app(scope, _recv, _send)
    raw = b"".join(chunks).decode("utf-8", errors="replace")
    return status_code, (json.loads(raw) if raw.strip() else {})


def _mcp_result_data(rpc: dict[str, Any]) -> dict[str, Any]:
    res = rpc.get("result") or {}
    if isinstance(res.get("structuredContent"), dict):
        return res["structuredContent"]
    content = res.get("content") or []
    if content and isinstance(content[0], dict) and isinstance(content[0].get("text"), str):
        return json.loads(content[0]["text"])
    return {}


async def _mcp_call(app: Starlette, token: str, name: str, arguments: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return await _asgi_req(
        app,
        "POST",
        "/mcp",
        token=token,
        payload={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )


def _git_init_with_commit(repo_dir: Path, filename: str = "app.py", content: str = "def hello():\n    return 'hi'\n") -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_TERMINAL_PROMPT": "0",
    }
    subprocess.run(["git", "init", "-q"], cwd=str(repo_dir), check=True, env=env)
    (repo_dir / filename).write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", filename], cwd=str(repo_dir), check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", "initial commit"], cwd=str(repo_dir), check=True, env=env)


class TestP1MacroIntentTools(unittest.TestCase):
    def _make_app(self, root: Path, *, profile: str = "power", extra_env: dict[str, str] | None = None) -> tuple[Starlette, Path, str]:
        ws = root / "ws"
        home = root / "home"
        ws.mkdir(exist_ok=True)
        home.mkdir(exist_ok=True)
        tok = "tok_" + secrets.token_hex(24)
        env = {
            "TASK_GATEWAY_TOKEN": tok,
            "TASK_GATEWAY_WORKSPACE_ROOT": str(ws),
            "TASK_GATEWAY_SECURITY_PROFILE": profile,
        }
        if extra_env:
            env.update(extra_env)
        app = task_gateway.create_app(home_dir=home, env_overrides=env)
        return app, ws, tok

    def test_01_search_batch_heterogeneous_list_read_git_and_403_mutating_git(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_p1_batch_") as td:
            root = Path(td).resolve()
            app, ws, tok = self._make_app(root, profile="power")
            try:
                fake_tok = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4J3h2"
                _git_init_with_commit(
                    ws,
                    "service.py",
                    (
                        "HEADER = 1\n\n"
                        "def compute_total(a: int, b: int) -> int:\n"
                        f"    # secret={fake_tok}\n"
                        "    return a + b\n\n"
                        "def helper() -> str:\n"
                        "    return 'ok'\n"
                    ),
                )
                (ws / "sub").mkdir()
                (ws / "sub" / "notes.txt").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")

                async def _run() -> None:
                    # First read to obtain exact ETag for known_etag hit test
                    st_r0, r0 = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/read",
                        token=tok,
                        payload={"path": "sub/notes.txt", "start_line": 1, "end_line": 10},
                    )
                    self.assertEqual(st_r0, 200, r0)
                    notes_etag = r0["etag"]

                    # 1. Heterogeneous 1-RTT batch: list + read(symbol) + read(known_etag) + git(status) + git(log) + search
                    st, body = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/search_batch",
                        token=tok,
                        payload={
                            "queries": [
                                {"type": "list", "path": ".", "depth": 2},
                                {"type": "read", "path": "service.py", "symbol": "compute_total", "line_numbers": True},
                                {"type": "read", "path": "sub/notes.txt", "start_line": 1, "end_line": 10, "known_etag": notes_etag},
                                {"type": "git", "args": ["status", "--short", "-uall"], "path": "."},
                                {"type": "git", "args": ["log", "--oneline", "-n", "3"], "path": "."},
                                {"type": "search", "pattern": "compute_total", "path": "."},
                            ]
                        },
                    )
                    self.assertEqual(st, 200, body)
                    self.assertTrue(body["ok"])
                    self.assertEqual(body["count"], 6)
                    self.assertEqual(body["succeeded"], 6)
                    res = body["results"]

                    # list
                    self.assertEqual(res[0]["type"], "list")
                    self.assertTrue(res[0]["ok"])
                    listed_paths = {e["path"] for e in res[0]["entries"]}
                    self.assertIn("service.py", listed_paths)
                    self.assertIn("sub/notes.txt", listed_paths)

                    # read with symbol + line_numbers + redaction
                    self.assertEqual(res[1]["type"], "read")
                    self.assertTrue(res[1]["ok"])
                    self.assertEqual(res[1]["matched_symbol"]["name"], "compute_total")
                    self.assertIn("L3: def compute_total", res[1]["content"])
                    self.assertNotIn(fake_tok, res[1]["content"])
                    self.assertIn("[REDACTED", res[1]["content"])
                    self.assertTrue(res[1]["etag"])

                    # read with known_etag -> unchanged receipt
                    self.assertEqual(res[2]["type"], "read")
                    self.assertTrue(res[2]["ok"])
                    self.assertTrue(res[2]["unchanged"])
                    self.assertNotIn("content", res[2])
                    self.assertGreater(res[2]["saved_chars"], 0)

                    # git read-only status & log
                    self.assertEqual(res[3]["type"], "git")
                    self.assertTrue(res[3]["ok"])
                    self.assertEqual(res[3]["exit_code"], 0)
                    self.assertIn("notes.txt", res[3]["stdout"])

                    self.assertEqual(res[4]["type"], "git")
                    self.assertTrue(res[4]["ok"])
                    self.assertIn("initial commit", res[4]["stdout"])

                    # search still works identically
                    self.assertEqual(res[5]["type"], "search")
                    self.assertTrue(res[5]["ok"])
                    self.assertGreaterEqual(res[5]["count"], 1)

                    # 2. Fail-closed 403 rejection on mutating or unsafe git subcommands/flags
                    for bad_args in (
                        ["commit", "-m", "hijack"],
                        ["status", "-v"],
                        ["status", "--verbose"],
                        ["status", "-vv"],
                        ["push", "origin", "main"],
                        ["branch", "-D", "main"],
                        ["reflog", "expire", "--all"],
                        ["add", "."],
                        ["diff", "--no-index", "service.py", "sub/notes.txt"],
                    ):
                        st_bad, body_bad = await _asgi_req(
                            app,
                            "POST",
                            "/v1/files/search_batch",
                            token=tok,
                            payload={
                                "queries": [
                                    {"type": "list", "path": "."},
                                    {"type": "git", "args": bad_args, "path": "."},
                                ]
                            },
                        )
                        self.assertEqual(st_bad, 403, f"Expected 403 for git {bad_args}, got {st_bad}: {body_bad}")
                        self.assertFalse(body_bad.get("ok"))

                    # 3. Budget cap trims oversized read/list/git responses cleanly
                    (ws / "huge.txt").write_text("A" * 5000 + "\n", encoding="utf-8")
                    st_bud, body_bud = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/search_batch",
                        token=tok,
                        payload={
                            "max_total_chars": 2000,
                            "queries": [
                                {"type": "read", "path": "huge.txt", "start_line": 1, "end_line": 10},
                            ],
                        },
                    )
                    self.assertEqual(st_bud, 200, body_bud)
                    self.assertTrue(body_bud["budget_truncated"])
                    self.assertTrue(body_bud["results"][0]["truncated"])
                    self.assertLess(len(body_bud["results"][0]["content"]), 2000)

                    # 4. End-to-end via MCP tools/call (files_search_batch with list + read + git)
                    st_mcp, rpc_mcp = await _mcp_call(
                        app,
                        tok,
                        "files_search_batch",
                        {
                            "queries": [
                                {"type": "list", "path": ".", "depth": 1},
                                {"type": "read", "path": "service.py", "symbol": "helper"},
                                {"type": "git", "args": ["log", "--oneline", "-n", "1"], "path": "."},
                            ]
                        },
                    )
                    self.assertEqual(st_mcp, 200, rpc_mcp)
                    self.assertFalse(rpc_mcp["result"]["isError"], rpc_mcp)
                    mcp_data = _mcp_result_data(rpc_mcp)
                    self.assertEqual(mcp_data["succeeded"], 3)
                    self.assertEqual(mcp_data["results"][1]["matched_symbol"]["name"], "helper")
                    self.assertIn("initial commit", mcp_data["results"][2]["stdout"])

                asyncio.run(_run())
            finally:
                _close_ctx(app)

    def test_02_files_patch_create_if_missing_single_and_multi_safeguards(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_p1_create_") as td:
            root = Path(td).resolve()
            app, ws, tok = self._make_app(root, profile="power")
            ctx = app.state.ctx
            # Set small max_file_write_bytes (1024 B) vs larger max_file_patch_bytes (64 KiB) to test safeguard #2
            ctx.max_file_write_bytes = 1024
            ctx.max_file_patch_bytes = 65536
            try:
                existing = ws / "base.py"
                existing.write_text("VAL = 1\n", encoding="utf-8")
                outside = root / "outside_dir"
                outside.mkdir()

                async def _run() -> None:
                    # Safeguard #1: reject create_if_missing=True without explicit content string (empty edits trick)
                    st_no_c, b_no_c = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/patch",
                        token=tok,
                        payload={"path": "new_empty.py", "create_if_missing": True, "edits": []},
                    )
                    self.assertEqual(st_no_c, 400, b_no_c)
                    self.assertFalse((ws / "new_empty.py").exists())

                    # Existing file with create_if_missing=True + content (no edits) -> 409 (never clobbers!)
                    st_clob, b_clob = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/patch",
                        token=tok,
                        payload={"path": "base.py", "create_if_missing": True, "content": "OVERWRITTEN = 1\n"},
                    )
                    self.assertEqual(st_clob, 409, b_clob)
                    self.assertEqual(existing.read_text(encoding="utf-8"), "VAL = 1\n")

                    # Safeguard #2: enforce max_file_write_bytes (1024B) NOT max_file_patch_bytes (64KiB)
                    big_content = "x = '" + ("A" * 2048) + "'\n"
                    st_413, b_413 = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/patch",
                        token=tok,
                        payload={"path": "too_big.py", "create_if_missing": True, "content": big_content},
                    )
                    self.assertEqual(st_413, 413, b_413)
                    self.assertFalse((ws / "too_big.py").exists())

                    st_413m, b_413m = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/patch_multi",
                        token=tok,
                        payload={
                            "files": [
                                {"path": "base.py", "edits": [{"target": "VAL = 1", "replacement": "VAL = 2"}]},
                                {"path": "too_big_m.py", "create_if_missing": True, "content": big_content},
                            ]
                        },
                    )
                    self.assertEqual(st_413m, 413, b_413m)
                    self.assertEqual(existing.read_text(encoding="utf-8"), "VAL = 1\n")
                    self.assertFalse((ws / "too_big_m.py").exists())

                    # Safeguard #3: reject symlink parent (real symlink if permitted, plus simulated in-lock link check)
                    link_parent = ws / "linked_parent"
                    created_real_link = False
                    try:
                        os.symlink(outside, link_parent, target_is_directory=True)
                        created_real_link = True
                    except OSError:
                        created_real_link = False
                    if created_real_link:
                        st_sym, b_sym = await _asgi_req(
                            app,
                            "POST",
                            "/v1/files/patch",
                            token=tok,
                            payload={"path": "linked_parent/evil.py", "create_if_missing": True, "content": "X = 1\n"},
                        )
                        self.assertEqual(st_sym, 403, b_sym)
                        self.assertFalse((outside / "evil.py").exists())

                    # Simulate symlink race appearing AFTER pre-lock resolve (inside acquire_path_locks)
                    race_dir = ws / "race_dir"
                    race_dir.mkdir()
                    real_is_link = file_ops._is_link_or_junction
                    calls = {"n": 0}

                    def _flaky_link_check(p: Path) -> bool:
                        if p.name == "race_dir":
                            calls["n"] += 1
                            if calls["n"] >= 2:
                                return True
                        return real_is_link(p)

                    with patch("gateway.security._is_link_or_junction", side_effect=_flaky_link_check):
                        st_race, b_race = await _asgi_req(
                            app,
                            "POST",
                            "/v1/files/patch",
                            token=tok,
                            payload={"path": "race_dir/raced.py", "create_if_missing": True, "content": "X = 1\n"},
                        )
                    self.assertEqual(st_race, 403, b_race)
                    self.assertFalse((race_dir / "raced.py").exists())

                    # Safeguard #4a: Single-file create_if_missing=True + PASSING verify -> creates file & valid checkpoint (kind='created')
                    st_ok, b_ok = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/patch",
                        token=tok,
                        payload={
                            "path": "pkg/created_ok.py",
                            "create_if_missing": True,
                            "content": "def ok():\n    return 42\n",
                            "verify": {"tool": "python_check", "args": ["py_compile", "pkg/created_ok.py"]},
                            "rollback_on_fail": True,
                        },
                    )
                    self.assertEqual(st_ok, 200, b_ok)
                    self.assertTrue(b_ok["ok"])
                    self.assertTrue(b_ok.get("created"))
                    self.assertTrue((ws / "pkg" / "created_ok.py").is_file())
                    cp_ok = b_ok["checkpoint_id"]
                    self.assertTrue(cp_ok)
                    meta_ok = ctx.checkpoints._read_meta(ctx.checkpoints._cp_dir(cp_ok))
                    self.assertIsNotNone(meta_ok)
                    self.assertEqual(meta_ok["files"][0]["kind"], "created")

                    # Safeguard #4b: Single-file create_if_missing=True + FAILING verify + rollback_on_fail=True -> UNLINKs created file!
                    st_rb, b_rb = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/patch",
                        token=tok,
                        payload={
                            "path": "broken_new.py",
                            "create_if_missing": True,
                            "content": "def broken(:\n    pass\n",
                            "verify": {"tool": "python_check", "args": ["py_compile", "broken_new.py"]},
                            "rollback_on_fail": True,
                        },
                    )
                    self.assertEqual(st_rb, 200, b_rb)
                    self.assertFalse(b_rb["ok"])
                    self.assertTrue(b_rb["rolled_back"])
                    self.assertFalse(b_rb["patch_applied"])
                    self.assertFalse((ws / "broken_new.py").exists(), "Created file must be unlinked (no 0-byte leftover)!")

                    # Safeguard #4c: Multi-file patch (modify base.py + create multi_new.py) + FAILING verify + rollback_on_fail=True
                    st_mrb, b_mrb = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/patch_multi",
                        token=tok,
                        payload={
                            "files": [
                                {"path": "base.py", "edits": [{"target": "VAL = 1", "replacement": "VAL = 99"}]},
                                {"path": "multi_new.py", "create_if_missing": True, "content": "def bad(:\n"},
                            ],
                            "verify": {"tool": "python_check", "args": ["py_compile", "base.py", "multi_new.py"]},
                            "rollback_on_fail": True,
                        },
                    )
                    self.assertEqual(st_mrb, 200, b_mrb)
                    self.assertFalse(b_mrb["ok"])
                    self.assertTrue(b_mrb["rolled_back"])
                    self.assertEqual(existing.read_text(encoding="utf-8"), "VAL = 1\n")
                    self.assertFalse((ws / "multi_new.py").exists(), "Multi-file created file must be unlinked on rollback!")

                    # Safeguard #4d: Multi-file _commit_all mid-commit write error unlinks previously created file (no 0-byte garbage!)
                    real_atomic_write = file_ops._atomic_write_bytes
                    write_cnt = {"n": 0}

                    def _fail_second_write(target: Path, data: bytes) -> None:
                        write_cnt["n"] += 1
                        if write_cnt["n"] == 2:
                            raise OSError("Simulated disk full on second file")
                        real_atomic_write(target, data)

                    with patch("gateway.file_ops._atomic_write_bytes", side_effect=_fail_second_write):
                        st_err, b_err = await _asgi_req(
                            app,
                            "POST",
                            "/v1/files/patch_multi",
                            token=tok,
                            payload={
                                "files": [
                                    {"path": "commit_created.py", "create_if_missing": True, "content": "X = 1\n"},
                                    {"path": "base.py", "edits": [{"target": "VAL = 1", "replacement": "VAL = 2"}]},
                                ]
                            },
                        )
                    self.assertEqual(st_err, 500, b_err)
                    self.assertIn("commit_created.py", b_err["rolled_back"])
                    self.assertFalse((ws / "commit_created.py").exists(), "Mid-commit rollback must unlink created file!")
                    self.assertEqual(existing.read_text(encoding="utf-8"), "VAL = 1\n")

                asyncio.run(_run())
            finally:
                _close_ctx(app)

    def test_03_files_patch_multi_verify_array_pass_and_short_circuit_rollback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_p1_vlist_") as td:
            root = Path(td).resolve()
            app, ws, tok = self._make_app(root, profile="power")
            try:
                mod = ws / "math_ops.py"
                mod.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
                test_f = ws / "test_math_ops.py"
                test_f.write_text(
                    "import unittest\nfrom math_ops import add\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_add(self):\n"
                    "        self.assertEqual(add(2, 3), 5)\n",
                    encoding="utf-8",
                )
                marker = ws / "should_not_run.flag"

                async def _run() -> None:
                    # 1. Passing verify[] array (2 sequential checks)
                    st_ok, b_ok = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/patch",
                        token=tok,
                        payload={
                            "path": "math_ops.py",
                            "edits": [{"target": "return a + b", "replacement": "return int(a) + int(b)"}],
                            "verify": [
                                {"tool": "python_check", "args": ["py_compile", "math_ops.py"]},
                                {"tool": "python_check", "args": ["unittest", "discover", "-s", ".", "-p", "test_math_ops.py"]},
                            ],
                            "rollback_on_fail": True,
                        },
                    )
                    self.assertEqual(st_ok, 200, b_ok)
                    self.assertTrue(b_ok["ok"])
                    self.assertFalse(b_ok["rolled_back"])
                    self.assertTrue(b_ok["verify"]["ok"])
                    self.assertEqual(b_ok["verify"]["passed"], 2)
                    self.assertEqual(b_ok["verify"]["total"], 2)
                    self.assertEqual(b_ok["verify"]["executed"], 2)
                    self.assertFalse(b_ok["verify"]["short_circuited"])
                    self.assertEqual(len(b_ok["verify"]["checks"]), 2)

                    # 2. Short-circuit on check #1 failure + rollback_on_fail=True -> check #2 MUST NOT run!
                    before_txt = mod.read_text(encoding="utf-8")
                    py_exe = sys.executable
                    touch_cmd = (
                        f'& "{py_exe}" -c "from pathlib import Path; Path(\'should_not_run.flag\').write_text(\'ran\')"'
                        if sys.platform == "win32"
                        else f'"{py_exe}" -c "from pathlib import Path; Path(\'should_not_run.flag\').write_text(\'ran\')"'
                    )
                    st_sc, b_sc = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/patch",
                        token=tok,
                        payload={
                            "path": "math_ops.py",
                            "edits": [{"target": "return int(a) + int(b)", "replacement": "return (((broken"}],
                            "verify": [
                                {"tool": "python_check", "args": ["py_compile", "math_ops.py"]},
                                touch_cmd,
                            ],
                            "rollback_on_fail": True,
                        },
                    )
                    self.assertEqual(st_sc, 200, b_sc)
                    self.assertFalse(b_sc["ok"])
                    self.assertTrue(b_sc["rolled_back"])
                    self.assertFalse(b_sc["verify"]["ok"])
                    self.assertEqual(b_sc["verify"]["executed"], 1)
                    self.assertEqual(b_sc["verify"]["total"], 2)
                    self.assertTrue(b_sc["verify"]["short_circuited"])
                    self.assertEqual(b_sc["verify"]["failed_index"], 0)
                    self.assertEqual(len(b_sc["verify"]["checks"]), 1)
                    self.assertFalse(marker.exists(), "Second verify check must be short-circuited on failure!")
                    self.assertEqual(mod.read_text(encoding="utf-8"), before_txt)

                    # 3. Empty list and >3 checks rejected BEFORE mutating disk
                    st_empty, _ = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/patch",
                        token=tok,
                        payload={
                            "path": "math_ops.py",
                            "edits": [{"target": "int(a)", "replacement": "a"}],
                            "verify": [],
                        },
                    )
                    self.assertEqual(st_empty, 400)
                    st_many, _ = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/patch",
                        token=tok,
                        payload={
                            "path": "math_ops.py",
                            "edits": [{"target": "int(a)", "replacement": "a"}],
                            "verify": [
                                {"tool": "python_check", "args": ["py_compile", "math_ops.py"]},
                                {"tool": "python_check", "args": ["py_compile", "math_ops.py"]},
                                {"tool": "python_check", "args": ["py_compile", "math_ops.py"]},
                                {"tool": "python_check", "args": ["py_compile", "math_ops.py"]},
                            ],
                        },
                    )
                    self.assertEqual(st_many, 400)
                    self.assertEqual(mod.read_text(encoding="utf-8"), before_txt)

                asyncio.run(_run())
            finally:
                _close_ctx(app)

    def test_04_workspace_spec_include_docs_bounded_and_excludes_readme(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_p1_docs_") as td:
            root = Path(td).resolve()
            app, ws, tok = self._make_app(root, profile="power")
            try:
                fake_tok = "ghp_" + "M1n2O3p4Q5r6S7t8U9v0W1x2Y3z4A5b6C7d8"
                agents_body = (
                    "# Project Rules\n"
                    f"api_token={fake_tok}\n"
                    + "".join(f"- Rule {i:03d}: keep changes focused and tested.\n" for i in range(120))
                )
                (ws / "AGENTS.md").write_text(agents_body, encoding="utf-8")
                (ws / "README.md").write_text(
                    "# Huge Readme\nREADME_UNIQUE_SENTINEL_DO_NOT_INCLUDE\n" + ("R" * 15000) + "\n",
                    encoding="utf-8",
                )

                async def _run() -> None:
                    st, body = await _asgi_req(
                        app,
                        "GET",
                        "/v1/spec",
                        token=tok,
                        query="include=docs",
                    )
                    self.assertEqual(st, 200, body)
                    docs = body.get("docs")
                    self.assertIsInstance(docs, dict)
                    self.assertEqual(docs["count"], 1)
                    self.assertLessEqual(docs["total_chars"], 2500)
                    self.assertTrue(docs["truncated"])
                    self.assertEqual(docs["files"][0]["path"], "AGENTS.md")
                    self.assertLessEqual(len(docs["files"][0]["content"]), 2500)
                    self.assertIn("# Project Rules", docs["files"][0]["content"])
                    self.assertNotIn(fake_tok, docs["files"][0]["content"])
                    self.assertNotIn("README_UNIQUE_SENTINEL_DO_NOT_INCLUDE", json.dumps(docs))
                    # Ensure README.md is still listed in metadata entry_docs, just never inlined in docs excerpt
                    meta_paths = [d["path"] for d in body.get("entry_docs", [])]
                    self.assertIn("README.md", meta_paths)
                    self.assertIn("AGENTS.md", meta_paths)

                    # Also verify via MCP tools/call workspace_spec(include=["docs"])
                    st_m, rpc_m = await _mcp_call(app, tok, "workspace_spec", {"include": ["docs"]})
                    self.assertEqual(st_m, 200, rpc_m)
                    self.assertFalse(rpc_m["result"]["isError"], rpc_m)
                    m_data = _mcp_result_data(rpc_m)
                    self.assertEqual(m_data["docs"]["count"], 1)
                    self.assertLessEqual(m_data["docs"]["total_chars"], 2500)
                    self.assertNotIn("README_UNIQUE_SENTINEL_DO_NOT_INCLUDE", json.dumps(m_data["docs"]))

                asyncio.run(_run())
            finally:
                _close_ctx(app)

    def test_05_exec_jobs_exempt_regex_threshold_stderr_and_499_disconnect(self) -> None:
        # 1. Expanded _AUTO_COMPACT_EXEMPT_SHELL_RE
        rex = exec_jobs_routes._AUTO_COMPACT_EXEMPT_SHELL_RE
        for should_match in (
            "git diff",
            "git --no-pager diff",
            "git -C sub --no-pager diff HEAD~1",
            "gh pr diff 42",
            "diff -u old.py new.py",
            "cd sub; git diff",
            "cd sub && git --no-pager diff",
            'cd "my repo" && git status',
            "rg pattern src/",
        ):
            self.assertIsNotNone(rex.match(should_match), f"Expected exempt match for: {should_match!r}")
        for should_not_match in (
            "pytest -q",
            "cd sub && pytest -q",
            "python emit_big.py",
        ):
            self.assertIsNone(rex.match(should_not_match), f"Did not expect exempt match for: {should_not_match!r}")

        with tempfile.TemporaryDirectory(prefix="gb_p1_exec_") as td:
            root = Path(td).resolve()
            app, ws, tok = self._make_app(
                root,
                profile="power",
                extra_env={"TASK_GATEWAY_AUTO_COMPACT": "1"},
            )
            try:
                (ws / "emit_9k.py").write_text(
                    "for i in range(180):\n    print(f'LINE_{i:03d}_' + 'x' * 40)\n",
                    encoding="utf-8",
                )
                (ws / "emit_14k_fail_stderr.py").write_text(
                    "import sys\n"
                    "for i in range(280):\n    print(f'LOG_{i:03d}_' + 'y' * 42)\n"
                    "sys.stderr.write('FATAL_STDERR_ONLY_BOOM: connection refused\\n')\n"
                    "sys.exit(1)\n",
                    encoding="utf-8",
                )
                (ws / "slow_job.py").write_text(
                    "import time\ntime.sleep(1.5)\nprint('done')\n",
                    encoding="utf-8",
                )
                py_exe = sys.executable

                async def _run() -> None:
                    cmd_9k = f'& "{py_exe}" emit_9k.py' if sys.platform == "win32" else f'"{py_exe}" emit_9k.py'
                    st_9k, b_9k = await _asgi_req(
                        app,
                        "POST",
                        "/v1/shell",
                        token=tok,
                        payload={"command": cmd_9k},
                    )
                    self.assertEqual(st_9k, 200, b_9k)
                    self.assertNotIn("auto_compacted", b_9k)
                    self.assertGreater(len(b_9k["stdout"]), 8000)

                    cmd_14k = (
                        f'& "{py_exe}" emit_14k_fail_stderr.py'
                        if sys.platform == "win32"
                        else f'"{py_exe}" emit_14k_fail_stderr.py'
                    )
                    st_14k, b_14k = await _asgi_req(
                        app,
                        "POST",
                        "/v1/shell",
                        token=tok,
                        payload={"command": cmd_14k},
                    )
                    self.assertEqual(st_14k, 200, b_14k)
                    self.assertTrue(b_14k.get("auto_compacted"))
                    self.assertIn("FATAL_STDERR_ONLY_BOOM", b_14k["stderr"])

                    # Disconnect during POST /jobs wait_sec returns 499 immediately
                    cmd_slow = f'& "{py_exe}" slow_job.py' if sys.platform == "win32" else f'"{py_exe}" slow_job.py'
                    st_499, _ = await _asgi_req(
                        app,
                        "POST",
                        "/jobs",
                        token=tok,
                        payload={"tool": "shell", "args": [cmd_slow], "wait_sec": 5},
                        disconnect_after_body=True,
                    )
                    self.assertEqual(st_499, 499)

                    # Disconnect during GET /jobs/{job_id}?wait_sec=5 returns 499 immediately
                    st_sub, b_sub = await _asgi_req(
                        app,
                        "POST",
                        "/jobs",
                        token=tok,
                        payload={"tool": "shell", "args": [cmd_slow], "wait_sec": 0},
                    )
                    self.assertEqual(st_sub, 202, b_sub)
                    jid = b_sub["job_id"]
                    st_get_499, _ = await _asgi_req(
                        app,
                        "GET",
                        f"/jobs/{jid}",
                        token=tok,
                        query="wait_sec=5",
                        disconnect_after_body=True,
                    )
                    self.assertEqual(st_get_499, 499)
                    # Cancel all spawned slow jobs cleanly before TemporaryDirectory teardown (avoids Windows WinError 32)
                    st_jl, b_jl = await _asgi_req(app, "GET", "/jobs", token=tok)
                    if st_jl == 200:
                        for j_item in b_jl.get("jobs", []):
                            j_id = j_item.get("job_id")
                            if j_id and j_item.get("status") in ("queued", "running"):
                                await _asgi_req(app, "POST", f"/jobs/{j_id}/cancel", token=tok)
                    # Wait briefly for worker threads to release handles before rmtree
                    for _ in range(25):
                        with app.state.ctx.jobs_lock:
                            if not app.state.ctx.running_procs:
                                break
                        await asyncio.sleep(0.05)

                asyncio.run(_run())
            finally:
                _close_ctx(app)

    def test_06_python_search_fstat_blocks_hardlink_even_when_direntry_nlink_zero(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_p0_hl_") as td:
            root = Path(td).resolve()
            app, ws, _tok = self._make_app(root, profile="power")
            ctx = app.state.ctx
            try:
                (ws / "normal.py").write_text("FIND_ME = 'ok'\n", encoding="utf-8")
                outside_secret = root / "outside_secret.txt"
                outside_secret.write_text("FIND_ME = 'LEAKED_HARDLINK'\n", encoding="utf-8")
                os.link(outside_secret, ws / "hardlinked.py")

                real_scandir = os.scandir

                class _ZeroNlinkStat:
                    def __init__(self, inner: os.stat_result) -> None:
                        self._inner = inner
                        self.st_nlink = 0
                        self.st_reparse_tag = int(getattr(inner, "st_reparse_tag", 0) or 0)

                    def __getattr__(self, item: str) -> Any:
                        return getattr(self._inner, item)

                class _ZeroNlinkEntry:
                    def __init__(self, inner: os.DirEntry[str]) -> None:
                        self._inner = inner

                    def __getattr__(self, item: str) -> Any:
                        return getattr(self._inner, item)

                    def stat(self, *, follow_symlinks: bool = True) -> Any:
                        return _ZeroNlinkStat(self._inner.stat(follow_symlinks=follow_symlinks))

                class _ScandirWrapper:
                    def __init__(self, path: Any) -> None:
                        self._cm = real_scandir(path)

                    def __enter__(self) -> Any:
                        it = self._cm.__enter__()
                        return (_ZeroNlinkEntry(e) for e in it)

                    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
                        return self._cm.__exit__(exc_type, exc, tb)

                with patch("gateway.file_ops.os.scandir", side_effect=_ScandirWrapper):
                    matches, _trunc, _to = file_ops._python_search_files(
                        ctx,
                        ws,
                        "FIND_ME",
                        "",
                        50,
                        base_root=ws,
                    )
                joined = "\n".join(matches)
                self.assertIn("normal.py:1:FIND_ME = 'ok'", joined)
                self.assertNotIn("LEAKED_HARDLINK", joined)
                self.assertNotIn("hardlinked.py", joined)
            finally:
                _close_ctx(app)

    def test_07_search_batch_water_filling_no_starvation_and_anti_etag_poisoning(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_p1_wf_") as td:
            root = Path(td).resolve()
            app, ws, tok = self._make_app(root, profile="power")
            try:
                big_lines = [f"line_{i:04d} = '" + ("x" * 70) + "'" for i in range(1, 401)]
                _git_init_with_commit(ws, "big.py", "\n".join(big_lines) + "\n")
                (ws / "tiny.py").write_text("def alpha():\n    return 1\n\ndef beta():\n    return 2\n", encoding="utf-8")
                (ws / "sub").mkdir()
                (ws / "sub" / "note.txt").write_text("hello world\nsecond line\n", encoding="utf-8")
                (ws / "mega.txt").write_text("M" * 5000 + "\n", encoding="utf-8")

                async def _run() -> None:
                    # (a) 8-op batch with early unbounded 350-line read (~30KB) + trailing list/git/search/glob/outline/read
                    st, body = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/search_batch",
                        token=tok,
                        payload={
                            "max_total_chars": 8000,
                            "queries": [
                                {"type": "read", "path": "big.py"},
                                {"type": "list", "path": ".", "depth": 2},
                                {"type": "git", "args": ["status", "--short"], "path": "."},
                                {"type": "git", "args": ["log", "--oneline", "-n", "2"], "path": "."},
                                {"type": "search", "pattern": "hello world", "path": "sub"},
                                {"type": "glob", "pattern": "*.py", "path": "."},
                                {"type": "outline", "path": "tiny.py"},
                                {"type": "read", "path": "sub/note.txt", "start_line": 1, "end_line": 5},
                            ],
                        },
                    )
                    self.assertEqual(st, 200, body)
                    self.assertTrue(body["ok"])
                    self.assertEqual(body["count"], 8)
                    self.assertEqual(body["succeeded"], 8, body)
                    self.assertTrue(body["budget_truncated"])
                    res = body["results"]
                    self.assertEqual([r["index"] for r in res], list(range(8)))
                    self.assertEqual(
                        [r["type"] for r in res],
                        ["read", "list", "git", "git", "search", "glob", "outline", "read"],
                    )
                    # Total serialized item size never exceeds max_total_chars
                    total_ser = sum(len(json.dumps(r, ensure_ascii=False)) for r in res)
                    self.assertLessEqual(total_ser, 8000)

                    # Trailing lightweight ops 1..7 are 100% intact (0 starvation)
                    for idx_small in range(1, 8):
                        self.assertTrue(res[idx_small]["ok"], res[idx_small])
                        self.assertFalse(res[idx_small].get("truncated", False), res[idx_small])
                    listed_paths = {e["path"] for e in res[1]["entries"]}
                    self.assertIn("big.py", listed_paths)
                    self.assertIn("sub/note.txt", listed_paths)
                    self.assertIn("initial commit", res[3]["stdout"])
                    self.assertGreaterEqual(res[4]["count"], 1)
                    self.assertIn("big.py", res[5]["matches"])
                    self.assertEqual(res[6]["count"], 2)
                    self.assertIn("hello world", res[7]["content"])

                    # (b) Trimmed read snaps to whole line boundary + updates end_line/next_start_line/etag accurately
                    r0 = res[0]
                    self.assertTrue(r0["ok"])
                    self.assertTrue(r0["truncated"])
                    self.assertTrue(r0["has_more"])
                    self.assertLess(r0["end_line"], 350)
                    self.assertEqual(r0["next_start_line"], r0["end_line"] + 1)
                    kept_lines = r0["content"].split("\n")
                    self.assertEqual(len(kept_lines), r0["end_line"] - r0["start_line"] + 1)
                    self.assertTrue(kept_lines[-1].endswith("'"), kept_lines[-1])
                    trimmed_etag = r0.get("etag")
                    self.assertTrue(trimmed_etag)

                    # Follow-up read for full 1..350 with trimmed_etag MUST NOT false-hit unchanged=True!
                    st_full, b_full = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/read",
                        token=tok,
                        payload={"path": "big.py", "start_line": 1, "end_line": 350, "known_etag": trimmed_etag},
                    )
                    self.assertEqual(st_full, 200, b_full)
                    self.assertFalse(b_full.get("unchanged", False), b_full)
                    self.assertIn("content", b_full)
                    self.assertEqual(b_full["end_line"], 350)

                    # Follow-up read for the exact trimmed range 1..end_line DOES match trimmed_etag cleanly
                    st_same, b_same = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/read",
                        token=tok,
                        payload={
                            "path": "big.py",
                            "start_line": 1,
                            "end_line": r0["end_line"],
                            "known_etag": trimmed_etag,
                        },
                    )
                    self.assertEqual(st_same, 200, b_same)
                    self.assertTrue(b_same.get("unchanged", False), b_same)

                    # Pagination continuation starts cleanly at next_start_line with zero gap
                    st_next, b_next = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/read",
                        token=tok,
                        payload={
                            "path": "big.py",
                            "start_line": r0["next_start_line"],
                            "end_line": r0["next_start_line"],
                        },
                    )
                    self.assertEqual(st_next, 200, b_next)
                    self.assertIn(f"line_{r0['next_start_line']:04d} =", b_next["content"])

                    # Single mega-line cut at max_total_chars=2000 MUST delete etag & keep start/end/next=1
                    st_mega, b_mega = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/search_batch",
                        token=tok,
                        payload={
                            "max_total_chars": 2000,
                            "queries": [{"type": "read", "path": "mega.txt", "start_line": 1, "end_line": 10}],
                        },
                    )
                    self.assertEqual(st_mega, 200, b_mega)
                    self.assertTrue(b_mega["budget_truncated"])
                    rm0 = b_mega["results"][0]
                    self.assertTrue(rm0["truncated"])
                    self.assertTrue(rm0["has_more"])
                    self.assertEqual(rm0["end_line"], 1)
                    self.assertEqual(rm0["next_start_line"], 1)
                    self.assertNotIn("etag", rm0)
                    self.assertLessEqual(len(json.dumps(rm0, ensure_ascii=False)), 2000)

                    # Tight-budget 8-op safety (max_total_chars=2000 across 8 heavy queries never overflows)
                    st_tight, b_tight = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/search_batch",
                        token=tok,
                        payload={
                            "max_total_chars": 2000,
                            "queries": [{"type": "read", "path": "mega.txt"} for _ in range(8)],
                        },
                    )
                    self.assertEqual(st_tight, 200, b_tight)
                    self.assertEqual(b_tight["succeeded"], 8)
                    tight_ser = sum(len(json.dumps(r, ensure_ascii=False)) for r in b_tight["results"])
                    self.assertLessEqual(tight_ser, 2000)
                    self.assertTrue(all("etag" not in r for r in b_tight["results"]))

                    # Default max_total_chars aligned to 60000 (30KB batch NOT truncated at old 24K cap)
                    st_def, b_def = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/search_batch",
                        token=tok,
                        payload={"queries": [{"type": "read", "path": "big.py"}]},
                    )
                    self.assertEqual(st_def, 200, b_def)
                    self.assertFalse(b_def["budget_truncated"])
                    self.assertEqual(b_def["results"][0]["end_line"], 350)

                    # /v1/spec reflects aligned max_total_chars=60000
                    st_sp, b_sp = await _asgi_req(app, "GET", "/v1/spec", token=tok)
                    self.assertEqual(st_sp, 200, b_sp)
                    self.assertIn("max_total_chars=60000", b_sp["endpoints"]["POST /v1/files/search_batch"])

                asyncio.run(_run())
            finally:
                _close_ctx(app)

    def test_08_files_read_batch_water_filling_no_starvation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_p1_rb_wf_") as td:
            root = Path(td).resolve()
            app, ws, tok = self._make_app(root, profile="power")
            try:
                for i in range(3):
                    (ws / f"big{i}.py").write_text(
                        "\n".join(f"B{i}_LINE_{ln} = {ln}" for ln in range(1, 901)) + "\n",
                        encoding="utf-8",
                    )
                for i in range(3):
                    (ws / f"small{i}.py").write_text(
                        "\n".join(f"S{i}_LINE_{ln} = {ln}" for ln in range(1, 11)) + "\n",
                        encoding="utf-8",
                    )

                async def _run() -> None:
                    st, body = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/read_batch",
                        token=tok,
                        payload={
                            "items": [
                                {"path": "big0.py", "start_line": 1, "end_line": 800},
                                {"path": "big1.py", "start_line": 1, "end_line": 800},
                                {"path": "big2.py", "start_line": 1, "end_line": 800},
                                {"path": "small0.py", "start_line": 1, "end_line": 10},
                                {"path": "small1.py", "start_line": 1, "end_line": 10},
                                {"path": "small2.py", "start_line": 1, "end_line": 10},
                            ]
                        },
                    )
                    self.assertEqual(st, 200, body)
                    self.assertTrue(body["ok"])
                    self.assertEqual(body["count"], 6)
                    self.assertEqual(body["succeeded"], 6, body)
                    res = body["results"]
                    self.assertEqual(
                        [r["path"] for r in res],
                        ["big0.py", "big1.py", "big2.py", "small0.py", "small1.py", "small2.py"],
                    )
                    # Trailing 10-line slices are 100% intact (0 starvation)
                    for idx_s in (3, 4, 5):
                        self.assertTrue(res[idx_s]["ok"])
                        self.assertEqual(res[idx_s]["end_line"], 10)
                        self.assertFalse(res[idx_s]["has_more"])
                        self.assertIn(f"S{idx_s - 3}_LINE_10 = 10", res[idx_s]["content"])
                    # Three 800-line reads fairly share the remaining 1970 lines (657, 657, 656)
                    big_counts = [r["end_line"] for r in res[:3]]
                    self.assertEqual(big_counts, [657, 657, 656])
                    self.assertEqual(sum(r["end_line"] for r in res), 2000)
                    for r_big in res[:3]:
                        self.assertTrue(r_big["has_more"])
                        self.assertEqual(r_big["next_start_line"], r_big["end_line"] + 1)
                    self.assertIn("read_warning", body)

                asyncio.run(_run())
            finally:
                _close_ctx(app)

    def test_09_files_patch_planned_nested_subdirs_mount_and_collision(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_p02_overlay_") as td:
            root = Path(td).resolve()
            ext_mount = root / "ext_mount"
            ext_mount.mkdir()
            app, ws, tok = self._make_app(
                root,
                profile="standard",
                extra_env={"TASK_GATEWAY_EXTRA_ROOTS": f"ext:rw={ext_mount}"},
            )
            try:
                async def _run() -> None:
                    # (d1) Nested new subdir newsub/pkg/mod.py + test_mod.py with verify_cwd="newsub/pkg" + verify[]
                    st1, b1 = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/patch",
                        token=tok,
                        payload={
                            "files": [
                                {
                                    "path": "newsub/pkg/mod.py",
                                    "create_if_missing": True,
                                    "content": "def triple(n: int) -> int:\n    return n * 3\n",
                                },
                                {
                                    "path": "newsub/pkg/test_mod.py",
                                    "create_if_missing": True,
                                    "content": (
                                        "import unittest\n"
                                        "from mod import triple\n"
                                        "class T(unittest.TestCase):\n"
                                        "    def test_triple(self):\n"
                                        "        self.assertEqual(triple(4), 12)\n"
                                    ),
                                },
                            ],
                            "verify_cwd": "newsub/pkg",
                            "verify": [
                                {"tool": "python_check", "args": ["py_compile", "mod.py", "test_mod.py"]},
                                {"tool": "python_check", "args": ["unittest", "discover", "-s", ".", "-p", "test_*.py"]},
                            ],
                            "rollback_on_fail": True,
                        },
                    )
                    self.assertEqual(st1, 200, b1)
                    self.assertTrue(b1["ok"], b1)
                    self.assertTrue(b1["verify"]["ok"], b1)
                    self.assertEqual(b1["verify"]["passed"], 2)
                    self.assertTrue((ws / "newsub" / "pkg" / "mod.py").is_file())
                    self.assertTrue((ws / "newsub" / "pkg" / "test_mod.py").is_file())

                    # (d2) @mount/newsub nested create + verify_cwd="@ext/newsub"
                    st2, b2 = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/patch",
                        token=tok,
                        payload={
                            "files": [
                                {
                                    "path": "@ext/newsub/calc.py",
                                    "create_if_missing": True,
                                    "content": "def square(x: int) -> int:\n    return x * x\n",
                                },
                                {
                                    "path": "@ext/newsub/test_calc.py",
                                    "create_if_missing": True,
                                    "content": (
                                        "import unittest\n"
                                        "from calc import square\n"
                                        "class T(unittest.TestCase):\n"
                                        "    def test_sq(self):\n"
                                        "        self.assertEqual(square(5), 25)\n"
                                    ),
                                },
                            ],
                            "verify_cwd": "@ext/newsub",
                            "verify": {"tool": "python_check", "args": ["unittest", "discover", "-s", ".", "-p", "test_*.py"]},
                            "rollback_on_fail": True,
                        },
                    )
                    self.assertEqual(st2, 200, b2)
                    self.assertTrue(b2["ok"], b2)
                    self.assertTrue(b2["verify"]["ok"], b2)
                    self.assertTrue((ext_mount / "newsub" / "calc.py").is_file())

                    # (d3) Failing verify on nested new subdir + rollback_on_fail=True removes file & empty dirs
                    st_fb, b_fb = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/patch",
                        token=tok,
                        payload={
                            "files": [
                                {
                                    "path": "fail_sub/deep/bad.py",
                                    "create_if_missing": True,
                                    "content": "def broken(:\n    pass\n",
                                }
                            ],
                            "verify_cwd": "fail_sub/deep",
                            "verify": [
                                {"tool": "python_check", "args": ["py_compile", "bad.py"]},
                            ],
                            "rollback_on_fail": True,
                        },
                    )
                    self.assertEqual(st_fb, 200, b_fb)
                    self.assertFalse(b_fb["ok"])
                    self.assertTrue(b_fb["rolled_back"])
                    self.assertFalse((ws / "fail_sub" / "deep" / "bad.py").exists())
                    self.assertFalse((ws / "fail_sub").exists())

                    # (d4) Intra-batch file/dir collision (a/b as file AND a/b/c.py under dir a/b) rejected pre-write!
                    st_col, b_col = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/patch",
                        token=tok,
                        payload={
                            "files": [
                                {"path": "collide/item", "create_if_missing": True, "content": "x = 1\n"},
                                {"path": "collide/item/child.py", "create_if_missing": True, "content": "y = 2\n"},
                            ],
                            "verify_cwd": "collide/item",
                            "verify": {"tool": "python_check", "args": ["py_compile", "child.py"]},
                        },
                    )
                    self.assertEqual(st_col, 400, b_col)
                    self.assertFalse(b_col.get("ok"))
                    self.assertIn("Conflicting planned file and directory", b_col.get("error", ""))
                    self.assertFalse((ws / "collide").exists())

                asyncio.run(_run())
            finally:
                _close_ctx(app)

    def test_10_missing_pytest_jit_hints_across_exec_shell_jobs_and_verify(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_p1_hints_") as td:
            root = Path(td).resolve()
            app, ws, tok = self._make_app(root, profile="power")
            try:
                (ws / "sample.py").write_text("X = 1\n", encoding="utf-8")
                (ws / "emit_no_pytest.py").write_text(
                    "import sys\n"
                    "sys.stdout.write('RAW_KEEP_STDOUT\\n')\n"
                    "sys.stderr.write('No module named pytest\\n')\n"
                    "sys.exit(1)\n",
                    encoding="utf-8",
                )
                py_exe = sys.executable
                emit_cmd = (
                    f'& "{py_exe}" emit_no_pytest.py'
                    if sys.platform == "win32"
                    else f'"{py_exe}" emit_no_pytest.py'
                )

                async def _run() -> None:
                    # 1. shell_exec emits unittest hint without mutating stdout
                    st_sh, b_sh = await _asgi_req(
                        app,
                        "POST",
                        "/v1/shell",
                        token=tok,
                        payload={"command": emit_cmd},
                    )
                    self.assertEqual(st_sh, 200, b_sh)
                    self.assertFalse(b_sh["ok"])
                    self.assertEqual(b_sh["stdout"], "RAW_KEEP_STDOUT\n")
                    self.assertIn("unittest", b_sh.get("hint", "").lower())

                    # 2. exec_tool(pytest) emits unittest hint without mutating stdout
                    with patch(
                        "gateway.routes.exec_jobs._run_sync_proc",
                        return_value=(1, b"RAW_EXEC_OUT\n", b"python: No module named pytest\n"),
                    ):
                        st_ex, b_ex = await _asgi_req(
                            app,
                            "POST",
                            "/v1/exec",
                            token=tok,
                            payload={"tool": "pytest", "args": ["-q"]},
                        )
                    self.assertEqual(st_ex, 200, b_ex)
                    self.assertFalse(b_ex["ok"])
                    self.assertEqual(b_ex["stdout"], "RAW_EXEC_OUT\n")
                    self.assertIn("unittest", b_ex.get("hint", "").lower())

                    # 3. job_submit(wait_sec>0) & job_status emit unittest hint without mutating stdout
                    st_js, b_js = await _asgi_req(
                        app,
                        "POST",
                        "/jobs",
                        token=tok,
                        payload={"tool": "shell", "args": [emit_cmd], "wait_sec": 5},
                    )
                    self.assertEqual(st_js, 200, b_js)
                    self.assertEqual(b_js["status"], "failed")
                    self.assertEqual(b_js["job"]["stdout"], "RAW_KEEP_STDOUT\n")
                    self.assertIn("unittest", b_js["job"].get("hint", "").lower())
                    self.assertIn("unittest", b_js.get("hint", "").lower())

                    jid = b_js["job_id"]
                    st_jg, b_jg = await _asgi_req(app, "GET", f"/jobs/{jid}", token=tok)
                    self.assertEqual(st_jg, 200, b_jg)
                    self.assertEqual(b_jg["job"]["stdout"], "RAW_KEEP_STDOUT\n")
                    self.assertIn("unittest", b_jg["job"].get("hint", "").lower())
                    self.assertIn("unittest", b_jg.get("hint", "").lower())

                    # 4. files_patch(verify=pytest) preserves BOTH rollback checkpoint hint AND unittest hint
                    with patch(
                        "gateway.exec_policy._run_sync_proc",
                        return_value=(1, b"VERIFY_RAW_OUT\n", b"No module named pytest\n"),
                    ):
                        st_pv, b_pv = await _asgi_req(
                            app,
                            "POST",
                            "/v1/files/patch",
                            token=tok,
                            payload={
                                "path": "sample.py",
                                "edits": [{"target": "X = 1", "replacement": "X = 2"}],
                                "verify": {"tool": "pytest", "args": ["-q"]},
                                "compact": False,
                                "rollback_on_fail": True,
                            },
                        )
                    self.assertEqual(st_pv, 200, b_pv)
                    self.assertFalse(b_pv["ok"])
                    self.assertTrue(b_pv["rolled_back"])
                    self.assertEqual(b_pv["verify"]["stdout"], "VERIFY_RAW_OUT\n")
                    self.assertIn("unittest", b_pv["verify"].get("hint", "").lower())
                    self.assertIn("unittest", b_pv.get("hint", "").lower())
                    self.assertIn("rolled back", b_pv.get("hint", "").lower())

                    # 5. Missing safe executable RuntimeError on POST /v1/exec attaches structured hint
                    with patch("gateway.exec_policy.cfg.find_executable_safe", return_value=None):
                        st_rt, b_rt = await _asgi_req(
                            app,
                            "POST",
                            "/v1/exec",
                            token=tok,
                            payload={"tool": "cargo_check", "args": ["check"]},
                        )
                    self.assertEqual(st_rt, 400, b_rt)
                    self.assertIn("cargo", b_rt.get("hint", "").lower())

                asyncio.run(_run())
            finally:
                _close_ctx(app)


if __name__ == "__main__":
    unittest.main()
