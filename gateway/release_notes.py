#!/usr/bin/env python3
"""
Packaged release highlights and safe GitHub Release Markdown summary extractor.

Pure Python 3.11+ stdlib only. Produces plain-text bullet items for `/ui`
and `gembridge upgrade` so users always see what changed (online or offline).
"""

from __future__ import annotations

import re

# Concise curated highlights for recent releases (plain text, zero em-dashes).
# Keep the current release at the top during version bumps.
LOCAL_RELEASE_NOTES: dict[str, dict[str, tuple[str, ...]]] = {
    "0.14.3": {
        "en": (
            "Added opt-in `TASK_GATEWAY_OAUTH_REFRESH_REUSE=1` mode (default OFF) for single-user gateways so delayed Web-AI refresh-token retries mint a fresh pair instead of revoking the whole family, supporting both `gateway.env` and process env while preserving manual `/ui` Revoke.",
            "Parallelized Tailscale Funnel multi-ingress keepalive probing with fast shutdown abort so slow ingress edges no longer stall a keepalive cycle.",
            "Added standard `retry: 3000` reconnect directive to `GET /mcp` SSE streams and zero-config post-compaction deferred-tool expansion guidance in MCP `initialize.instructions`.",
            "Added hardened Cloudflare Named Tunnel migration guide (with path allowlist and `browser_check=off` checklist) and expanded Gemini Web onboarding and troubleshooting docs.",
        ),
        "zh": (
            "新增可选 `TASK_GATEWAY_OAUTH_REFRESH_REUSE=1` 模式（默认关闭）：单用户场景下云端 AI 延迟重试旧 refresh_token 时改为签发新令牌对而非吊销整组会话，完整支持 `gateway.env` 与环境变量，且不影响 `/ui` 手动吊销。",
            "将 Tailscale Funnel 多入口公网保活探针改为并发探测并支持停机快速中止，避免单个慢节点拖慢整轮保活。",
            "为 `GET /mcp` SSE 首帧补齐标准 `retry: 3000` 重连指令，并在 MCP `initialize.instructions` 内置上下文压缩后延迟工具自动展开提示（零用户配置）。",
            "补充加固版 Cloudflare Named Tunnel 迁移文档（含路径白名单与关闭 `browser_check` 检查项）及 Gemini Web 自定义连接器接入与排障避坑指南。",
        ),
    },
    "0.14.2": {
        "en": (
            "Non-intrusive /ui update checker with What's New highlights, Skip This Version, and All vs Minor/Major notification filtering across 6 locales (opt-out via TASK_GATEWAY_CHECK_UPDATES=0).",
            "Explicit `gembridge upgrade` CLI (--check, --dry-run, --yes, --version, --skip, --notify-level) with install-method detection, pre-stop version verification, and OS background service restart.",
            "Prevented `--tunnel auto` and explicit `--public-url` from hijacking an active Tailscale Funnel port used by another live instance or service.",
            "Clamped non-stream POST /mcp `job_submit` and `proc_manage` long-poll wait_sec to 15s (matching `job_status`), extended default npx/uvx cold-start handshake budget to 35s, and hardened Windows UTF-8 subprocess decoding.",
            "Fixed Collab read-only reply preservation (`agent-reply.md`), `verify_exit_code` acceptance-criteria honesty, and fuzzy SEARCH/REPLACE outer indentation alignment.",
        ),
        "zh": (
            "新增非侵入式 /ui 版本更新弹窗：支持「这次更新了什么」变更摘要、忽略此版本、全部/仅次大版本过滤与 6 语种文案（支持 TASK_GATEWAY_CHECK_UPDATES=0 零外连关闭）。",
            "新增显式 `gembridge upgrade` CLI（支持 --check / --dry-run / --yes / --version / --skip / --notify-level），自动识别安装方式、停服前核验版本并自动启停后台服务。",
            "修复 `--tunnel auto` 与显式 `--public-url` 误劫持本机已存活 Tailscale Funnel 端口导致主力网关 502 的隐患。",
            "统一将非流式 POST /mcp 下 `job_submit` 与 `proc_manage` 长轮询钳制在 15s 以内、放宽 npx/uvx 冷启握手超时至 35s，并补齐 Windows UTF-8 子进程解码容错。",
            "修复 Collab 只读诊断任务丢失模型正文、verify 失败仍误标验收通过，以及 SEARCH/REPLACE 模糊匹配丢失外层缩进的问题。",
        ),
    },
    "0.14.1": {
        "en": (
            "Interactive M6 Star-Map Hub Topology: drag cloud AI and local IDE orbs freely at 60fps with persistent layouts and live message-flow edges.",
            "Zero-leak OAuth same-alias replacement and 1-click Replace pairing codes to prevent duplicate cloud client slots.",
            "Local IDE stdio MCP bridge (`gembridge mcp setup`) connecting Antigravity, Cursor, Claude Code, and Codex to local GemBridge.",
            "Multi-judge AI review panel and restored full Python 3.11 / 3.12 / 3.13 compatibility.",
        ),
        "zh": (
            "全新 M6 瓷感硬件星图拓扑：支持云端 AI 与本机 IDE 节点 60fps 自由拖拽、布局记忆与实时连线动画。",
            "OAuth 同名客户端自动替换与一键重连配对码：零枚举泄露，从源头杜绝重复 Google/云端节点。",
            "本机 IDE stdio MCP 桥接（gembridge mcp setup）：一键接入 Antigravity、Cursor、Claude Code 与 Codex。",
            "多裁判盲审面板上线，并恢复 Python 3.11 / 3.12 / 3.13 全版本兼容。",
        ),
    },
    "0.14.0": {
        "en": (
            "Interactive Star-Map Hub Topology with 60fps draggable nodes and live board activity links.",
            "Multi-judge AI cross-review panel and local IDE stdio MCP bridge (`gembridge mcp setup`).",
            "Same-alias OAuth grant replacement and 1-click slot-targeted pairing codes.",
        ),
        "zh": (
            "上线可 60fps 拖拽的星图互联拓扑与实时共享消息板流向展示。",
            "新增多裁判交叉盲审面板与本机 IDE stdio MCP 桥接（gembridge mcp setup）。",
            "支持 OAuth 同名客户端自动替换与一键重连配对码。",
        ),
    },
    "0.13.1": {
        "en": (
            "Dirty working-tree safe copy sync and 3-way merge without touching other uncommitted edits.",
            "Live 4-stage Collab progress tracking and zero-memory clean-room AI audit honesty.",
            "MCP Web UX fixes and automatic token-saving compaction refinements.",
        ),
        "zh": (
            "支持脏工作区未提交文件同步至隔离安全副本，并安全三方合并回原项目。",
            "协作任务 4 阶段实时进度展示与独立零记忆盲审结论标识。",
            "修复多项 MCP 网页端兼容细节与输出自动压缩体验。",
        ),
    },
}

