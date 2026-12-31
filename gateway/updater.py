#!/usr/bin/env python3
"""
Non-intrusive PyPI version checker and explicit CLI upgrade helper for GemBridge.

Design invariants:
- NEVER silently downloads, overwrites, or executes updates in the background.
- Pure Python 3.11+ stdlib only (no `packaging` or external HTTP dependencies).
- Strict HTTPS URL validation, bounded PyPI JSON reads, strict version regex validation.
- Respects `TASK_GATEWAY_CHECK_UPDATES=0` for server/UI checks (zero outbound traffic).
- Preserves `<LAGK_HOME>/gateway.env`, `mcp_hub.json`, `state/`, and `logs/` untouched.
"""

from __future__ import annotations

from collections.abc import Callable
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.request
from urllib.parse import urlparse

try:
    from . import __version__ as _PKG_VERSION
    from . import config as cfg
    from . import release_notes as relnotes
    from . import service as svc
except ImportError:
    from gateway import __version__ as _PKG_VERSION  # type: ignore[no-redef]
    from gateway import config as cfg  # type: ignore[no-redef]
    from gateway import release_notes as relnotes  # type: ignore[no-redef]
    from gateway import service as svc  # type: ignore[no-redef]

PACKAGE_NAME = "gembridge"
DEFAULT_PYPI_JSON_URL = "https://pypi.org/pypi/gembridge/json"
GITHUB_RELEASE_TAG_BASE = "https://github.com/mingzi206-gh/GemBridge/releases/tag/v"
GITHUB_RELEASE_API_TAG_BASE = "https://api.github.com/repos/mingzi206-gh/GemBridge/releases/tags/v"
GITHUB_RELEASES_URL = "https://github.com/mingzi206-gh/GemBridge/releases"

CACHE_TTL_SEC = 24 * 60 * 60
FORCE_MIN_INTERVAL_SEC = 5.0
DEFAULT_TIMEOUT_SEC = 4.0
GITHUB_NOTES_TIMEOUT_SEC = 3.0
MAX_PYPI_RESPONSE_BYTES = 512 * 1024
MAX_GITHUB_NOTES_BYTES = 64 * 1024
VALID_NOTIFY_LEVELS: frozenset[str] = frozenset({"all", "minor"})

# Strict PEP-440 release versions accepted from PyPI or --version CLI flag.
_STRICT_PYPI_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:(a|b|rc)(\d+))?$")
# Lenient local version parser (also handles `-personal`, `+local`, `.devN`, leading `v`).
_LOCAL_VERSION_RE = re.compile(
    r"^v?(\d+)\.(\d+)\.(\d+)"
    r"(?:(?:\.?dev(\d+))|(?:(a|alpha|b|beta|rc)\.?(\d+))|(?:[-+]([A-Za-z0-9._-]{1,32})))?$",
    re.IGNORECASE,
)
_SIMPLE_DIST_VERSION_RE = re.compile(
    r"gembridge-(\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?)(?:-[^\"'<>\s/]+\.whl|\.tar\.gz)",
    re.IGNORECASE,
)
_WINDOWS_LOCK_HINTS = (
    "winerror 5",
    "winerror 32",
    "os error 5",
    "os error 32",
    "access is denied",
    "being used by another process",
    "cannot access the file",
)

_CACHE_LOCK = threading.Lock()
_MEM_CACHE: dict[str, dict[str, Any]] = {}
_LAST_FORCE_AT: dict[str, float] = {}


def _get_runtime_version() -> str:
    """Resolve active GemBridge runtime version consistently across CLI and /ui."""
    mod = sys.modules.get("gateway.mcp_server") or sys.modules.get("mcp_server")
    if mod is not None:
        ver = str(getattr(mod, "MCP_SERVER_VERSION", "") or "").strip()
        if ver:
            return ver
    return _PKG_VERSION


def clear_update_cache() -> None:
    """Clear in-memory PyPI update cache and force-refresh cooldown (for tests)."""
    with _CACHE_LOCK:
        _MEM_CACHE.clear()
        _LAST_FORCE_AT.clear()


def normalize_pypi_version(raw: str) -> str | None:
    """Validate and normalize a PyPI version string strictly; return None if invalid."""
    text = str(raw or "").strip()
    if text.lower().startswith("v"):
        text = text[1:]
    if not text or len(text) > 32:
        return None
    if _STRICT_PYPI_VERSION_RE.fullmatch(text) is None:
        return None
    return text


def parse_version_key(raw: str) -> tuple[int, int, int, int, int] | None:
    """Parse a GemBridge version into a comparable 5-tuple: (major, minor, patch, stage, pre_num).

    Stage ordering: dev=-1, alpha=0, beta=1, rc=2, final (including `-personal`/`+local`)=3.
    This guarantees `0.14.1-personal` compares equal to `0.14.1` (no false update prompt)
    while `0.14.1-personal` < `0.14.2` still flags genuine new releases.
    """
    text = str(raw or "").strip()
    if not text or len(text) > 64:
        return None
    m = _LOCAL_VERSION_RE.fullmatch(text)
    if m is None:
        return None
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    dev_num = m.group(4)
    pre_tag = m.group(5)
    pre_num = m.group(6)
    if dev_num is not None:
        return (major, minor, patch, -1, int(dev_num))
    if pre_tag is not None:
        tag_low = pre_tag.lower()
        stage = 0 if tag_low.startswith("a") else (1 if tag_low.startswith("b") else 2)
        return (major, minor, patch, stage, int(pre_num or 0))
    return (major, minor, patch, 3, 0)


def is_prerelease_version(raw: str) -> bool:
    key = parse_version_key(raw)
    return key is not None and key[3] < 3


def is_newer_version(
    current: str,
    candidate: str,
    *,
    allow_prerelease: bool = False,
) -> bool:
    """Return True iff `candidate` is strictly newer than `current`."""
    cur_key = parse_version_key(current)
    cand_key = parse_version_key(candidate)
    if cur_key is None or cand_key is None:
        return False
    if cand_key[3] < 3 and not allow_prerelease and cur_key[3] >= 3:
        return False
    return cand_key > cur_key


def normalize_notify_level(raw: str | None) -> str:
    """Normalize notification level to 'all' (default) or 'minor' (skip patch bumps)."""
    s = str(raw or "").strip().lower()
    if s in VALID_NOTIFY_LEVELS:
        return s
    return "all"


def is_filtered_by_level(current: str, candidate: str, notify_level: str) -> bool:
    """Return True when `candidate` is a patch-only update suppressed by notify_level='minor'."""
    if normalize_notify_level(notify_level) != "minor":
        return False
    if not is_newer_version(current, candidate):
        return False
    cur_key = parse_version_key(current)
    cand_key = parse_version_key(candidate)
    if cur_key is None or cand_key is None:
        return False
    return (cand_key[0], cand_key[1]) <= (cur_key[0], cur_key[1])


