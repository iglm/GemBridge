"""Dedicated regression tests for field-test P0-1/P0-2/P1-1/P1-2 fixes:
- security.py: `_check_pre_resolve_links` logical `nonexistent/../existing_symlink` hardening
- file_ops.py & runtime_extras.py: safe empty-dir rollback on `_commit_all` & `CheckpointStore.restore_checkpoint`
- runtime_extras.py: `_PARTIAL_SECRET_TAIL_RE` 14-prefix sync
- exec_policy.py: canonical Windows env keys, single-line `_format_proc_output` zero-leak & raw-offset mapping,
  virtual post-write overlay across all `must_exist` runner sites
- verify_and_compact.py: `validate_verify_spec` virtual post-write overlay + `reject_links=True`,
  unified `_cap_line` / `_join_head_tail_bounded` across all compactors, and `infer_exec_failure_hint` + `run_inline_verify` wiring.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from gateway import (
    config as cfg,
    context,
    exec_policy,
    file_ops,
    runtime_extras,
    security,
    task_gateway,
    verify_and_compact,
)


def _create_dir_link_or_junction(link_path: Path, target_dir: Path) -> bool:
    if os.name == "nt":
        cp = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
        )
        return cp.returncode == 0
    try:
        os.symlink(str(target_dir), str(link_path), target_is_directory=True)
        return True
    except OSError:
        return False


def _remove_dir_link_or_junction(link_path: Path) -> None:
    if not os.path.lexists(link_path):
        return
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "rmdir", str(link_path)], capture_output=True)
    else:
        try:
            link_path.unlink()
        except OSError:
            pass


def _make_ctx(root: Path, *, profile: str = "standard", extra_roots: str = "") -> tuple[context.GatewayContext, Path]:
    ws = (root / "ws").resolve()
    home = (root / "home").resolve()
    ws.mkdir(parents=True, exist_ok=True)
    home.mkdir(parents=True, exist_ok=True)
    env_over = {
        "TASK_GATEWAY_TOKEN": "tok_" + secrets.token_hex(24),
        "TASK_GATEWAY_WORKSPACE_ROOT": str(ws),
        "TASK_GATEWAY_SECURITY_PROFILE": profile,
        "TASK_GATEWAY_ALLOW_SHELL": "1" if profile == "power" else "0",
        "TASK_GATEWAY_READ_ONLY": "1" if profile == "readonly" else "0",
    }
    if extra_roots:
        env_over["TASK_GATEWAY_EXTRA_ROOTS"] = extra_roots
    app = task_gateway.create_app(home_dir=home, env_overrides=env_over)
    return app.state.ctx, ws


def _close_ctx(ctx: context.GatewayContext) -> None:
    if ctx.memory is not None:
        ctx.memory.close()
    if ctx.collab is not None:
        ctx.collab.close()
    ctx.flush_and_close_log_handles()


class TestSecurityPreResolveLinksHardening(unittest.TestCase):
    def test_nonexistent_dotdot_existing_symlink_blocked_relative_and_absolute(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_ft_link_") as td:
            root = Path(td).resolve()
            ctx, ws = _make_ctx(root, profile="standard")
            real_dir = ws / "real_target"
            real_dir.mkdir()
            (real_dir / "a.py").write_text("x = 1\n", encoding="utf-8")
            link_dir = ws / "existing_link"
            created = _create_dir_link_or_junction(link_dir, real_dir)
            try:
                self.assertTrue(created, "Expected directory junction/symlink creation to succeed")

                # Relative bypass attempts: nonexistent/../existing_link[/...]
                for bad_rel in (
                    "nonexistent/../existing_link",
                    "nonexistent/../existing_link/a.py",
                    "nonexistent/sub/../../existing_link/new.py",
                    "real_target/nonexistent/../../existing_link/a.py",
                    "existing_link/../real_target/a.py",
                ):
                    with self.subTest(bad_rel=bad_rel):
                        with self.assertRaises(security.GatewayPermissionError):
                            security.resolve_workspace_path_with_root(
                                ctx, bad_rel, must_exist=False, reject_links=True
                            )

                # Absolute path variants (also exercises _resolve_relative_to_cwd)
                for bad_abs in (
                    str(ws / "nonexistent" / ".." / "existing_link"),
                    str(ws / "nonexistent" / ".." / "existing_link" / "a.py"),
                    str(ws / "existing_link" / ".." / "real_target" / "a.py"),
                ):
                    with self.subTest(bad_abs=bad_abs):
                        with self.assertRaises(security.GatewayPermissionError):
                            security.resolve_workspace_path_with_root(
                                ctx, bad_abs, must_exist=False, reject_links=True
                            )

                # Relative-to-cwd variant from a planned non-existent subdir
                planned_cwd = ws / "newsub"
                with self.assertRaises(security.GatewayPermissionError):
                    security._resolve_relative_to_cwd(
                        ctx, "../existing_link/a.py", planned_cwd, must_exist=False, reject_links=True
                    )

                # Benign normalized path without symlinks MUST still succeed
                ok_res, ok_rel, _, _ = security.resolve_workspace_path_with_root(
                    ctx, "real_target/../real_target/a.py", must_exist=True, reject_links=True
                )
                self.assertEqual(ok_res, (real_dir / "a.py").resolve())
                self.assertEqual(ok_rel, "real_target/a.py")
            finally:
                _remove_dir_link_or_junction(link_dir)
                _close_ctx(ctx)


class TestVirtualOverlayAndVerifySpec(unittest.TestCase):
    def test_validate_verify_spec_with_planned_overlay_and_fail_closed_policies(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_ft_vspec_") as td:
            root = Path(td).resolve()
            ro_mount = (root / "ro_mount").resolve()
            ro_mount.mkdir()
            ctx, ws = _make_ctx(root, profile="standard", extra_roots=f"rodata={ro_mount}:ro")
            existing_file = ws / "existing.txt"
            existing_file.write_text("hello\n", encoding="utf-8")
            real_sub = ws / "real_sub"
            real_sub.mkdir()
            link_sub = ws / "link_sub"
            link_ok = _create_dir_link_or_junction(link_sub, real_sub)
            try:
                self.assertTrue(link_ok)

                planned_dirs = frozenset(
                    cfg._canonical_key(ws / p, already_resolved=True)
                    for p in ("a", "a/b", "a/b/c", "newpkg", "newsub")
                )
                planned_files = frozenset(
                    cfg._canonical_key(ws / p, already_resolved=True)
                    for p in (
                        "a/b/c/mod.py",
                        "a/b/c/test_mod.py",
                        "newpkg/test_a.py",
                        "newsub/mod.py",
                        "newsub/pytest.ini",
                        "newsub/ruff.toml",
                        "newsub/mypy.ini",
                        "newsub/Cargo.toml",
                        "newsub/note.txt",
                        "newsub/package.json",
                    )
                )

                # 1) Nested new subdir `a/b/c` as verify_cwd + py_compile planned file
                spec1 = verify_and_compact.validate_verify_spec(
                    ctx,
                    {"tool": "python_check", "args": ["py_compile", "mod.py"]},
                    verify_cwd="a/b/c",
                    verify_timeout_sec=15,
                    planned_files=planned_files,
                    planned_dirs=planned_dirs,
                )
                self.assertTrue(spec1.get("_deferred_verify"))
                self.assertEqual(spec1["verify_cwd"], "a/b/c")
                self.assertEqual(spec1["verify_timeout_sec"], 15)
                self.assertEqual(spec1["raw"], {"tool": "python_check", "args": ["py_compile", "mod.py"]})

                # 2) unittest -s / --start-directory= / -snewpkg on planned dir
                for ut_args in (
                    ["unittest", "discover", "-s", "newpkg", "-p", "test_*.py"],
                    ["unittest", "discover", "--start-directory=newpkg"],
                    ["unittest", "discover", "-snewpkg"],
                ):
                    sp = verify_and_compact.validate_verify_spec(
                        ctx,
                        {"tool": "python_check", "args": ut_args},
                        planned_files=planned_files,
                        planned_dirs=planned_dirs,
                    )
                    self.assertTrue(sp.get("_deferred_verify"), ut_args)

                # Passing a planned FILE to unittest -s (requires dir) MUST fail pre-write
                with self.assertRaises(ValueError):
                    verify_and_compact.validate_verify_spec(
                        ctx,
                        {"tool": "python_check", "args": ["unittest", "discover", "-s", "newsub/mod.py"]},
                        planned_files=planned_files,
                        planned_dirs=planned_dirs,
                    )

                # 3) pytest -c / --config-file / --rootdir on planned paths
                for pt_args in (
                    ["-c", "newsub/pytest.ini", "-q"],
                    ["--config-file=newsub/pytest.ini", "--rootdir", "newsub"],
                    ["-cnewsub/pytest.ini"],
                ):
                    sp = verify_and_compact.validate_verify_spec(
                        ctx,
                        {"tool": "pytest", "args": pt_args},
                        planned_files=planned_files,
                        planned_dirs=planned_dirs,
                    )
                    self.assertTrue(sp.get("_deferred_verify"), pt_args)

                # 4) git -C newsub status succeeds (deferred), but disallowed git subcommand fails pre-write!
                sp_git = verify_and_compact.validate_verify_spec(
                    ctx,
                    {"tool": "git", "args": ["-C", "newsub", "status"]},
                    planned_files=planned_files,
                    planned_dirs=planned_dirs,
                )
                self.assertTrue(sp_git.get("_deferred_verify"))
                with self.assertRaises(security.GatewayPermissionError):
                    verify_and_compact.validate_verify_spec(
                        ctx,
                        {"tool": "git", "args": ["-C", "newsub", "push", "origin", "main"]},
                        planned_files=planned_files,
                        planned_dirs=planned_dirs,
                    )

                # 5) py_compile, ruff --config, mypy --config-file, rg, cargo_check, session_sync, npm_test
                sp_pyc = verify_and_compact.validate_verify_spec(
                    ctx,
                    "python -m py_compile newsub/mod.py",
                    planned_files=planned_files,
                    planned_dirs=planned_dirs,
                )
                self.assertTrue(sp_pyc.get("_deferred_verify"))

                sp_ruff = verify_and_compact.validate_verify_spec(
                    ctx,
                    {"tool": "python_check", "args": ["ruff", "check", "--config", "newsub/ruff.toml", "newsub"]},
                    planned_files=planned_files,
                    planned_dirs=planned_dirs,
                )
                self.assertTrue(sp_ruff.get("_deferred_verify"))

                sp_mypy = verify_and_compact.validate_verify_spec(
                    ctx,
                    {"tool": "python_check", "args": ["mypy", "--config-file=newsub/mypy.ini", "newsub"]},
                    planned_files=planned_files,
                    planned_dirs=planned_dirs,
                )
                self.assertTrue(sp_mypy.get("_deferred_verify"))

                with patch.object(exec_policy, "_resolve_rg_exec", return_value="rg"):
                    sp_rg = verify_and_compact.validate_verify_spec(
                        ctx,
                        {"tool": "rg", "args": ["hello", "newsub"]},
                        planned_files=planned_files,
                        planned_dirs=planned_dirs,
                    )
                    self.assertTrue(sp_rg.get("_deferred_verify"))

                with patch.object(exec_policy, "_find_safe_exec", return_value="cargo"):
                    sp_cargo = verify_and_compact.validate_verify_spec(
                        ctx,
                        {"tool": "cargo_check", "args": ["check", "--manifest-path", "newsub/Cargo.toml"]},
                        planned_files=planned_files,
                        planned_dirs=planned_dirs,
                    )
                    self.assertTrue(sp_cargo.get("_deferred_verify"))

                sp_ss = verify_and_compact.validate_verify_spec(
                    ctx,
                    {"tool": "session_sync", "args": ["report", "--file", "newsub/note.txt"]},
                    planned_files=planned_files,
                    planned_dirs=planned_dirs,
                )
                self.assertTrue(sp_ss.get("_deferred_verify"))

                with patch.object(exec_policy, "_find_safe_exec", return_value="npm"):
                    sp_npm = verify_and_compact.validate_verify_spec(
                        ctx,
                        {"tool": "npm_test", "args": ["custom_verify"]},
                        verify_cwd="newsub",
                        planned_files=planned_files,
                        planned_dirs=planned_dirs,
                    )
                    self.assertTrue(sp_npm.get("_deferred_verify"))

                # 6) Symlink/junction verify_cwd & traversal rejected even with planned overlay
                for bad_cwd in ("link_sub", "nonexistent/../link_sub"):
                    with self.subTest(bad_cwd=bad_cwd):
                        with self.assertRaises(security.GatewayPermissionError):
                            verify_and_compact.validate_verify_spec(
                                ctx,
                                {"tool": "python_check", "args": ["py_compile", "mod.py"]},
                                verify_cwd=bad_cwd,
                                planned_files=planned_files,
                                planned_dirs=planned_dirs,
                            )

                # Symlink verify_cwd also rejected WITHOUT overlay (`reject_links=True` always on!)
                with self.assertRaises(security.GatewayPermissionError):
                    verify_and_compact.validate_verify_spec(
                        ctx,
                        {"tool": "git", "args": ["status"]},
                        verify_cwd="link_sub",
                    )

                # 7) Existing regular file as verify_cwd rejected
                with self.assertRaises(ValueError):
                    verify_and_compact.validate_verify_spec(
                        ctx,
                        {"tool": "git", "args": ["status"]},
                        verify_cwd="existing.txt",
                        planned_files=planned_files,
                        planned_dirs=planned_dirs,
                    )

                # 8) Non-allowlisted command, forbidden flag, pure sleep, read-only profile, :ro mount ALL fail pre-write!
                with self.assertRaises(security.GatewayPermissionError):
                    verify_and_compact.validate_verify_spec(
                        ctx,
                        "echo not_allowlisted",
                        verify_cwd="a/b/c",
                        planned_files=planned_files,
                        planned_dirs=planned_dirs,
                    )
                with self.assertRaises(security.GatewayPermissionError):
                    verify_and_compact.validate_verify_spec(
                        ctx,
                        {"tool": "python_check", "args": ["py_compile", "-x", "mod.py"]},
                        verify_cwd="a/b/c",
                        planned_files=planned_files,
                        planned_dirs=planned_dirs,
                    )
                with self.assertRaises(ValueError):
                    verify_and_compact.validate_verify_spec(
                        ctx,
                        "sleep 10",
                        verify_cwd="a/b/c",
                        effective_profile="power",
                        planned_files=planned_files,
                        planned_dirs=planned_dirs,
                    )
                with self.assertRaises(security.GatewayPermissionError):
                    verify_and_compact.validate_verify_spec(
                        ctx,
                        {"tool": "git", "args": ["status"]},
                        verify_cwd="a/b/c",
                        effective_profile="readonly",
                        planned_files=planned_files,
                        planned_dirs=planned_dirs,
                    )
                with self.assertRaises(security.GatewayPermissionError):
                    verify_and_compact.validate_verify_spec(
                        ctx,
                        {"tool": "git", "args": ["status"]},
                        verify_cwd="@rodata",
                        planned_files=planned_files,
                        planned_dirs=planned_dirs,
                    )
                # Unplanned missing path still raises FileNotFoundError
                with self.assertRaises(FileNotFoundError):
                    verify_and_compact.validate_verify_spec(
                        ctx,
                        {"tool": "python_check", "args": ["py_compile", "does_not_exist.py"]},
                        planned_files=planned_files,
                        planned_dirs=planned_dirs,
                    )
            finally:
                _remove_dir_link_or_junction(link_sub)
                _close_ctx(ctx)


class TestSafeEmptyDirRollback(unittest.TestCase):
    def test_commit_all_rollback_prunes_created_empty_dirs_only(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_ft_rb_") as td:
            root = Path(td).resolve()
            ctx, ws = _make_ctx(root, profile="standard")
            existing_empty = ws / "pre_existing_empty"
            existing_empty.mkdir()
            try:
                files_spec = [
                    {
                        "path": "pre_existing_empty/new_a/new_b/first.py",
                        "create_if_missing": True,
                        "content": "a = 1\n",
                    },
                    {
                        "path": "other_new/deep/second.py",
                        "create_if_missing": True,
                        "content": "b = 2\n",
                    },
                ]
                real_atomic_write = file_ops._atomic_write_bytes
                call_count = 0

                def _fail_second(resolved: Path, out_bytes: bytes) -> None:
                    nonlocal call_count
                    call_count += 1
                    if call_count == 2:
                        # Simulate mkdir succeeding before atomic write fails
                        resolved.parent.mkdir(parents=True, exist_ok=True)
                        raise OSError("simulated disk full on second file")
                    real_atomic_write(resolved, out_bytes)

                with patch.object(file_ops, "_atomic_write_bytes", side_effect=_fail_second):
                    resp = asyncio.run(
                        file_ops._execute_multi_file_patch(
                            ctx, "127.0.0.1", "/v1/files/patch_multi", files_spec
                        )
                    )
                self.assertEqual(resp.status_code, 500)
                body = json.loads(resp.body.decode("utf-8"))
                self.assertFalse(body["ok"])
                self.assertIn("pre_existing_empty/new_a/new_b/first.py", body["rolled_back"])

                # Created files and created empty dirs must be pruned
                self.assertFalse((ws / "pre_existing_empty" / "new_a" / "new_b" / "first.py").exists())
                self.assertFalse((ws / "pre_existing_empty" / "new_a" / "new_b").exists())
                self.assertFalse((ws / "pre_existing_empty" / "new_a").exists())
                self.assertFalse((ws / "other_new" / "deep").exists())
                self.assertFalse((ws / "other_new").exists())
                # Pre-existing empty dir MUST remain untouched!
                self.assertTrue(existing_empty.is_dir())
            finally:
                _close_ctx(ctx)

    def test_checkpoint_restore_prunes_created_empty_dirs_and_respects_existing_and_nonempty_and_links(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_ft_cp_") as td:
            root = Path(td).resolve()
            ctx, ws = _make_ctx(root, profile="standard")
            existing_empty = ws / "pre_existing"
            existing_empty.mkdir()
            link_target = ws / "real_keep"
            link_target.mkdir()
            try:
                # Case 1: pure newly created nested file -> checkpoint -> write -> restore prunes new_x/new_y, keeps pre_existing
                target1 = existing_empty / "new_x" / "new_y" / "mod.py"
                cp1 = ctx.checkpoints.create_checkpoint("test_create", [(target1, "pre_existing/new_x/new_y/mod.py")])
                self.assertIsNotNone(cp1)
                target1.parent.mkdir(parents=True, exist_ok=True)
                target1.write_text("x = 1\n", encoding="utf-8")

                res1 = ctx.checkpoints.restore_checkpoint(cp1["id"])
                self.assertTrue(res1["ok"])
                self.assertFalse(target1.exists())
                self.assertFalse((existing_empty / "new_x" / "new_y").exists())
                self.assertFalse((existing_empty / "new_x").exists())
                self.assertTrue(existing_empty.is_dir())

                # Case 2: non-empty intermediate created dir (unrelated file added later) -> rmdir only removes empty leaf!
                target2 = existing_empty / "shared_new" / "leaf_new" / "a.py"
                cp2 = ctx.checkpoints.create_checkpoint("test_nonempty", [(target2, "pre_existing/shared_new/leaf_new/a.py")])
                self.assertIsNotNone(cp2)
                target2.parent.mkdir(parents=True, exist_ok=True)
                target2.write_text("a = 1\n", encoding="utf-8")
                unrelated = existing_empty / "shared_new" / "keep.txt"
                unrelated.write_text("keep\n", encoding="utf-8")

                res2 = ctx.checkpoints.restore_checkpoint(cp2["id"])
                self.assertTrue(res2["ok"])
                self.assertFalse(target2.exists())
                self.assertFalse((existing_empty / "shared_new" / "leaf_new").exists())
                self.assertTrue(unrelated.is_file())
                self.assertTrue((existing_empty / "shared_new").is_dir())

                # Case 3: directory replaced by junction/symlink before restore MUST NOT be removed
                target3 = ws / "sym_case" / "sub" / "f.py"
                cp3 = ctx.checkpoints.create_checkpoint("test_link", [(target3, "sym_case/sub/f.py")])
                self.assertIsNotNone(cp3)
                # Create sym_case as a junction pointing to link_target (target3 itself does not exist)
                if _create_dir_link_or_junction(ws / "sym_case", link_target):
                    try:
                        # Pass 1 rejects symlink ancestor on restore (fail-closed!)
                        with self.assertRaises(PermissionError):
                            ctx.checkpoints.restore_checkpoint(cp3["id"])
                        self.assertTrue(os.path.lexists(ws / "sym_case"))
                        self.assertTrue(link_target.is_dir())
                    finally:
                        _remove_dir_link_or_junction(ws / "sym_case")
            finally:
                _close_ctx(ctx)


class TestUnifiedHeadTailBoundedCompactor(unittest.TestCase):
    def test_exit0_long_head_lines_preserve_marker_and_tail(self) -> None:
        head = [f"HEAD_LINE_{i:02d} " + ("H" * 280) for i in range(15)]
        middle = [f"MID_NOISE_{i:02d} " + ("M" * 80) for i in range(40)]
        tail = [f"TAIL_SUMMARY_{i:02d}: OK" for i in range(15)]
        raw = "\n".join(head + middle + tail)
        res = verify_and_compact.compact_command_output(raw, "", tool="shell", exit_code=0, max_chars=1200)
        summary = res["summary"]
        self.assertLessEqual(len(summary), 1200)
        self.assertIn("HEAD_LINE_00", summary)
        self.assertIn("omitted", summary)
        self.assertIn("TAIL_SUMMARY_14: OK", summary)

    def test_single_20kb_mega_line_splits_head_marker_tail(self) -> None:
        mega = "START_SENTINEL_" + ("A" * 20000) + "_END_SENTINEL"
        for cap in (1000, 300, 120):
            with self.subTest(cap=cap):
                out = verify_and_compact._join_head_tail_bounded([mega], cap)
                self.assertLessEqual(len(out), cap)
                self.assertIn("START_SENTINEL_", out)
                self.assertIn("omitted", out)
                self.assertIn("_END_SENTINEL", out)

    def test_10kb_stdout_plus_short_stderr_preserves_stderr(self) -> None:
        huge_stdout = "\n".join(f"stdout error noise line {i:03d}: " + ("X" * 180) for i in range(60))
        short_stderr = "FATAL_STDERR_SENTINEL: database connection refused"
        for rc in (0, 1):
            with self.subTest(rc=rc):
                res = verify_and_compact.compact_command_output(
                    huge_stdout, short_stderr, tool="shell", exit_code=rc, max_chars=1000
                )
                self.assertLessEqual(len(res["summary"]), 1000)
                self.assertIn("FATAL_STDERR_SENTINEL", res["summary"])

    def test_verbose_framework_failures_keep_final_summaries_and_strict_bounds(self) -> None:
        # go_test verbose failure
        go_lines = [f"    pkg/file_{i}.go:{i + 1}: unexpected failure " + ("g" * 160) for i in range(40)]
        go_lines.extend(["--- FAIL: TestFinalCase (0.02s)", "FAIL\texample.com/finalpkg\t0.123s"])
        res_go = verify_and_compact.compact_command_output("\n".join(go_lines), "", tool="go_test", exit_code=1, max_chars=1200)
        self.assertEqual(res_go["framework"], "go_test")
        self.assertLessEqual(len(res_go["summary"]), 1200)
        self.assertIn("FAIL\texample.com/finalpkg", res_go["summary"])

        # cargo verbose failure
        cargo_lines = [f"error[E0308]: mismatched types case {i} " + ("c" * 160) for i in range(40)]
        cargo_lines.append("test result: FAILED. 0 passed; 40 failed; FINAL_CARGO_VERDICT")
        res_cargo = verify_and_compact.compact_command_output("\n".join(cargo_lines), "", tool="cargo_check", exit_code=1, max_chars=1200)
        self.assertEqual(res_cargo["framework"], "cargo")
        self.assertLessEqual(len(res_cargo["summary"]), 1200)
        self.assertIn("FINAL_CARGO_VERDICT", res_cargo["summary"])

        # tsc/npm verbose failure
        tsc_lines = [f"src/mod_{i}.ts({i + 1},5): error TS2322: mismatch " + ("t" * 160) for i in range(40)]
        tsc_lines.append("Tests  40 failed | FINAL_VITEST_SUMMARY")
        res_tsc = verify_and_compact.compact_command_output("\n".join(tsc_lines), "", tool="npm_test", exit_code=1, max_chars=1200)
        self.assertLessEqual(len(res_tsc["summary"]), 1200)
        self.assertIn("FINAL_VITEST_SUMMARY", res_tsc["summary"])

        # pytest verbose failure with >40 short summary lines
        pt_lines = ["=== test session starts ==="]
        for i in range(50):
            pt_lines.append(f"E   AssertionError: huge dict {i} = " + ("p" * 200))
        pt_lines.append("=========================== short test summary info ============================")
        for i in range(50):
            pt_lines.append(f"FAILED tests/test_many.py::test_case_{i} - AssertionError: detail " + ("q" * 60))
        pt_lines.append("========================= 50 failed in 3.21s =========================")
        res_pt = verify_and_compact.compact_command_output("\n".join(pt_lines), "", tool="pytest", exit_code=1, max_chars=1500)
        self.assertEqual(res_pt["framework"], "pytest")
        self.assertLessEqual(len(res_pt["summary"]), 1500)
        self.assertIn("50 failed in 3.21s", res_pt["summary"])

        # unittest verbose failure with mega AssertionError line
        ut_lines = [
            "FAIL: test_huge (tests.test_huge.T.test_huge)",
            "Traceback (most recent call last):",
            '  File "tests/test_huge.py", line 10, in test_huge',
            "    self.assertEqual(a, b)",
            "AssertionError: " + ("u" * 5000),
            "Ran 10 tests in 0.123s",
            "FAILED (failures=1)",
        ]
        res_ut = verify_and_compact.compact_command_output("", "\n".join(ut_lines), exit_code=1, max_chars=800)
        self.assertEqual(res_ut["framework"], "unittest")
        self.assertLessEqual(len(res_ut["summary"]), 800)
        self.assertIn("FAILED (failures=1)", res_ut["summary"])

    def test_redacted_marker_never_sliced_and_tight_budget_invariant(self) -> None:
        # Place [REDACTED_SECRET] at every possible offset around tight budgets
        lines = [f"line_{i:02d}_" + ("x" * (i % 19)) + "[REDACTED_SECRET]" + ("y" * 60) for i in range(60)]
        for cap in (120, 150, 200, 300, 600):
            out = verify_and_compact._join_head_tail_bounded(lines, cap)
            self.assertLessEqual(len(out), cap)
            self.assertEqual(out.count("[REDACTED"), out.count("[REDACTED_SECRET]"))

        # Single mega-line packed with [REDACTED_SECRET] markers
        mega_red = ("ab[REDACTED_SECRET]cd" * 200)
        for cap in (120, 137, 250, 500):
            out = verify_and_compact._join_head_tail_bounded([mega_red], cap)
            self.assertLessEqual(len(out), cap)
            self.assertEqual(out.count("[REDACTED"), out.count("[REDACTED_SECRET]"))

        # Oversized JSON packed with [REDACTED_SECRET] at tight budget
        big_json = json.dumps({"items": [f"v{i}_[REDACTED_SECRET]_tail" for i in range(80)]})
        out_j = verify_and_compact._compact_generic([big_json], 0, 120, raw_combined=big_json)
        self.assertLessEqual(len(out_j), 120)
        self.assertEqual(out_j.count("[REDACTED"), out_j.count("[REDACTED_SECRET]"))


class TestSingleLineTruncationRedactionAndTailSync(unittest.TestCase):
    def test_format_proc_output_single_line_700char_jwt_and_bearer_zero_leak(self) -> None:
        fake_ctx = SimpleNamespace(
            max_output_chars=1200,
            redact=lambda s: cfg.redact_secrets(s),
        )
        # Runtime-constructed synthetic 705-char JWT (GH013-safe)
        jwt_hdr = "eyJ" + ("hbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" * 6)
        jwt_pay = "eyJ" + ("zdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6Il" * 8)
        jwt_sig = "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV" + ("SignaturePart99" * 12)
        jwt_700 = f"{jwt_hdr}.{jwt_pay}.{jwt_sig}"
        self.assertGreater(len(jwt_700), 650)

        # Case 1: Single-line 700-char JWT crossing tail region (no newlines anywhere!)
        tail_payload = ("a" * 9500) + " token=" + jwt_700 + " " + ("z" * 300)
        out1, tr1 = exec_policy._format_proc_output(fake_ctx, tail_payload.encode("utf-8"), limit=1200)
        self.assertTrue(tr1)
        self.assertNotIn("SignaturePart99", out1)
        self.assertNotIn(jwt_sig[:30], out1)
        self.assertNotIn(jwt_pay[:30], out1)
        self.assertIn("[REDACTED_SECRET]", out1)

        # Case 2: Single-line earlier-secret shrinkage head leak (Bearer tokens shrink head_end,
        # slicing a secret right at head_end = 400 + 2048 = 2448 with NO delimiter after it!)
        sk_secret = "sk-" + "proj-" + "HeadShrinkSecretLeakProbe9876543210"
        bearer_1100_a = "Bearer " + ("A" * 1100)
        bearer_1100_b = "Bearer " + ("B" * 1100)
        # Position sk_secret so it straddles index 2448 (only first 12 chars before 2448)
        prefix_before_sk = f"{bearer_1100_a} {bearer_1100_b} " + ("X" * (2436 - len(bearer_1100_a) - len(bearer_1100_b) - 2))
        self.assertEqual(len(prefix_before_sk), 2436)
        shrink_payload = prefix_before_sk + sk_secret + ("Z" * 10000)
        out2, tr2 = exec_policy._format_proc_output(fake_ctx, shrink_payload.encode("utf-8"), limit=1200)
        self.assertTrue(tr2)
        self.assertNotIn("sk-" + "proj-", out2)
        self.assertNotIn("HeadShrinkSecretLeakProbe", out2)
        self.assertIn("[REDACTED_SECRET]", out2)

        # Case 3: Single-line 10,000-char unbroken Bearer token (straddles both head_end and tail_start!)
        mega_bearer = "Bearer " + ("SuperSecretBodyChunk" * 500)
        out3, tr3 = exec_policy._format_proc_output(fake_ctx, mega_bearer.encode("utf-8"), limit=1200)
        self.assertTrue(tr3)
        self.assertNotIn("SuperSecretBodyChunk", out3)
        self.assertIn("[REDACTED_SECRET]", out3)

        # Case 4: Mirror-image later-secret shrinkage at tail_start
        tail_shrink = ("Q" * 8000) + sk_secret + " " + ("Bearer " + "R" * 2200)
        out4, tr4 = exec_policy._format_proc_output(fake_ctx, tail_shrink.encode("utf-8"), limit=1200)
        self.assertTrue(tr4)
        self.assertNotIn("HeadShrinkSecretLeakProbe", out4)
        self.assertNotIn("RRRRRRRRRRRRRRRRRRRR", out4)

    def test_partial_secret_tail_re_sync_all_14_prefixes(self) -> None:
        samples = [
            "eyJ" + "hbGciOi",
            "github_" + "pat_11ABC",
            "sk_" + "live_51Abc",
            "rk_" + "test_99Xyz",
            "AS" + "IAIOSFODNN7",
            "lag" + "k_at_0123",
            "h" + "f_AbCdEf",
            "glp" + "at-123456",
            "gs" + "k_AbCdEf",
            "whs" + "ec_123456",
            "np" + "m_AbCdEf",
            "-----" + "BEGIN RSA",
            "Cookie" + ": sessionid=abc",
            "__Sec" + "ure-3PSID=abc",
            "Authorization: " + "Basic dXNlcjpwYXNz",
        ]
        for s in samples:
            with self.subTest(sample=s):
                self.assertTrue(runtime_extras._is_partial_secret_tail(s), f"Missed prefix in {s!r}")

        for benign in ("hello world", "Building project...", "Tests passed: 12", ""):
            with self.subTest(benign=benign):
                self.assertFalse(runtime_extras._is_partial_secret_tail(benign))

    def test_exec_policy_allowed_env_keys_includes_windows_core(self) -> None:
        for key in ("SYSTEMDRIVE", "PROGRAMDATA", "ALLUSERSPROFILE", "PUBLIC", "SYSTEMROOT", "WINDIR"):
            self.assertIn(key, exec_policy.ALLOWED_ENV_KEYS)
        cfg_core = getattr(cfg, "WINDOWS_CORE_ENV_KEYS", None)
        if cfg_core is not None:
            self.assertTrue(cfg_core.issubset(exec_policy.ALLOWED_ENV_KEYS))


class TestExecFailureHints(unittest.TestCase):
    def test_infer_exec_failure_hint_missing_runners_and_clean_exit(self) -> None:
        # exit_code == 0 MUST always return ""
        self.assertEqual(
            verify_and_compact.infer_exec_failure_hint("pytest", 0, "", "No module named pytest"),
            "",
        )

        # Missing pytest across Python / Windows PowerShell / CMD / POSIX
        for err_msg in (
            "/usr/bin/python3: No module named pytest",
            "ModuleNotFoundError: No module named 'pytest'",
            "pytest : The term 'pytest' is not recognized as the name of a cmdlet",
            "'pytest' is not recognized as an internal or external command",
            "bash: pytest: command not found",
        ):
            with self.subTest(err_msg=err_msg):
                hint = verify_and_compact.infer_exec_failure_hint("pytest", 1, "", err_msg)
                self.assertIn("unittest", hint)
                self.assertIn("python_check", hint)

        # Missing ruff / mypy
        hint_ruff = verify_and_compact.infer_exec_failure_hint("python_check", 1, "", "No module named ruff")
        self.assertIn("ruff", hint_ruff)
        self.assertIn("py_compile", hint_ruff)

        hint_mypy = verify_and_compact.infer_exec_failure_hint("python_check", 1, "", "mypy: command not found")
        self.assertIn("mypy", hint_mypy)
        self.assertIn("py_compile", hint_mypy)

        # Real pytest session failure mentioning the phrase inside test assertion stdout MUST NOT false-positive
        real_pt_stdout = (
            "=== test session starts ===\n"
            "FAILED tests/test_hint.py::test_err - AssertionError: 'No module named pytest' not in ''\n"
            "=== 1 failed in 0.12s ===\n"
        )
        self.assertEqual(
            verify_and_compact.infer_exec_failure_hint("pytest", 1, real_pt_stdout, ""),
            "",
        )

    def test_run_inline_verify_attaches_hint_without_mutating_output(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_ft_hint_") as td:
            root = Path(td).resolve()
            ctx, ws = _make_ctx(root, profile="standard")
            try:
                spec = {
                    "tool": "pytest",
                    "display": "pytest -q",
                    "argv": ["python", "-m", "pytest", "-q"],
                    "cwd": ws,
                    "cwd_rel": ".",
                    "base_root": ws,
                    "for_internal_tool": False,
                    "timeout_sec": 10,
                }
                err_bytes = b"python.exe: No module named pytest\n"
                with patch.object(exec_policy, "_run_sync_proc", return_value=(1, b"", err_bytes)):
                    res = asyncio.run(verify_and_compact.run_inline_verify(ctx, spec, compact=False))
                self.assertFalse(res["ok"])
                self.assertEqual(res["stderr"], "python.exe: No module named pytest\n")
                self.assertIn("unittest", res.get("hint", ""))
                self.assertIn("python_check", res.get("hint", ""))

                # Passing run must not attach a hint
                with patch.object(exec_policy, "_run_sync_proc", return_value=(0, b"1 passed in 0.01s\n", b"")):
                    res_ok = asyncio.run(verify_and_compact.run_inline_verify(ctx, spec, compact=True))
                self.assertTrue(res_ok["ok"])
                self.assertNotIn("hint", res_ok)
            finally:
                _close_ctx(ctx)


if __name__ == "__main__":
    unittest.main()
