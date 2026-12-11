#!/usr/bin/env python3
"""
In-memory background job tracking for promoted MCP Hub calls (`gateway/hub/jobs.py`).

Pure Python 3.11+ stdlib leaf module.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import time
from typing import Any, Callable


HUB_JOB_MAX_ITEMS = 100
HUB_JOB_RETENTION_SEC = 3600.0
MAX_CONCURRENT_HUB_JOBS = 16


@dataclass
class _HubJob:
    """In-memory async wrapper for long-running bridged MCP tool calls (`hub_*`)."""

    job_id: str
    server: str
    tool: str
    status: str = "running"  # running | succeeded | failed | cancelled
    created_at: float = field(default_factory=time.time)
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    result: dict[str, Any] | None = None
    error: str = ""
    done_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[dict[str, Any]] | None = None


def _extract_mcp_result_text(result: dict[str, Any] | None) -> str:
    if not isinstance(result, dict):
        return ""
    parts: list[str] = []
    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, dict) and item.get("type") in ("image", "audio"):
                parts.append(f"[{item.get('type')} payload omitted in stdout; inspect job.result.content]")
    if parts:
        return "\n".join(parts)
    if "structuredContent" in result:
        return json.dumps(result["structuredContent"], ensure_ascii=False)
    return ""


def prune_hub_jobs(hub_jobs: dict[str, _HubJob]) -> None:
    now = time.time()
    expired = [
        jid
        for jid, j in hub_jobs.items()
        if j.status != "running" and j.finished_at is not None and (now - j.finished_at) > HUB_JOB_RETENTION_SEC
    ]
    for jid in expired:
        hub_jobs.pop(jid, None)
    if len(hub_jobs) > HUB_JOB_MAX_ITEMS:
        finished = sorted(
            (j for j in hub_jobs.values() if j.status != "running"),
            key=lambda x: x.finished_at or x.created_at,
        )
        excess = len(hub_jobs) - HUB_JOB_MAX_ITEMS
        for j in finished[:excess]:
            hub_jobs.pop(j.job_id, None)


def serialize_hub_job(job: _HubJob) -> dict[str, Any]:
    now = time.time()
    elapsed = round((job.finished_at or now) - job.started_at, 2)
    stdout_text = _extract_mcp_result_text(job.result) if job.result is not None else ""
    is_err = (
        bool(job.result.get("isError", False))
        if isinstance(job.result, dict)
        else (job.status in ("failed", "cancelled"))
    )
    exit_code: int | None = None
    if job.status != "running":
        exit_code = 1 if (is_err or job.status in ("failed", "cancelled")) else 0
    payload: dict[str, Any] = {
        "job_id": job.job_id,
        "tool": f"hub:{job.server}/{job.tool}",
        "server": job.server,
        "bridged_tool": job.tool,
        "cwd": ".",
        "args": [],
        "status": job.status,
        "running_live": job.status == "running",
        "is_error": is_err,
        "exit_code": exit_code,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "elapsed_sec": elapsed,
        "stdout": stdout_text,
        "stderr": "",
        "truncated": False,
        "error": job.error or None,
    }
    # Avoid 2x payload duplication: text lives once in `stdout`; only attach non-text media
    # blocks or genuinely distinct structuredContent when present.
    if isinstance(job.result, dict):
        raw_content = job.result.get("content")
        if isinstance(raw_content, list):
            non_text = [
                item
                for item in raw_content
                if isinstance(item, dict) and str(item.get("type") or "").strip().lower() != "text"
            ]
            if non_text:
                payload["non_text_content"] = non_text
        sc = job.result.get("structuredContent")
        if sc is not None:
            try:
                sc_compact = json.dumps(sc, separators=(",", ":"), ensure_ascii=False)
            except Exception:
                sc_compact = ""
            stdout_norm = stdout_text.strip()
            is_dup = False
            if sc_compact and stdout_norm:
                if sc_compact == stdout_norm:
                    is_dup = True
                else:
                    try:
                        if json.loads(stdout_norm) == sc:
                            is_dup = True
                    except Exception:
                        pass
            if not is_dup:
                payload["structured_content"] = sc
    return payload


def list_hub_jobs_summary(hub_jobs: dict[str, _HubJob], limit: int = 20) -> list[dict[str, Any]]:
    prune_hub_jobs(hub_jobs)
    items = sorted(hub_jobs.values(), key=lambda j: j.created_at, reverse=True)[: max(1, min(100, int(limit)))]
    out: list[dict[str, Any]] = []
    for j in items:
        s = serialize_hub_job(j)
        out.append(
            {
                "job_id": s["job_id"],
                "tool": s["tool"],
                "cwd": s["cwd"],
                "status": s["status"],
                "exit_code": s["exit_code"],
                "created_at": s["created_at"],
                "started_at": s["started_at"],
                "finished_at": s["finished_at"],
                "error": s["error"],
            }
        )
    return out


async def wait_for_hub_job(
    hub_jobs: dict[str, _HubJob],
    job_id: str,
    *,
    wait_sec: float = 0.0,
    disconnect_check: Callable[[], Any] | None = None,
) -> dict[str, Any] | None:
    prune_hub_jobs(hub_jobs)
    job = hub_jobs.get(job_id)
    if job is None:
        return None
    if wait_sec > 0.0 and job.status == "running":
        deadline = time.monotonic() + min(25.0, float(wait_sec))
        while job.status == "running":
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                break
            if callable(disconnect_check):
                try:
                    if await disconnect_check():
                        break
                except Exception:
                    pass
            try:
                await asyncio.wait_for(job.done_event.wait(), timeout=min(0.5, rem))
            except asyncio.TimeoutError:
                continue
    return serialize_hub_job(job)


async def cancel_hub_job_entry(hub_jobs: dict[str, _HubJob], job_id: str) -> dict[str, Any] | None:
    prune_hub_jobs(hub_jobs)
    job = hub_jobs.get(job_id)
    if job is None:
        return None
    if job.status != "running" or job.task is None or job.task.done():
        return {"ok": True, "job_id": job.job_id, "status": job.status, "already_finished": True}
    job.status = "cancelled"
    job.finished_at = time.time()
    job.error = "Cancelled by caller"
    job.done_event.set()
    job.task.cancel()
    try:
        await asyncio.wait_for(asyncio.gather(job.task, return_exceptions=True), timeout=1.0)
    except Exception:
        pass
    return {"ok": True, "job_id": job.job_id, "status": "cancelled"}