def is_version_skipped(candidate: str, skipped_version: str) -> bool:
    """Return True when `candidate` is equal to or older than the user's skipped version."""
    cand_key = parse_version_key(candidate)
    skip_key = parse_version_key(skipped_version)
    if cand_key is None or skip_key is None:
        return False
    return cand_key <= skip_key


def validate_index_url(raw_url: str | None) -> str | None:
    """Validate an optional custom HTTPS package index URL; return normalized URL or None."""
    if raw_url is None:
        return None
    text = str(raw_url).strip()
    if not text:
        return None
    if any(ch.isspace() or ord(ch) < 32 for ch in text):
        raise ValueError("Invalid --index-url: whitespace or control characters are not allowed.")
    parsed = urlparse(text)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ValueError("Invalid --index-url: must be an https:// URL.")
    if parsed.username or parsed.password:
        raise ValueError("Invalid --index-url: embedded credentials are not allowed.")
    return text.rstrip("/")


def release_url_for(version: str | None) -> str:
    norm = normalize_pypi_version(version or "")
    if norm:
        return f"{GITHUB_RELEASE_TAG_BASE}{norm}"
    return GITHUB_RELEASES_URL


def _format_cmd(argv: list[str]) -> str:
    if sys.platform == "win32":
        parts: list[str] = []
        for tok in argv:
            if not tok or any(ch.isspace() or ch in '"&|<>^' for ch in tok):
                parts.append('"' + tok.replace('"', '\\"') + '"')
            else:
                parts.append(tok)
        return " ".join(parts)
    return shlex.join(argv)


def detect_install_method(
    *,
    current_version: str = _PKG_VERSION,
    executable: str | None = None,
    package_file: str | Path | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
    target_version: str | None = None,
    index_url: str | None = None,
) -> dict[str, Any]:
    """Detect how GemBridge is installed and return the exact safe upgrade command."""
    exe_raw = str(executable or sys.executable or "")
    pkg_path = Path(package_file) if package_file is not None else Path(__file__)
    try:
        pkg_res = pkg_path.resolve(strict=False)
    except OSError:
        pkg_res = pkg_path
    try:
        exe_res = Path(exe_raw).resolve(strict=False) if exe_raw else Path()
    except OSError:
        exe_res = Path(exe_raw)

    norm_candidates = [
        exe_raw.replace("\\", "/").lower(),
        str(exe_res).replace("\\", "/").lower(),
        str(pkg_path).replace("\\", "/").lower(),
        str(pkg_res).replace("\\", "/").lower(),
    ]
    ver_str = str(current_version or _PKG_VERSION).strip()
    pinned_ver = normalize_pypi_version(target_version) if target_version else None
    pkg_spec = f"{PACKAGE_NAME}=={pinned_ver}" if pinned_ver else PACKAGE_NAME
    safe_idx = validate_index_url(index_url) if index_url else None

    # 1. Personal adapter build (e.g. `0.14.1-personal` synced into ~/.lsm-gateway)
    if "-personal" in ver_str.lower() or any("/.lsm-gateway/" in c for c in norm_candidates):
        return {
            "install_method": "personal_adapter",
            "can_self_upgrade": False,
            "recommended_command": "git pull && sync gateway/ to your personal gateway folder",
            "upgrade_argv": None,
            "reason": (
                "Running a personal adapter installation (version suffix '-personal'). "
                "Update your source repository and sync gateway/ manually instead of overwriting from PyPI."
            ),
        }

    # 2. Ephemeral uvx cache
    eph_exe, _ = svc.is_ephemeral_python(exe_raw or None)
    eph_pkg, _ = svc.is_ephemeral_python(str(pkg_res))
    if eph_exe or eph_pkg:
        uvx_cmd = f"uvx --refresh {PACKAGE_NAME}@{pinned_ver} up" if pinned_ver else f"uvx --refresh {PACKAGE_NAME} up"
        return {
            "install_method": "uvx_ephemeral",
            "can_self_upgrade": False,
            "recommended_command": uvx_cmd,
            "upgrade_argv": None,
            "reason": (
                "Running from an ephemeral uvx cache. Re-run with '--refresh' to launch the latest release, "
                "or install persistently with 'uv tool install gembridge'."
            ),
        }

    # 3. Persistent uv tool install
    if any("/uv/tools/" in c for c in norm_candidates):
        uv_bin = which_fn("uv")
        if pinned_ver:
            argv = [uv_bin or "uv", "tool", "install", "--force", pkg_spec]
            if safe_idx:
                argv.extend(["--index-url", safe_idx])
            rec = f"uv tool install --force {pkg_spec}" + (f" --index-url {safe_idx}" if safe_idx else "")
        else:
            argv = [uv_bin or "uv", "tool", "upgrade", PACKAGE_NAME]
            if safe_idx:
                argv.extend(["--index-url", safe_idx])
            rec = f"uv tool upgrade {PACKAGE_NAME}" + (f" --index-url {safe_idx}" if safe_idx else "")
        if not uv_bin:
            return {
                "install_method": "uv_tool",
                "can_self_upgrade": False,
                "recommended_command": rec,
                "upgrade_argv": None,
                "reason": "Installed via uv tool, but 'uv' was not found on PATH.",
            }
        return {
            "install_method": "uv_tool",
            "can_self_upgrade": True,
            "recommended_command": rec,
            "upgrade_argv": argv,
            "reason": "",
        }

    # 4. pipx install
    if any("/pipx/venvs/" in c for c in norm_candidates):
        pipx_bin = which_fn("pipx")
        if pinned_ver:
            argv = [pipx_bin or "pipx", "install", "--force", pkg_spec]
            if safe_idx:
                argv.extend(["--pip-args", f"--index-url {safe_idx}"])
            rec = f"pipx install --force {pkg_spec}"
        else:
            argv = [pipx_bin or "pipx", "upgrade", PACKAGE_NAME]
            if safe_idx:
                argv.extend(["--pip-args", f"--index-url {safe_idx}"])
            rec = f"pipx upgrade {PACKAGE_NAME}"
        if not pipx_bin:
            return {
                "install_method": "pipx",
                "can_self_upgrade": False,
                "recommended_command": rec,
                "upgrade_argv": None,
                "reason": "Installed via pipx, but 'pipx' was not found on PATH.",
            }
        return {
            "install_method": "pipx",
            "can_self_upgrade": True,
            "recommended_command": rec,
            "upgrade_argv": argv,
            "reason": "",
        }

    # 5. Editable / local git source checkout (never overwrite a dev checkout from PyPI)
    pkg_root = pkg_res.parent.parent if pkg_res.parent.name == "gateway" else pkg_res.parent
    if (pkg_root / ".git").exists() and (pkg_root / "pyproject.toml").is_file():
        return {
            "install_method": "editable_source",
            "can_self_upgrade": False,
            "recommended_command": "git pull",
            "upgrade_argv": None,
            "reason": (
                f"Running from a local Git source checkout ({pkg_root}). "
                "Update with 'git pull' instead of overwriting with PyPI."
            ),
        }

    # 6. Standard pip / virtualenv install
    in_venv = bool(
        getattr(sys, "prefix", "") != getattr(sys, "base_prefix", "")
        or os.environ.get("VIRTUAL_ENV")
        or any(m in c for c in norm_candidates for m in ("/.venv/", "/venv/", "/envs/"))
    )
    py_exe = exe_raw or sys.executable
    pip_argv = [py_exe, "-m", "pip", "install", "--upgrade", pkg_spec]
    if safe_idx:
        pip_argv.extend(["--index-url", safe_idx])
    rec = f"pip install -U {pkg_spec}" + (f" --index-url {safe_idx}" if safe_idx else "")
    return {
        "install_method": "pip_venv" if in_venv else "pip",
        "can_self_upgrade": bool(py_exe),
        "recommended_command": rec,
        "upgrade_argv": pip_argv if py_exe else None,
        "reason": "" if py_exe else "Could not locate Python interpreter to run pip.",
    }


