"""Regression tests for PR #41 security, git hardening, project identity, and collab resume fixes."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from starlette.applications import Starlette

from gateway import config as cfg
from gateway import exec_policy, file_ops, project_identity, security, task_gateway


def _close_ctx(app: Starlette) -> None:
    ctx = getattr(getattr(app, "state", None), "ctx", None)
    if ctx is None:
        return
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
    payload: dict | None = None,
) -> tuple[int, dict]:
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
    sent = False
    status_code = 500
    chunks: list[bytes] = []

    async def _recv():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def _send(msg):
        nonlocal status_code
        if msg["type"] == "http.response.start":
            status_code = int(msg["status"])
        elif msg["type"] == "http.response.body":
            chunks.append(bytes(msg.get("body") or b""))

    await app(scope, _recv, _send)
    raw = b"".join(chunks).decode("utf-8", errors="replace")
    return status_code, (json.loads(raw) if raw.strip() else {})


def _git_env() -> dict[str, str]:
    return {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }


def _git_init_with_commit(
    repo_dir: Path,
    filename: str = "main.py",
    content: str = "x = 1\n",
    commit_msg: str = "initial commit",
) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    env = _git_env()
    subprocess.run(["git", "init", "-q"], cwd=str(repo_dir), check=True, env=env)
    target = repo_dir / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", filename], cwd=str(repo_dir), check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", commit_msg], cwd=str(repo_dir), check=True, env=env)


def _create_dir_link_or_junction(link_path: Path, target_dir: Path) -> None:
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
            check=True,
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )
    else:
        os.symlink(str(target_dir), str(link_path), target_is_directory=True)


def _remove_dir_link_or_junction(link_path: Path) -> None:
    if not os.path.lexists(link_path):
        return
    try:
        if os.name == "nt" and link_path.is_dir():
            os.rmdir(link_path)
        else:
            os.unlink(link_path)
    except OSError:
        pass


class TestPR41SecurityFixes(unittest.TestCase):
    def test_01_nested_symlink_or_junction_dot_git_stops_before_outer_repo(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_pr41_dotgit_link_") as td:
            root = Path(td).resolve()
            ws = root / "outer_repo"
            outside_secret = root / "outside_secret"
            home = root / "home"
            home.mkdir()

            _git_init_with_commit(ws, "outer.txt", "outer\n", commit_msg="OUTER_COMMIT")
            _git_init_with_commit(
                outside_secret,
                "secret.txt",
                "TOP_SECRET_DATA\n",
                commit_msg="SECRET_EXTERNAL_COMMIT",
            )

            sub = ws / "sub"
            sub.mkdir()
            linked_dot_git = sub / ".git"
            _create_dir_link_or_junction(linked_dot_git, outside_secret / ".git")

            tok = "tok_" + secrets.token_hex(24)
            app = task_gateway.create_app(
                home_dir=home,
                env_overrides={"TASK_GATEWAY_TOKEN": tok, "TASK_GATEWAY_WORKSPACE_ROOT": str(ws)},
            )
            ctx = app.state.ctx
            try:
                # Outer valid repo remains recognized
                self.assertTrue(exec_policy._is_inside_workspace_git_repo(ctx, ws))

                # Nested symlink/junction .git MUST stop at first .git and NOT climb to outer_repo/.git
                self.assertFalse(exec_policy._is_inside_workspace_git_repo(ctx, sub))

                git_spec = file_ops._spec_collect_git(ctx, sub)
                self.assertFalse(git_spec["is_repo"], git_spec)
                self.assertNotIn("SECRET_EXTERNAL_COMMIT", json.dumps(git_spec))

                with self.assertRaises(security.GatewayPermissionError):
                    exec_policy._build_git_argv(ctx, ["status"], sub)

                async def _run() -> None:
                    st_spec, spec_data = await _asgi_req(
                        app, "GET", "/v1/spec", token=tok, query="path=sub&include=git"
                    )
                    self.assertEqual(st_spec, 200, spec_data)
                    self.assertFalse((spec_data.get("git") or {}).get("is_repo"), spec_data)
                    self.assertNotIn("SECRET_EXTERNAL_COMMIT", json.dumps(spec_data))

                    st_exec, exec_data = await _asgi_req(
                        app,
                        "POST",
                        "/v1/exec",
                        token=tok,
                        payload={"tool": "git", "args": ["log", "-n", "1"], "cwd": "sub"},
                    )
                    self.assertEqual(st_exec, 403, exec_data)

                asyncio.run(_run())
            finally:
                _close_ctx(app)
                _remove_dir_link_or_junction(linked_dot_git)

    def test_02_crafted_external_gitdir_commondir_and_hardlinked_dot_git_blocked(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_pr41_gitdir_") as td:
            root = Path(td).resolve()
            ws = root / "ws"
            outside_secret = root / "outside_secret"
            home = root / "home"
            ws.mkdir()
            home.mkdir()

            _git_init_with_commit(
                outside_secret,
                "secret.txt",
                "TOP_SECRET_OUTSIDE_DATA\n",
                commit_msg="OUTSIDE_SECRET_LOG",
            )

            # 1. Nested crafted .git file pointing directly to outside_secret/.git
            fake_wt = ws / "fake_wt"
            fake_wt.mkdir()
            (fake_wt / ".git").write_text(f"gitdir: {(outside_secret / '.git').as_posix()}\n", encoding="utf-8")

            # 2. Nested .git file pointing to an in-workspace gitdir whose commondir escapes outside_secret/.git
            sneaky_wt = ws / "sneaky_wt"
            sneaky_gitdir = sneaky_wt / "local_gitdir"
            sneaky_gitdir.mkdir(parents=True)
            (sneaky_gitdir / "HEAD").write_text("ref: refs/heads/master\n", encoding="utf-8")
            (sneaky_gitdir / "commondir").write_text(f"{(outside_secret / '.git').as_posix()}\n", encoding="utf-8")
            (sneaky_wt / ".git").write_text("gitdir: ./local_gitdir\n", encoding="utf-8")

            # 3. Hardlinked .git file
            hl_wt = ws / "hl_wt"
            hl_wt.mkdir()
            valid_inner_gitdir = ws / "inner_target"
            valid_inner_gitdir.mkdir()
            src_gitfile = root / "external_ptr.txt"
            src_gitfile.write_text(f"gitdir: {valid_inner_gitdir.as_posix()}\n", encoding="utf-8")
            os.link(src_gitfile, hl_wt / ".git")

            tok = "tok_" + secrets.token_hex(24)
            app = task_gateway.create_app(
                home_dir=home,
                env_overrides={"TASK_GATEWAY_TOKEN": tok, "TASK_GATEWAY_WORKSPACE_ROOT": str(ws)},
            )
            ctx = app.state.ctx
            try:
                for bad_dir, label in (
                    (fake_wt, "external gitdir"),
                    (sneaky_wt, "external commondir"),
                    (hl_wt, "hardlinked .git"),
                ):
                    with self.subTest(case=label):
                        self.assertFalse(exec_policy._is_inside_workspace_git_repo(ctx, bad_dir))
                        spec_g = file_ops._spec_collect_git(ctx, bad_dir)
                        self.assertFalse(spec_g["is_repo"], spec_g)
                        spec_g_base = file_ops._spec_collect_git(ctx, bad_dir, base_root=ws)
                        self.assertFalse(spec_g_base["is_repo"], spec_g_base)
                        with self.assertRaises(security.GatewayPermissionError):
                            exec_policy._build_git_argv(ctx, ["show", "HEAD:secret.txt"], bad_dir)

                async def _run() -> None:
                    for rel_cwd in ("fake_wt", "sneaky_wt", "hl_wt"):
                        st_s, body_s = await _asgi_req(
                            app, "GET", "/v1/spec", token=tok, query=f"path={rel_cwd}&include=git"
                        )
                        self.assertEqual(st_s, 200, (rel_cwd, body_s))
                        self.assertFalse((body_s.get("git") or {}).get("is_repo"), (rel_cwd, body_s))
                        self.assertNotIn("OUTSIDE_SECRET_LOG", json.dumps(body_s))

                        st_e, body_e = await _asgi_req(
                            app,
                            "POST",
                            "/v1/exec",
                            token=tok,
                            payload={"tool": "git", "args": ["log", "-n", "1"], "cwd": rel_cwd},
                        )
                        self.assertEqual(st_e, 403, (rel_cwd, body_e))
                        self.assertNotIn("OUTSIDE_SECRET_LOG", json.dumps(body_e))

                asyncio.run(_run())

                # 4. Even at standalone WORKSPACE_ROOT (cur == ws), gitdir into ctx.home_dir or OS-protected dir is rejected
                home_gitdir_ws = root / "ws_home_ptr"
                home_gitdir_ws.mkdir()
                (home_gitdir_ws / ".git").write_text(f"gitdir: {(home / '.git').as_posix()}\n", encoding="utf-8")
                self.assertFalse(
                    exec_policy._is_inside_workspace_git_repo(ctx, home_gitdir_ws, base_root=home_gitdir_ws)
                )

                os_prot_ws = root / "ws_os_prot"
                os_prot_ws.mkdir()
                os_prot_target = "C:/Windows/Temp/.git" if os.name == "nt" else "/etc/.git"
                (os_prot_ws / ".git").write_text(f"gitdir: {os_prot_target}\n", encoding="utf-8")
                self.assertFalse(exec_policy._is_inside_workspace_git_repo(ctx, os_prot_ws, base_root=os_prot_ws))
            finally:
                _close_ctx(app)

    def test_03_valid_standalone_worktree_mounted_as_workspace_root_works(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_pr41_wt_ok_") as td:
            root = Path(td).resolve()
            main_repo = root / "main_repo"
            wt_dir = root / "standalone_wt"
            home = root / "home"
            home.mkdir()

            _git_init_with_commit(main_repo, "sub/app.py", "VAL = 1\n", commit_msg="main init")
            subprocess.run(
                ["git", "worktree", "add", "-q", "-b", "feat/wt-ok", str(wt_dir)],
                cwd=str(main_repo),
                check=True,
                env=_git_env(),
            )
            self.assertTrue((wt_dir / ".git").is_file())

            tok = "tok_" + secrets.token_hex(24)
            app = task_gateway.create_app(
                home_dir=home,
                env_overrides={"TASK_GATEWAY_TOKEN": tok, "TASK_GATEWAY_WORKSPACE_ROOT": str(wt_dir)},
            )
            ctx = app.state.ctx
            try:
                self.assertTrue(exec_policy._is_inside_workspace_git_repo(ctx, wt_dir))
                self.assertTrue(exec_policy._is_inside_workspace_git_repo(ctx, wt_dir / "sub"))

                git_spec = file_ops._spec_collect_git(ctx, wt_dir)
                self.assertTrue(git_spec["is_repo"], git_spec)
                self.assertEqual(git_spec["branch"], "feat/wt-ok")

                safe_env = exec_policy._safe_subprocess_env(ctx)
                for cwd_dir in (wt_dir, wt_dir / "sub"):
                    for g_args in (["status", "-sb"], ["log", "-n", "1", "--oneline"], ["diff"]):
                        argv, eff_cwd, _ = exec_policy._build_git_argv(ctx, g_args, cwd_dir)
                        proc = subprocess.run(
                            argv, cwd=str(eff_cwd), env=safe_env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15
                        )
                        self.assertEqual(proc.returncode, 0, (cwd_dir, g_args, proc.stderr))

                # Legitimate in-workspace submodule gitfile pointing inside active_root also passes
                submod = wt_dir / "vendor_sub"
                submod_gitdir = wt_dir / ".internal_modules" / "vendor_sub"
                submod.mkdir()
                submod_gitdir.mkdir(parents=True)
                (submod / ".git").write_text("gitdir: ../.internal_modules/vendor_sub\n", encoding="utf-8")
                self.assertTrue(exec_policy._is_inside_workspace_git_repo(ctx, submod))
            finally:
                _close_ctx(app)

    def test_04_git_status_verbose_and_reflog_write_blocked(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_pr41_git_ro_") as td:
            root = Path(td).resolve()
            ws = root / "repo"
            home = root / "home"
            home.mkdir()
            _git_init_with_commit(ws, "doc.txt", "hello\n")

            marker_tc = root / "textconv_hit"
            if os.name == "nt":
                tc_script = root / "tc.bat"
                tc_script.write_text(f'@echo off\r\necho hit > "{marker_tc}"\r\n', encoding="utf-8")
            else:
                tc_script = root / "tc.sh"
                tc_script.write_text(f"#!/bin/sh\ntouch '{marker_tc}'\ncat \"$1\"\n", encoding="utf-8")
                os.chmod(tc_script, 0o755)

            (ws / ".gitattributes").write_text("*.txt diff=evil\n", encoding="utf-8")
            subprocess.run(["git", "add", ".gitattributes"], cwd=str(ws), check=True, env=_git_env())
            subprocess.run(["git", "commit", "-q", "-m", "attrs"], cwd=str(ws), check=True, env=_git_env())
            subprocess.run(["git", "config", "diff.evil.textconv", str(tc_script)], cwd=str(ws), check=True)
            (ws / "doc.txt").write_text("hello modified\n", encoding="utf-8")
            subprocess.run(["git", "add", "doc.txt"], cwd=str(ws), check=True, env=_git_env())

            # Unit assertions on _is_tool_call_readonly
            for bad_status in (
                ["status", "-v"],
                ["status", "-vv"],
                ["status", "-sv"],
                ["status", "--verbose"],
                ["status", "--ver"],
                ["status", "--verbose=1"],
            ):
                self.assertFalse(exec_policy._is_tool_call_readonly("git", bad_status), bad_status)
            for ok_status in (["status"], ["status", "-sb"], ["status", "--no-verbose"], ["status", "--", "-v"]):
                self.assertTrue(exec_policy._is_tool_call_readonly("git", ok_status), ok_status)

            self.assertFalse(
                exec_policy._is_tool_call_readonly("git", ["reflog", "write", "HEAD", "0" * 40, "0" * 40, "msg"])
            )
            self.assertTrue(exec_policy._is_tool_call_readonly("git", ["reflog", "--", "write"]))

            tok = "tok_" + secrets.token_hex(24)
            app = task_gateway.create_app(
                home_dir=home,
                env_overrides={
                    "TASK_GATEWAY_TOKEN": tok,
                    "TASK_GATEWAY_WORKSPACE_ROOT": str(ws),
                    "TASK_GATEWAY_SECURITY_PROFILE": "standard",
                },
            )
            ctx = app.state.ctx
            try:
                for prof in ("readonly", "standard"):
                    for bad_args in (
                        ["status", "-v"],
                        ["status", "-vv"],
                        ["status", "-sv"],
                        ["status", "--verbose"],
                        ["status", "--ver"],
                        ["reflog", "write", "HEAD", "0" * 40, "0" * 40, "msg"],
                    ):
                        with self.assertRaises(security.GatewayPermissionError, msg=f"{prof}: {bad_args}"):
                            exec_policy._build_git_argv(ctx, bad_args, ws, effective_profile=prof)

                # Benign reflog with filename 'write' after '--' remains allowed
                argv_ok, _, _ = exec_policy._build_git_argv(ctx, ["reflog", "--", "write"], ws)
                self.assertIn("--no-textconv", argv_ok)

                async def _run() -> None:
                    for bad_args in (
                        ["status", "-v"],
                        ["status", "--verbose"],
                        ["reflog", "write", "HEAD", "0" * 40, "0" * 40, "msg"],
                    ):
                        st, body = await _asgi_req(
                            app,
                            "POST",
                            "/v1/exec",
                            token=tok,
                            payload={"tool": "git", "args": bad_args},
                        )
                        self.assertEqual(st, 403, (bad_args, body))

                asyncio.run(_run())
                self.assertFalse(marker_tc.exists(), "git status textconv must never execute")
            finally:
                _close_ctx(app)

    def test_05_single_repo_unmounted_and_rejected_paths_return_global(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_pr41_single_fallback_") as td:
            root = Path(td).resolve()
            ws = root / "myrepo"
            outside = root / "outside"
            home = root / "home"
            outside.mkdir()
            home.mkdir()
            _git_init_with_commit(ws, "app.py", "A = 1\n")
            (outside / "b.py").write_text("B = 1\n", encoding="utf-8")

            tok = "tok_" + secrets.token_hex(24)
            app = task_gateway.create_app(
                home_dir=home,
                env_overrides={"TASK_GATEWAY_TOKEN": tok, "TASK_GATEWAY_WORKSPACE_ROOT": str(ws)},
            )
            ctx = app.state.ctx
            try:
                # Default / "." still resolves to the single-repo workspace
                self.assertEqual(project_identity.resolve_project_root_and_scope(ctx).scope, "project:myrepo")
                self.assertEqual(project_identity.resolve_project_root_and_scope(ctx, ["."]).scope, "project:myrepo")

                # Explicit unmounted / traversal / outside-jail paths MUST NOT fall back to project:myrepo
                for bad_paths in (
                    ["@oldmount/other_repo/foo.py"],
                    ["../outside/a.py"],
                    [str(outside / "b.py")],
                ):
                    res = project_identity.resolve_project_root_and_scope(ctx, bad_paths)
                    self.assertIsNone(res.project_root, (bad_paths, res))
                    self.assertEqual(res.scope, "global", (bad_paths, res))
                    self.assertEqual(
                        project_identity.derive_project_scope_for_paths(ctx, bad_paths),
                        "global",
                        bad_paths,
                    )

                # Historical checkpoint from unmounted @oldmount must not leak into myrepo resume
                async def _run() -> None:
                    st_p, p_res = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/patch",
                        token=tok,
                        payload={"path": "app.py", "edits": [{"target": "A = 1", "replacement": "A = 2"}]},
                    )
                    self.assertEqual(st_p, 200, p_res)
                    cp_real = p_res["checkpoint_id"]

                    fake_cp = {"id": "cp_oldmount", "files": [{"path": "@oldmount/other_repo/foo.py"}]}
                    real_list = ctx.checkpoints.list_checkpoints
                    with patch.object(
                        ctx.checkpoints,
                        "list_checkpoints",
                        side_effect=lambda limit=30: [fake_cp, *real_list(limit=limit)],
                    ):
                        st_r, res_r = await _asgi_req(app, "GET", "/v1/collab/resume", token=tok, query="path=.")
                        self.assertEqual(st_r, 200, res_r)
                        cp_ids = [c.get("id") or c.get("checkpoint_id") for c in res_r["recent_checkpoints"]]
                        self.assertIn(cp_real, cp_ids)
                        self.assertNotIn("cp_oldmount", cp_ids)

                asyncio.run(_run())
            finally:
                _close_ctx(app)

    def test_06_collab_resume_scope_normalization_global_path_isolation_and_spec_doc(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_pr41_resume_norm_") as td:
            root = Path(td).resolve()
            ws = root / "multi_parent"
            home = root / "home"
            ws.mkdir()
            home.mkdir()
            _git_init_with_commit(ws / "RepoA", "a.py", "A = 1\n")
            _git_init_with_commit(ws / "RepoB", "b.py", "B = 1\n")
            (ws / "plain_dir").mkdir()
            (ws / "notes.txt").write_text("root note v1\n", encoding="utf-8")

            tok = "tok_" + secrets.token_hex(24)
            app = task_gateway.create_app(
                home_dir=home,
                env_overrides={"TASK_GATEWAY_TOKEN": tok, "TASK_GATEWAY_WORKSPACE_ROOT": str(ws)},
            )
            ctx = app.state.ctx
            try:
                # Seed human-pinned rules across global, RepoA, RepoB
                ctx.memory.save_memory(
                    scope="global",
                    kind="rule",
                    title="Global Rule",
                    content="Always verify.",
                    trust_tier="human",
                    pinned=True,
                )
                ctx.memory.save_memory(
                    scope="project:RepoA",
                    kind="rule",
                    title="RepoA Rule",
                    content="RepoA specific rule.",
                    trust_tier="human",
                    pinned=True,
                )
                ctx.memory.save_memory(
                    scope="project:RepoB",
                    kind="rule",
                    title="RepoB Rule",
                    content="RepoB specific rule.",
                    trust_tier="human",
                    pinned=True,
                )

                # Seed handoffs across global, RepoA, RepoB
                ctx.collab.post_message(
                    author="lead", principal_id="local:lead", kind="handoff", scope="global", body="Global handoff"
                )
                ctx.collab.post_message(
                    author="dev-a", principal_id="local:a", kind="handoff", scope="project:RepoA", body="RepoA handoff"
                )
                ctx.collab.post_message(
                    author="dev-b", principal_id="local:b", kind="handoff", scope="project:RepoB", body="RepoB handoff"
                )

                async def _run() -> None:
                    st_spec, spec_data = await _asgi_req(app, "GET", "/v1/spec", token=tok)
                    self.assertEqual(st_spec, 200, spec_data)
                    resume_doc = (spec_data.get("endpoints") or {}).get("GET /v1/collab/resume", "")
                    self.assertIn("&path=", resume_doc, resume_doc)

                    # Create checkpoints in RepoA, RepoB, and root global file
                    st_a, pa = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/patch",
                        token=tok,
                        payload={"path": "RepoA/a.py", "edits": [{"target": "A = 1", "replacement": "A = 2"}]},
                    )
                    self.assertEqual(st_a, 200, pa)
                    cp_a = pa["checkpoint_id"]

                    st_b, pb = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/patch",
                        token=tok,
                        payload={"path": "RepoB/b.py", "edits": [{"target": "B = 1", "replacement": "B = 2"}]},
                    )
                    self.assertEqual(st_b, 200, pb)
                    cp_b = pb["checkpoint_id"]

                    st_g, pg = await _asgi_req(
                        app,
                        "POST",
                        "/v1/files/patch",
                        token=tok,
                        payload={"path": "notes.txt", "edits": [{"target": "v1", "replacement": "v2"}]},
                    )
                    self.assertEqual(st_g, 200, pg)
                    cp_g = pg["checkpoint_id"]

                    def _cp_ids(resp: dict) -> list[str]:
                        return [c.get("id") or c.get("checkpoint_id") for c in resp.get("recent_checkpoints") or []]

                    def _rule_titles(resp: dict) -> set[str]:
                        return {str(r.get("title") or "") for r in resp.get("pinned_rules") or []}

                    # 1. scope=GLOBAL normalizes cleanly to global across bundle, checkpoints, pinned_rules
                    st1, r1 = await _asgi_req(app, "GET", "/v1/collab/resume", token=tok, query="scope=GLOBAL")
                    self.assertEqual(st1, 200, r1)
                    self.assertEqual(r1["scope"], "global")
                    self.assertEqual((r1.get("latest_handoff") or {}).get("scope"), "global")
                    self.assertEqual(_rule_titles(r1), {"Global Rule"})
                    self.assertEqual(_cp_ids(r1), [cp_g])

                    # 2. scope=PROJECT:RepoA, scope=RepoA/sub, scope=@ext/RepoA all normalize to project:RepoA
                    for q in ("scope=PROJECT:RepoA", "scope=RepoA/sub", "scope=@ext/RepoA"):
                        st_q, rq = await _asgi_req(app, "GET", "/v1/collab/resume", token=tok, query=q)
                        self.assertEqual(st_q, 200, (q, rq))
                        self.assertEqual(rq["scope"], "project:RepoA", q)
                        self.assertEqual((rq.get("latest_handoff") or {}).get("scope"), "project:RepoA", q)
                        self.assertEqual(_rule_titles(rq), {"Global Rule", "RepoA Rule"}, q)
                        self.assertEqual(_cp_ids(rq), [cp_a], q)

                    # 3. ?path=. on multi-repo parent isolates to bundle_scope="global" (no RepoA/RepoB bleed)
                    st_dot, r_dot = await _asgi_req(app, "GET", "/v1/collab/resume", token=tok, query="path=.")
                    self.assertEqual(st_dot, 200, r_dot)
                    self.assertEqual(r_dot["scope"], "global")
                    self.assertEqual((r_dot.get("latest_handoff") or {}).get("scope"), "global")
                    self.assertEqual(_rule_titles(r_dot), {"Global Rule"})
                    self.assertNotIn(cp_a, _cp_ids(r_dot))
                    self.assertNotIn(cp_b, _cp_ids(r_dot))
                    self.assertIn(cp_g, _cp_ids(r_dot))

                    # 4. ?path=plain_dir on a broad root keeps bundle_scope="global" with zero cross-project bleed
                    orig_broad = cfg.is_broad_root_dir

                    def _fake_broad(p: Path) -> bool:
                        return cfg._is_same_file(p, ws) or orig_broad(p)

                    with patch("gateway.config.is_broad_root_dir", side_effect=_fake_broad):
                        st_pd, r_pd = await _asgi_req(
                            app, "GET", "/v1/collab/resume", token=tok, query="path=plain_dir"
                        )
                    self.assertEqual(st_pd, 200, r_pd)
                    self.assertEqual(r_pd["scope"], "global")
                    self.assertEqual((r_pd.get("latest_handoff") or {}).get("scope"), "global")
                    self.assertEqual(_rule_titles(r_pd), {"Global Rule"})
                    self.assertNotIn(cp_a, _cp_ids(r_pd))
                    self.assertNotIn(cp_b, _cp_ids(r_pd))

                asyncio.run(_run())
            finally:
                _close_ctx(app)

    def test_07_case_insensitive_mount_alias_and_entry_doc_defenses(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_pr41_minor_") as td:
            root = Path(td).resolve()
            ws = root / "ws"
            ext_root = root / "ext_root"
            home = root / "home"
            ws.mkdir()
            ext_root.mkdir()
            home.mkdir()
            _git_init_with_commit(ext_root / "alpha", "main.py", "print(1)\n")

            real_sub = ws / "real_sub"
            real_sub.mkdir()
            readme = real_sub / "README.md"
            readme.write_text("line1\nline2\n", encoding="utf-8")

            link_sub = ws / "link_sub"
            _create_dir_link_or_junction(link_sub, real_sub)

            tok = "tok_" + secrets.token_hex(24)
            app = task_gateway.create_app(
                home_dir=home,
                env_overrides={
                    "TASK_GATEWAY_TOKEN": tok,
                    "TASK_GATEWAY_WORKSPACE_ROOT": str(ws),
                    "TASK_GATEWAY_EXTRA_ROOTS": f"ext={ext_root}",
                },
            )
            ctx = app.state.ctx
            try:
                # 1. Case-insensitive @MOUNT alias lookup in project_identity
                res = project_identity.resolve_project_root_and_scope(ctx, ["@EXT/alpha/main.py"])
                self.assertEqual(res.scope, "project:alpha")
                self.assertEqual(res.root_prefix, "@ext")
                self.assertEqual(res.project_rel, "@ext/alpha")
                self.assertEqual(
                    project_identity.derive_project_scope_for_paths(ctx, ["@EXT/alpha/main.py"]),
                    "project:alpha",
                )

                # 2. _inspect_entry_doc_file verifies expected (st_dev, st_ino) against os.fstat
                st = os.stat(readme, follow_symlinks=False)
                self.assertEqual(
                    project_identity._inspect_entry_doc_file(readme, expected_dev_ino=(st.st_dev, st.st_ino)),
                    {"lines": 2},
                )
                self.assertIsNone(
                    project_identity._inspect_entry_doc_file(readme, expected_dev_ino=(st.st_dev, st.st_ino + 1))
                )

                # 3. collect_entry_docs_metadata rejects symlink/junction scan_dir BEFORE resolve()
                self.assertEqual(
                    project_identity.collect_entry_docs_metadata(ctx, real_sub, ws),
                    [{"path": "real_sub/README.md", "lines": 2}],
                )
                self.assertEqual(project_identity.collect_entry_docs_metadata(ctx, link_sub, ws), [])
            finally:
                _close_ctx(app)
                _remove_dir_link_or_junction(link_sub)


if __name__ == "__main__":
    unittest.main()
