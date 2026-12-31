"""Unit and integration tests for GemBridge update check (/ui) and `gembridge upgrade` CLI."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
import unittest
from typing import Any
from unittest import mock

from gateway import cli, collab_runner, collab_store, release_notes, service as svc, task_gateway, ui_bridge, updater
from gateway.routes import build_rest_routes


async def _asgi_req(
    app: Any,
    method: str,
    path: str,
    *,
    body: bytes = b"",
    headers: dict[str, str] | None = None,
    client_ip: str = "127.0.0.1",
    port: int = 18971,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    raw_headers: list[tuple[bytes, bytes]] = [(b"host", f"127.0.0.1:{port}".encode("ascii"))]
    if body:
        raw_headers.append((b"content-length", str(len(body)).encode("ascii")))
    for k, v in (headers or {}).items():
        raw_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))

    p_only = path
    qs = b""
    if "?" in path:
        p_only, qs_s = path.split("?", 1)
        qs = qs_s.encode("ascii")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": p_only,
        "raw_path": p_only.encode("ascii"),
        "query_string": qs,
        "headers": raw_headers,
        "client": (client_ip, 54321),
        "server": ("127.0.0.1", port),
    }

    sent = False

    async def _recv() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    status = 500
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def _send(msg: dict[str, Any]) -> None:
        nonlocal status
        if msg["type"] == "http.response.start":
            status = int(msg["status"])
            for hk, hv in msg.get("headers") or []:
                resp_headers[hk.decode("latin-1").lower()] = hv.decode("latin-1")
        elif msg["type"] == "http.response.body":
            chunks.append(bytes(msg.get("body") or b""))

    await app(scope, _recv, _send)
    text = b"".join(chunks).decode("utf-8", errors="replace").strip()
    data = json.loads(text) if text.startswith("{") else {}
    return status, resp_headers, data


class TestUpdaterVersionAndParsing(unittest.TestCase):
    def setUp(self) -> None:
        updater.clear_update_cache()

    def tearDown(self) -> None:
        updater.clear_update_cache()

    def test_semver_comparison_and_personal_suffix(self) -> None:
        self.assertTrue(updater.is_newer_version("0.14.1", "0.14.2"))
        self.assertTrue(updater.is_newer_version("0.14.1", "0.15.0"))
        self.assertFalse(updater.is_newer_version("0.14.1", "0.14.1"))
        self.assertFalse(updater.is_newer_version("0.14.2", "0.14.1"))

        # Personal adapter builds must NOT falsely report an update for the same base release
        self.assertFalse(updater.is_newer_version("0.14.1-personal", "0.14.1"))
        self.assertTrue(updater.is_newer_version("0.14.1-personal", "0.14.2"))

        # Stable users ignore prereleases unless explicitly allowed or already on prerelease
        self.assertFalse(updater.is_newer_version("0.14.1", "0.15.0rc1"))
        self.assertTrue(updater.is_newer_version("0.14.1", "0.15.0rc1", allow_prerelease=True))
        self.assertTrue(updater.is_newer_version("0.15.0b1", "0.15.0rc1"))
        self.assertTrue(updater.is_newer_version("0.15.0rc1", "0.15.0"))
        self.assertTrue(updater.is_newer_version("0.15.0.dev1", "0.15.0"))

        # Malformed or hostile versions are rejected fail-closed
        for bad in ("", "latest", "0.15.0; rm -rf /", "../../etc/passwd", "0.14", "1.2.3\n4.5.6"):
            self.assertIsNone(updater.normalize_pypi_version(bad), f"expected None for {bad!r}")
            self.assertFalse(updater.is_newer_version("0.14.1", bad))

    def test_validate_index_url_enforces_https_only(self) -> None:
        self.assertEqual(updater.validate_index_url("https://pypi.org/simple/"), "https://pypi.org/simple")
        self.assertIsNone(updater.validate_index_url(""))
        for bad in (
            "http://pypi.org/simple",
            "file:///tmp/index",
            "https://user:pass@pypi.example.com/simple",
            "https://pypi.org/simple\nX-Injected: 1",
        ):
            with self.assertRaises(ValueError, msg=f"expected ValueError for {bad!r}"):
                updater.validate_index_url(bad)

    def test_pypi_json_yanked_fallback_and_simple_index(self) -> None:
        yanked_payload = json.dumps(
            {
                "info": {"version": "0.16.0", "yanked": True},
                "releases": {
                    "0.14.1": [{"yanked": False}],
                    "0.15.0": [{"yanked": False}],
                    "0.16.0": [{"yanked": True}],
                    "0.17.0rc1": [{"yanked": False}],
                },
            }
        ).encode("utf-8")
        ver = updater.fetch_latest_pypi_version(
            current_version="0.14.1",
            http_get=lambda *_a, **_kw: (200, "application/json", yanked_payload),
        )
        self.assertEqual(ver, "0.15.0")

        # PEP 691 JSON simple index on custom mirror
        simple_json = json.dumps(
            {
                "files": [
                    {"filename": "gembridge-0.14.1-py3-none-any.whl", "yanked": False},
                    {"filename": "gembridge-0.15.2-py3-none-any.whl", "yanked": False},
                    {"filename": "gembridge-0.15.3-py3-none-any.whl", "yanked": True},
                ]
            }
        ).encode("utf-8")
        ver2 = updater.fetch_latest_pypi_version(
            current_version="0.14.1",
            index_url="https://mirror.example.com/simple",
            http_get=lambda url, **_kw: (
                200 if url == "https://mirror.example.com/simple/gembridge/" else 404,
                "application/vnd.pypi.simple.v1+json",
                simple_json,
            ),
        )
        self.assertEqual(ver2, "0.15.2")

        # PEP 503 HTML simple index fallback
        simple_html = b'<a href="gembridge-0.14.1.tar.gz">0.14.1</a><a href="gembridge-0.15.4-py3-none-any.whl">0.15.4</a>'
        ver3 = updater.fetch_latest_pypi_version(
            current_version="0.14.1",
            index_url="https://mirror.example.com/simple",
            http_get=lambda *_a, **_kw: (200, "text/html", simple_html),
        )
        self.assertEqual(ver3, "0.15.4")

    def test_24h_memory_and_disk_cache_plus_opt_out(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_upd_cache_") as td:
            home = Path(td)
            calls = 0

            def _fake_http(*_a: Any, **_kw: Any) -> tuple[int, str, bytes]:
                nonlocal calls
                calls += 1
                body = json.dumps({"info": {"version": "0.15.0"}}).encode("utf-8")
                return 200, "application/json", body

            # 1. Opt-out via gateway.env makes ZERO outbound HTTP calls
            (home / "gateway.env").write_text("TASK_GATEWAY_CHECK_UPDATES=0\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("TASK_GATEWAY_CHECK_UPDATES", None)
                r_off = updater.check_for_ui(current_version="0.14.1", home_dir=home, force=False, http_get=_fake_http)
                r_off_force = updater.check_for_ui(current_version="0.14.1", home_dir=home, force=True, http_get=_fake_http)
            self.assertTrue(r_off["ok"])
            self.assertFalse(r_off["enabled"])
            self.assertFalse(r_off_force["enabled"])
            self.assertEqual(calls, 0)

            # 2. Re-enable and verify 24h memory cache -> disk cache -> forced refresh
            (home / "gateway.env").write_text("TASK_GATEWAY_CHECK_UPDATES=1\n", encoding="utf-8")
            now_box = [1_700_000_000.0]
            r1 = updater.check_latest_version(
                current_version="0.14.1",
                home_dir=home,
                respect_opt_out=True,
                http_get=_fake_http,
                now_fn=lambda: now_box[0],
            )
            self.assertTrue(r1["ok"])
            self.assertTrue(r1["update_available"])
            self.assertFalse(r1["cached"])
            self.assertEqual(calls, 1)
            self.assertTrue((home / "state" / "update_check.json").is_file())

            # Second hit within 24h comes from memory cache
            now_box[0] += 600.0
            r2 = updater.check_latest_version(
                current_version="0.14.1",
                home_dir=home,
                respect_opt_out=True,
                http_get=_fake_http,
                now_fn=lambda: now_box[0],
            )
            self.assertTrue(r2["cached"])
            self.assertEqual(calls, 1)

            # Clearing memory cache still hits disk cache within 24h
            updater.clear_update_cache()
            r3 = updater.check_latest_version(
                current_version="0.14.1",
                home_dir=home,
                respect_opt_out=True,
                http_get=_fake_http,
                now_fn=lambda: now_box[0],
            )
            self.assertTrue(r3["cached"])
            self.assertEqual(calls, 1)

            # Explicit force=True bypasses cache
            r4 = updater.check_latest_version(
                current_version="0.14.1",
                home_dir=home,
                force=True,
                respect_opt_out=True,
                http_get=_fake_http,
                now_fn=lambda: now_box[0],
            )
            self.assertFalse(r4["cached"])
            self.assertEqual(calls, 2)


class TestInstallDetectionAndUpgradePlan(unittest.TestCase):
    def setUp(self) -> None:
        updater.clear_update_cache()

    def tearDown(self) -> None:
        updater.clear_update_cache()

    def test_detect_install_methods(self) -> None:
        # 1. Personal adapter
        p = updater.detect_install_method(current_version="0.14.1-personal")
        self.assertEqual(p["install_method"], "personal_adapter")
        self.assertFalse(p["can_self_upgrade"])

        # 2. Ephemeral uvx
        u_eph = updater.detect_install_method(
            current_version="0.14.1",
            executable="/home/u/.cache/uv/archive-v0/abc123/bin/python",
            package_file="/home/u/.cache/uv/archive-v0/abc123/lib/gateway/updater.py",
        )
        self.assertEqual(u_eph["install_method"], "uvx_ephemeral")
        self.assertFalse(u_eph["can_self_upgrade"])
        self.assertIn("uvx --refresh", u_eph["recommended_command"])

        # 3. Persistent uv tool
        u_tool = updater.detect_install_method(
            current_version="0.14.1",
            executable="/home/u/.local/share/uv/tools/gembridge/bin/python",
            package_file="/home/u/.local/share/uv/tools/gembridge/lib/gateway/updater.py",
            which_fn=lambda name: "/usr/local/bin/uv" if name == "uv" else None,
        )
        self.assertEqual(u_tool["install_method"], "uv_tool")
        self.assertTrue(u_tool["can_self_upgrade"])
        self.assertEqual(u_tool["upgrade_argv"], ["/usr/local/bin/uv", "tool", "upgrade", "gembridge"])

        # Pinned uv tool
        u_tool_pin = updater.detect_install_method(
            current_version="0.14.1",
            executable="/home/u/.local/share/uv/tools/gembridge/bin/python",
            package_file="/home/u/.local/share/uv/tools/gembridge/lib/gateway/updater.py",
            which_fn=lambda name: "/usr/local/bin/uv" if name == "uv" else None,
            target_version="0.15.0",
            index_url="https://pypi.org/simple",
        )
        self.assertEqual(
            u_tool_pin["upgrade_argv"],
            ["/usr/local/bin/uv", "tool", "install", "--force", "gembridge==0.15.0", "--index-url", "https://pypi.org/simple"],
        )

        # 4. pipx
        px = updater.detect_install_method(
            current_version="0.14.1",
            executable="/home/u/.local/pipx/venvs/gembridge/bin/python",
            package_file="/home/u/.local/pipx/venvs/gembridge/lib/gateway/updater.py",
            which_fn=lambda name: "/usr/local/bin/pipx" if name == "pipx" else None,
        )
        self.assertEqual(px["install_method"], "pipx")
        self.assertTrue(px["can_self_upgrade"])
        self.assertEqual(px["upgrade_argv"], ["/usr/local/bin/pipx", "upgrade", "gembridge"])

        # 5. Editable local git source checkout (this repository itself)
        src = updater.detect_install_method(current_version="0.14.1")
        self.assertEqual(src["install_method"], "editable_source")
        self.assertFalse(src["can_self_upgrade"])
        self.assertEqual(src["recommended_command"], "git pull")

        # 6. Standard pip virtualenv
        pip_i = updater.detect_install_method(
            current_version="0.14.1",
            executable="/opt/myapp/.venv/bin/python",
            package_file="/opt/myapp/.venv/lib/python3.12/site-packages/gateway/updater.py",
        )
        self.assertEqual(pip_i["install_method"], "pip_venv")
        self.assertTrue(pip_i["can_self_upgrade"])
        self.assertEqual(pip_i["upgrade_argv"], ["/opt/myapp/.venv/bin/python", "-m", "pip", "install", "--upgrade", "gembridge"])

    def test_upgrade_plan_check_dry_run_and_service_restart_lifecycle(self) -> None:
        def fake_pypi(*_a: Any, **_kw: Any) -> tuple[int, str, bytes]:
            return 200, "application/json", json.dumps({"info": {"version": "0.15.0"}}).encode("utf-8")
        uv_inst = {
            "install_method": "uv_tool",
            "can_self_upgrade": True,
            "recommended_command": "uv tool upgrade gembridge",
            "upgrade_argv": ["/usr/bin/uv", "tool", "upgrade", "gembridge"],
            "reason": "",
        }
        running_svc = {"ok": True, "installed": True, "state": "Running", "name": "LAGK-Task-Gateway"}

        with tempfile.TemporaryDirectory(prefix="gb_upg_plan_") as td:
            home = Path(td)

            # 1. --check only
            rc_chk, res_chk = updater.run_upgrade_plan(
                current_version="0.14.1",
                home_dir=home,
                check_only=True,
                http_get=fake_pypi,
                install_info=uv_inst,
            )
            self.assertEqual(rc_chk, 0)
            self.assertTrue(res_chk["update_available"])
            self.assertFalse(res_chk["upgraded"])

            # 2. --dry-run previews stop -> upgrade -> restart without executing anything
            events: list[str] = []
            rc_dry, res_dry = updater.run_upgrade_plan(
                current_version="0.14.1",
                home_dir=home,
                dry_run=True,
                http_get=fake_pypi,
                install_info=uv_inst,
                service_status_fn=lambda **_kw: running_svc,
                stop_service_fn=lambda **_kw: (events.append("stop") or {"ok": True}),
                start_service_fn=lambda **_kw: (events.append("start") or {"ok": True}),
                run_cmd_fn=lambda *_a, **_kw: (events.append("run") or subprocess.CompletedProcess([], 0, "", "")),
            )
            self.assertEqual(rc_dry, 0)
            self.assertTrue(res_dry["service_will_restart"])
            self.assertEqual(len(res_dry["steps"]), 3)
            self.assertEqual(events, [])

            # 3. Non-interactive without --yes refuses mutation cleanly
            rc_no_yes, res_no_yes = updater.run_upgrade_plan(
                current_version="0.14.1",
                home_dir=home,
                yes=False,
                as_json=True,
                http_get=fake_pypi,
                install_info=uv_inst,
                service_status_fn=lambda **_kw: running_svc,
            )
            self.assertEqual(rc_no_yes, 2)
            self.assertTrue(res_no_yes["action_required"])

            # 4. Full explicit upgrade stops running OS service, runs command, restarts service
            events.clear()
            ran_argv: list[list[str]] = []

            def _fake_run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
                events.append("run")
                ran_argv.append(list(argv))
                return subprocess.CompletedProcess(argv, 0, "Updated gembridge 0.14.1 -> 0.15.0", "")

            rc_ok, res_ok = updater.run_upgrade_plan(
                current_version="0.14.1",
                home_dir=home,
                yes=True,
                http_get=fake_pypi,
                install_info=uv_inst,
                service_status_fn=lambda **_kw: running_svc,
                stop_service_fn=lambda **_kw: (events.append("stop") or {"ok": True, "detail": "stopped"}),
                start_service_fn=lambda **_kw: (events.append("start") or {"ok": True, "detail": "started"}),
                run_cmd_fn=_fake_run,
            )
            self.assertEqual(rc_ok, 0)
            self.assertTrue(res_ok["upgraded"])
            self.assertTrue(res_ok["service_restarted"])
            self.assertEqual(events, ["stop", "run", "start"])
            self.assertEqual(ran_argv, [["/usr/bin/uv", "tool", "upgrade", "gembridge"]])

            # 5. Failed upgrade STILL restarts stopped service so gateway is never left dead
            events.clear()
            rc_fail, res_fail = updater.run_upgrade_plan(
                current_version="0.14.1",
                home_dir=home,
                yes=True,
                http_get=fake_pypi,
                install_info=uv_inst,
                service_status_fn=lambda **_kw: running_svc,
                stop_service_fn=lambda **_kw: (events.append("stop") or {"ok": True, "detail": "stopped"}),
                start_service_fn=lambda **_kw: (events.append("start") or {"ok": True, "detail": "started"}),
                run_cmd_fn=lambda argv, **_kw: (events.append("run") or subprocess.CompletedProcess(argv, 1, "", "WinError 5: Access is denied")),
            )
            self.assertEqual(rc_fail, 1)
            self.assertFalse(res_fail["upgraded"])
            self.assertTrue(res_fail["service_restarted"])
            self.assertEqual(events, ["stop", "run", "start"])

            # 6. Source checkout refuses blind PyPI overwrite with exit 2 and git pull hint
            src_inst = {
                "install_method": "editable_source",
                "can_self_upgrade": False,
                "recommended_command": "git pull",
                "upgrade_argv": None,
                "reason": "Local source checkout",
            }
            rc_src, res_src = updater.run_upgrade_plan(
                current_version="0.14.1",
                home_dir=home,
                yes=True,
                http_get=fake_pypi,
                install_info=src_inst,
            )
            self.assertEqual(rc_src, 2)
            self.assertTrue(res_src["action_required"])
            self.assertEqual(res_src["recommended_command"], "git pull")

    def test_pinned_version_verifies_before_stop_and_preserves_latest_cache(self) -> None:
        pypi_releases = json.dumps(
            {
                "info": {"version": "0.15.0", "yanked": False},
                "releases": {
                    "0.14.0": [{"filename": "gembridge-0.14.0-py3-none-any.whl", "yanked": False}],
                    "0.14.1": [{"filename": "gembridge-0.14.1-py3-none-any.whl", "yanked": False}],
                    "0.14.8": [{"filename": "gembridge-0.14.8-py3-none-any.whl", "yanked": True}],
                    "0.15.0": [{"filename": "gembridge-0.15.0-py3-none-any.whl", "yanked": False}],
                },
            }
        ).encode("utf-8")
        def fake_pypi(*_a: Any, **_kw: Any) -> tuple[int, str, bytes]:
            return 200, "application/json", pypi_releases
        uv_inst = {
            "install_method": "uv_tool",
            "can_self_upgrade": True,
            "recommended_command": "uv tool install --force gembridge==0.14.0",
            "upgrade_argv": ["/usr/bin/uv", "tool", "install", "--force", "gembridge==0.14.0"],
            "reason": "",
        }
        running_svc = {"ok": True, "installed": True, "state": "Running", "name": "LAGK-Task-Gateway"}

        # Tighten is_service_running: static systemd/launchd 'loaded' must NOT be treated as active
        self.assertFalse(svc.is_service_running({"installed": True, "state": "loaded"}))
        self.assertFalse(svc.is_service_running({"installed": True, "state": "inactive (enabled)"}))
        self.assertTrue(svc.is_service_running({"installed": True, "state": "Running"}))
        self.assertTrue(svc.is_service_running({"installed": True, "state": "active (enabled)"}))

        with tempfile.TemporaryDirectory(prefix="gb_pin_guard_") as td:
            home = Path(td)
            cache_file = home / "state" / "update_check.json"
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(
                json.dumps({"package": "gembridge", "latest_version": "0.15.0", "checked_at": 1_700_000_000.0}),
                encoding="utf-8",
            )

            # 1. Missing version (0.14.9) fails BEFORE stopping the running service
            events: list[str] = []
            rc_miss, res_miss = updater.run_upgrade_plan(
                current_version="0.14.1",
                home_dir=home,
                yes=True,
                target_version="0.14.9",
                http_get=fake_pypi,
                install_info=uv_inst,
                service_status_fn=lambda **_kw: running_svc,
                stop_service_fn=lambda **_kw: (events.append("stop") or {"ok": True}),
                start_service_fn=lambda **_kw: (events.append("start") or {"ok": True}),
                run_cmd_fn=lambda argv, **_kw: (events.append("run") or subprocess.CompletedProcess(argv, 0, "", "")),
            )
            self.assertEqual(rc_miss, 1)
            self.assertIn("not found", res_miss["error"].lower())
            self.assertEqual(events, [])

            # 2. Yanked version (0.14.8) also fails BEFORE stopping the running service
            rc_yank, res_yank = updater.run_upgrade_plan(
                current_version="0.14.1",
                home_dir=home,
                yes=True,
                target_version="0.14.8",
                http_get=fake_pypi,
                install_info=uv_inst,
                service_status_fn=lambda **_kw: running_svc,
                stop_service_fn=lambda **_kw: (events.append("stop") or {"ok": True}),
                start_service_fn=lambda **_kw: (events.append("start") or {"ok": True}),
                run_cmd_fn=lambda argv, **_kw: (events.append("run") or subprocess.CompletedProcess(argv, 0, "", "")),
            )
            self.assertEqual(rc_yank, 1)
            self.assertIn("yanked", res_yank["error"].lower())
            self.assertEqual(events, [])

            # 3. Valid rollback pin (0.14.0) succeeds WITHOUT overwriting latest_version=0.15.0 in update_check.json
            rc_pin, res_pin = updater.run_upgrade_plan(
                current_version="0.14.1",
                home_dir=home,
                yes=True,
                target_version="0.14.0",
                http_get=fake_pypi,
                install_info=uv_inst,
                service_status_fn=lambda **_kw: running_svc,
                stop_service_fn=lambda **_kw: (events.append("stop") or {"ok": True, "detail": "stopped"}),
                start_service_fn=lambda **_kw: (events.append("start") or {"ok": True, "detail": "started"}),
                run_cmd_fn=lambda argv, **_kw: (events.append("run") or subprocess.CompletedProcess(argv, 0, "ok", "")),
            )
            self.assertEqual(rc_pin, 0)
            self.assertTrue(res_pin["upgraded"])
            self.assertEqual(events, ["stop", "run", "start"])
            cached_after = json.loads(cache_file.read_text(encoding="utf-8"))
            self.assertEqual(cached_after["latest_version"], "0.15.0")

    def test_collab_indent_alignment_verify_criteria_and_readonly_reply(self) -> None:
        # 1. Fuzzy SEARCH/REPLACE preserves outer indentation across both drift modes
        src_py = (
            "class Demo:\n"
            "    def compute(self, x):\n"
            "        if x > 0:\n"
            "            return x + 1\n"
            "        return 0\n"
        )
        # Case A: model dropped 4-space outer indent on BOTH SEARCH and REPLACE
        out_a, ok_a = collab_runner._apply_search_replace_hunk(
            src_py,
            ["def compute(self, x):", "    if x > 0:", "        return x + 1"],
            ["def compute(self, x):", "    if x > 0:", "        return x + 2"],
        )
        self.assertTrue(ok_a)
        compile(out_a, "<case_a>", "exec")
        self.assertIn("            return x + 2\n", out_a)

        # Case B: model kept SEARCH indent (trailing space drift) but dropped REPLACE outer indent
        out_b, ok_b = collab_runner._apply_search_replace_hunk(
            src_py,
            ["        if x > 0:   ", "            return x + 1"],
            ["if x > 0:", "    return x * 10"],
        )
        self.assertTrue(ok_b)
        compile(out_b, "<case_b>", "exec")
        self.assertIn("        if x > 0:\n            return x * 10\n", out_b)

        # Case C: model dropped SEARCH indent, kept REPLACE already aligned (must NOT double-indent!)
        out_c, ok_c = collab_runner._apply_search_replace_hunk(
            src_py,
            ["if x > 0:", "    return x + 1"],
            ["        if x > 0:", "            return x + 9"],
        )
        self.assertTrue(ok_c)
        compile(out_c, "<case_c>", "exec")
        self.assertIn("        if x > 0:\n            return x + 9\n", out_c)

        # 2. submit_for_review MUST NOT mark criteria passed=True when verify_exit_code != 0
        with tempfile.TemporaryDirectory(prefix="gb_crit_verify_") as td:
            root = Path(td).resolve()
            ws = root / "repo"
            home = root / "home"
            ws.mkdir()
            home.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=str(ws), check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(ws), check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(ws), check=True)
            (ws / "app.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=str(ws), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(ws), check=True)

            store = collab_store.CollabStore(home / "state" / "collab.db")
            try:
                batch = store.dag.create_batch_with_tasks(
                    home_dir=home,
                    workspace_root=ws,
                    extra_mounts=(),
                    title="Verify criteria honesty",
                    tasks=[
                        {
                            "id": "t1",
                            "title": "Fix app.py",
                            "criteria": ["Code compiles", "Built-in verify passes"],
                            "assigned_agent": "local-worker",
                            "verify_cmd": f'"{sys.executable}" -c "import app; assert app.ok() == 2"',
                        }
                    ],
                )
                tid = batch["tasks"][0]["task_id"]
                claimed = store.dag.claim_task(home_dir=home, task_id=tid, worker_agent="local-worker")
                wt_path = Path(claimed["task"]["worktree_path"])
                # Broken edit -> verify_cmd exits 1
                (wt_path / "app.py").write_text("def ok():\n    return 999\n", encoding="utf-8")
                store.dag.run_task_verification(home_dir=home, task_id=tid)
                sub_fail = store.dag.submit_for_review(home_dir=home, task_id=tid, summary="attempted fix")
                self.assertEqual(sub_fail["task"]["verify_exit_code"], 1)
                self.assertTrue(all(not c["passed"] for c in sub_fail["task"]["criteria"]))

                # Fixed edit -> verify_cmd exits 0 -> criteria flip to passed=True
                (wt_path / "app.py").write_text("def ok():\n    return 2\n", encoding="utf-8")
                store.dag.run_task_verification(home_dir=home, task_id=tid)
                sub_ok = store.dag.submit_for_review(home_dir=home, task_id=tid, summary="verified fix")
                self.assertEqual(sub_ok["task"]["verify_exit_code"], 0)
                self.assertTrue(all(c["passed"] for c in sub_ok["task"]["criteria"]))
            finally:
                store.close()

        # 3. Read-only analysis reply (no patch blocks) is persisted to agent-reply.md & task.summary
        with tempfile.TemporaryDirectory(prefix="gb_ro_reply_") as td:
            root = Path(td).resolve()
            ws = root / "repo"
            home = root / "home"
            ws.mkdir()
            home.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=str(ws), check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(ws), check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(ws), check=True)
            (ws / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=str(ws), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(ws), check=True)

            fake_srv = root / "fake_ro_mcp.py"
            fake_srv.write_text(
                "import json, sys\n"
                "for line in sys.stdin:\n"
                "    msg = json.loads(line)\n"
                "    mid = msg.get('id')\n"
                "    method = msg.get('method')\n"
                "    if method == 'initialize':\n"
                "        resp = {'jsonrpc': '2.0', 'id': mid, 'result': {'protocolVersion': '2025-03-26', 'capabilities': {}}}\n"
                "    elif method == 'tools/call':\n"
                "        resp = {'jsonrpc': '2.0', 'id': mid, 'result': {'content': [{'type': 'text', 'text': json.dumps({'reply': 'Diagnostic finding: missing .gitignore rule for build artifacts.', 'account': 'diag-1'})}]}}\n"
                "    else:\n"
                "        continue\n"
                "    sys.stdout.write(json.dumps(resp) + '\\n')\n"
                "    sys.stdout.flush()\n",
                encoding="utf-8",
            )
            (home / "collab_workers.json").write_text(
                json.dumps(
                    {
                        "workers": [
                            {
                                "id": "diag-web",
                                "label": "Diagnostic Web Worker",
                                "command": sys.executable,
                                "args": [str(fake_srv)],
                                "tool": "ask",
                                "prompt_arg": "prompt",
                                "reply_field": "reply",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            store = collab_store.CollabStore(home / "state" / "collab.db")
            try:
                batch = store.dag.create_batch_with_tasks(
                    home_dir=home,
                    workspace_root=ws,
                    extra_mounts=(),
                    title="Read-only project review",
                    tasks=[{"id": "t1", "title": "Inspect project issues", "assigned_agent": "diag-web"}],
                )
                tid = batch["tasks"][0]["task_id"]
                runner = collab_runner.CollabAutoRunner()
                runner.start_task_run(dag_mgr=store.dag, home_dir=home, task_id=tid)
                for _ in range(200):
                    snap = runner.get_run_snapshot(tid, include_output=False)
                    if snap and snap["status"] in ("succeeded", "failed", "stopped"):
                        break
                    time.sleep(0.08)
                det = store.dag.get_task_detail(tid, home_dir=home)["task"]
                self.assertIn("Diagnostic finding: missing .gitignore rule", det["summary"])
                self.assertNotIn("[Self-Heal]", det["summary"])
                handoff_names = {f["name"] for f in (det.get("evidence") or {}).get("handoff_files") or []}
                self.assertIn("agent-reply.md", handoff_names)
            finally:
                store.close()

    def test_cli_parser_supports_upgrade_flags(self) -> None:
        parser = cli._build_parser()
        args = parser.parse_args(
            [
                "upgrade",
                "--check",
                "--dry-run",
                "--yes",
                "--version",
                "0.15.0",
                "--index-url",
                "https://pypi.org/simple",
                "--no-restart",
                "--json",
            ]
        )
        self.assertEqual(args.cmd, "upgrade")
        self.assertTrue(args.check)
        self.assertTrue(args.dry_run)
        self.assertTrue(args.yes)
        self.assertEqual(args.version, "0.15.0")
        self.assertEqual(args.index_url, "https://pypi.org/simple")
        self.assertTrue(args.no_restart)
        self.assertTrue(args.json)

        args_skip = parser.parse_args(["upgrade", "--skip", "0.14.2", "--notify-level", "minor"])
        self.assertEqual(args_skip.skip, "0.14.2")
        self.assertEqual(args_skip.notify_level, "minor")
        args_skip_latest = parser.parse_args(["upgrade", "--skip"])
        self.assertEqual(args_skip_latest.skip, "__LATEST__")
        args_unskip = parser.parse_args(["upgrade", "--unskip"])
        self.assertTrue(args_unskip.unskip)

    def test_resolve_tunnel_mode_never_hijacks_live_funnel_or_explicit_public_url(self) -> None:
        # 1. Explicit --public-url (even a .ts.net origin) implies --tunnel none
        self.assertEqual(
            cli._resolve_tunnel_mode(
                "auto",
                configured_public_url="https://demo.tailnet.ts.net",
                explicit_public_url=True,
                target_port=18794,
            ),
            "none",
        )
        # 2. Under --tunnel auto, refuse to hijack an active Tailscale Funnel on live port 8787
        with (
            mock.patch.object(cli, "_is_tailscale_funnel_available", return_value=True),
            mock.patch.object(cli, "_detect_active_funnel_port", return_value=8787),
            mock.patch.object(cli, "_probe_port_state", return_value="gembridge"),
            mock.patch.object(cli.shutil, "which", return_value=None),
        ):
            self.assertEqual(cli._resolve_tunnel_mode("auto", target_port=18794), "none")
            # Same port reuses Funnel cleanly
            self.assertEqual(cli._resolve_tunnel_mode("auto", target_port=8787), "funnel")
            # Explicit --tunnel funnel still overrides intentionally
            self.assertEqual(cli._resolve_tunnel_mode("funnel", target_port=18794), "funnel")

    def test_whats_new_skip_version_and_notify_level_filtering(self) -> None:
        # 1. Markdown highlight extraction strips code blocks, links, install sections, and em-dashes
        md_body = (
            "## What's New\n"
            "- **Update Badge**: Non-intrusive [PyPI check](https://pypi.org) \u2014 zero silent execution.\n"
            "- Added `gembridge upgrade --skip` and notify-level filtering.\n"
            "## Upgrade\n"
            "- `pip install -U gembridge`\n"
            "```bash\nuvx --refresh gembridge up\n```\n"
        )
        items = release_notes.parse_markdown_highlights(md_body)
        self.assertEqual(len(items), 2)
        self.assertIn("Update Badge: Non-intrusive PyPI check", items[0])
        self.assertNotIn("\u2014", items[0])
        self.assertIn("gembridge upgrade --skip", items[1])

        # 2. Local packaged highlights work offline and handle '-personal' suffix
        local_i18n = release_notes.get_local_release_notes_i18n("0.14.1-personal")
        self.assertTrue(local_i18n.get("en"))
        self.assertTrue(local_i18n.get("zh"))

        # 3. Notify level & skip-version semantics
        self.assertTrue(updater.is_filtered_by_level("0.14.1", "0.14.2", "minor"))
        self.assertTrue(updater.is_filtered_by_level("0.14.1-personal", "0.14.2", "minor"))
        self.assertFalse(updater.is_filtered_by_level("0.14.1", "0.15.0", "minor"))
        self.assertFalse(updater.is_filtered_by_level("0.14.1", "1.0.0", "minor"))
        self.assertFalse(updater.is_filtered_by_level("0.14.1", "0.14.2", "all"))

        self.assertTrue(updater.is_version_skipped("0.14.2", "0.14.2"))
        self.assertFalse(updater.is_version_skipped("0.14.3", "0.14.2"))

        # 4. End-to-end check_latest_version with mocked PyPI + GitHub Release notes + persistence
        with tempfile.TemporaryDirectory(prefix="gb_wn_prefs_") as td:
            home = Path(td)
            gh_notes_payload = json.dumps({"body": md_body}).encode("utf-8")

            def _pypi_patch(*_a: Any, **_kw: Any) -> tuple[int, str, bytes]:
                return 200, "application/json", json.dumps({"info": {"version": "0.14.2"}}).encode("utf-8")

            def _gh_notes(*_a: Any, **_kw: Any) -> tuple[int, str, bytes]:
                return 200, "application/json", gh_notes_payload

            r1 = updater.check_latest_version(
                current_version="0.14.1",
                home_dir=home,
                http_get=_pypi_patch,
                notes_http_get=_gh_notes,
            )
            self.assertTrue(r1["badge_visible"])
            self.assertEqual(r1["whats_new_source"], "remote")
            self.assertEqual(r1["whats_new_version"], "0.14.2")
            self.assertEqual(len(r1["whats_new"]), 2)

            # Skip v0.14.2 -> badge hides immediately while preserving cached release_notes
            updater.update_preferences(home_dir=home, skip_version="0.14.2")
            r2 = updater.check_latest_version(current_version="0.14.1", home_dir=home, http_get=_pypi_patch)
            self.assertTrue(r2["is_skipped"])
            self.assertFalse(r2["badge_visible"])
            self.assertEqual(len(r2["whats_new"]), 2)

            # Newer patch v0.14.3 wakes up badge even when v0.14.2 was skipped
            def _pypi_0143(*_a: Any, **_kw: Any) -> tuple[int, str, bytes]:
                return 200, "application/json", json.dumps({"info": {"version": "0.14.3"}}).encode("utf-8")

            r3 = updater.check_latest_version(current_version="0.14.1", home_dir=home, force=True, http_get=_pypi_0143)
            self.assertFalse(r3["is_skipped"])
            self.assertTrue(r3["badge_visible"])

            # Switching notify_level='minor' mutes v0.14.3 patch, but v0.15.0 minor still triggers badge!
            updater.update_preferences(home_dir=home, skip_version="", notify_level="minor")
            r4 = updater.check_latest_version(current_version="0.14.1", home_dir=home, http_get=_pypi_0143)
            self.assertTrue(r4["filtered_by_level"])
            self.assertFalse(r4["badge_visible"])

            def _pypi_0150(*_a: Any, **_kw: Any) -> tuple[int, str, bytes]:
                return 200, "application/json", json.dumps({"info": {"version": "0.15.0"}}).encode("utf-8")

            r5 = updater.check_latest_version(current_version="0.14.1", home_dir=home, force=True, http_get=_pypi_0150)
            self.assertFalse(r5["filtered_by_level"])
            self.assertTrue(r5["badge_visible"])


class TestLocalUiUpdateCheckEndpoint(unittest.TestCase):
    def setUp(self) -> None:
        updater.clear_update_cache()

    def tearDown(self) -> None:
        updater.clear_update_cache()

    def test_loopback_isolation_csrf_opt_out_and_route_invariant(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_ui_upd_") as td:
            root = Path(td).resolve()
            ws = root / "ws"
            home = root / "home"
            ws.mkdir()
            home.mkdir()
            tok = "upd_" + secrets.token_hex(24)

            app = task_gateway.create_app(
                home_dir=home,
                env_overrides={
                    "TASK_GATEWAY_TOKEN": tok,
                    "TASK_GATEWAY_WORKSPACE_ROOT": str(ws),
                    "TASK_GATEWAY_PORT": "18971",
                    "TASK_GATEWAY_CHECK_UPDATES": "0",
                },
            )
            ctx = app.state.ctx
            try:
                # 1. Exact 46 REST routes / 44 handlers preserved
                routes, handlers = build_rest_routes(ctx)
                self.assertEqual(len(routes), 46)
                self.assertEqual(len(handlers), 44)

                csrf = ui_bridge._extract_local_ui_csrf(app.routes)
                self.assertTrue(csrf)

                async def _run() -> None:
                    # 2. Proxied request to GET & POST /_local/api/update-check MUST return 404
                    st_p1, _, _ = await _asgi_req(
                        app,
                        "GET",
                        "/_local/api/update-check",
                        headers={"X-Forwarded-For": "203.0.113.9"},
                    )
                    st_p2, _, _ = await _asgi_req(
                        app,
                        "POST",
                        "/_local/api/update-check",
                        body=b"{}",
                        headers={"X-Forwarded-For": "203.0.113.9"},
                    )
                    self.assertEqual(st_p1, 404)
                    self.assertEqual(st_p2, 404)

                    # 3. POST without CSRF or Bearer MUST return 403
                    st_no_csrf, _, _ = await _asgi_req(
                        app,
                        "POST",
                        "/_local/api/update-check",
                        body=b"{}",
                    )
                    self.assertEqual(st_no_csrf, 403)

                    # 4. Opt-out TASK_GATEWAY_CHECK_UPDATES=0 makes zero HTTP calls on both GET and POST
                    with mock.patch.object(updater, "_read_bounded_http", side_effect=AssertionError("must not call PyPI when disabled")):
                        st_g, hdr_g, d_g = await _asgi_req(app, "GET", "/_local/api/update-check")
                        self.assertEqual(st_g, 200)
                        self.assertEqual(hdr_g.get("cache-control"), "no-store")
                        self.assertTrue(d_g["ok"])
                        self.assertFalse(d_g["enabled"])
                        self.assertFalse(d_g["update_available"])

                        st_post, _, d_post = await _asgi_req(
                            app,
                            "POST",
                            "/_local/api/update-check",
                            body=b"{}",
                            headers={
                                "Origin": "http://127.0.0.1:18971",
                                "X-GemBridge-UI-CSRF": csrf,
                            },
                        )
                        self.assertEqual(st_post, 200)
                        self.assertFalse(d_post["enabled"])

                    # 5. Re-enable checks and verify mocked PyPI update response + GitHub notes + preferences
                    ctx.check_updates = True
                    fake_resp = (200, "application/json", json.dumps({"info": {"version": "9.9.9"}}).encode("utf-8"))
                    fake_gh = (200, "application/json", json.dumps({"body": "- Highlight A\n- Highlight B\n"}).encode("utf-8"))
                    with (
                        mock.patch.dict(os.environ, {"TASK_GATEWAY_CHECK_UPDATES": "1"}),
                        mock.patch.object(updater, "_read_bounded_http", return_value=fake_resp) as m_http,
                        mock.patch.object(updater, "_fetch_github_release_http", return_value=fake_gh),
                    ):
                        st_ok, _, d_ok = await _asgi_req(app, "GET", "/_local/api/update-check")
                        self.assertEqual(st_ok, 200)
                        self.assertTrue(d_ok["ok"])
                        self.assertTrue(d_ok["enabled"])
                        self.assertEqual(d_ok["latest_version"], "9.9.9")
                        self.assertTrue(d_ok["update_available"])
                        self.assertTrue(d_ok["badge_visible"])
                        self.assertEqual(d_ok["whats_new"], ["Highlight A", "Highlight B"])
                        self.assertEqual(d_ok["release_url"], "https://github.com/mingzi206-gh/GemBridge/releases/tag/v9.9.9")
                        self.assertGreaterEqual(len(d_ok["commands"]), 3)
                        self.assertEqual(m_http.call_count, 1)

                        # Subsequent GET hits 24h cache without extra PyPI call
                        st_ok2, _, d_ok2 = await _asgi_req(app, "GET", "/_local/api/update-check")
                        self.assertEqual(st_ok2, 200)
                        self.assertTrue(d_ok2["cached"])
                        self.assertEqual(m_http.call_count, 1)

                        # POST preference-only update (skip_version + notify_level) makes ZERO extra PyPI calls
                        csrf_headers = {
                            "Origin": "http://127.0.0.1:18971",
                            "X-GemBridge-UI-CSRF": csrf,
                        }
                        st_pref, _, d_pref = await _asgi_req(
                            app,
                            "POST",
                            "/_local/api/update-check",
                            body=json.dumps({"skip_version": "9.9.9", "notify_level": "minor"}).encode("utf-8"),
                            headers=csrf_headers,
                        )
                        self.assertEqual(st_pref, 200)
                        self.assertTrue(d_pref["is_skipped"])
                        self.assertEqual(d_pref["notify_level"], "minor")
                        self.assertFalse(d_pref["badge_visible"])
                        self.assertEqual(m_http.call_count, 1)

                        # Invalid notify_level returns 400
                        st_bad, _, _ = await _asgi_req(
                            app,
                            "POST",
                            "/_local/api/update-check",
                            body=json.dumps({"notify_level": "invalid"}).encode("utf-8"),
                            headers=csrf_headers,
                        )
                        self.assertEqual(st_bad, 400)

                        # POST empty body with valid CSRF forces fresh PyPI call while preserving saved preferences
                        st_force, _, d_force = await _asgi_req(
                            app,
                            "POST",
                            "/_local/api/update-check",
                            body=b"{}",
                            headers=csrf_headers,
                        )
                        self.assertEqual(st_force, 200)
                        self.assertFalse(d_force["cached"])
                        self.assertTrue(d_force["is_skipped"])
                        self.assertEqual(d_force["notify_level"], "minor")
                        self.assertEqual(m_http.call_count, 2)

                asyncio.run(_run())
            finally:
                ctx.notify_hub.close_all()
                ctx.procs.close_all()
                if ctx.memory is not None:
                    ctx.memory.close()
                if ctx.collab is not None:
                    ctx.collab.close()
                ctx.close_loggers()


if __name__ == "__main__":
    unittest.main()