def build_ui_command_options(
    install_info: dict[str, Any],
    *,
    latest_version: str | None = None,
) -> list[dict[str, Any]]:
    """Build copyable upgrade command options for the /ui Update modal."""
    method = str(install_info.get("install_method") or "pip")
    rec_cmd = str(install_info.get("recommended_command") or "").strip()
    norm_lat = normalize_pypi_version(latest_version or "")
    uvx_cmd = f"uvx --refresh gembridge@{norm_lat} up" if norm_lat else "uvx --refresh gembridge up"

    options: list[dict[str, Any]] = []
    seen_cmds: set[str] = set()

    def _add(opt_id: str, label: str, cmd: str, *, recommended: bool = False) -> None:
        clean = cmd.strip()
        if not clean or clean in seen_cmds:
            return
        seen_cmds.add(clean)
        options.append({"id": opt_id, "label": label, "cmd": clean, "recommended": recommended})

    if method in ("uv_tool", "pipx", "pip_venv", "pip"):
        _add("cli", "GemBridge CLI", "gembridge upgrade", recommended=True)
        if rec_cmd and rec_cmd != "gembridge upgrade":
            _add(method, method.replace("_", " "), rec_cmd, recommended=False)
    elif method == "uvx_ephemeral":
        _add("uvx", "uvx", uvx_cmd, recommended=True)
    elif method == "editable_source":
        _add("git", "Git source", "git pull", recommended=True)
    elif method == "personal_adapter":
        _add("cli", "GemBridge CLI (PyPI)", "gembridge upgrade", recommended=False)

    _add("uv_tool", "uv tool", "uv tool upgrade gembridge", recommended=False)
    _add("uvx", "uvx", uvx_cmd, recommended=False)
    _add("pip", "pip", "pip install -U gembridge", recommended=False)
    return options


def _read_bounded_http(
    url: str,
    *,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    max_bytes: int = MAX_PYPI_RESPONSE_BYTES,
    accept: str = "application/json",
) -> tuple[int, str, bytes]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"gembridge-updater/{_PKG_VERSION}",
            "Accept": accept,
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        status = int(getattr(resp, "status", 200))
        ctype = str(resp.headers.get("Content-Type") or "")
        raw = resp.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError(f"PyPI metadata response exceeded {max_bytes} bytes safety limit.")
        return status, ctype, raw


def _parse_latest_from_pypi_json(raw: bytes, *, current_version: str) -> str:
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("PyPI JSON payload is not an object.")
    info = payload.get("info")
    if isinstance(info, dict):
        ver = normalize_pypi_version(str(info.get("version") or ""))
        yanked = bool(info.get("yanked", False))
        if ver and not yanked:
            return ver
    # Fallback: scan releases keys for highest non-yanked valid version
    releases = payload.get("releases")
    if isinstance(releases, dict):
        allow_pre = is_prerelease_version(current_version)
        best_ver = ""
        best_key: tuple[int, int, int, int, int] | None = None
        for raw_ver, files in releases.items():
            norm = normalize_pypi_version(str(raw_ver))
            if not norm:
                continue
            if isinstance(files, list) and files and all(isinstance(f, dict) and f.get("yanked") for f in files):
                continue
            key = parse_version_key(norm)
            if key is None:
                continue
            if key[3] < 3 and not allow_pre:
                continue
            if best_key is None or key > best_key:
                best_key = key
                best_ver = norm
        if best_ver:
            return best_ver
    raise ValueError("No valid non-yanked gembridge version found in PyPI response.")


def _parse_simple_index_versions(raw: bytes, ctype: str) -> list[str]:
    candidates: list[str] = []
    if "json" in ctype.lower() or raw.lstrip().startswith(b"{"):
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            payload = None
        if isinstance(payload, dict):
            files = payload.get("files")
            if isinstance(files, list):
                for entry in files:
                    if not isinstance(entry, dict) or entry.get("yanked"):
                        continue
                    fname = str(entry.get("filename") or "")
                    m = _SIMPLE_DIST_VERSION_RE.search(fname)
                    if m:
                        norm = normalize_pypi_version(m.group(1))
                        if norm:
                            candidates.append(norm)
            versions = payload.get("versions")
            if not candidates and isinstance(versions, list):
                for rv in versions:
                    norm = normalize_pypi_version(str(rv))
                    if norm:
                        candidates.append(norm)
    if not candidates:
        text = raw.decode("utf-8", errors="replace")
        for m in _SIMPLE_DIST_VERSION_RE.finditer(text):
            norm = normalize_pypi_version(m.group(1))
            if norm:
                candidates.append(norm)
    return candidates


def _parse_latest_from_simple_index(raw: bytes, ctype: str, *, current_version: str) -> str:
    allow_pre = is_prerelease_version(current_version)
    candidates = _parse_simple_index_versions(raw, ctype)

    best_ver = ""
    best_key: tuple[int, int, int, int, int] | None = None
    for ver in candidates:
        key = parse_version_key(ver)
        if key is None:
            continue
        if key[3] < 3 and not allow_pre:
            continue
        if best_key is None or key > best_key:
            best_key = key
            best_ver = ver
    if not best_ver:
        raise ValueError("No valid gembridge version found on custom package index.")
    return best_ver