_MD_LINK_RE = re.compile(r"\[([^\]]{1,120})\]\([^)]+\)")
_MD_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*|__([^_]+)__")
_MD_CODE_RE = re.compile(r"`([^`]+)`")
_MD_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+(.+)$")
_MD_HEADING_RE = re.compile(r"^\s*#{1,6}\s+(.+)$")
_SKIP_SECTION_RE = re.compile(
    r"(?:upgrade|install|installation|full\s+changelog|verification|checksum|assets|升级|安装)",
    re.IGNORECASE,
)
_SKIP_LINE_PREFIXES = (
    "uvx ",
    "uv tool ",
    "pip ",
    "pipx ",
    "gembridge ",
    "full changelog",
    "**full changelog",
    "compare:",
)


def base_version_key(raw: str) -> str:
    """Strip leading 'v' and local suffixes like '-personal' or '+local'."""
    s = str(raw or "").strip()
    if s.lower().startswith("v"):
        s = s[1:]
    for sep in ("-", "+"):
        if sep in s:
            s = s.split(sep, 1)[0]
    return s.strip()


def get_local_release_notes_i18n(version: str) -> dict[str, list[str]]:
    """Return packaged `{en, zh}` highlight lists for `version`, or empty dict if not bundled."""
    key = base_version_key(version)
    entry = LOCAL_RELEASE_NOTES.get(key)
    if not entry:
        return {}
    return {
        "en": list(entry.get("en") or ()),
        "zh": list(entry.get("zh") or ()),
    }


def get_local_release_notes(version: str, *, lang: str = "en") -> list[str]:
    """Return packaged highlights for `version` in the closest matching language."""
    bundle = get_local_release_notes_i18n(version)
    if not bundle:
        return []
    low = str(lang or "en").strip().lower()
    if low.startswith("zh") and bundle.get("zh"):
        return bundle["zh"]
    return bundle.get("en") or bundle.get("zh") or []


def _clean_md_line(text: str, *, max_chars: int = 180) -> str:
    s = _MD_LINK_RE.sub(r"\1", text)
    s = _MD_BOLD_RE.sub(lambda m: m.group(1) or m.group(2) or "", s)
    s = _MD_CODE_RE.sub(r"\1", s)
    s = s.replace("\u2014", " - ").replace("\r", " ").replace("\n", " ")
    s = re.sub(r"\s+", " ", s).strip(" -*•\t")
    if len(s) > max_chars:
        s = s[: max_chars - 3].rstrip() + "..."
    return s


def parse_markdown_highlights(
    body: str,
    *,
    max_items: int = 6,
    max_item_chars: int = 180,
) -> list[str]:
    """Extract clean plain-text bullet highlights from a GitHub Release markdown body."""
    if not body or not isinstance(body, str):
        return []

    in_code_fence = False
    skip_section = False
    bullets: list[str] = []
    paragraphs: list[str] = []
    seen: set[str] = set()

    for raw_line in body.splitlines():
        line = raw_line.strip()
        if line.startswith("```") or line.startswith("~~~"):
            in_code_fence = not in_code_fence
            continue
        if in_code_fence or not line:
            continue

        hm = _MD_HEADING_RE.match(line)
        if hm:
            heading_txt = _clean_md_line(hm.group(1), max_chars=80)
            skip_section = bool(_SKIP_SECTION_RE.search(heading_txt))
            continue

        if skip_section:
            continue

        low = line.lower()
        if low.startswith(_SKIP_LINE_PREFIXES) or low.startswith(("http://", "https://", "<!--")):
            continue

        bm = _MD_BULLET_RE.match(raw_line)
        if bm:
            cleaned = _clean_md_line(bm.group(1), max_chars=max_item_chars)
            if len(cleaned) >= 4 and cleaned not in seen:
                seen.add(cleaned)
                bullets.append(cleaned)
                if len(bullets) >= max_items:
                    break
            continue

        if not bullets and len(paragraphs) < max_items:
            cleaned = _clean_md_line(line, max_chars=max_item_chars)
            if len(cleaned) >= 10 and cleaned not in seen:
                seen.add(cleaned)
                paragraphs.append(cleaned)

    return bullets if bullets else paragraphs[:max_items]
