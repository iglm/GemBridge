"""Checkpoint diff + one-click rollback, pure stdlib.

Snapshots copy file bytes under <root>/.gembridge-checkpoints/<id>/ with a
sha256 manifest. diff() renders a unified diff against a snapshot;
rollback() restores files after first snapshotting the current state, so a
rollback is itself reversible. Paths outside the root are refused.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Sequence

STORE = ".gembridge-checkpoints"


def _root(root: str | Path) -> Path:
    return Path(root).resolve()


def _safe_rel(root: Path, rel: str) -> Path:
    target = (root / rel).resolve()
    if root != target and root not in target.parents:
        raise ValueError(f"path escapes workspace: {rel}")
    return target


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def create_checkpoint(root: str | Path, paths: Sequence[str],
                      label: str = "") -> dict:
    root = _root(root)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    cid = stamp + (("-" + "".join(c if c.isalnum() else "-"
                    for c in label)[:40].strip("-")) if label else "")
    dest = root / STORE / cid
    dest.mkdir(parents=True, exist_ok=False)
    manifest = {"id": cid, "label": label, "files": {}}
    for rel in paths:
        src = _safe_rel(root, rel)
        if not src.is_file():
            manifest["files"][rel] = {"exists": False}
            continue
        data = src.read_bytes()
        out = dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        manifest["files"][rel] = {"exists": True, "sha256": _sha(data),
                                  "bytes": len(data)}
    (dest / "manifest.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def list_checkpoints(root: str | Path) -> List[dict]:
    store = _root(root) / STORE
    if not store.is_dir():
        return []
    out = []
    for d in sorted(store.iterdir()):
        mf = d / "manifest.json"
        if mf.is_file():
            try:
                out.append(json.loads(mf.read_text(encoding="utf-8")))
            except (ValueError, OSError):
                out.append({"id": d.name, "files": {}, "corrupt": True})
    return out


def _load(root: Path, checkpoint_id: str) -> tuple[Path, dict]:
    dest = root / STORE / checkpoint_id
    mf = dest / "manifest.json"
    if not mf.is_file():
        raise FileNotFoundError(f"checkpoint not found: {checkpoint_id}")
    return dest, json.loads(mf.read_text(encoding="utf-8"))


def diff_checkpoint(root: str | Path, checkpoint_id: str) -> str:
    root = _root(root)
    dest, manifest = _load(root, checkpoint_id)
    chunks: List[str] = []
    for rel, meta in sorted(manifest["files"].items()):
        current = _safe_rel(root, rel)
        old = (dest / rel).read_bytes() if meta.get("exists") else b""
        new = current.read_bytes() if current.is_file() else b""
        if _sha(old) == _sha(new):
            continue
        try:
            diff = difflib.unified_diff(
                old.decode("utf-8").splitlines(keepends=True),
                new.decode("utf-8").splitlines(keepends=True),
                fromfile=f"checkpoint/{rel}", tofile=f"worktree/{rel}")
            chunks.append("".join(diff))
        except UnicodeDecodeError:
            chunks.append(f"Binary file {rel} changed "
                          f"({len(old)} -> {len(new)} bytes)\n")
    return "".join(chunks) or "(no differences)\n"


def rollback(root: str | Path, checkpoint_id: str,
             paths: Sequence[str] | None = None) -> dict:
    """Restore files; snapshot current state first (reversible rollback)."""
    root = _root(root)
    dest, manifest = _load(root, checkpoint_id)
    targets = list(paths) if paths else sorted(manifest["files"])
    unknown = [t for t in targets if t not in manifest["files"]]
    if unknown:
        raise ValueError(f"not in checkpoint: {unknown}")
    safety = create_checkpoint(root, targets,
                               label=f"pre-rollback-{checkpoint_id}")
    restored, removed = [], []
    for rel in targets:
        meta = manifest["files"][rel]
        target = _safe_rel(root, rel)
        if meta.get("exists"):
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(dest / rel, target)
            restored.append(rel)
        elif target.is_file():
            target.unlink()
            removed.append(rel)
    return {"checkpoint": checkpoint_id, "restored": restored,
            "removed": removed, "safety_checkpoint": safety["id"]}
