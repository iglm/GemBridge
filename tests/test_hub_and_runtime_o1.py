"""Unit tests for O1 Hub lock de-I/O, async config persistence, init summary, SWR probes, and office_ops caching."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

from gateway import config as cfg
from gateway import file_ops, mcp_hub, office_ops, task_gateway, ui_bridge
from gateway.mcp.instructions import build_initialize_instructions


class TestHubAndRuntimeO1(unittest.TestCase):
    def test_hub_get_init_summary_shape_and_skips_oauth_lock_and_masking(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_o1_init_sum_") as td:
            root = Path(td).resolve()
            home = root / "home"
            ws = root / "ws"
            ws.mkdir()
            hub = mcp_hub.McpHub(home_dir=home, workspace_root=ws)
            hub.upsert_server(
                "dev_tools",
                command=sys.executable,
                args=["-c", "pass"],
                enabled=True,
                mode="direct",
                read_only=False,
            )
            hub.upsert_server(
                "remote_docs",
                transport="http",
                url="https://mcp.example.com/mcp",
                enabled=False,
                mode="catalog",
                read_only=True,
            )
            with hub._config_lock:
                hub._servers["dev_tools"]["cached_tools"] = [
                    {"name": "ping", "description": "Ping", "inputSchema": {"type": "object"}},
                    {"name": "echo", "description": "Echo", "inputSchema": {"type": "object"}},
                ]
                hub._servers["remote_docs"]["cached_tools"] = [
                    {"name": "search", "description": "Search", "inputSchema": {"type": "object"}},
                ]
                hub._rebuild_exposed_index_locked()

            # Hold RemoteOAuthStore._lock from another thread to prove get_init_summary never touches it.
            lock_acquired = threading.Event()
            release_lock = threading.Event()

            def _hold_oauth_lock() -> None:
                with hub._oauth_store._lock:
                    lock_acquired.set()
                    release_lock.wait(timeout=5.0)

            holder = threading.Thread(target=_hold_oauth_lock, daemon=True)
            holder.start()
            self.assertTrue(lock_acquired.wait(timeout=2.0))
            try:
                with (
                    patch.object(hub, "_mask_server_entry", side_effect=AssertionError("must not call _mask_server_entry")),
                    patch.object(hub._oauth_store, "has_token", side_effect=AssertionError("must not call has_token")),
                ):
                    t0 = time.perf_counter()
                    summary = hub.get_init_summary()
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.assertLess(elapsed_ms, 200.0, f"get_init_summary unexpectedly slow: {elapsed_ms:.1f}ms")
                self.assertIs(summary["enabled"], True)
                self.assertEqual(summary["count"], 2)
                self.assertEqual(summary["enabled_count"], 1)
                by_name = {s["name"]: s for s in summary["servers"]}
                self.assertEqual(set(by_name.keys()), {"dev_tools", "remote_docs"})
                self.assertEqual(
                    by_name["dev_tools"],
                    {
                        "name": "dev_tools",
                        "mode": "direct",
                        "enabled": True,
                        "tools_count": 2,
                        "tool_count": 2,
                        "running": False,
                        "read_only": False,
                        "transport": "stdio",
                    },
                )
                self.assertEqual(
                    by_name["remote_docs"],
                    {
                        "name": "remote_docs",
                        "mode": "catalog",
                        "enabled": False,
                        "tools_count": 1,
                        "tool_count": 1,
                        "running": False,
                        "read_only": True,
                        "transport": "http",
                    },
                )

                # Verify _spec_collect_hub & build_initialize_instructions consume get_init_summary without get_ui_summary
                fake_ctx = types.SimpleNamespace(mcp_hub=hub)
                with patch.object(hub, "get_ui_summary", side_effect=AssertionError("must not call get_ui_summary")):
                    spec_hub = file_ops._spec_collect_hub(fake_ctx)  # type: ignore[arg-type]
                self.assertEqual(spec_hub["enabled_count"], 1)
                self.assertEqual(len(spec_hub["servers"]), 1)
                self.assertEqual(spec_hub["servers"][0]["name"], "dev_tools")
                self.assertEqual(spec_hub["servers"][0]["tool_count"], 2)

                fake_rt = types.SimpleNamespace(mcp_hub=hub)
                st = {
                    "workspace_root": ws,
                    "allow_shell": False,
                    "read_only": False,
                    "hub_summary": summary,
                    "shell_dialect": "Linux bash/sh",
                }
                instr = build_initialize_instructions(fake_rt, st)  # type: ignore[arg-type]
                self.assertIn("MCP Hub: dev_tools(direct, 2t).", instr)
                self.assertNotIn("remote_docs", instr)
            finally:
                release_lock.set()
                holder.join(timeout=2.0)

    def test_mcp_runtime_state_uses_get_init_summary_and_caches_broad_workspace(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_o1_rt_state_") as td:
            root = Path(td).resolve()
            ws = root / "ws"
            ws.mkdir()
            app = task_gateway.create_app(
                home_dir=root / "home",
                env_overrides={"TASK_GATEWAY_TOKEN": secrets.token_hex(24), "TASK_GATEWAY_WORKSPACE_ROOT": str(ws)},
            )
            ctx = app.state.ctx
            orig_broad_cache = dict(ui_bridge._BROAD_WORKSPACE_CACHE)
            self.addCleanup(self._restore_broad_cache, orig_broad_cache)
            with ui_bridge._BROAD_WORKSPACE_CACHE_LOCK:
                ui_bridge._BROAD_WORKSPACE_CACHE.clear()
            try:
                # Direct cache check: 5 repeated calls invoke cfg.is_broad_root_dir once
                with patch.object(cfg, "is_broad_root_dir", wraps=cfg.is_broad_root_dir) as direct_spy:
                    vals = [ui_bridge._is_broad_workspace_cached(ws) for _ in range(5)]
                self.assertEqual(direct_spy.call_count, 1)
                self.assertEqual(len(set(vals)), 1)

                # Full _get_mcp_runtime_state: uses get_init_summary() and warm calls trigger 0 broad_root_dir calls
                with (
                    patch.object(ctx.mcp_hub, "get_ui_summary", side_effect=AssertionError("must not call get_ui_summary")),
                    patch.object(cfg, "is_broad_root_dir", wraps=cfg.is_broad_root_dir) as broad_spy,
                ):
                    st1 = ui_bridge._get_mcp_runtime_state(ctx)
                    after_cold = broad_spy.call_count
                    st2 = ui_bridge._get_mcp_runtime_state(ctx)
                    st3 = ui_bridge._get_mcp_runtime_state(ctx)
                self.assertEqual(broad_spy.call_count, after_cold)
                self.assertEqual(st1["is_broad_workspace"], st2["is_broad_workspace"])
                self.assertEqual(st2["is_broad_workspace"], st3["is_broad_workspace"])
                self.assertIn("servers", st1["hub_summary"])
                self.assertIn("count", st1["hub_summary"])
                self.assertIn("enabled", st1["hub_summary"])
            finally:
                ctx.collab.close()
                ctx.close_loggers()

    def test_hub_async_and_sync_persistence_never_hold_config_lock_and_skip_stale_seq(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_o1_persist_") as td:
            root = Path(td).resolve()
            home = root / "home"
            ws = root / "ws"
            ws.mkdir()
            hub = mcp_hub.McpHub(home_dir=home, workspace_root=ws)
            hub.upsert_server(
                "demo",
                command=sys.executable,
                args=["-c", "pass"],
                enabled=True,
                mode="direct",
            )
            with hub._config_lock:
                hub._servers["demo"]["cached_tools"] = [
                    {"name": "hello", "description": "Hello", "inputSchema": {"type": "object"}}
                ]
                hub._rebuild_exposed_index_locked()

            orig_write = mcp_hub._atomic_write_json

            # 1. Verify async persistence (toggle_server_async) releases _config_lock before slow disk write
            async def _run_async_check() -> None:
                write_entered = threading.Event()
                release_write = threading.Event()

                def _slow_write(path: Path, payload: dict) -> None:
                    write_entered.set()
                    release_write.wait(timeout=5.0)
                    orig_write(path, payload)

                with patch.object(mcp_hub, "_atomic_write_json", side_effect=_slow_write):
                    toggle_task = asyncio.create_task(hub.toggle_server_async("demo", read_only=True))
                    self.assertTrue(await asyncio.to_thread(write_entered.wait, 2.0))

                    # Verify readers complete immediately on BOTH the event loop AND a separate OS thread
                    t0 = time.perf_counter()
                    tools_loop = hub.list_exposed_tools()
                    init_loop = hub.get_init_summary()
                    loop_ms = (time.perf_counter() - t0) * 1000.0
                    self.assertLess(loop_ms, 150.0, f"Event-loop reader blocked: {loop_ms:.1f}ms")
                    self.assertEqual([t["name"] for t in tools_loop], ["demo__hello"])
                    self.assertTrue(init_loop["servers"][0]["read_only"])

                    cross_thread_ok = threading.Event()
                    cross_results: list[tuple[list, dict]] = []

                    def _reader_thread() -> None:
                        cross_results.append((hub.list_exposed_tools(), hub.get_init_summary()))
                        cross_thread_ok.set()

                    rt = threading.Thread(target=_reader_thread, daemon=True)
                    rt.start()
                    self.assertTrue(await asyncio.to_thread(cross_thread_ok.wait, 1.0), "_config_lock held across disk write!")
                    rt.join(timeout=1.0)
                    self.assertEqual(len(cross_results), 1)
                    self.assertEqual([t["name"] for t in cross_results[0][0]], ["demo__hello"])

                    release_write.set()
                    res = await toggle_task
                    self.assertTrue(res["ok"])
                    self.assertTrue(res["server"]["read_only"])

                # 2. Verify probe_server also releases _config_lock before slow disk write
                write_entered2 = threading.Event()
                release_write2 = threading.Event()

                def _slow_write2(path: Path, payload: dict) -> None:
                    write_entered2.set()
                    release_write2.wait(timeout=5.0)
                    orig_write(path, payload)

                fake_rt = hub._get_runtime("demo")
                fake_cfg = hub._get_server_cfg_snapshot("demo")
                assert fake_cfg is not None

                async def _fake_ensure_started(*_a, **_kw):
                    return fake_rt, fake_cfg, False

                async def _fake_fetch(*_a, **_kw):
                    return [{"name": "hello2", "description": "Hello 2", "inputSchema": {"type": "object"}}]

                with (
                    patch.object(hub, "_ensure_started", side_effect=_fake_ensure_started),
                    patch.object(hub, "_fetch_tools_list", side_effect=_fake_fetch),
                    patch.object(mcp_hub, "_atomic_write_json", side_effect=_slow_write2),
                ):
                    probe_task = asyncio.create_task(hub.probe_server("demo"))
                    self.assertTrue(await asyncio.to_thread(write_entered2.wait, 2.0))
                    probe_reader_ok = threading.Event()

                    def _probe_reader() -> None:
                        s = hub.get_init_summary()
                        t = hub.list_exposed_tools()
                        if s["enabled"] and [x["name"] for x in t] == ["demo__hello2"]:
                            probe_reader_ok.set()

                    pr = threading.Thread(target=_probe_reader, daemon=True)
                    pr.start()
                    self.assertTrue(
                        await asyncio.to_thread(probe_reader_ok.wait, 1.0),
                        "probe_server held _config_lock during _atomic_write_json!",
                    )
                    pr.join(timeout=1.0)
                    release_write2.set()
                    pres = await probe_task
                    self.assertTrue(pres["ok"], pres)

                await hub.close_all()

            asyncio.run(_run_async_check())

            # 3. Verify sync caller (upsert_server) also does NOT hold _config_lock during _atomic_write_json
            lock_free_during_sync_write = False

            def _check_lock_in_sync_write(path: Path, payload: dict) -> None:
                nonlocal lock_free_during_sync_write
                acquired_other = threading.Event()

                def _try_acquire() -> None:
                    if hub._config_lock.acquire(blocking=False):
                        hub._config_lock.release()
                        acquired_other.set()

                th = threading.Thread(target=_try_acquire, daemon=True)
                th.start()
                th.join(timeout=1.0)
                lock_free_during_sync_write = acquired_other.is_set()
                orig_write(path, payload)

            with patch.object(mcp_hub, "_atomic_write_json", side_effect=_check_lock_in_sync_write):
                hub.upsert_server("sync_srv", command=sys.executable, args=["-c", "pass"], enabled=True)
            self.assertTrue(lock_free_during_sync_write, "sync upsert_server held _config_lock during disk I/O")

            # 4. Verify stale _persist_seq writes are skipped once a newer seq has flushed
            with hub._config_lock:
                seq1, payload1 = hub._snapshot_config_for_persist_locked()
                hub._servers["sync_srv"]["read_only"] = True
                seq2, payload2 = hub._snapshot_config_for_persist_locked()
            self.assertGreater(seq2, seq1)
            writes: list[dict] = []

            def _record_write(path: Path, payload: dict) -> None:
                writes.append(payload)
                orig_write(path, payload)

            with patch.object(mcp_hub, "_atomic_write_json", side_effect=_record_write):
                self.assertTrue(hub._persist_config_snapshot_sync(seq2, payload2))
                self.assertFalse(hub._persist_config_snapshot_sync(seq1, payload1))
            self.assertEqual(len(writes), 1)
            disk_doc = json.loads(hub.config_path.read_text(encoding="utf-8"))
            self.assertTrue(disk_doc["servers"]["sync_srv"]["read_only"])

    def test_shell_dialect_single_flight_swr_and_workspace_key_isolation(self) -> None:
        orig_cache = dict(file_ops._SHELL_DIALECT_CACHE)
        orig_inflight = dict(file_ops._SHELL_DIALECT_INFLIGHT)
        self.addCleanup(self._restore_shell_cache, orig_cache, orig_inflight)
        with file_ops._SHELL_DIALECT_CACHE_LOCK:
            file_ops._SHELL_DIALECT_CACHE.clear()
            file_ops._SHELL_DIALECT_INFLIGHT.clear()

        self.assertEqual(file_ops._SHELL_DIALECT_TTL_SEC, 3600.0)

        with tempfile.TemporaryDirectory(prefix="gb_o1_shell_") as td:
            ws1 = (Path(td) / "ws1").resolve()
            ws2 = (Path(td) / "ws2").resolve()
            ws1.mkdir()
            ws2.mkdir()
            ctx1 = types.SimpleNamespace(get_workspace_root=lambda: ws1)
            ctx2 = types.SimpleNamespace(get_workspace_root=lambda: ws2)

            # 1. Cold miss single-flight coalescing: 5 concurrent callers -> 1 probe
            entered = threading.Event()
            release = threading.Event()
            probe_calls: list[Path] = []
            probe_lock = threading.Lock()

            def _cold_probe(ws: Path) -> str:
                with probe_lock:
                    probe_calls.append(ws)
                entered.set()
                release.wait(timeout=5.0)
                return f"dialect-v1:{ws.name}"

            results: list[str] = []
            res_lock = threading.Lock()

            def _caller(c) -> None:
                val = file_ops._get_shell_dialect(c)
                with res_lock:
                    results.append(val)

            with patch.object(file_ops, "_probe_shell_dialect", side_effect=_cold_probe):
                threads = [threading.Thread(target=_caller, args=(ctx1,), daemon=True) for _ in range(5)]
                for t in threads:
                    t.start()
                self.assertTrue(entered.wait(timeout=2.0))
                time.sleep(0.05)
                release.set()
                for t in threads:
                    t.join(timeout=2.0)

            self.assertEqual(len(probe_calls), 1)
            self.assertEqual(results, ["dialect-v1:ws1"] * 5)

            # 2. Workspace-key isolation: ws2 MUST NOT hit ws1's cache entry
            with patch.object(file_ops, "_probe_shell_dialect", side_effect=lambda ws: f"dialect-v1:{ws.name}") as iso_spy:
                d_ws2 = file_ops._get_shell_dialect(ctx2)  # type: ignore[arg-type]
                d_ws1_cached = file_ops._get_shell_dialect(ctx1)  # type: ignore[arg-type]
            self.assertEqual(d_ws2, "dialect-v1:ws2")
            self.assertEqual(d_ws1_cached, "dialect-v1:ws1")
            self.assertEqual(iso_spy.call_count, 1)

            # 3. Non-blocking SWR: expired ws1 triggers 1 leader refresh while concurrent caller immediately gets stale
            key1 = (str(ws1), os.environ.get("PATH", ""))
            with file_ops._SHELL_DIALECT_CACHE_LOCK:
                _, old_val = file_ops._SHELL_DIALECT_CACHE[key1]
                file_ops._SHELL_DIALECT_CACHE[key1] = (time.monotonic() - file_ops._SHELL_DIALECT_TTL_SEC - 10.0, old_val)

            swr_entered = threading.Event()
            swr_release = threading.Event()
            swr_calls = 0

            def _swr_probe(ws: Path) -> str:
                nonlocal swr_calls
                swr_calls += 1
                swr_entered.set()
                swr_release.wait(timeout=5.0)
                return f"dialect-v2:{ws.name}"

            leader_out: list[str] = []

            def _leader() -> None:
                leader_out.append(file_ops._get_shell_dialect(ctx1))  # type: ignore[arg-type]

            with patch.object(file_ops, "_probe_shell_dialect", side_effect=_swr_probe):
                lt = threading.Thread(target=_leader, daemon=True)
                lt.start()
                self.assertTrue(swr_entered.wait(timeout=2.0))

                t0 = time.perf_counter()
                stale_got = file_ops._get_shell_dialect(ctx1)  # type: ignore[arg-type]
                stale_ms = (time.perf_counter() - t0) * 1000.0
                self.assertEqual(stale_got, "dialect-v1:ws1")
                self.assertLess(stale_ms, 150.0, f"SWR concurrent caller blocked: {stale_ms:.1f}ms")

                swr_release.set()
                lt.join(timeout=2.0)

            self.assertEqual(swr_calls, 1)
            self.assertEqual(leader_out, ["dialect-v2:ws1"])
            # Subsequent call gets fresh cached value without probing
            with patch.object(file_ops, "_probe_shell_dialect", side_effect=AssertionError("unexpected re-probe")):
                self.assertEqual(file_ops._get_shell_dialect(ctx1), "dialect-v2:ws1")  # type: ignore[arg-type]

    def test_desktop_clis_single_flight_swr_and_path_isolation(self) -> None:
        orig_cache = dict(ui_bridge._DESKTOP_CLIS_CACHE)
        orig_inflight = dict(ui_bridge._DESKTOP_CLIS_INFLIGHT)
        self.addCleanup(self._restore_desktop_cache, orig_cache, orig_inflight)
        with ui_bridge._DESKTOP_CLIS_LOCK:
            ui_bridge._DESKTOP_CLIS_CACHE.clear()
            ui_bridge._DESKTOP_CLIS_INFLIGHT.clear()

        self.assertEqual(ui_bridge._DESKTOP_CLIS_TTL_SEC, 600.0)

        # 1. Cold miss single-flight coalescing
        entered = threading.Event()
        release = threading.Event()
        calls = 0

        def _cold_probe() -> list[str]:
            nonlocal calls
            calls += 1
            entered.set()
            release.wait(timeout=5.0)
            return ["agent-desktop"]

        outs: list[list[str]] = []
        outs_lock = threading.Lock()

        def _worker() -> None:
            v = ui_bridge._detect_desktop_clis_cached()
            with outs_lock:
                outs.append(v)

        with patch.object(ui_bridge, "_probe_desktop_clis", side_effect=_cold_probe):
            threads = [threading.Thread(target=_worker, daemon=True) for _ in range(5)]
            for t in threads:
                t.start()
            self.assertTrue(entered.wait(timeout=2.0))
            time.sleep(0.05)
            release.set()
            for t in threads:
                t.join(timeout=2.0)

        self.assertEqual(calls, 1)
        self.assertEqual(outs, [["agent-desktop"]] * 5)
        # Mutating returned list must not corrupt cache
        outs[0].append("mutated")
        with patch.object(ui_bridge, "_probe_desktop_clis", side_effect=AssertionError("unexpected re-probe")):
            self.assertEqual(ui_bridge._detect_desktop_clis_cached(), ["agent-desktop"])

        # 2. Non-blocking SWR on expiry
        path_key = os.environ.get("PATH", "")
        with ui_bridge._DESKTOP_CLIS_LOCK:
            _, old_list = ui_bridge._DESKTOP_CLIS_CACHE[path_key]
            ui_bridge._DESKTOP_CLIS_CACHE[path_key] = (
                time.monotonic() - ui_bridge._DESKTOP_CLIS_TTL_SEC - 10.0,
                old_list,
            )

        swr_entered = threading.Event()
        swr_release = threading.Event()
        swr_calls = 0

        def _swr_probe() -> list[str]:
            nonlocal swr_calls
            swr_calls += 1
            swr_entered.set()
            swr_release.wait(timeout=5.0)
            return []

        leader_res: list[list[str]] = []

        def _leader() -> None:
            leader_res.append(ui_bridge._detect_desktop_clis_cached())

        with patch.object(ui_bridge, "_probe_desktop_clis", side_effect=_swr_probe):
            lt = threading.Thread(target=_leader, daemon=True)
            lt.start()
            self.assertTrue(swr_entered.wait(timeout=2.0))
            t0 = time.perf_counter()
            stale_val = ui_bridge._detect_desktop_clis_cached()
            stale_ms = (time.perf_counter() - t0) * 1000.0
            self.assertEqual(stale_val, ["agent-desktop"])
            self.assertLess(stale_ms, 150.0)
            swr_release.set()
            lt.join(timeout=2.0)

        self.assertEqual(swr_calls, 1)
        self.assertEqual(leader_res, [[]])

        # 3. PATH key isolation
        with (
            patch.dict(os.environ, {"PATH": path_key + os.pathsep + "__gb_isolated_path__"}),
            patch.object(ui_bridge, "_probe_desktop_clis", return_value=["agent-desktop"]) as path_spy,
        ):
            self.assertEqual(ui_bridge._detect_desktop_clis_cached(), ["agent-desktop"])
            self.assertEqual(ui_bridge._detect_desktop_clis_cached(), ["agent-desktop"])
            self.assertEqual(path_spy.call_count, 1)

    def test_office_ops_find_spec_caching_and_sys_modules_override(self) -> None:
        orig_cache = dict(office_ops._FIND_SPEC_CACHE)
        self.addCleanup(self._restore_office_cache, orig_cache)
        with office_ops._FIND_SPEC_CACHE_LOCK:
            office_ops._FIND_SPEC_CACHE.clear()

        fake_mod = "_gb_o1_nonexistent_office_mod_test"
        self.assertNotIn(fake_mod, sys.modules)

        # 1. Repeated lookups hit cache -> only 1 find_spec call
        with patch.object(importlib.util, "find_spec", return_value=None) as fs_mock:
            for _ in range(8):
                self.assertFalse(office_ops._has_module(fake_mod))
            self.assertEqual(fs_mock.call_count, 1)

            # 2. sys.modules present override takes immediate precedence over cached False
            with patch.dict(sys.modules, {fake_mod: types.ModuleType(fake_mod)}):
                self.assertTrue(office_ops._has_module(fake_mod))
            self.assertEqual(fs_mock.call_count, 1)

        # 3. Cached True is immediately overridden by sys.modules None sentinel
        with office_ops._FIND_SPEC_CACHE_LOCK:
            office_ops._FIND_SPEC_CACHE.clear()
        with patch.object(importlib.util, "find_spec", return_value=object()) as fs_true:
            self.assertTrue(office_ops._has_module(fake_mod))
            self.assertTrue(office_ops._has_module(fake_mod))
            self.assertEqual(fs_true.call_count, 1)
            with patch.dict(sys.modules, {fake_mod: None}):
                self.assertFalse(office_ops._has_module(fake_mod))
            self.assertEqual(fs_true.call_count, 1)

            # 4. Changing sys.path invalidates the cache key cleanly
            orig_sys_path = list(sys.path)
            try:
                sys.path.append("__gb_o1_dummy_sys_path__")
                self.assertTrue(office_ops._has_module(fake_mod))
                self.assertEqual(fs_true.call_count, 2)
            finally:
                sys.path[:] = orig_sys_path

        # 5. Monkeypatching _has_module still controls has_office_read_support / has_office_write_support
        with patch.object(office_ops, "_has_module", side_effect=lambda name: name == "pypdf"):
            self.assertTrue(office_ops.has_office_read_support())
            self.assertFalse(office_ops.has_office_write_support())

    @staticmethod
    def _restore_broad_cache(orig: dict[str, bool]) -> None:
        with ui_bridge._BROAD_WORKSPACE_CACHE_LOCK:
            ui_bridge._BROAD_WORKSPACE_CACHE.clear()
            ui_bridge._BROAD_WORKSPACE_CACHE.update(orig)

    @staticmethod
    def _restore_shell_cache(orig_cache: dict, orig_inflight: dict) -> None:
        with file_ops._SHELL_DIALECT_CACHE_LOCK:
            file_ops._SHELL_DIALECT_CACHE.clear()
            file_ops._SHELL_DIALECT_CACHE.update(orig_cache)
            file_ops._SHELL_DIALECT_INFLIGHT.clear()
            file_ops._SHELL_DIALECT_INFLIGHT.update(orig_inflight)

    @staticmethod
    def _restore_desktop_cache(orig_cache: dict, orig_inflight: dict) -> None:
        with ui_bridge._DESKTOP_CLIS_LOCK:
            ui_bridge._DESKTOP_CLIS_CACHE.clear()
            ui_bridge._DESKTOP_CLIS_CACHE.update(orig_cache)
            ui_bridge._DESKTOP_CLIS_INFLIGHT.clear()
            ui_bridge._DESKTOP_CLIS_INFLIGHT.update(orig_inflight)

    @staticmethod
    def _restore_office_cache(orig: dict) -> None:
        with office_ops._FIND_SPEC_CACHE_LOCK:
            office_ops._FIND_SPEC_CACHE.clear()
            office_ops._FIND_SPEC_CACHE.update(orig)


if __name__ == "__main__":
    unittest.main()