def verify_pypi_version_exists(
    target_version: str,
    *,
    index_url: str | None = None,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    http_get: Callable[..., tuple[int, str, bytes]] | None = None,
) -> tuple[bool, str]:
    """Verify a pinned target version exists and is not yanked before stopping any service."""
    norm_target = normalize_pypi_version(target_version)
    if not norm_target:
        return False, f"Invalid --version {target_version!r}."
    getter = http_get or _read_bounded_http
    safe_idx = validate_index_url(index_url)
    try:
        if not safe_idx or safe_idx == "https://pypi.org/simple":
            status, _ctype, raw = getter(
                DEFAULT_PYPI_JSON_URL,
                timeout_sec=timeout_sec,
                max_bytes=MAX_PYPI_RESPONSE_BYTES,
                accept="application/json",
            )
            if status != 200:
                return False, f"PyPI returned HTTP {status} while verifying v{norm_target}."
            payload = json.loads(raw.decode("utf-8"))
            if not isinstance(payload, dict):
                return False, "PyPI JSON payload is not an object."
            releases = payload.get("releases")
            if isinstance(releases, dict):
                matched_files = None
                for raw_ver, files in releases.items():
                    if normalize_pypi_version(str(raw_ver)) == norm_target:
                        matched_files = files
                        break
                if matched_files is None:
                    return False, f"Version v{norm_target} was not found on PyPI."
                if isinstance(matched_files, list):
                    if not matched_files:
                        return False, f"Version v{norm_target} has no downloadable files on PyPI."
                    if all(isinstance(f, dict) and f.get("yanked") for f in matched_files):
                        return False, f"Version v{norm_target} is yanked on PyPI."
                return True, ""
            info = payload.get("info")
            if isinstance(info, dict) and normalize_pypi_version(str(info.get("version") or "")) == norm_target:
                if bool(info.get("yanked", False)):
                    return False, f"Version v{norm_target} is yanked on PyPI."
                return True, ""
            return False, f"Version v{norm_target} was not found on PyPI."

        simple_url = f"{safe_idx}/{PACKAGE_NAME}/"
        status, ctype, raw = getter(
            simple_url,
            timeout_sec=timeout_sec,
            max_bytes=MAX_PYPI_RESPONSE_BYTES,
            accept="application/vnd.pypi.simple.v1+json, text/html;q=0.5",
        )
        if status != 200:
            return False, f"Package index returned HTTP {status} while verifying v{norm_target}."
        versions = _parse_simple_index_versions(raw, ctype)
        if norm_target not in versions:
            return False, f"Version v{norm_target} was not found (or is yanked) on {safe_idx}."
        return True, ""
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError) as exc:
        return False, f"Unable to verify v{norm_target} on package index: {cfg.redact_secrets(str(exc))}"


def fetch_latest_pypi_version(
    *,
    current_version: str = _PKG_VERSION,
    index_url: str | None = None,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    http_get: Callable[..., tuple[int, str, bytes]] | None = None,
) -> str:
    """Query PyPI JSON API (or a custom HTTPS Simple API index) for the latest release."""
    getter = http_get or _read_bounded_http
    safe_idx = validate_index_url(index_url)
    if not safe_idx or safe_idx == "https://pypi.org/simple":
        status, _ctype, raw = getter(
            DEFAULT_PYPI_JSON_URL,
            timeout_sec=timeout_sec,
            max_bytes=MAX_PYPI_RESPONSE_BYTES,
            accept="application/json",
        )
        if status != 200:
            raise ValueError(f"PyPI returned HTTP {status}")
        return _parse_latest_from_pypi_json(raw, current_version=current_version)

    simple_url = f"{safe_idx}/{PACKAGE_NAME}/"
    status, ctype, raw = getter(
        simple_url,
        timeout_sec=timeout_sec,
        max_bytes=MAX_PYPI_RESPONSE_BYTES,
        accept="application/vnd.pypi.simple.v1+json, text/html;q=0.5",
    )
    if status != 200:
        raise ValueError(f"Package index returned HTTP {status}")
    return _parse_latest_from_simple_index(raw, ctype, current_version=current_version)


def _cache_file_path(home_dir: Path | None) -> Path | None:
    if home_dir is None:
        return None
    return Path(home_dir).expanduser().resolve(strict=False) / "state" / "update_check.json"


def _read_state_file(cache_path: Path | None) -> dict[str, Any]:
    if cache_path is None or not cache_path.is_file():
        return {}
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _write_state_file(cache_path: Path | None, updates: dict[str, Any]) -> dict[str, Any]:
    if cache_path is None:
        return dict(updates)
    with _CACHE_LOCK:
        cur = _read_state_file(cache_path)
        merged = dict(cur)
        merged["package"] = PACKAGE_NAME
        merged.update(updates)
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache_path.with_name(cache_path.name + f".tmp.{os.getpid()}")
            tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, cache_path)
        except OSError:
            pass
        return merged


def _load_preferences(cache_path: Path | None) -> dict[str, str]:
    raw = _read_state_file(cache_path)
    skipped = normalize_pypi_version(str(raw.get("skipped_version") or "")) or ""
    level = normalize_notify_level(str(raw.get("notify_level") or "all"))
    return {"skipped_version": skipped, "notify_level": level}


def _load_cached_release_notes(cache_path: Path | None, version: str) -> list[str] | None:
    norm = normalize_pypi_version(version)
    if not norm:
        return None
    raw = _read_state_file(cache_path)
    rn = raw.get("release_notes")
    if isinstance(rn, dict) and norm in rn and isinstance(rn[norm], list):
        return [str(x) for x in rn[norm] if str(x).strip()]
    return None


def _load_disk_cache(cache_path: Path | None, *, now: float, ttl_sec: float) -> dict[str, Any] | None:
    raw = _read_state_file(cache_path)
    if not raw:
        return None
    try:
        checked_at = float(raw.get("checked_at") or 0.0)
        latest = normalize_pypi_version(str(raw.get("latest_version") or ""))
        if not latest or checked_at <= 0.0 or (now - checked_at) > ttl_sec:
            return None
        rn = raw.get("release_notes")
        notes = None
        if isinstance(rn, dict) and latest in rn and isinstance(rn[latest], list):
            notes = [str(x) for x in rn[latest] if str(x).strip()]
        return {"latest_version": latest, "checked_at": checked_at, "remote_notes": notes}
    except Exception:
        return None


def _save_disk_cache(
    cache_path: Path | None,
    *,
    latest_version: str,
    checked_at: float,
    remote_notes: list[str] | None = None,
) -> None:
    if cache_path is None:
        return
    updates: dict[str, Any] = {
        "latest_version": latest_version,
        "checked_at": round(float(checked_at), 3),
    }
    if remote_notes is not None:
        updates["release_notes"] = {latest_version: list(remote_notes)}
    _write_state_file(cache_path, updates)


