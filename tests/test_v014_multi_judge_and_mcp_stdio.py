#!/usr/bin/env python3
"""
Tests for GemBridge v0.14.0 upgrades:
1. Multi-Judge Parallel Cross-Review Panel (lane dedup, conservative aggregation,
   concurrent execution, SQLite persistence, cockpit prefs).
2. Ultra-thin local IDE stdio MCP bridge (`gateway/mcp_stdio.py`), SEP-1865
   Antigravity MCP App (`ui://gembridge/collab.html`), and idempotent multi-IDE
   `gembridge mcp setup` installer.
3. Antigravity `plugins/` MCP & skill discovery respecting `config.json` and
   `plugin.json` disabled states, `mcp.json` fallback, and direct + nested `SKILL.md`.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

from gateway import collab_dag, collab_runner, collab_store, config as cfg, context_substrate, mcp_discovery, mcp_stdio


class TestMultiJudgePanel(unittest.TestCase):
    def test_select_independent_reviewers_dedupes_worker_and_accounts(self) -> None:
        fake_clis = {
            "codex": "/bin/codex",
            "claude-code": "/bin/claude",
            "gemini-cli": "/bin/gemini",
        }
        fake_custom = [
            {
                "engine": "web-alpha",
                "label": "Web Alpha",
                "installed": True,
                "binary_path": "mcp://web/ask",
                "fixed_args": {"account": "acct1"},
            },
            {
                "engine": "web-alpha-dup",
                "label": "Web Alpha Dup",
                "installed": True,
                "binary_path": "mcp://web/ask",
                "fixed_args": {"account": "acct1"},
            },
            {
                "engine": "web-beta",
                "label": "Web Beta",
                "installed": True,
                "binary_path": "mcp://web/ask",
                "fixed_args": {"account": "acct2"},
            },
        ]
        with mock.patch.object(
            collab_runner, "_find_cli_binary", side_effect=lambda eng: fake_clis.get(eng, "")
        ), mock.patch.object(
            collab_runner, "load_custom_mcp_workers", return_value=fake_custom
        ):
            picked = collab_runner.select_independent_reviewers(
                "codex",
                panel_size=3,
                worker_account="acct1",
            )
        engines = [p[0] for p in picked]
        self.assertEqual(len(picked), 3)
        self.assertNotIn("codex", engines)
        # acct1 custom lanes must be excluded because worker_account == acct1
        self.assertNotIn("web-alpha", engines)
        self.assertNotIn("web-alpha-dup", engines)
        self.assertIn("web-beta", engines)
        self.assertTrue(all(p[3] is True for p in picked))

    def test_aggregate_panel_reviews_unanimous_and_split(self) -> None:
        unanimous = collab_runner._aggregate_panel_reviews(
            [
                {
                    "reviewer": "claude-code",
                    "reviewer_label": "Claude Code",
                    "verdict": "safe",
                    "cross_checked": True,
                    "headline": "Looks clean and tests pass",
                    "what_changed": ["Updated timeout value"],
                    "risks": [],
                    "fix_prompt": "",
                },
                {
                    "reviewer": "gemini-cli",
                    "reviewer_label": "Gemini CLI",
                    "verdict": "safe",
                    "cross_checked": True,
                    "headline": "No regressions spotted",
                    "what_changed": ["Updated timeout value", "Added unit test"],
                    "risks": [],
                    "fix_prompt": "",
                },
            ],
            coder_engine="codex",
            lang="en",
        )
        self.assertEqual(unanimous["verdict"], "safe")
        self.assertEqual(unanimous["consensus"], "unanimous")
        self.assertEqual(unanimous["panel_size"], 2)
        self.assertEqual(unanimous["disagreements"], [])
        self.assertEqual(len(unanimous["panel"]), 2)

        split = collab_runner._aggregate_panel_reviews(
            [
                {
                    "reviewer": "claude-code",
                    "reviewer_label": "Claude Code",
                    "verdict": "safe",
                    "cross_checked": True,
                    "headline": "Seems fine",
                    "what_changed": ["Changed parser"],
                    "risks": [],
                    "fix_prompt": "",
                },
                {
                    "reviewer": "gemini-cli",
                    "reviewer_label": "Gemini CLI",
                    "verdict": "reject",
                    "cross_checked": True,
                    "headline": "Null pointer crash on empty input",
                    "what_changed": ["Changed parser"],
                    "risks": ["Empty payload crashes handler"],
                    "fix_prompt": "Guard empty input before indexing",
                },
            ],
            coder_engine="codex",
            lang="en",
        )
        self.assertEqual(split["verdict"], "reject")
        self.assertEqual(split["consensus"], "split")
        self.assertEqual(len(split["disagreements"]), 2)
        self.assertIn("Guard empty input", split["fix_prompt"])

    def test_parallel_panel_run_persists_to_collab_dag(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="gb_panel_"))
        try:
            home_dir = tmp / "home"
            repo_dir = tmp / "repo"
            home_dir.mkdir(parents=True, exist_ok=True)
            repo_dir.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
            (repo_dir / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir, check=True)

            store = collab_store.CollabStore(home_dir / "state" / "collab.db")
            dag_mgr = store.dag
            prefs = dag_mgr.update_cockpit_prefs(
                home_dir=home_dir,
                workspace_root=repo_dir,
                review_panel_size=2,
            )
            self.assertEqual(prefs["review_panel_size"], 2)
            # Clamp bounds check
            prefs_hi = dag_mgr.update_cockpit_prefs(
                home_dir=home_dir,
                workspace_root=repo_dir,
                review_panel_size=99,
            )
            self.assertEqual(prefs_hi["review_panel_size"], 3)

            plan = dag_mgr.create_batch_with_tasks(
                home_dir=home_dir,
                workspace_root=repo_dir,
                title="Panel Test",
                repo_hint=str(repo_dir),
                tasks=[{"title": "Bump value", "goal": "Change VALUE to 2", "assigned_agent": "codex"}],
            )
            tid = plan["tasks"][0]["task_id"]
            claimed = dag_mgr.claim_task(home_dir=home_dir, task_id=tid, worker_agent="codex")
            wt_path = Path(claimed["task"]["worktree_path"])
            (wt_path / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            dag_mgr.submit_for_review(home_dir=home_dir, task_id=tid, summary="Updated VALUE", actor="codex")

            seen_judges: list[str] = []

            def fake_invoke_single_judge(
                *,
                tid: str,
                home_dir: Path,
                prompt_text: str,
                judge_eng: str,
                bin_path: str,
                custom_spec: dict | None,
                judge_label: str,
                cross_ok: bool,
                timeout_sec: float,
            ) -> dict:
                seen_judges.append(judge_eng)
                if judge_eng == "claude-code":
                    return {
                        "reviewer": judge_eng,
                        "reviewer_label": judge_label,
                        "cross_checked": cross_ok,
                        "verdict": "safe",
                        "headline": "Clean change",
                        "what_changed": ["VALUE bumped to 2"],
                        "risks": [],
                        "fix_prompt": "",
                        "elapsed_sec": 0.2,
                    }
                return {
                    "reviewer": judge_eng,
                    "reviewer_label": judge_label,
                    "cross_checked": cross_ok,
                    "verdict": "caution",
                    "headline": "Add unit test for VALUE",
                    "what_changed": ["VALUE bumped to 2"],
                    "risks": ["Missing assertion"],
                    "fix_prompt": "Add test verifying VALUE == 2",
                    "elapsed_sec": 0.3,
                }

            runner = collab_runner.CollabAutoRunner()
            fake_clis = {"codex": "/bin/codex", "claude-code": "/bin/claude", "gemini-cli": "/bin/gemini"}
            with mock.patch.object(
                collab_runner, "_find_cli_binary", side_effect=lambda eng: fake_clis.get(eng, "")
            ), mock.patch.object(
                collab_runner, "load_custom_mcp_workers", return_value=[]
            ), mock.patch.object(
                runner, "_invoke_single_judge", side_effect=fake_invoke_single_judge
            ):
                res = runner.run_ai_review(
                    dag_mgr=dag_mgr,
                    home_dir=home_dir,
                    task_id=tid,
                    panel_size=2,
                    lang="en",
                )
            self.assertEqual(set(seen_judges), {"claude-code", "gemini-cli"})
            ai_rev = res["task"]["evidence"]["ai_review"]
            self.assertEqual(ai_rev["verdict"], "caution")
            self.assertEqual(ai_rev["panel_size"], 2)
            self.assertEqual(ai_rev["consensus"], "split")
            self.assertEqual(len(ai_rev["panel"]), 2)
            self.assertEqual(len(ai_rev["disagreements"]), 2)

            # Re-read from SQLite to confirm persistence + verify mcp_stdio offline SQLite snapshot reads it!
            reloaded = dag_mgr.get_task_detail(tid, home_dir=home_dir)["task"]["evidence"]["ai_review"]
            self.assertEqual(reloaded["consensus"], "split")
            self.assertEqual(len(reloaded["panel"]), 2)

            offline_snap = mcp_stdio._read_offline_collab_snapshot(home_dir)
            self.assertEqual(len(offline_snap["all_tasks"]), 1)
            compact = mcp_stdio._compact_task_for_app(offline_snap["all_tasks"][0])
            self.assertEqual(compact["ai_review"]["consensus"], "split")
            self.assertEqual(len(compact["ai_review"]["panel"]), 2)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestMcpStdioAndApp(unittest.TestCase):
    def test_stdio_ide_preset_fail_closed_and_sep1865_app(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="gb_stdio_"))
        try:
            home_dir = tmp / "home"
            home_dir.mkdir(parents=True, exist_ok=True)
            # Pick a guaranteed-unused local port so offline fallback path is deterministic
            reqs = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {"jsonrpc": "2.0", "id": 3, "method": "resources/list", "params": {}},
                {"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": mcp_stdio.APP_RESOURCE_URI}},
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "shell_exec", "arguments": {"command": "echo hi"}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {"name": "gembridge_cockpit", "arguments": {}},
                },
            ]
            in_buf = io.BytesIO(("\n".join(json.dumps(r) for r in reqs) + "\n").encode("utf-8"))
            out_buf = io.BytesIO()

            with mock.patch.object(
                mcp_stdio.StdioMcpBridge,
                "_loopback_mcp_request",
                return_value=(None, "offline"),
            ), mock.patch.object(
                mcp_stdio.StdioMcpBridge,
                "_loopback_local_api",
                return_value=(None, "offline"),
            ):
                rc = mcp_stdio.run_stdio_bridge(
                    preset="ide",
                    home_dir=home_dir,
                    port=19991,
                    enable_app=True,
                    in_stream=in_buf,
                    out_stream=out_buf,
                )
            self.assertEqual(rc, 0)
            lines = [json.loads(ln) for ln in out_buf.getvalue().decode("utf-8").splitlines() if ln.strip()]
            by_id = {m["id"]: m for m in lines}

            # 1. initialize advertises resources & tools
            init_res = by_id[1]["result"]
            self.assertIn("resources", init_res["capabilities"])
            self.assertIn("tools", init_res["capabilities"])

            # 2. tools/list has preset tools + status/control + opt-in SEP-1865 gembridge_cockpit, no shell_exec / files_write / mcp_hub_*
            tools = {t["name"]: t for t in by_id[2]["result"]["tools"]}
            self.assertIn("collab_board", tools)
            self.assertIn("memory_manage", tools)
            self.assertIn("gembridge_status", tools)
            self.assertIn("gembridge_control", tools)
            self.assertNotIn("mcp_hub_search", tools)
            self.assertIn("gembridge_cockpit", tools)
            self.assertIn("gembridge_cockpit_action", tools)
            self.assertNotIn("shell_exec", tools)
            self.assertNotIn("files_write", tools)

            cockpit_meta = tools["gembridge_cockpit"]["_meta"]
            self.assertEqual(cockpit_meta["ui"]["resourceUri"], mcp_stdio.APP_RESOURCE_URI)
            self.assertEqual(cockpit_meta["ui/resourceUri"], mcp_stdio.APP_RESOURCE_URI)
            ep_types = [e["type"] for e in cockpit_meta["com.google.antigravity/ui"]["entrypoints"]]
            self.assertEqual(ep_types, ["aux_pane", "global"])
            self.assertEqual(tools["gembridge_cockpit_action"]["_meta"]["ui"]["visibility"], ["app"])

            # 3. resources/list + resources/read serve self-contained MCP App HTML
            res_list = by_id[3]["result"]["resources"]
            self.assertEqual(len(res_list), 1)
            self.assertEqual(res_list[0]["uri"], mcp_stdio.APP_RESOURCE_URI)
            self.assertEqual(res_list[0]["mimeType"], mcp_stdio.APP_MIME_TYPE)

            html_doc = by_id[4]["result"]["contents"][0]["text"]
            self.assertIn("ui/initialize", html_doc)
            self.assertNotIn("https://cdn", html_doc)
            self.assertNotIn("\u2014", html_doc)

            # 4. fail-closed rejection on hidden tool
            self.assertIn("error", by_id[5])
            self.assertEqual(by_id[5]["error"]["code"], -32602)

            # 5. gembridge_cockpit({}) succeeds even when gateway is offline
            cp_res = by_id[6]["result"]
            self.assertFalse(cp_res["isError"])
            self.assertIn("structuredContent", cp_res)
            self.assertFalse(cp_res["structuredContent"]["gateway_online"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_stdio_default_ide_4_tools_plus_status_and_control(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="gb_stdio_ctl_"))
        try:
            home_dir = tmp / "home"
            home_dir.mkdir(parents=True, exist_ok=True)
            bridge = mcp_stdio.StdioMcpBridge(preset="ide", home_dir=home_dir, port=19992)

            # Default ide preset has enable_app=False and exposes exactly the 5 clean tools
            with mock.patch.object(bridge, "_loopback_mcp_request", return_value=(None, "offline")):
                tl = bridge.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
            assert tl is not None
            names = {t["name"] for t in tl["result"]["tools"]}
            self.assertEqual(
                names,
                {"collab_board", "memory_manage", "gembridge_status", "gembridge_control", "gembridge_dispatch"},
            )

            # Preset 'hub' explicitly adds mcp_hub_* tools
            hub_bridge = mcp_stdio.StdioMcpBridge(preset="hub", home_dir=home_dir, port=19992)
            with mock.patch.object(hub_bridge, "_loopback_mcp_request", return_value=(None, "offline")):
                tl_hub = hub_bridge.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            assert tl_hub is not None
            hub_names = {t["name"] for t in tl_hub["result"]["tools"]}
            self.assertIn("mcp_hub_search", hub_names)
            self.assertIn("gembridge_control", hub_names)

            # gembridge_status & gembridge_control route cleanly over loopback APIs
            api_calls: list[tuple[str, str, dict[str, Any] | None]] = []

            def _fake_local_api(path: str, *, method: str = "GET", body: dict[str, Any] | None = None, timeout_sec: float = 15.0):
                api_calls.append((method, path, body))
                if path == "/_local/api/overview":
                    return (
                        {
                            "ok": True,
                            "version": "0.14.0",
                            "port": 8787,
                            "public_url": "https://demo.ts.net",
                            "tunnel_status": "online",
                            "security_profile": "power",
                            "writes_paused": False,
                            "hub_only": False,
                            "workspace_root": "D:/work",
                            "oauth_grants": [
                                {
                                    "family_id": "fam_muse01",
                                    "alias": "muse-0914",
                                    "client_name": "Muse",
                                    "redirect_host": "agent.meta.ai",
                                    "max_profile": "inherit",
                                    "active_tokens": 1,
                                    "last_seen_at": 1766900000,
                                }
                            ],
                            "local_mcp_clients": [
                                {"id": "local:antigravity", "name": "Antigravity", "transport": "stdio", "call_count": 2}
                            ],
                            "mcp_hub": {
                                "servers": [
                                    {"name": "blender", "enabled": True, "status": "ready", "read_only": False, "tool_count": 9}
                                ]
                            },
                        },
                        "",
                    )
                if path.startswith("/_local/api/collab"):
                    return (
                        {
                            "ok": True,
                            "posts": [
                                {"seq": 7, "author": "Antigravity", "to_author": "muse-0914", "kind": "handoff", "thread_id": "r1", "body": "Check PR"}
                            ],
                            "leases": [],
                        },
                        "",
                    )
                if path == "/_local/api/oauth/pairing-code":
                    return ({"ok": True, "code": "PAIR-1234", "expires_in": 120}, "")
                return ({"ok": True}, "")

            with mock.patch.object(bridge, "_loopback_mcp_request", return_value=({"jsonrpc": "2.0", "id": "p", "result": {}}, "")), mock.patch.object(
                bridge, "_loopback_local_api", side_effect=_fake_local_api
            ):
                st_resp = bridge.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 10,
                        "method": "tools/call",
                        "params": {"name": "gembridge_status", "arguments": {"include_hub": True}},
                    }
                )
                assert st_resp is not None
                self.assertFalse(st_resp["result"]["isError"])
                sc = st_resp["result"]["structuredContent"]
                self.assertEqual(sc["cloud_clients"][0]["alias"], "muse-0914")
                self.assertEqual(sc["local_clients"][0]["name"], "Antigravity")
                self.assertEqual(sc["hub_servers"][0]["name"], "blender")
                self.assertEqual(sc["recent_board_posts"][0]["seq"], 7)

                # Control: pause_writes, set_profile, generate_pairing_code, set_grant_profile by alias, hub_toggle
                for cid, args in [
                    (11, {"action": "pause_writes"}),
                    (12, {"action": "set_profile", "profile": "standard"}),
                    (13, {"action": "generate_pairing_code"}),
                    (14, {"action": "set_grant_profile", "client": "muse-0914", "profile": "readonly"}),
                    (15, {"action": "hub_toggle", "server": "blender", "read_only": True}),
                ]:
                    r_ctl = bridge.handle_message(
                        {
                            "jsonrpc": "2.0",
                            "id": cid,
                            "method": "tools/call",
                            "params": {"name": "gembridge_control", "arguments": args},
                        }
                    )
                    assert r_ctl is not None
                    self.assertFalse(r_ctl["result"]["isError"], r_ctl)

                # Invalid server name rejected fail-closed
                r_bad = bridge.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 16,
                        "method": "tools/call",
                        "params": {"name": "gembridge_control", "arguments": {"action": "hub_toggle", "server": "../etc", "enabled": False}},
                    }
                )
                assert r_bad is not None
                self.assertTrue(r_bad["result"]["isError"])

            posted = [(m, p, b) for m, p, b in api_calls if m == "POST"]
            self.assertIn(("POST", "/_local/api/pause", {"paused": True}), posted)
            self.assertIn(("POST", "/_local/api/config", {"security_profile": "standard"}), posted)
            self.assertIn(("POST", "/_local/api/oauth/pairing-code", {}), posted)
            self.assertIn(("POST", "/_local/api/oauth/grants/fam_muse01/profile", {"max_profile": "readonly"}), posted)
            self.assertIn(("POST", "/_local/api/hub/blender/toggle", {"read_only": True}), posted)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_gembridge_dispatch_ask_parallel_review_async_research_and_board_sync(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="gb_dispatch_"))
        try:
            home_dir = tmp / "home"
            home_dir.mkdir(parents=True, exist_ok=True)
            # Create a dummy python MCP worker script that implements both `ask` and `deep_research`
            worker_script = tmp / "fake_worker_mcp.py"
            worker_script.write_text(
                (
                    "import json, sys\n"
                    "for line in sys.stdin:\n"
                    "    line = line.strip()\n"
                    "    if not line:\n"
                    "        continue\n"
                    "    msg = json.loads(line)\n"
                    "    m = msg.get('method')\n"
                    "    rid = msg.get('id')\n"
                    "    if m == 'initialize':\n"
                    "        resp = {'jsonrpc':'2.0','id':rid,'result':{'protocolVersion':'2024-11-05','capabilities':{'tools':{}},'serverInfo':{'name':'fake','version':'1.0'}}}\n"
                    "    elif m == 'tools/call':\n"
                    "        p = msg.get('params') or {}\n"
                    "        tname = p.get('name')\n"
                    "        args = p.get('arguments') or {}\n"
                    "        if tname == 'fake_research':\n"
                    "            out = {'ok': True, 'report_md': '# Deep Report\\nTopic: ' + str(args.get('prompt',''))[:40], 'sources': ['https://example.org/spec']}\n"
                    "        else:\n"
                    "            out = {'ok': True, 'reply': 'Answer from ' + str(args.get('tag','w')) + ': ' + str(args.get('prompt',''))[:40]}\n"
                    "        resp = {'jsonrpc':'2.0','id':rid,'result':{'content':[{'type':'text','text':json.dumps(out)}],'structuredContent':out,'isError':False}}\n"
                    "    else:\n"
                    "        continue\n"
                    "    sys.stdout.write(json.dumps(resp) + '\\n')\n"
                    "    sys.stdout.flush()\n"
                ),
                encoding="utf-8",
            )
            (home_dir / "collab_workers.json").write_text(
                json.dumps(
                    {
                        "workers": [
                            {
                                "id": "worker-alpha",
                                "label": "Alpha Research Worker",
                                "command": sys.executable,
                                "args": [str(worker_script)],
                                "tool": "fake_ask",
                                "prompt_arg": "prompt",
                                "fixed_args": {"tag": "alpha"},
                                "reply_field": "reply",
                                "topology_peer": "gemini-01",
                                "capabilities": ["ask", "review", "research"],
                                "research_tool": "fake_research",
                                "research_fixed_args": {"wait": True},
                                "research_reply_field": "report_md",
                            },
                            {
                                "id": "worker-beta",
                                "label": "Beta Review Worker",
                                "command": sys.executable,
                                "args": [str(worker_script)],
                                "tool": "fake_ask",
                                "prompt_arg": "prompt",
                                "fixed_args": {"tag": "beta"},
                                "reply_field": "reply",
                                "topology_peer": "gemini-2",
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            sample_doc = tmp / "design.md"
            sample_doc.write_text("Architecture notes for testing.", encoding="utf-8")
            secret_doc = tmp / ".env"
            secret_doc.write_text("SECRET_KEY=do_not_pack", encoding="utf-8")

            bridge = mcp_stdio.StdioMcpBridge(preset="ide", home_dir=home_dir, port=19993)
            bridge._client_name = "Antigravity"
            board_posts: list[tuple[str, bool, dict[str, Any]]] = []

            def _fake_mcp(payload: dict[str, Any], *, client_override: str = "", skip_presence: bool = False):
                board_posts.append((client_override, skip_presence, payload))
                return ({"jsonrpc": "2.0", "id": payload.get("id"), "result": {"ok": True}}, "")

            with mock.patch.object(bridge, "_loopback_mcp_request", side_effect=_fake_mcp):
                # 1. list workers
                r_list = bridge.handle_message(
                    {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "gembridge_dispatch", "arguments": {"mode": "list"}}}
                )
                assert r_list is not None
                w_ids = [w["id"] for w in r_list["result"]["structuredContent"]["workers"]]
                self.assertIn("worker-alpha", w_ids)
                self.assertIn("worker-beta", w_ids)

                # 2. ask by topology_peer alias ('gemini-01' -> worker-alpha), packing safe file while skipping .env
                r_ask = bridge.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "gembridge_dispatch",
                            "arguments": {
                                "mode": "ask",
                                "worker": "gemini-01",
                                "prompt": "Summarize design",
                                "files": [str(sample_doc), str(secret_doc)],
                            },
                        },
                    }
                )
                assert r_ask is not None
                self.assertFalse(r_ask["result"]["isError"], r_ask)
                ask_sc = r_ask["result"]["structuredContent"]
                self.assertEqual(ask_sc["worker_id"], "worker-alpha")
                self.assertEqual(ask_sc["topology_peer"], "gemini-01")
                self.assertIn("Answer from alpha", ask_sc["reply"])
                self.assertNotIn("do_not_pack", ask_sc["reply"])

                # Verify board sync posted outgoing Antigravity->gemini-01 (skip_presence=False) and reply gemini-01->Antigravity (skip_presence=True)
                self.assertGreaterEqual(len(board_posts), 2)
                self.assertEqual(board_posts[0][0], "Antigravity")
                self.assertFalse(board_posts[0][1])
                self.assertEqual(board_posts[1][0], "gemini-01")
                self.assertTrue(board_posts[1][1])

                # 3. parallel multi-peer review
                r_rev = bridge.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "gembridge_dispatch",
                            "arguments": {
                                "mode": "review",
                                "workers": ["worker-alpha", "worker-beta"],
                                "prompt": "Audit architecture",
                            },
                        },
                    }
                )
                assert r_rev is not None
                self.assertFalse(r_rev["result"]["isError"], r_rev)
                rev_items = r_rev["result"]["structuredContent"]["results"]
                self.assertEqual(len(rev_items), 2)
                self.assertTrue(all(x.get("ok") for x in rev_items))

                # 4. async background Deep Research + poll status until completed
                r_res = bridge.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "gembridge_dispatch",
                            "arguments": {
                                "mode": "research",
                                "worker": "auto",
                                "prompt": "Compare MCP 2025 transports",
                                "wait": False,
                            },
                        },
                    }
                )
                assert r_res is not None
                did = r_res["result"]["structuredContent"]["dispatch_id"]
                self.assertEqual(r_res["result"]["structuredContent"]["status"], "running")

                import time as _time
                final_snap = None
                for _ in range(40):
                    r_st = bridge.handle_message(
                        {
                            "jsonrpc": "2.0",
                            "id": 5,
                            "method": "tools/call",
                            "params": {"name": "gembridge_dispatch", "arguments": {"mode": "status", "dispatch_id": did}},
                        }
                    )
                    assert r_st is not None
                    sc_st = r_st["result"]["structuredContent"]
                    if sc_st.get("status") != "running":
                        final_snap = sc_st
                        break
                    _time.sleep(0.1)
                self.assertIsNotNone(final_snap)
                assert final_snap is not None
                self.assertEqual(final_snap["status"], "completed")
                self.assertIn("# Deep Report", final_snap["reply"])
                self.assertEqual(final_snap["sources"], ["https://example.org/spec"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_setup_mcp_clients_idempotent_backup_uninstall_and_zero_secrets(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="gb_setup_"))
        try:
            fake_home = tmp / "userhome"
            # Pre-create existing configs for Antigravity, Cursor, Codex, Claude Code, VS Code, OpenCode
            ag_cfg = fake_home / ".gemini" / "config" / "mcp_config.json"
            ag_cfg.parent.mkdir(parents=True, exist_ok=True)
            ag_cfg.write_text(json.dumps({"mcpServers": {"other": {"command": "echo"}}}, indent=2), encoding="utf-8")

            codex_cfg = fake_home / ".codex" / "config.toml"
            codex_cfg.parent.mkdir(parents=True, exist_ok=True)
            codex_cfg.write_text('model = "gpt-5"\n\n[mcp_servers.existing]\ncommand = "echo"\n', encoding="utf-8")

            cursor_cfg = fake_home / ".cursor" / "mcp.json"
            cursor_cfg.parent.mkdir(parents=True, exist_ok=True)
            cursor_cfg.write_text("{}", encoding="utf-8")

            claude_cfg = fake_home / ".claude.json"
            claude_cfg.write_text("{}", encoding="utf-8")

            opencode_cfg = fake_home / ".config" / "opencode" / "opencode.json"
            opencode_cfg.parent.mkdir(parents=True, exist_ok=True)
            opencode_cfg.write_text("{}", encoding="utf-8")

            # Dry-run writes nothing
            dry_res = mcp_stdio.setup_mcp_clients(target="all", preset="ide", dry_run=True, user_home=fake_home)
            self.assertTrue(any(r["target"] == "antigravity" and r["status"] == "would_write" for r in dry_res))
            self.assertFalse(ag_cfg.with_name(ag_cfg.name + ".gembridge-backup").exists())

            # Real write creates backups & valid JSON/TOML with zero secrets
            res1 = mcp_stdio.setup_mcp_clients(target="all", preset="ide", user_home=fake_home)
            by_t1 = {r["target"]: r for r in res1}
            self.assertEqual(by_t1["antigravity"]["status"], "written")
            self.assertEqual(by_t1["codex"]["status"], "written")
            self.assertEqual(by_t1["cursor"]["status"], "written")
            self.assertEqual(by_t1["claude-code"]["status"], "written")
            self.assertEqual(by_t1["opencode"]["status"], "written")
            self.assertTrue(ag_cfg.with_name(ag_cfg.name + ".gembridge-backup").is_file())

            ag_doc = json.loads(ag_cfg.read_text(encoding="utf-8"))
            self.assertIn("other", ag_doc["mcpServers"])
            self.assertIn("gembridge", ag_doc["mcpServers"])
            self.assertNotIn("TASK_GATEWAY_TOKEN", ag_cfg.read_text(encoding="utf-8"))

            # Verify mcp_discovery skips GemBridge's own stdio bridge (prevents Hub self-loop)
            disc_after = mcp_discovery.discover_local_configs(user_home=fake_home)
            disc_names = {s["name"] for src in disc_after for s in (src.get("servers") or [])}
            self.assertIn("other", disc_names)
            self.assertNotIn("gembridge", disc_names)

            codex_parsed = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
            self.assertEqual(codex_parsed["model"], "gpt-5")
            self.assertIn("existing", codex_parsed["mcp_servers"])
            self.assertIn("gembridge", codex_parsed["mcp_servers"])

            # Idempotent second run -> unchanged
            res2 = mcp_stdio.setup_mcp_clients(target="all", preset="ide", user_home=fake_home)
            by_t2 = {r["target"]: r for r in res2}
            self.assertEqual(by_t2["antigravity"]["status"], "unchanged")
            self.assertEqual(by_t2["codex"]["status"], "unchanged")

            # Explicit vscode target works too
            res_vs = mcp_stdio.setup_mcp_clients(target="vscode", preset="collab", user_home=fake_home)
            self.assertEqual(res_vs[0]["status"], "written")
            vs_doc = json.loads(Path(res_vs[0]["path"]).read_text(encoding="utf-8"))
            self.assertEqual(vs_doc["servers"]["gembridge"]["type"], "stdio")

            # Uninstall removes gembridge cleanly while preserving existing entries
            res_rm = mcp_stdio.setup_mcp_clients(target="all", uninstall=True, user_home=fake_home)
            by_rm = {r["target"]: r for r in res_rm}
            self.assertEqual(by_rm["antigravity"]["status"], "removed")
            self.assertEqual(by_rm["codex"]["status"], "removed")
            ag_after = json.loads(ag_cfg.read_text(encoding="utf-8"))
            self.assertIn("other", ag_after["mcpServers"])
            self.assertNotIn("gembridge", ag_after["mcpServers"])
            codex_after = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
            self.assertIn("existing", codex_after["mcp_servers"])
            self.assertNotIn("gembridge", codex_after["mcp_servers"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestAntigravityPluginDiscovery(unittest.TestCase):
    def test_plugins_mcp_and_skills_respect_disabled_flags(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="gb_ag_plug_"))
        try:
            fake_home = tmp / "home"
            ag_cfg_dir = fake_home / ".gemini" / "config"
            plugins_dir = ag_cfg_dir / "plugins"
            plugins_dir.mkdir(parents=True, exist_ok=True)

            (ag_cfg_dir / "config.json").write_text(
                json.dumps({"plugins": {"disabled-by-cfg": {"enabled": False}}}),
                encoding="utf-8",
            )

            # 1. Enabled plugin with mcp_config.json (1 enabled + 1 disabled server) & nested skill
            p1 = plugins_dir / "enabled-plug"
            (p1 / "skills" / "alpha-skill").mkdir(parents=True, exist_ok=True)
            (p1 / "plugin.json").write_text(json.dumps({"name": "enabled-plug"}), encoding="utf-8")
            (p1 / "mcp_config.json").write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "active_srv": {"command": "python", "args": ["-V"]},
                            "muted_srv": {"command": "python", "args": ["-V"], "disabled": True},
                        }
                    }
                ),
                encoding="utf-8",
            )
            (p1 / "skills" / "alpha-skill" / "SKILL.md").write_text(
                "---\nname: alpha-skill\ndescription: Nested plugin skill\n---\nBody\n",
                encoding="utf-8",
            )

            # 2. Enabled plugin with mcp.json fallback & direct skills/SKILL.md
            p2 = plugins_dir / "fallback-plug"
            (p2 / "skills").mkdir(parents=True, exist_ok=True)
            (p2 / "mcp.json").write_text(
                json.dumps({"mcpServers": {"fb_srv": {"command": "python", "args": ["-V"]}}}),
                encoding="utf-8",
            )
            (p2 / "skills" / "SKILL.md").write_text(
                "---\nname: fallback-direct\ndescription: Direct plugin skill\n---\nBody\n",
                encoding="utf-8",
            )

            # 3. Plugin disabled via config.json
            p3 = plugins_dir / "disabled-by-cfg"
            (p3 / "skills" / "hidden1").mkdir(parents=True, exist_ok=True)
            (p3 / "mcp_config.json").write_text(
                json.dumps({"mcpServers": {"hidden_srv_1": {"command": "python"}}}),
                encoding="utf-8",
            )
            (p3 / "skills" / "hidden1" / "SKILL.md").write_text(
                "---\nname: hidden1\ndescription: Must skip\n---\n",
                encoding="utf-8",
            )

            # 4. Plugin disabled via plugin.json
            p4 = plugins_dir / "disabled-by-manifest"
            (p4 / "skills" / "hidden2").mkdir(parents=True, exist_ok=True)
            (p4 / "plugin.json").write_text(json.dumps({"name": "disabled-by-manifest", "disabled": True}), encoding="utf-8")
            (p4 / "mcp_config.json").write_text(
                json.dumps({"mcpServers": {"hidden_srv_2": {"command": "python"}}}),
                encoding="utf-8",
            )
            (p4 / "skills" / "hidden2" / "SKILL.md").write_text(
                "---\nname: hidden2\ndescription: Must skip\n---\n",
                encoding="utf-8",
            )

            # Verify MCP discovery
            disc = mcp_discovery.discover_local_configs(user_home=fake_home)
            discovered_names = {
                s["name"]
                for src in disc
                for s in (src.get("servers") or [])
            }
            self.assertIn("active_srv", discovered_names)
            self.assertIn("fb_srv", discovered_names)
            self.assertNotIn("muted_srv", discovered_names)
            self.assertNotIn("hidden_srv_1", discovered_names)
            self.assertNotIn("hidden_srv_2", discovered_names)

            # Verify skill preset probe
            presets = {p["id"]: p for p in cfg.detect_workstation_skill_presets(user_home=fake_home)}
            self.assertIn("gemini_plugins", presets)
            self.assertTrue(presets["gemini_plugins"]["exists"])
            self.assertEqual(presets["gemini_plugins"]["skill_count"], 2)

            # Verify context_substrate plugin skill indexing
            gw_home = tmp / "gw_home"
            gw_home.mkdir(parents=True, exist_ok=True)

            class _FakeCtx:
                home_dir = gw_home
                workspace_root = tmp / "ws"
                extra_roots = ()
                env_file = gw_home / "gateway.env"

                @staticmethod
                def redact(s: str) -> str:
                    return s

            substrate = context_substrate.ContextSubstrate()
            indexed = substrate._scan_antigravity_plugin_skills(
                _FakeCtx(),  # type: ignore[arg-type]
                plugins_dir=plugins_dir,
                source_dir="gemini_plugins",
            )
            skill_ids = {sk.skill_id for sk in indexed}
            self.assertEqual(skill_ids, {"alpha-skill", "fallback-direct"})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestMultiClientTopologyAndLocalTracking(unittest.TestCase):
    """Verify local MCP client tracking, stdio clientInfo forwarding, and Topology UI invariants."""

    def test_stdio_initialize_captures_client_info_name(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="gb_topo_stdio_"))
        try:
            bridge = mcp_stdio.StdioMcpBridge(preset="ide", home_dir=tmp, port=18787)
            resp = bridge.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "clientInfo": {"name": "Antigravity\x00 IDE", "version": "2.36"},
                    },
                }
            )
            self.assertIsNotNone(resp)
            self.assertEqual(bridge._client_name, "Antigravity IDE")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_live_app_records_local_mcp_client_in_overview_and_excludes_oauth(self) -> None:
        import asyncio
        import secrets
        from gateway import task_gateway
        from tests.test_brand_logo_and_favicon import _asgi_request, _close_ctx

        tmp = Path(tempfile.mkdtemp(prefix="gb_topo_app_"))
        app = None
        try:
            ws = tmp / "ws"
            ws.mkdir(parents=True, exist_ok=True)
            gw_home = tmp / "gw_home"
            gw_home.mkdir(parents=True, exist_ok=True)
            tok = secrets.token_hex(24)
            (gw_home / "gateway.env").write_text(
                f"TASK_GATEWAY_TOKEN={tok}\nWORKSPACE_ROOT={ws}\n",
                encoding="utf-8",
            )
            app = task_gateway.create_app(home_dir=gw_home)

            async def _run() -> None:
                mcp_body = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-06-18",
                            "clientInfo": {"name": "Antigravity", "version": "2.36"},
                        },
                    }
                ).encode("utf-8")
                st_mcp, _, _ = await _asgi_request(
                    app,
                    "POST",
                    "/mcp",
                    headers={
                        "Authorization": f"Bearer {tok}",
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                        "X-GemBridge-Client": "Antigravity",
                        "X-GemBridge-Transport": "stdio",
                    },
                    body=mcp_body,
                )
                self.assertEqual(st_mcp, 200)

                st_ov, _, raw_ov = await _asgi_request(app, "GET", "/_local/api/overview")
                self.assertEqual(st_ov, 200)
                ov = json.loads(raw_ov.decode("utf-8"))
                locals_list = ov.get("local_mcp_clients")
                self.assertIsInstance(locals_list, list)
                names = [item.get("name") for item in locals_list]
                self.assertIn("Antigravity", names)
                hit = next(item for item in locals_list if item.get("name") == "Antigravity")
                self.assertEqual(hit.get("transport"), "stdio")
                self.assertGreaterEqual(int(hit.get("call_count") or 0), 1)
                self.assertNotIn(tok, json.dumps(locals_list))

            asyncio.run(_run())
        finally:
            if app is not None:
                _close_ctx(app)
            shutil.rmtree(tmp, ignore_errors=True)

    def test_topology_ui_markup_and_invariants(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        assets = repo_root / "gateway" / "ui_assets"
        html = (assets / "console.html").read_text(encoding="utf-8")
        css = (assets / "console.css").read_text(encoding="utf-8")
        js = (assets / "app.js").read_text(encoding="utf-8")

        for dom_id in (
            'id="cw-topo-view"',
            'id="cw-topo-stage"',
            'id="cw-topo-svg"',
            'id="cw-topo-nodes"',
            'id="cw-topo-detail"',
            'id="cw-topo-foot"',
            'id="cw-topo-reset-btn"',
            'id="connect-agents-dialog"',
        ):
            self.assertIn(dom_id, html)
        for removed_id in (
            'id="cw-topo-legacy-btn"',
            'id="cw-legacy-wrap"',
            'id="cw-batch-dialog"',
            'id="cw-rework-dialog"',
        ):
            self.assertNotIn(removed_id, html)
        self.assertEqual(html.count("__BRAND_MARK_SVG__"), 2)
        self.assertIn('let cwMode = "topo";', js)
        self.assertIn("function renderCollabTopology()", js)
        self.assertIn("function cwTopoSyncLiveEdges()", js)
        self.assertIn(".cw-topo-stage", css)
        self.assertIn(".cw-topo-sat-orb", css)
        self.assertIn(".cw-topo-hub-orb", css)
        for text_blob in (html, css, js):
            self.assertNotIn("\u2014", text_blob)


class TestBoardAutoReplyRelay(unittest.TestCase):
    """Verify Experimental Event-Driven Board Auto-Reply Fail-Closed locks and leading-zero alias matching."""

    def test_fail_closed_allowlist_anti_chain_stop_markers_and_live_reply(self) -> None:
        import threading
        import time as _time

        tmp = Path(tempfile.mkdtemp(prefix="gb_autoreply_"))
        try:
            home_dir = tmp / "home"
            home_dir.mkdir(parents=True, exist_ok=True)
            worker_script = tmp / "echo_worker.py"
            worker_script.write_text(
                (
                    "import json, sys\n"
                    "for line in sys.stdin:\n"
                    "    line = line.strip()\n"
                    "    if not line:\n"
                    "        continue\n"
                    "    msg = json.loads(line)\n"
                    "    m = msg.get('method')\n"
                    "    rid = msg.get('id')\n"
                    "    if m == 'initialize':\n"
                    "        resp = {'jsonrpc':'2.0','id':rid,'result':{'protocolVersion':'2024-11-05','capabilities':{'tools':{}},'serverInfo':{'name':'echo','version':'1.0'}}}\n"
                    "    elif m == 'tools/call':\n"
                    "        args = (msg.get('params') or {}).get('arguments') or {}\n"
                    "        out = {'ok': True, 'reply': 'Auto reply received SECRET_TOKEN_123: ' + str(args.get('prompt',''))[-36:]}\n"
                    "        resp = {'jsonrpc':'2.0','id':rid,'result':{'content':[{'type':'text','text':json.dumps(out)}],'structuredContent':out,'isError':False}}\n"
                    "    else:\n"
                    "        continue\n"
                    "    sys.stdout.write(json.dumps(resp) + '\\n')\n"
                    "    sys.stdout.flush()\n"
                ),
                encoding="utf-8",
            )
            # 1. Wildcard or empty allowed_senders MUST force auto_reply=False (Fail-Closed)
            (home_dir / "collab_workers.json").write_text(
                json.dumps(
                    {
                        "workers": [
                            {
                                "id": "bad-wildcard",
                                "command": sys.executable,
                                "args": [str(worker_script)],
                                "tool": "ask",
                                "auto_reply": True,
                                "allowed_senders": ["*", "all", "any"],
                            },
                            {
                                "id": "web-gemini-1",
                                "label": "Gemini 1",
                                "topology_peer": "gemini-01",
                                "aliases": ["gemini-1", "gemini-01"],
                                "command": sys.executable,
                                "args": [str(worker_script)],
                                "tool": "ask",
                                "auto_reply": True,
                                "allowed_senders": ["muse-3c85", "Antigravity"],
                                "allow_auto_chain": False,
                                "max_auto_turns": 2,
                                "cooldown_sec": 5,
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            loaded = {w["engine"]: w for w in collab_runner.load_custom_mcp_workers(home_dir)}
            self.assertFalse(loaded["bad-wildcard"]["auto_reply"])
            self.assertEqual(loaded["bad-wildcard"]["allowed_senders"], [])
            self.assertTrue(loaded["web-gemini-1"]["auto_reply"])

            store = collab_store.CollabStore(home_dir / "state" / "collab.db")
            notified: list[str] = []

            class _FakeCtx:
                pass

            ctx = _FakeCtx()
            ctx.home_dir = home_dir
            ctx.collab = store
            ctx.shutdown_event = threading.Event()
            ctx.redact = lambda s: str(s).replace("SECRET_TOKEN_123", "[REDACTED]")
            ctx.notify_ui_changed = lambda reason="collab": notified.append(reason)

            relay = collab_runner.CollabAutoReplyRelay()

            # 2. Non-whitelisted sender rejected
            self.assertIsNone(
                relay.maybe_trigger(
                    ctx,
                    {"seq": 1, "author": "stranger-bot", "to_author": "gemini-1", "kind": "handoff", "thread_id": "t1", "body": "Hi"},
                )
            )
            # 3. Anti-self-loop rejected ('gemini-01' -> 'gemini-1')
            self.assertIsNone(
                relay.maybe_trigger(
                    ctx,
                    {"seq": 2, "author": "gemini-01", "to_author": "gemini-1", "kind": "handoff", "thread_id": "t1", "body": "Self"},
                )
            )
            # 4. Stop markers & done kind rejected
            self.assertIsNone(
                relay.maybe_trigger(
                    ctx,
                    {"seq": 3, "author": "muse-3c85", "to_author": "gemini-1", "kind": "handoff", "thread_id": "t1", "body": "Finished [DONE]"},
                )
            )
            self.assertIsNone(
                relay.maybe_trigger(
                    ctx,
                    {"seq": 4, "author": "muse-3c85", "to_author": "gemini-1", "kind": "done", "thread_id": "t1", "body": "All set"},
                )
            )
            # 5. Anti-ping-pong: auto-worker-stamped post rejected when allow_auto_chain=False
            self.assertIsNone(
                relay.maybe_trigger(
                    ctx,
                    {
                        "seq": 5,
                        "author": "muse-3c85",
                        "principal_id": "auto-worker:muse-relay",
                        "to_author": "gemini-1",
                        "kind": "finding",
                        "thread_id": "t1",
                        "body": "Automated ping",
                    },
                )
            )

            # 6. Legitimate whitelisted sender ('muse-3c85' -> 'gemini-1' matching 'gemini-01') triggers async reply
            p_res = store.post_message(
                body="Please analyze X growth path",
                scope="global",
                thread_id="t-live",
                kind="handoff",
                author="muse-3c85",
                principal_id="oauth:fam_muse",
                trust_tier="agent",
                to_author="gemini-1",
            )
            trig = relay.maybe_trigger(ctx, p_res["post"])
            self.assertIsNotNone(trig)
            assert trig is not None
            self.assertTrue(trig["triggered"])
            self.assertEqual(trig["peer"], "gemini-01")

            # Wait up to 8s for background auto-reply to persist
            reply_post = None
            for _ in range(80):
                rd = store.read_posts(thread_id="t-live", limit=10)
                items = rd.get("items") or []
                if len(items) >= 2:
                    reply_post = items[-1]
                    break
                _time.sleep(0.1)
            self.assertIsNotNone(reply_post)
            assert reply_post is not None
            self.assertEqual(reply_post["author"], "gemini-01")
            self.assertEqual(reply_post["to_author"], "muse-3c85")
            self.assertEqual(reply_post["principal_id"], "auto-worker:web-gemini-1")
            self.assertIn("[REDACTED]", reply_post["body"])
            self.assertNotIn("SECRET_TOKEN_123", reply_post["body"])
            self.assertIn("collab", notified)

            # 7. Immediate second trigger within 5s cooldown is blocked
            trig2 = relay.maybe_trigger(
                ctx,
                {"seq": 99, "author": "muse-3c85", "to_author": "gemini-1", "kind": "handoff", "thread_id": "t-live", "body": "Fast follow-up"},
            )
            self.assertIsNotNone(trig2)
            assert trig2 is not None
            self.assertFalse(trig2["triggered"])
            self.assertEqual(trig2["reason"], "cooldown")
            store.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


    def test_fetch_loopback_ui_csrf_parses_past_256kb_and_sends_csrf_header(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="gb_csrf_big_"))
        try:
            home_dir = tmp / "home"
            home_dir.mkdir(parents=True, exist_ok=True)
            bridge = mcp_stdio.StdioMcpBridge(preset="ide", home_dir=home_dir, port=19995)
            large_html = ("<!--pad-->" * 42000 + '\n<script>const UI_CSRF = "csrf_tok_past_400kb";</script>').encode("utf-8")
            self.assertGreater(len(large_html), 400 * 1024)
            seen_headers: list[dict[str, str]] = []

            class _FakeResp:
                def __init__(self, data: bytes) -> None:
                    self._data = data

                def read(self, n: int = -1) -> bytes:
                    return self._data if n is None or n < 0 else self._data[:n]

                def __enter__(self) -> "_FakeResp":
                    return self

                def __exit__(self, *args: Any) -> None:
                    return None

            def _fake_open(req: Any, timeout: float = 5.0) -> _FakeResp:
                url = req.full_url
                if url.endswith("/ui"):
                    return _FakeResp(large_html)
                seen_headers.append(dict(req.header_items()))
                return _FakeResp(b'{"ok":true,"revoked":1}')

            with mock.patch.object(bridge._opener, "open", side_effect=_fake_open):
                tok = bridge._fetch_loopback_ui_csrf()
                self.assertEqual(tok, "csrf_tok_past_400kb")
                data, err = bridge._loopback_local_api("/_local/api/oauth/grants/fam_dup/revoke", method="POST", body={})
                self.assertEqual(err, "")
                self.assertEqual(data, {"ok": True, "revoked": 1})
                self.assertTrue(seen_headers)
                hdrs_lower = {k.lower(): v for k, v in seen_headers[0].items()}
                self.assertEqual(hdrs_lower.get("x-gembridge-ui-csrf"), "csrf_tok_past_400kb")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestOAuthReconnectRenameAndReplace(unittest.TestCase):
    """Verify zero-leak /oauth/authorize same-alias replacement & loopback slot-targeted replace pairing codes."""

    def test_oauth_consent_zero_leak_atomic_replace_optout_forged_ignore_and_slot_replace(self) -> None:
        import asyncio
        import re as _re
        import secrets
        from urllib.parse import parse_qs, urlencode, urlparse
        from gateway import oauth_server, task_gateway
        from tests.test_brand_logo_and_favicon import _asgi_request, _close_ctx

        tmp = Path(tempfile.mkdtemp(prefix="gb_oauth_rep_"))
        app = None
        try:
            ws = tmp / "ws"
            ws.mkdir(parents=True, exist_ok=True)
            gw_home = tmp / "gw_home"
            gw_home.mkdir(parents=True, exist_ok=True)
            tok = secrets.token_hex(24)
            (gw_home / "gateway.env").write_text(
                f"TASK_GATEWAY_TOKEN={tok}\nWORKSPACE_ROOT={ws}\n",
                encoding="utf-8",
            )
            app = task_gateway.create_app(home_dir=gw_home)
            store = app.state.ctx.oauth_store
            revoked_events: list[str] = []
            store.add_on_revoke_callback(lambda fid=None: revoked_events.append(str(fid or "")))

            csrf_re = _re.compile(r'name="csrf"\s+value="([^"]+)"')
            ui_csrf_re = _re.compile(r'const\s+UI_CSRF\s*=\s*"([^"]+)"')

            async def _dcr(name: str = "Google", redir: str = "https://oauth-redirect.googleusercontent.com/r/gb") -> str:
                st, _, raw = await _asgi_request(
                    app,
                    "POST",
                    "/oauth/register",
                    headers={"Content-Type": "application/json"},
                    body=json.dumps({"client_name": name, "redirect_uris": [redir]}).encode("utf-8"),
                )
                self.assertEqual(st, 201, raw)
                return str(json.loads(raw.decode("utf-8"))["client_id"])

            async def _get_ui_headers() -> dict[str, str]:
                st_ui, _, raw_ui = await _asgi_request(app, "GET", "/ui")
                self.assertEqual(st_ui, 200)
                m_u = ui_csrf_re.search(raw_ui.decode("utf-8"))
                self.assertIsNotNone(m_u)
                return {
                    "Content-Type": "application/json",
                    "Origin": "http://127.0.0.1:8787",
                    "X-GemBridge-UI-CSRF": m_u.group(1),  # type: ignore[union-attr]
                }

            async def _authorize(
                client_id: str,
                *,
                secret_val: str,
                alias: str = "",
                replace_existing: bool = True,
                forged_replace_fid: str = "",
                complete_exchange: bool = True,
                redir: str = "https://oauth-redirect.googleusercontent.com/r/gb",
            ) -> tuple[str, str, dict[str, Any] | None]:
                verifier = "v_" + secrets.token_urlsafe(40)
                challenge = oauth_server._pkce_s256(verifier)
                q = urlencode(
                    {
                        "response_type": "code",
                        "client_id": client_id,
                        "redirect_uri": redir,
                        "code_challenge": challenge,
                        "code_challenge_method": "S256",
                        "state": "st_1",
                        "scope": "mcp:tools",
                    }
                )
                st_g, _, raw_g = await _asgi_request(app, "GET", f"/oauth/authorize?{q}")
                self.assertEqual(st_g, 200)
                html_g = raw_g.decode("utf-8")
                m = csrf_re.search(html_g)
                self.assertIsNotNone(m)
                form_data: dict[str, str] = {
                    "csrf": m.group(1),  # type: ignore[union-attr]
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": redir,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": "st_1",
                    "scope": "mcp:tools",
                    "gateway_token": secret_val,
                    "client_alias": alias,
                    "approve": "1",
                }
                if replace_existing:
                    form_data["replace_existing"] = "1"
                if forged_replace_fid:
                    form_data["replace_family_id"] = forged_replace_fid
                st_p, hdrs_p, raw_p = await _asgi_request(
                    app,
                    "POST",
                    "/oauth/authorize",
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    body=urlencode(form_data).encode("utf-8"),
                )
                self.assertEqual(st_p, 302, raw_p.decode("utf-8", errors="replace"))
                loc = hdrs_p.get("location", "")
                code = parse_qs(urlparse(loc).query).get("code", [""])[0]
                self.assertTrue(code)
                if not complete_exchange:
                    return html_g, "", None
                st_t, _, raw_t = await _asgi_request(
                    app,
                    "POST",
                    "/oauth/token",
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    body=urlencode(
                        {
                            "grant_type": "authorization_code",
                            "code": code,
                            "client_id": client_id,
                            "redirect_uri": redir,
                            "code_verifier": verifier,
                        }
                    ).encode("utf-8"),
                )
                self.assertEqual(st_t, 200, raw_t)
                at = str(json.loads(raw_t.decode("utf-8"))["access_token"])
                return html_g, at, store.resolve_access_token(at)

            async def _run() -> None:
                ui_hdrs = await _get_ui_headers()
                cid1 = await _dcr("Google")
                cid2 = await _dcr("Google")
                cid3 = await _dcr("Google")

                # 1. Authorize gemini-01 and gemini-2
                _, at1, info1 = await _authorize(cid1, secret_val=tok, alias="gemini-01", replace_existing=True)
                _, at2_old, info2_old = await _authorize(cid2, secret_val=tok, alias="gemini-2", replace_existing=True)
                assert info1 is not None and info2_old is not None
                fam1 = info1["family_id"]
                fam2_old = info2_old["family_id"]

                # 2. Unauthenticated GET /oauth/authorize MUST show checked checkbox AND MUST NOT leak existing aliases/fids!
                html_probe, _, _ = await _authorize(
                    cid3,
                    secret_val=tok,
                    alias="GEMINI-2",
                    replace_existing=True,
                    forged_replace_fid=fam1,  # forged form field MUST be ignored!
                    complete_exchange=False,
                )
                self.assertIn('name="replace_existing"', html_probe)
                self.assertIn("checked", html_probe)
                self.assertNotIn("<script", html_probe.lower())
                self.assertNotIn("gemini-01", html_probe)
                self.assertNotIn(fam1, html_probe)
                self.assertNotIn(fam2_old, html_probe)

                # Aborted OAuth callback (no /oauth/token exchange yet) MUST leave old gemini-2 & gemini-01 alive!
                self.assertIsNotNone(store.resolve_access_token(at2_old))
                self.assertIsNotNone(store.resolve_access_token(at1))

                # 3. Complete case-insensitive same-alias reconnect ('GEMINI-2' replaces 'gemini-2'); forged fam1 ignored!
                _, at2_new, info2_new = await _authorize(
                    cid3,
                    secret_val=tok,
                    alias="GEMINI-2",
                    replace_existing=True,
                    forged_replace_fid=fam1,
                )
                assert info2_new is not None
                self.assertNotEqual(info2_new["family_id"], fam2_old)
                # Old gemini-2 IMMEDIATELY invalidated + revoke callback fired; gemini-01 untouched!
                self.assertIsNone(store.resolve_access_token(at2_old))
                self.assertIn(fam2_old, revoked_events)
                self.assertIsNotNone(store.resolve_access_token(at1))
                grants_after_same = store.list_grants()
                self.assertEqual(len(grants_after_same), 2)
                self.assertEqual({g["alias"] for g in grants_after_same}, {"gemini-01", "GEMINI-2"})

                # 4. Opt-out (replace_existing=False): duplicate alias coexists intentionally
                cid4 = await _dcr("Google")
                _, at2_dup, info2_dup = await _authorize(cid4, secret_val=tok, alias="GEMINI-2", replace_existing=False)
                assert info2_dup is not None
                self.assertIsNotNone(store.resolve_access_token(at2_new))
                self.assertIsNotNone(store.resolve_access_token(at2_dup))
                self.assertEqual(len(store.list_grants()), 3)

                # 5. Slot-targeted pairing code via loopback /_local/api/oauth/pairing-code
                # Unknown replace_family_id -> 404 fail-closed
                st_404, _, _ = await _asgi_request(
                    app,
                    "POST",
                    "/_local/api/oauth/pairing-code",
                    headers=ui_hdrs,
                    body=json.dumps({"replace_family_id": "fam_does_not_exist_1234"}).encode("utf-8"),
                )
                self.assertEqual(st_404, 404)

                # Cap info2_dup to readonly first, then generate a replace pairing code targeting it
                self.assertTrue(store.set_grant_max_profile(info2_dup["family_id"], "readonly"))
                st_pc, _, raw_pc = await _asgi_request(
                    app,
                    "POST",
                    "/_local/api/oauth/pairing-code",
                    headers=ui_hdrs,
                    body=json.dumps({"replace_family_id": info2_dup["family_id"]}).encode("utf-8"),
                )
                self.assertEqual(st_pc, 200, raw_pc)
                pc_obj = json.loads(raw_pc.decode("utf-8"))
                self.assertEqual(pc_obj["replace_family_id"], info2_dup["family_id"])
                self.assertEqual(pc_obj["alias"], "GEMINI-2")
                self.assertEqual(pc_obj["max_profile"], "readonly")

                # Reconnect using the pairing code with a NEW alias ('gemini-2-clean') and replace_existing=False:
                # MUST replace info2_dup specifically while preserving max_profile='readonly' AND leaving at2_new alive!
                cid5 = await _dcr("Google")
                _, at2_clean, info2_clean = await _authorize(
                    cid5,
                    secret_val=pc_obj["code"],
                    alias="gemini-2-clean",
                    replace_existing=False,
                )
                assert info2_clean is not None
                self.assertEqual(info2_clean["alias"], "gemini-2-clean")
                self.assertEqual(info2_clean["max_profile"], "readonly")
                self.assertIsNone(store.resolve_access_token(at2_dup))
                self.assertIn(info2_dup["family_id"], revoked_events)
                self.assertIsNotNone(store.resolve_access_token(at2_new))
                self.assertIsNotNone(store.resolve_access_token(at1))
                self.assertEqual({g["alias"] for g in store.list_grants()}, {"gemini-01", "GEMINI-2", "gemini-2-clean"})

            asyncio.run(_run())
        finally:
            if app is not None:
                _close_ctx(app)
            shutil.rmtree(tmp, ignore_errors=True)

    def test_mcp_stdio_generate_pairing_code_with_replace_client(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="gb_pair_ctl_"))
        try:
            home_dir = tmp / "home"
            home_dir.mkdir(parents=True, exist_ok=True)
            bridge = mcp_stdio.StdioMcpBridge(preset="ide", home_dir=home_dir, port=19996)
            posted: list[tuple[str, dict[str, Any]]] = []

            def _fake_api(path: str, *, method: str = "GET", body: dict[str, Any] | None = None, timeout_sec: float = 15.0):
                if method == "GET" and path == "/_local/api/overview":
                    return (
                        {"oauth_grants": [{"family_id": "fam_g4818", "alias": "google-4818", "client_name": "Google"}]},
                        "",
                    )
                posted.append((path, dict(body or {})))
                return (
                    {
                        "ok": True,
                        "code": "ABCD-2345",
                        "ttl_sec": 120,
                        "alias": "gemini-2",
                        "replace_family_id": "fam_g4818",
                        "replace_alias": "google-4818",
                    },
                    "",
                )

            with mock.patch.object(bridge, "_loopback_local_api", side_effect=_fake_api):
                r = bridge.handle_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "gembridge_control",
                            "arguments": {"action": "generate_pairing_code", "client": "google-4818", "alias": "gemini-2"},
                        },
                    }
                )
            assert r is not None
            self.assertFalse(r["result"]["isError"], r)
            sc = r["result"]["structuredContent"]
            self.assertEqual(sc["code"], "ABCD-2345")
            self.assertEqual(sc["replace_family_id"], "fam_g4818")
            self.assertEqual(posted, [("/_local/api/oauth/pairing-code", {"alias": "gemini-2", "replace_family_id": "fam_g4818"})])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
