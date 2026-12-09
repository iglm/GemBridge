#!/usr/bin/env python3
"""Doctor de la rama casa: diagnostico en segundos, sin imprimir secretos.

Uso: python scripts/doctor_casa.py [--json] [--workspace DIR]
Chequea: Python >=3.11, modulos casa importables, workspace escribible,
presencia (nunca valor) de variables de tunel, y conteo de tests casa.
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
import tempfile
from pathlib import Path

CORE = ["mission_queue", "memory_bank", "context_tools"]
EXPERIMENTAL = ["worker_panel", "parallel_workspaces", "assisted_update",
                "agent_metrics", "supervised_swarm"]


def check(workspace: Path) -> dict:
    checks = []
    checks.append({"name": "python>=3.11", "ok": sys.version_info >= (3, 11),
                   "detail": sys.version.split()[0]})
    for mod in CORE + EXPERIMENTAL:
        try:
            importlib.import_module(mod)
            checks.append({"name": f"import {mod}",
                           "ok": True,
                           "tier": "core" if mod in CORE else "experimental"})
        except Exception as exc:  # noqa: BLE001 - doctor reporta, no explota
            checks.append({"name": f"import {mod}", "ok": False,
                           "detail": type(exc).__name__})
    try:
        workspace.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=workspace, delete=True) as fh:
            fh.write(b"ok")
        checks.append({"name": "workspace escribible", "ok": True,
                       "detail": str(workspace)})
    except OSError as exc:
        checks.append({"name": "workspace escribible", "ok": False,
                       "detail": type(exc).__name__})
    for var in ("PUBLIC_URL", "GEMBRIDGE_PUBLIC_URL"):
        checks.append({"name": f"env {var} presente (valor no impreso)",
                       "ok": bool(os.environ.get(var)), "optional": True})
    tests = sorted(p.name for p in Path("tests").glob("test_*.py")) \
        if Path("tests").is_dir() else []
    checks.append({"name": "tests casa presentes",
                   "ok": any("failure" in t for t in tests),
                   "detail": f"{len(tests)} archivos test_*.py"})
    core_ok = all(c["ok"] for c in checks
                  if not c.get("optional") and c.get("tier") != "experimental")
    return {"ok": core_ok, "checks": checks}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--workspace", default=".")
    args = ap.parse_args()
    # Importar modulos casa desde la raiz del repo aunque se corra de otro cwd
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    result = check(Path(args.workspace))
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        for c in result["checks"]:
            mark = "PASS" if c["ok"] else ("WARN" if c.get("optional") else "FAIL")
            print(f"[{mark}] {c['name']}" + (f" — {c.get('detail','')}" if c.get("detail") else ""))
        print("DOCTOR:", "OK" if result["ok"] else "REVISAR")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