def _fetch_github_release_http(
    url: str,
    *,
    timeout_sec: float = GITHUB_NOTES_TIMEOUT_SEC,
    max_bytes: int = MAX_GITHUB_NOTES_BYTES,
) -> tuple[int, str, bytes]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"gembridge-updater/{_PKG_VERSION}",
            "Accept": "application/vnd.github+json",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        status = int(getattr(resp, "status", 200))
        ctype = str(resp.headers.get("Content-Type") or "")
        raw = resp.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError("GitHub Release response exceeded safety limit.")
        return status, ctype, raw


def fetch_github_release_notes(
    version: str,
    *,
    timeout_sec: float = GITHUB_NOTES_TIMEOUT_SEC,
    notes_http_get: Callable[..., tuple[int, str, bytes]] | None = None,
) -> list[str]:
    """Best-effort fetch of plain-text release highlights from GitHub Releases API."""
    norm = normalize_pypi_version(version)
    if not norm:
        return []
    getter = notes_http_get or _fetch_github_release_http
    url = f"{GITHUB_RELEASE_API_TAG_BASE}{norm}"
    try:
        status, _ctype, raw = getter(url, timeout_sec=timeout_sec, max_bytes=MAX_GITHUB_NOTES_BYTES)
        if status != 200:
            return []
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            return []
        body = str(payload.get("body") or "")
        return relnotes.parse_markdown_highlights(body)
    except Exception:
        return []


def _resolve_whats_new(
    current_version: str,
    latest_version: str,
    *,
    update_available: bool,
    remote_notes: list[str] | None = None,
) -> dict[str, Any]:
    """Resolve 'What's new' bullet highlights for the target or installed version."""
    if update_available and latest_version:
        if remote_notes:
            return {
                "whats_new_version": latest_version,
                "whats_new_source": "remote",
                "whats_new": list(remote_notes),
                "whats_new_i18n": {},
            }
        local_lat = relnotes.get_local_release_notes_i18n(latest_version)
        if local_lat:
            return {
                "whats_new_version": latest_version,
                "whats_new_source": "local",
                "whats_new": list(local_lat.get("en") or local_lat.get("zh") or []),
                "whats_new_i18n": local_lat,
            }
        return {
            "whats_new_version": latest_version,
            "whats_new_source": "none",
            "whats_new": [],
            "whats_new_i18n": {},
        }

    base_cur = relnotes.base_version_key(current_version)
    local_cur = relnotes.get_local_release_notes_i18n(current_version)
    if local_cur:
        return {
            "whats_new_version": base_cur,
            "whats_new_source": "local",
            "whats_new": list(local_cur.get("en") or local_cur.get("zh") or []),
            "whats_new_i18n": local_cur,
        }
    return {
        "whats_new_version": base_cur,
        "whats_new_source": "none",
        "whats_new": [],
        "whats_new_i18n": {},
    }


def update_preferences(
    *,
    home_dir: Path | None = None,
    skip_version: str | None = None,
    notify_level: str | None = None,
) -> dict[str, str]:
    """Persist `skipped_version` and/or `notify_level` in `<home>/state/update_check.json`."""
    resolved_home = Path(home_dir).expanduser().resolve() if home_dir else cfg.resolve_home()
    cache_path = _cache_file_path(resolved_home)
    updates: dict[str, Any] = {}
    if skip_version is not None:
        raw_skip = str(skip_version).strip()
        if raw_skip == "":
            updates["skipped_version"] = ""
        else:
            norm_skip = normalize_pypi_version(raw_skip)
            if not norm_skip:
                raise ValueError(f"Invalid skip_version {skip_version!r} (expected e.g. 0.14.2 or empty string).")
            updates["skipped_version"] = norm_skip
    if notify_level is not None:
        raw_lvl = str(notify_level).strip().lower()
        if raw_lvl not in VALID_NOTIFY_LEVELS:
            raise ValueError(f"Invalid notify_level {notify_level!r} (expected 'all' or 'minor').")
        updates["notify_level"] = raw_lvl
    if updates:
        _write_state_file(cache_path, updates)
    return _load_preferences(cache_path)


def _decorate_check_result(
    base: dict[str, Any],
    *,
    cur_ver: str,
    latest: str,
    upd_avail: bool,
    prefs: dict[str, str],
    remote_notes: list[str] | None = None,
) -> dict[str, Any]:
    skipped_ver = prefs.get("skipped_version", "")
    notify_lvl = prefs.get("notify_level", "all")
    is_skipped = bool(upd_avail and latest and is_version_skipped(latest, skipped_ver))
    filtered_by_lvl = bool(upd_avail and latest and is_filtered_by_level(cur_ver, latest, notify_lvl))
    badge_visible = bool(base.get("ok") and base.get("enabled", True) and upd_avail and not is_skipped and not filtered_by_lvl)
    wn = _resolve_whats_new(cur_ver, latest, update_available=upd_avail, remote_notes=remote_notes)
    return {
        **base,
        "skipped_version": skipped_ver,
        "is_skipped": is_skipped,
        "notify_level": notify_lvl,
        "filtered_by_level": filtered_by_lvl,
        "badge_visible": badge_visible,
        **wn,
    }


