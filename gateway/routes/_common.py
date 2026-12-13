#!/usr/bin/env python3
"""Shared helpers for `gateway.routes` submodules."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
import hashlib
import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any
import urllib.request

from starlette.requests import Request
from starlette.responses import JSONResponse

from .. import config as cfg
from ..context import GatewayContext
from ..file_ops import (
    _checkpoint_path_validator,
    _checkpoint_sensitive_filter,
    _checkpoint_target_paths,
)
from ..project_identity import derive_project_scope_for_paths
from ..security import (
    _check_write_allowed,
    _client_ip,
    _is_link_or_junction,
    audit_event,
    resolve_workspace_path_with_root,
)
from ..verify_and_compact import (
    MAX_COMPACT_OUTPUT_CHARS,
    run_inline_verify,
    validate_verify_spec,
)

if TYPE_CHECKING:
    from ..security import CallerIdentity


class _NoRedirectLocal(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _list_extra_allowed_tools(ctx: GatewayContext, eff_ro: bool, eff_shell: bool) -> list[str]:
    """Extension hook for adapters adding custom allowlisted tools to /v1/spec."""
    _ = (ctx, eff_ro, eff_shell)
    return []


def _call_list_extra_allowed_tools(ctx: GatewayContext, eff_ro: bool, eff_shell: bool) -> list[str]:
    """Resolve `_list_extra_allowed_tools` via `gateway.rest_routes` so monkeypatches remain live."""
    from .. import rest_routes as _rr

    return _rr._list_extra_allowed_tools(ctx, eff_ro, eff_shell)


def _compact_command_output(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """Resolve `compact_command_output` via `gateway.rest_routes` so test spies remain live."""
    from .. import rest_routes as _rr

    return _rr.compact_command_output(*args, **kwargs)


def _call_find_rg_exec(ctx: GatewayContext) -> str | None:
    """Resolve `_find_rg_exec` via `gateway.rest_routes` so CI/test monkeypatches remain live."""
    from .. import rest_routes as _rr

    return _rr._find_rg_exec(ctx)


def _parse_bool_flag(raw: Any, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def require_write_access(
    ctx: GatewayContext,
    request: Request,
    *,
    require_shell: bool = False,
    endpoint: str = "",
) -> JSONResponse | None:
    """Enforce caller-effective profile (readonly / standard vs power) and writes_paused on REST routes."""
    return _check_write_allowed(
        ctx,
        _client_ip(ctx, request),
        request.method,
        endpoint or request.url.path,
        request=request,
        require_shell=require_shell,
    )


def _collect_planned_creates(
    ctx: GatewayContext,
    body: dict[str, Any],
    *,
    effective_profile: str | None = None,
) -> tuple[frozenset[str], frozenset[str]]:
    """Return `(planned_files, planned_dirs)` canonical keys for files created via `create_if_missing=True`."""
    planned_files: set[str] = set()
    planned_dirs: set[str] = set()
    raw_candidates: list[str] = []
    if isinstance(body.get("files"), list):
        for item in body["files"]:
            if (
                isinstance(item, dict)
                and bool(item.get("create_if_missing", False))
                and isinstance(item.get("content"), str)
            ):
                rp = str(item.get("path", "")).strip()
                if rp:
                    raw_candidates.append(rp)
    elif bool(body.get("create_if_missing", False)) and isinstance(body.get("content"), str):
        rp = str(body.get("path", "")).strip()
        if rp:
            raw_candidates.append(rp)

    for rp in raw_candidates:
        try:
            res_p, _rel_p, base_root, _root_prefix = resolve_workspace_path_with_root(
                ctx,
                rp,
                for_write=True,
                must_exist=False,
                reject_links=True,
                effective_profile=effective_profile,
            )
        except Exception:
            continue
        if os.path.lexists(res_p):
            continue
        base_key = cfg._canonical_key(base_root, already_resolved=True)
        pending_dirs: list[str] = []
        blocked_ancestor = False
        parent = res_p.parent
        while True:
            p_key = cfg._canonical_key(parent, already_resolved=True)
            if p_key == base_key or not cfg._canonical_same_or_inside(p_key, base_key):
                break
            if os.path.lexists(parent):
                if _is_link_or_junction(parent) or not parent.is_dir():
                    blocked_ancestor = True
                break
            pending_dirs.append(p_key)
            next_parent = parent.parent
            if next_parent == parent:
                break
            parent = next_parent
        if blocked_ancestor:
            continue
        planned_files.add(cfg._canonical_key(res_p, already_resolved=True))
        planned_dirs.update(pending_dirs)

    if planned_files & planned_dirs:
        raise ValueError("Conflicting planned file and directory paths in batch")
    return frozenset(planned_files), frozenset(planned_dirs)


def _prevalidate_patch_verify(
    ctx: GatewayContext,
    body: dict[str, Any],
    *,
    effective_profile: str | None = None,
) -> tuple[dict[str, Any] | list[dict[str, Any]] | None, bool, bool, int]:
    raw_verify = body.get("verify")
    if raw_verify is None or (isinstance(raw_verify, str) and not raw_verify.strip()):
        return None, False, True, MAX_COMPACT_OUTPUT_CHARS
    v_cwd = str(body.get("verify_cwd", ".") or ".")
    v_timeout = int(body.get("verify_timeout_sec", 20) or 20)
    rollback_on_fail = _parse_bool_flag(body.get("rollback_on_fail"), False)
    compact_flag = _parse_bool_flag(body.get("compact"), True)
    max_v_chars = max(300, min(16000, int(body.get("max_verify_chars", MAX_COMPACT_OUTPUT_CHARS) or MAX_COMPACT_OUTPUT_CHARS)))
    planned_files, planned_dirs = _collect_planned_creates(ctx, body, effective_profile=effective_profile)
    if isinstance(raw_verify, list):
        if not raw_verify:
            raise ValueError("verify list must contain 1 to 3 check specifications")
        if len(raw_verify) > 3:
            raise ValueError("Too many inline verify checks (max 3)")
        specs: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_verify):
            if not isinstance(item, (dict, str)) or (isinstance(item, str) and not item.strip()):
                raise ValueError(f"verify[{idx}] must be a non-empty command string or {{'tool': ..., 'args': [...]}}")
            item_timeout = v_timeout
            if isinstance(item, dict) and item.get("timeout_sec") is not None:
                item_timeout = int(item.get("timeout_sec") or v_timeout)
            specs.append(
                validate_verify_spec(
                    ctx,
                    item,
                    verify_cwd=v_cwd,
                    verify_timeout_sec=item_timeout,
                    effective_profile=effective_profile,
                    planned_files=planned_files,
                    planned_dirs=planned_dirs,
                )
            )
        return specs, rollback_on_fail, compact_flag, max_v_chars
    spec = validate_verify_spec(
        ctx,
        raw_verify,
        verify_cwd=v_cwd,
        verify_timeout_sec=v_timeout,
        effective_profile=effective_profile,
        planned_files=planned_files,
        planned_dirs=planned_dirs,
    )
    return spec, rollback_on_fail, compact_flag, max_v_chars


def _derive_activity_scope(ctx: GatewayContext, rel_paths: Sequence[str] | None = None) -> str:
    return derive_project_scope_for_paths(ctx, rel_paths)


def _record_auto_activity(
    ctx: GatewayContext,
    caller: CallerIdentity | None,
    action: str,
    *,
    rel_paths: Sequence[str] | None = None,
    summary: str = "",
    ok: bool = True,
    checkpoint_id: str = "",
) -> None:
    if caller is None:
        return
    try:
        rec_fn = getattr(ctx.collab, "record_activity_async", None) or ctx.collab.record_activity
        rec_fn(
            action=action,
            author=caller.author,
            principal_id=caller.principal_id,
            scope=_derive_activity_scope(ctx, rel_paths),
            paths=rel_paths or (),
            summary=summary,
            ok=ok,
            checkpoint_id=checkpoint_id or "",
        )
    except Exception:
        pass


async def _record_auto_activity_async(
    ctx: GatewayContext,
    caller: CallerIdentity | None,
    action: str,
    *,
    rel_paths: Sequence[str] | None = None,
    summary: str = "",
    ok: bool = True,
    checkpoint_id: str = "",
) -> None:
    """Offload `_derive_activity_scope` + activity enqueue off the asyncio event loop."""
    if caller is None:
        return
    await asyncio.to_thread(
        _record_auto_activity,
        ctx,
        caller,
        action,
        rel_paths=rel_paths,
        summary=summary,
        ok=ok,
        checkpoint_id=checkpoint_id,
    )


async def _finalize_patch_with_verify(
    ctx: GatewayContext,
    ip: str,
    endpoint: str,
    resp: JSONResponse,
    verify_spec: dict[str, Any] | list[dict[str, Any]] | None,
    rollback_on_fail: bool,
    compact_flag: bool,
    max_v_chars: int,
    *,
    post_hashes: dict[Path, str] | None = None,
    caller: CallerIdentity | None = None,
    effective_profile: str | None = None,
) -> JSONResponse:
    if resp.status_code >= 400:
        return resp
    payload = json.loads(resp.body.decode("utf-8"))
    if not payload.get("ok"):
        return resp
    act_paths = (
        [str(f.get("path", "")) for f in (payload.get("files") or []) if isinstance(f, dict) and f.get("path")]
        if isinstance(payload.get("files"), list)
        else ([str(payload.get("path", ""))] if payload.get("path") else [])
    )
    act_name = "patch_multi" if isinstance(payload.get("files"), list) else "patch"
    if verify_spec is None:
        await _record_auto_activity_async(
            ctx,
            caller,
            act_name,
            rel_paths=act_paths,
            summary=f"patched {', '.join(act_paths[:3])}",
            ok=True,
            checkpoint_id=str(payload.get("checkpoint_id") or ""),
        )
        return resp

    async def _run_resolved_spec(spec_obj: dict[str, Any]) -> dict[str, Any]:
        eff_spec = spec_obj
        if spec_obj.get("_deferred_verify"):
            raw_item = spec_obj["raw"] if "raw" in spec_obj else spec_obj.get("verify")
            raw_cwd = str(spec_obj.get("verify_cwd") or ".")
            raw_to = int(spec_obj.get("verify_timeout_sec") or 20)
            eff_prof = effective_profile if effective_profile is not None else spec_obj.get("effective_profile")
            try:
                eff_spec = await asyncio.to_thread(
                    validate_verify_spec,
                    ctx,
                    raw_item,
                    verify_cwd=raw_cwd,
                    verify_timeout_sec=raw_to,
                    effective_profile=eff_prof,
                    planned_files=frozenset(),
                    planned_dirs=frozenset(),
                )
            except Exception as val_exc:
                err_res: dict[str, Any] = {
                    "ok": False,
                    "command": ctx.redact(str(raw_item if raw_item is not None else "")),
                    "tool": "verify",
                    "cwd": raw_cwd,
                    "exit_code": -1,
                    "elapsed_sec": 0.0,
                    "timed_out": False,
                    "error": ctx.redact(str(val_exc)),
                }
                val_hint = getattr(val_exc, "hint", "")
                if val_hint:
                    err_res["hint"] = ctx.redact(str(val_hint))
                return err_res
        return await run_inline_verify(
            ctx,
            eff_spec,
            compact=compact_flag,
            max_verify_chars=max_v_chars,
        )

    if isinstance(verify_spec, list):
        checks_out: list[dict[str, Any]] = []
        for single_spec in verify_spec:
            res_i = await _run_resolved_spec(single_spec)
            checks_out.append(res_i)
            if not res_i["ok"]:
                break
        all_ok = bool(checks_out) and all(r["ok"] for r in checks_out)
        last_r = checks_out[-1]
        total_elapsed = round(sum(float(r.get("elapsed_sec") or 0.0) for r in checks_out), 2)
        verify_res: dict[str, Any] = {
            "ok": all_ok,
            "passed": sum(1 for r in checks_out if r["ok"]),
            "total": len(verify_spec),
            "executed": len(checks_out),
            "short_circuited": (not all_ok) and (len(checks_out) < len(verify_spec)),
            "tool": last_r["tool"],
            "exit_code": 0 if all_ok else last_r["exit_code"],
            "elapsed_sec": total_elapsed,
            "checks": checks_out,
        }
        if not all_ok:
            verify_res["failed_index"] = len(checks_out) - 1
            verify_res["failed_command"] = last_r.get("command", "")
            if last_r.get("output"):
                verify_res["output"] = last_r["output"]
            elif last_r.get("stderr"):
                verify_res["stderr"] = last_r["stderr"]
            if last_r.get("error"):
                verify_res["error"] = last_r["error"]
            if last_r.get("hint"):
                verify_res["hint"] = last_r["hint"]
    else:
        verify_res = await _run_resolved_spec(verify_spec)

    cp_id = payload.get("checkpoint_id")
    payload["verify"] = verify_res
    if verify_res["ok"]:
        payload["rolled_back"] = False
        audit_event(
            ctx,
            ip,
            "POST",
            endpoint,
            200,
            {"verify_tool": verify_res["tool"], "verify_rc": 0, "elapsed_s": verify_res["elapsed_sec"]},
        )
        await _record_auto_activity_async(
            ctx,
            caller,
            act_name,
            rel_paths=act_paths,
            summary=f"patched {', '.join(act_paths[:3])} | verify({verify_res['tool']}) PASS",
            ok=True,
            checkpoint_id=str(cp_id or ""),
        )
        return JSONResponse(payload, status_code=200)

    rolled_back = False
    rollback_skipped = ""
    rollback_error = ""
    if rollback_on_fail and cp_id:
        def _guarded_restore() -> tuple[bool, str]:
            restore_validator = (
                (
                    lambda target: _checkpoint_path_validator(ctx, target, effective_profile=effective_profile)
                    and not _checkpoint_sensitive_filter(ctx, target, effective_profile=effective_profile)
                )
                if effective_profile is not None
                else None
            )
            if post_hashes:
                lock_targets = list(post_hashes.keys())
                with ctx.acquire_path_locks(lock_targets):
                    for abs_p, expected_hex in post_hashes.items():
                        try:
                            if _is_link_or_junction(abs_p) or not abs_p.is_file():
                                return False, "concurrent_modification"
                            cur_hex = hashlib.sha256(abs_p.read_bytes()).hexdigest()
                        except OSError:
                            return False, "concurrent_modification"
                        if cur_hex != expected_hex:
                            return False, "concurrent_modification"
                    ctx.checkpoints.restore_checkpoint(str(cp_id), path_validator=restore_validator)
                    return True, ""
            targets = _checkpoint_target_paths(ctx, str(cp_id))
            if targets:
                with ctx.acquire_path_locks(targets):
                    ctx.checkpoints.restore_checkpoint(str(cp_id), path_validator=restore_validator)
            else:
                ctx.checkpoints.restore_checkpoint(str(cp_id), path_validator=restore_validator)
            return True, ""

        try:
            rolled_back, rollback_skipped = await asyncio.to_thread(_guarded_restore)
        except Exception as rb_exc:
            rollback_error = ctx.redact(str(rb_exc))
    payload["ok"] = False
    payload["patch_applied"] = not rolled_back
    payload["rolled_back"] = rolled_back
    if rollback_skipped:
        payload["rollback_skipped"] = rollback_skipped
    if rollback_error:
        payload["rollback_error"] = rollback_error
    rb_hint = ""
    if rolled_back:
        rb_hint = f"Inline verify failed (exit_code={verify_res['exit_code']}); patch was atomically rolled back via checkpoint {cp_id}."
    elif rollback_skipped == "concurrent_modification" and cp_id:
        rb_hint = (
            f"Inline verify failed (exit_code={verify_res['exit_code']}); automatic rollback skipped due to concurrent_modification. "
            f"Inspect current file contents before calling checkpoints_manage(action='restore', cp_id='{cp_id}')."
        )
    elif cp_id:
        rb_hint = (
            f"Patch applied (checkpoint_id={cp_id}) but inline verify failed (exit_code={verify_res['exit_code']}); "
            f"fix or call checkpoints_manage(action='restore', cp_id='{cp_id}') to revert."
        )
    verify_hint = str(verify_res.get("hint") or "").strip()
    if rb_hint and verify_hint:
        payload["hint"] = f"{rb_hint} {verify_hint}"
    elif rb_hint:
        payload["hint"] = rb_hint
    elif verify_hint:
        payload["hint"] = verify_hint
    audit_event(
        ctx,
        ip,
        "POST",
        endpoint,
        200,
        {
            "verify_tool": verify_res["tool"],
            "verify_rc": verify_res["exit_code"],
            "rolled_back": rolled_back,
            "rollback_skipped": rollback_skipped,
            "elapsed_s": verify_res["elapsed_sec"],
        },
    )
    rb_note = "rolled_back" if rolled_back else (rollback_skipped or "kept_on_disk")
    v_head = str(verify_res.get("output") or verify_res.get("stderr") or verify_res.get("error") or "").splitlines()[:1]
    v_snip = f" ({v_head[0][:90]})" if v_head else ""
    await _record_auto_activity_async(
        ctx,
        caller,
        act_name,
        rel_paths=act_paths,
        summary=f"patched {', '.join(act_paths[:3])} | verify({verify_res['tool']}) FAIL rc={verify_res['exit_code']} {rb_note}{v_snip}",
        ok=False,
        checkpoint_id=str(cp_id or ""),
    )
    return JSONResponse(payload, status_code=200)