def check_latest_version(
    *,
    current_version: str = _PKG_VERSION,
    home_dir: Path | None = None,
    force: bool = False,
    respect_opt_out: bool = False,
    enabled_override: bool | None = None,
    index_url: str | None = None,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    ttl_sec: float = CACHE_TTL_SEC,
    http_get: Callable[..., tuple[int, str, bytes]] | None = None,
    notes_http_get: Callable[..., tuple[int, str, bytes]] | None = None,
    now_fn: Callable[[], float] = time.time,
    install_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Check PyPI for a newer GemBridge release with 24h caching, preferences, and What's New."""
    cur_ver = str(current_version or _PKG_VERSION).strip()
    inst = install_info or detect_install_method(current_version=cur_ver, index_url=index_url)
    safe_idx = validate_index_url(index_url)
    cache_path = None if safe_idx else _cache_file_path(home_dir)
    prefs = _load_preferences(cache_path)

    enabled = True
    if respect_opt_out:
        if enabled_override is not None:
            enabled = bool(enabled_override)
        else:
            enabled = cfg.get_check_updates(home=home_dir)
        if not enabled:
            return _decorate_check_result(
                {
                    "ok": True,
                    "enabled": False,
                    "checked": False,
                    "current_version": cur_ver,
                    "latest_version": "",
                    "update_available": False,
                    "release_url": GITHUB_RELEASES_URL,
                    "releases_url": GITHUB_RELEASES_URL,
                    "install_method": inst["install_method"],
                    "can_self_upgrade": bool(inst["can_self_upgrade"]),
                    "recommended_command": inst["recommended_command"],
                    "commands": build_ui_command_options(inst),
                    "checked_at": 0.0,
                    "cached": False,
                    "error": "",
                },
                cur_ver=cur_ver,
                latest="",
                upd_avail=False,
                prefs=prefs,
            )

    cache_key = f"{str(home_dir.resolve(strict=False)) if home_dir else ''}|{safe_idx or 'pypi'}"
    now = float(now_fn())

    cached_entry: dict[str, Any] | None = None
    with _CACHE_LOCK:
        mem = _MEM_CACHE.get(cache_key)
        if mem is not None and (now - float(mem.get("checked_at") or 0.0)) <= ttl_sec:
            cached_entry = dict(mem)
        # Rate-limit repeated forced UI refreshes to avoid hammering PyPI.
        if force and cached_entry is not None:
            last_f = _LAST_FORCE_AT.get(cache_key, 0.0)
            if http_get is None and (now - last_f) < FORCE_MIN_INTERVAL_SEC:
                force = False

    if not force and cached_entry is None:
        disk = _load_disk_cache(cache_path, now=now, ttl_sec=ttl_sec)
        if disk is not None:
            cached_entry = disk
            with _CACHE_LOCK:
                _MEM_CACHE[cache_key] = dict(disk)

    if not force and cached_entry is not None:
        latest = str(cached_entry["latest_version"])
        upd_avail = is_newer_version(cur_ver, latest)
        remote_notes = cached_entry.get("remote_notes")
        if remote_notes is None:
            remote_notes = _load_cached_release_notes(cache_path, latest)
        return _decorate_check_result(
            {
                "ok": True,
                "enabled": enabled,
                "checked": True,
                "current_version": cur_ver,
                "latest_version": latest,
                "update_available": upd_avail,
                "release_url": release_url_for(latest),
                "releases_url": GITHUB_RELEASES_URL,
                "install_method": inst["install_method"],
                "can_self_upgrade": bool(inst["can_self_upgrade"]),
                "recommended_command": inst["recommended_command"],
                "commands": build_ui_command_options(inst, latest_version=latest),
                "checked_at": float(cached_entry["checked_at"]),
                "cached": True,
                "error": "",
            },
            cur_ver=cur_ver,
            latest=latest,
            upd_avail=upd_avail,
            prefs=prefs,
            remote_notes=remote_notes if isinstance(remote_notes, list) else None,
        )

    try:
        latest = fetch_latest_pypi_version(
            current_version=cur_ver,
            index_url=safe_idx,
            timeout_sec=timeout_sec,
            http_get=http_get,
        )
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError) as exc:
        err_msg = cfg.redact_secrets(str(exc))
        # Fall back to last cached version metadata if available, while still reporting error
        prev_latest = str(cached_entry["latest_version"]) if cached_entry else ""
        prev_at = float(cached_entry["checked_at"]) if cached_entry else 0.0
        prev_upd = bool(prev_latest and is_newer_version(cur_ver, prev_latest))
        prev_notes = cached_entry.get("remote_notes") if cached_entry else None
        return _decorate_check_result(
            {
                "ok": False,
                "enabled": enabled,
                "checked": False,
                "current_version": cur_ver,
                "latest_version": prev_latest,
                "update_available": prev_upd,
                "release_url": release_url_for(prev_latest),
                "releases_url": GITHUB_RELEASES_URL,
                "install_method": inst["install_method"],
                "can_self_upgrade": bool(inst["can_self_upgrade"]),
                "recommended_command": inst["recommended_command"],
                "commands": build_ui_command_options(inst, latest_version=prev_latest),
                "checked_at": prev_at,
                "cached": bool(prev_latest),
                "error": f"Unable to check PyPI for updates: {err_msg}",
            },
            cur_ver=cur_ver,
            latest=prev_latest,
            upd_avail=prev_upd,
            prefs=prefs,
            remote_notes=prev_notes if isinstance(prev_notes, list) else None,
        )

    upd_avail = is_newer_version(cur_ver, latest)
    remote_notes: list[str] | None = None
    if upd_avail:
        # Avoid unmocked outbound GitHub requests when caller injected a custom PyPI http_get without notes_http_get
        if http_get is None or notes_http_get is not None:
            fetched_notes = fetch_github_release_notes(latest, notes_http_get=notes_http_get)
            if fetched_notes:
                remote_notes = fetched_notes
            else:
                remote_notes = _load_cached_release_notes(cache_path, latest)

    entry = {"latest_version": latest, "checked_at": now, "remote_notes": remote_notes}
    with _CACHE_LOCK:
        _MEM_CACHE[cache_key] = dict(entry)
        if force:
            _LAST_FORCE_AT[cache_key] = now
    _save_disk_cache(cache_path, latest_version=latest, checked_at=now, remote_notes=remote_notes)

    return _decorate_check_result(
        {
            "ok": True,
            "enabled": enabled,
            "checked": True,
            "current_version": cur_ver,
            "latest_version": latest,
            "update_available": upd_avail,
            "release_url": release_url_for(latest),
            "releases_url": GITHUB_RELEASES_URL,
            "install_method": inst["install_method"],
            "can_self_upgrade": bool(inst["can_self_upgrade"]),
            "recommended_command": inst["recommended_command"],
            "commands": build_ui_command_options(inst, latest_version=latest),
            "checked_at": now,
            "cached": False,
            "error": "",
        },
        cur_ver=cur_ver,
        latest=latest,
        upd_avail=upd_avail,
        prefs=prefs,
        remote_notes=remote_notes,
    )


def check_for_ui(
    *,
    current_version: str = _PKG_VERSION,
    home_dir: Path | None = None,
    force: bool = False,
    enabled_override: bool | None = None,
    http_get: Callable[..., tuple[int, str, bytes]] | None = None,
    notes_http_get: Callable[..., tuple[int, str, bytes]] | None = None,
) -> dict[str, Any]:
    """Entry point for `/_local/api/update-check` (honors TASK_GATEWAY_CHECK_UPDATES=0)."""
    return check_latest_version(
        current_version=current_version,
        home_dir=home_dir,
        force=force,
        respect_opt_out=True,
        enabled_override=enabled_override,
        http_get=http_get,
        notes_http_get=notes_http_get,
    )


def _looks_like_windows_exe_lock(output: str) -> bool:
    if sys.platform != "win32":
        return False
    low = (output or "").lower()
    return any(hint in low for hint in _WINDOWS_LOCK_HINTS)


def run_upgrade_plan(
    *,
    current_version: str | None = None,
    home_dir: Path | None = None,
    check_only: bool = False,
    dry_run: bool = False,
    yes: bool = False,
    target_version: str | None = None,
    index_url: str | None = None,
    restart_service: bool = True,
    task_name: str = svc.DEFAULT_TASK_NAME,
    as_json: bool = False,
    http_get: Callable[..., tuple[int, str, bytes]] | None = None,
    install_info: dict[str, Any] | None = None,
    service_status_fn: Callable[..., dict[str, Any]] = svc.service_status,
    stop_service_fn: Callable[..., dict[str, Any]] = svc.stop_service,
    start_service_fn: Callable[..., dict[str, Any]] = svc.start_service,
    run_cmd_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    confirm_fn: Callable[[str], bool] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Execute or preview an explicit `gembridge upgrade` workflow.

    Returns `(exit_code, result_dict)`. Never silently runs without explicit CLI invocation.
    """
    resolved_home = Path(home_dir).expanduser().resolve() if home_dir else cfg.resolve_home()
    cur_ver = str(current_version or _get_runtime_version()).strip()

    pinned_ver: str | None = None
    if target_version:
        pinned_ver = normalize_pypi_version(target_version)
        if not pinned_ver:
            return 1, {
                "ok": False,
                "error": f"Invalid --version {target_version!r} (expected e.g. 0.14.2 or 0.15.0rc1).",
                "current_version": cur_ver,
            }

    try:
        safe_idx = validate_index_url(index_url)
    except ValueError as exc:
        return 1, {"ok": False, "error": str(exc), "current_version": cur_ver}

    inst = install_info or detect_install_method(
        current_version=cur_ver,
        target_version=pinned_ver,
        index_url=safe_idx,
    )

    if pinned_ver and not check_only:
        exists_ok, exists_err = verify_pypi_version_exists(
            pinned_ver,
            index_url=safe_idx,
            http_get=http_get,
        )
        if not exists_ok:
            return 1, {
                "ok": False,
                "enabled": True,
                "checked": False,
                "mode": "dry_run" if dry_run else "upgrade",
                "upgraded": False,
                "current_version": cur_ver,
                "target_version": pinned_ver,
                "install_method": inst["install_method"],
                "recommended_command": inst["recommended_command"],
                "error": exists_err,
            }
        check_res: dict[str, Any] = {
            "ok": True,
            "enabled": True,
            "checked": True,
            "current_version": cur_ver,
            "latest_version": pinned_ver,
            "update_available": parse_version_key(cur_ver) != parse_version_key(pinned_ver),
            "release_url": release_url_for(pinned_ver),
            "releases_url": GITHUB_RELEASES_URL,
            "install_method": inst["install_method"],
            "can_self_upgrade": bool(inst["can_self_upgrade"]),
            "recommended_command": inst["recommended_command"],
            "commands": build_ui_command_options(inst, latest_version=pinned_ver),
            "checked_at": time.time(),
            "cached": False,
            "error": "",
        }
    else:
        check_res = check_latest_version(
            current_version=cur_ver,
            home_dir=resolved_home,
            force=True,
            respect_opt_out=False,
            index_url=safe_idx,
            http_get=http_get,
            install_info=inst,
        )

    if check_only:
        return (0 if check_res["ok"] else 1), {**check_res, "mode": "check", "upgraded": False}

    if not check_res["ok"]:
        return 1, {**check_res, "mode": "upgrade", "upgraded": False}

    target_ver = pinned_ver or str(check_res.get("latest_version") or "")
    already_latest = not bool(check_res.get("update_available"))

    if already_latest and not pinned_ver:
        return 0, {
            **check_res,
            "mode": "dry_run" if dry_run else "upgrade",
            "upgraded": False,
            "up_to_date": True,
            "message": f"GemBridge v{cur_ver} is already up to date (latest: v{target_ver}).",
        }

    svc_state: dict[str, Any] = {"installed": False, "state": "not_installed", "name": task_name}
    try:
        svc_state = service_status_fn(task_name=task_name)
    except Exception:
        pass
    svc_running = svc.is_service_running(svc_state)

    if not inst.get("can_self_upgrade") or not inst.get("upgrade_argv"):
        return 2, {
            **check_res,
            "mode": "dry_run" if dry_run else "upgrade",
            "upgraded": False,
            "action_required": True,
            "service": svc_state,
            "message": inst.get("reason") or "Automatic self-upgrade is not applicable for this install method.",
        }

    argv = list(inst["upgrade_argv"])
    cmd_display = _format_cmd(argv)

    if dry_run:
        steps: list[str] = []
        if svc_running and restart_service:
            steps.append(f"Stop OS service '{svc_state.get('name', task_name)}'")
        steps.append(f"Run: {cmd_display}")
        if svc_running and restart_service:
            steps.append(f"Restart OS service '{svc_state.get('name', task_name)}'")
        return 0, {
            **check_res,
            "mode": "dry_run",
            "upgraded": False,
            "target_version": target_ver,
            "command": cmd_display,
            "argv": argv,
            "service": svc_state,
            "service_will_restart": bool(svc_running and restart_service),
            "steps": steps,
            "message": f"[DRY-RUN] Ready to upgrade GemBridge v{cur_ver} -> v{target_ver}.",
        }

    if not yes:
        if confirm_fn is not None:
            approved = bool(confirm_fn(f"Upgrade GemBridge v{cur_ver} -> v{target_ver} via `{cmd_display}`?"))
        elif sys.stdin.isatty() and not as_json:
            _print_whats_new_cli(check_res)
            try:
                ans = input(f"Upgrade GemBridge v{cur_ver} -> v{target_ver} via `{cmd_display}`? [Y/n] ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                ans = "n"
            approved = ans in ("", "y", "yes")
        else:
            return 2, {
                **check_res,
                "mode": "upgrade",
                "upgraded": False,
                "action_required": True,
                "command": cmd_display,
                "error": "Non-interactive terminal requires --yes to execute upgrade (or use --dry-run / --check).",
            }
        if not approved:
            return 0, {
                **check_res,
                "mode": "upgrade",
                "upgraded": False,
                "cancelled": True,
                "message": "Upgrade cancelled.",
            }

    stopped_service = False
    restarted_service = False
    restart_detail = ""
    if svc_running and restart_service:
        stop_res = stop_service_fn(task_name=task_name, home_dir=resolved_home, dry_run=False)
        stopped_service = bool(stop_res.get("ok"))

    proc_rc = 1
    out_text = ""
    err_text = ""
    try:
        proc = run_cmd_fn(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
        )
        proc_rc = int(proc.returncode)
        out_text = cfg.redact_secrets((proc.stdout or "").strip())
        err_text = cfg.redact_secrets((proc.stderr or "").strip())
    except Exception as exc:
        err_text = cfg.redact_secrets(str(exc))
    finally:
        if stopped_service and restart_service:
            start_res = start_service_fn(task_name=task_name, dry_run=False)
            restarted_service = bool(start_res.get("ok"))
            restart_detail = str(start_res.get("detail") or "")

    if proc_rc != 0:
        combined = "\n".join(x for x in (err_text, out_text) if x)
        win_lock = _looks_like_windows_exe_lock(combined)
        hint = (
            f"Windows locked the running gembridge.exe binary. Run this directly in your terminal instead: {inst['recommended_command']}"
            if win_lock
            else f"Upgrade command exited with code {proc_rc}. You can retry manually: {inst['recommended_command']}"
        )
        return 1, {
            **check_res,
            "mode": "upgrade",
            "upgraded": False,
            "command": cmd_display,
            "returncode": proc_rc,
            "windows_exe_locked": win_lock,
            "service_restarted": restarted_service,
            "service_restart_detail": restart_detail,
            "stdout_tail": out_text[-1200:] if out_text else "",
            "stderr_tail": err_text[-1200:] if err_text else "",
            "error": hint,
        }

    # Refresh 24h latest-version cache only on non-pinned upgrades (never pollute cache with an older --version pin)
    if not pinned_ver:
        _save_disk_cache(_cache_file_path(resolved_home), latest_version=target_ver, checked_at=time.time())
    return 0, {
        **check_res,
        "mode": "upgrade",
        "upgraded": True,
        "previous_version": cur_ver,
        "target_version": target_ver,
        "command": cmd_display,
        "returncode": 0,
        "service_restarted": restarted_service,
        "service_restart_detail": restart_detail,
        "stdout_tail": out_text[-1200:] if out_text else "",
        "message": f"Upgraded GemBridge v{cur_ver} -> v{target_ver}. Your gateway.env and state/ were preserved untouched.",
    }


def _print_whats_new_cli(res: dict[str, Any]) -> None:
    items = res.get("whats_new") or []
    ver = str(res.get("whats_new_version") or res.get("latest_version") or res.get("current_version") or "").strip()
    if not items or not ver:
        return
    print(f"What's new in v{ver}:")
    for item in items[:6]:
        print(f"  - {item}")


def run_upgrade_cli(args: Any) -> int:
    """CLI handler for `gembridge upgrade`."""
    home_arg = Path(args.home).expanduser().resolve() if getattr(args, "home", "") else None
    as_json = bool(getattr(args, "json", False))

    req_level = getattr(args, "notify_level", None)
    req_skip = getattr(args, "skip", None)
    req_unskip = bool(getattr(args, "unskip", False))
    if req_level is not None or req_skip is not None or req_unskip:
        try:
            skip_val: str | None = None
            if req_unskip:
                skip_val = ""
            elif req_skip is not None:
                if req_skip == "__LATEST__":
                    chk = check_latest_version(home_dir=home_arg, force=False)
                    if not chk.get("ok") or not chk.get("latest_version"):
                        err = chk.get("error") or "Unable to resolve latest PyPI version to skip."
                        if as_json:
                            print(json.dumps({"ok": False, "error": err}, ensure_ascii=False, indent=2))
                        else:
                            print(f"[ERROR] {err}", file=sys.stderr)
                        return 1
                    skip_val = str(chk["latest_version"])
                else:
                    skip_val = str(req_skip)
            prefs = update_preferences(
                home_dir=home_arg,
                skip_version=skip_val,
                notify_level=req_level,
            )
            payload = {"ok": True, "mode": "preferences", **prefs}
            if as_json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(f"Update notify level : {prefs['notify_level']}")
                print(f"Skipped version     : {'v' + prefs['skipped_version'] if prefs['skipped_version'] else '(none)'}")
            return 0
        except ValueError as exc:
            if as_json:
                print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
            else:
                print(f"[ERROR] {exc}", file=sys.stderr)
            return 1

    rc, res = run_upgrade_plan(
        home_dir=home_arg,
        check_only=bool(getattr(args, "check", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
        yes=bool(getattr(args, "yes", False)),
        target_version=(getattr(args, "version", "") or "").strip() or None,
        index_url=(getattr(args, "index_url", "") or "").strip() or None,
        restart_service=not bool(getattr(args, "no_restart", False)),
        task_name=str(getattr(args, "task_name", svc.DEFAULT_TASK_NAME) or svc.DEFAULT_TASK_NAME),
        as_json=as_json,
    )
    if as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return rc

    if res.get("mode") == "check":
        if not res.get("ok"):
            print(f"[ERROR] {res.get('error', 'Update check failed')}", file=sys.stderr)
            return rc
        print(f"Installed      : v{res['current_version']}")
        print(f"Latest on PyPI : v{res['latest_version']}")
        print(f"Install method : {res['install_method']}")
        print(f"Notify level   : {res.get('notify_level', 'all')}")
        if res.get("skipped_version"):
            print(f"Skipped ver    : v{res['skipped_version']}")
        if res.get("update_available"):
            extra = ""
            if res.get("is_skipped"):
                extra = " [skipped]"
            elif res.get("filtered_by_level"):
                extra = " [patch ignored by notify_level=minor]"
            print(f"Status         : Update available (v{res['current_version']} -> v{res['latest_version']}){extra}")
            _print_whats_new_cli(res)
            print(f"Release notes  : {res['release_url']}")
            print(f"Upgrade cmd    : {res['recommended_command']}")
        else:
            print("Status         : Up to date")
            _print_whats_new_cli(res)
        return rc

    if res.get("mode") == "dry_run":
        if res.get("up_to_date"):
            print(res["message"])
            return rc
        print(res.get("message", "[DRY-RUN]"))
        _print_whats_new_cli(res)
        for idx, step in enumerate(res.get("steps") or [], 1):
            print(f"  {idx}. {step}")
        if res.get("release_url"):
            print(f"Release notes: {res['release_url']}")
        return rc

    if res.get("cancelled"):
        print(res.get("message", "Upgrade cancelled."))
        return rc

    if res.get("up_to_date"):
        print(res["message"])
        return rc

    if res.get("action_required"):
        msg = res.get("error") or res.get("message") or "Manual upgrade required."
        print(f"[INFO] {msg}", file=sys.stderr if rc != 0 else sys.stdout)
        if res.get("recommended_command"):
            print(f"Run manually: {res['recommended_command']}")
        return rc

    if not res.get("ok") or not res.get("upgraded"):
        print(f"[ERROR] {res.get('error', 'Upgrade failed.')}", file=sys.stderr)
        if res.get("stderr_tail"):
            print(res["stderr_tail"], file=sys.stderr)
        if res.get("service_restarted"):
            print(f"[SERVICE] {res.get('service_restart_detail') or 'Service restarted.'}")
        return rc

    print(f"[OK] {res['message']}")
    if res.get("service_restarted"):
        print(f"[SERVICE] {res.get('service_restart_detail') or 'Background service restarted.'}")
    else:
        print("Note: If GemBridge is currently running in another terminal, restart it ('gembridge restart' or Ctrl+C then 'gembridge up') to load the new version.")
    if res.get("release_url"):
        print(f"Release notes: {res['release_url']}")
    return rc
