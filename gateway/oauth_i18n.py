#!/usr/bin/env python3
"""
Internationalization helpers and 6-locale strings for GemBridge OAuth HTML pages.

Covers:
- Hardened RFC 9110 Accept-Language parsing (`parse_accept_language`) and strict
  allowlisted query/header resolution (`resolve_oauth_lang`).
- `/oauth/authorize` zero-JS consent page copy across 6 locales
  (`en`, `zh`, `zh-TW`, `ja`, `es`, `ko`).
- MCP Hub OAuth callback HTML rendering (`/_local/oauth/callback` and ephemeral
  loopback callback in `gateway/hub/oauth_client.py`).

Pure Python 3.11+ stdlib only; zero import-time side effects; zero em-dashes.
"""

from __future__ import annotations

import html
import math
import re

from .brand import BRAND_MARK_SVG, BRAND_TITLE, FAVICON_SVG_DATA_URI

SUPPORTED_OAUTH_LANGS: tuple[str, ...] = ("en", "zh", "zh-TW", "ja", "es", "ko")
_QUERY_LANG_MAP: dict[str, str] = {code.lower(): code for code in SUPPORTED_OAUTH_LANGS}

HTML_LANG_ATTR: dict[str, str] = {
    "en": "en",
    "zh": "zh-CN",
    "zh-TW": "zh-TW",
    "ja": "ja",
    "es": "es",
    "ko": "ko",
}

OAUTH_LANG_LABELS: dict[str, str] = {
    "en": "English",
    "zh": "简体中文",
    "zh-TW": "繁體中文",
    "ja": "日本語",
    "es": "Español",
    "ko": "한국어",
}

_MAX_ACCEPT_LANGUAGE_BYTES = 512
_MAX_ACCEPT_LANGUAGE_ITEMS = 32
_LANG_TAG_RE = re.compile(r"^(?:\*|[a-z]{1,8}(?:-[a-z0-9]{1,8})*)$")
_QVALUE_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?$")
_BASE_EXCLUSION_TAGS: dict[str, frozenset[str]] = {
    "en": frozenset({"en"}),
    "zh": frozenset({"zh", "zh-hans"}),
    "zh-TW": frozenset({"zh-tw", "zh-hant"}),
    "ja": frozenset({"ja"}),
    "es": frozenset({"es"}),
    "ko": frozenset({"ko"}),
}


def _map_lang_tag(tag: str) -> str | None:
    """Map a normalized lowercase BCP-47 language tag to one of SUPPORTED_OAUTH_LANGS."""
    if not tag or tag == "*":
        return None
    parts = tag.split("-")
    primary = parts[0]
    if primary == "zh":
        subtags = parts[1:]
        if "hans" in subtags:
            return "zh"
        if any(st in ("hant", "tw", "hk", "mo") for st in subtags):
            return "zh-TW"
        return "zh"
    if primary == "ja":
        return "ja"
    if primary == "es":
        return "es"
    if primary == "ko":
        return "ko"
    if primary == "en":
        return "en"
    return None


def parse_accept_language(header: str | None) -> str:
    """
    Parse an HTTP Accept-Language header per RFC 9110 with strict bounds & validation.

    - Caps input length at 512 UTF-8 bytes (oversized or malformed headers fall back to 'en').
    - Validates `q=` weights strictly (rejects NaN, Inf, negative, >1.0, or non-numeric entries).
    - Respects `q=0` exclusions.
    - Maps `zh-Hant`/`zh-TW`/`zh-HK`/`zh-MO` -> `zh-TW`, other `zh*` -> `zh`,
      `ja*` -> `ja`, `es*` -> `es`, `ko*` -> `ko`, fallback `en`.
    """
    if not header or not isinstance(header, str):
        return "en"
    if len(header) > _MAX_ACCEPT_LANGUAGE_BYTES or len(header.encode("utf-8", errors="ignore")) > _MAX_ACCEPT_LANGUAGE_BYTES:
        return "en"
    if any(ord(ch) < 32 and ch != "\t" or ord(ch) == 127 for ch in header):
        return "en"

    # Track exact-tag and base-tag q=0 exclusions, plus positive candidates.
    excluded_exact_tags: set[str] = set()
    excluded_base_langs: set[str] = set()
    candidates: list[tuple[float, int, str, str]] = []

    raw_items = header.split(",")[:_MAX_ACCEPT_LANGUAGE_ITEMS]
    for idx, raw_item in enumerate(raw_items):
        item = raw_item.strip()
        if not item:
            continue
        segments = item.split(";")
        raw_tag = segments[0].strip().lower()
        if not _LANG_TAG_RE.fullmatch(raw_tag):
            continue

        q_val = 1.0
        q_seen = False
        valid_params = True
        for param in segments[1:]:
            p = param.strip()
            if not p:
                continue
            if "=" not in p:
                valid_params = False
                break
            pk, pv = p.split("=", 1)
            pk_low = pk.strip().lower()
            pv_s = pv.strip()
            if pk_low == "q":
                if q_seen or not _QVALUE_RE.fullmatch(pv_s):
                    valid_params = False
                    break
                try:
                    parsed_q = float(pv_s)
                except ValueError:
                    valid_params = False
                    break
                if not math.isfinite(parsed_q) or parsed_q < 0.0 or parsed_q > 1.0:
                    valid_params = False
                    break
                q_val = parsed_q
                q_seen = True
        if not valid_params:
            continue

        mapped = _map_lang_tag(raw_tag)
        if mapped is None:
            continue

        if q_val == 0.0:
            excluded_exact_tags.add(raw_tag)
            if raw_tag in _BASE_EXCLUSION_TAGS.get(mapped, ()):
                excluded_base_langs.add(mapped)
            continue

        candidates.append((q_val, idx, raw_tag, mapped))

    best_lang = "en"
    best_key: tuple[float, int] | None = None
    for q_val, idx, raw_tag, mapped in candidates:
        if raw_tag in excluded_exact_tags or mapped in excluded_base_langs:
            continue
        key = (q_val, -idx)
        if best_key is None or key > best_key:
            best_key = key
            best_lang = mapped

    return best_lang


def resolve_oauth_lang(query_lang: str | None, accept_language: str | None) -> str:
    """Resolve OAuth HTML language from strict allowlisted `?lang=` or `Accept-Language`."""
    if isinstance(query_lang, str):
        cand = query_lang.strip().lower()
        if cand in _QUERY_LANG_MAP:
            return _QUERY_LANG_MAP[cand]
    return parse_accept_language(accept_language)


def render_rich_html(template: str, html_tokens: dict[str, str]) -> str:
    """Escape plain-text template FIRST, then substitute pre-escaped trusted HTML tokens."""
    out = html.escape(template)
    for placeholder, raw_html in html_tokens.items():
        out = out.replace("{" + placeholder + "}", raw_html)
    return out


OAUTH_CONSENT_STRINGS: dict[str, dict[str, str]] = {
    "en": {
        "page_title": "Authorize GemBridge MCP Access",
        "lang_nav_aria": "Language",
        "badge_readonly": "Read-only · {count} tools",
        "badge_power": "Power · {count} tools",
        "badge_standard": "Standard · {count} tools",
        "scope_ro_1_strong": "Read-Only Audit Mode (TASK_GATEWAY_READ_ONLY=1):",
        "scope_ro_1_rest": "browse, glob, search, outline, read code & inspect images strictly inside the workspace",
        "scope_ro_2": "Run read-only dev inspections (git status/diff/log, rg, local loopback GET probes)",
        "scope_ro_3": "Zero file writes, zero shell execution, zero desktop GUI control, and automatic .env/.git isolation",
        "scope_rw_1": "Read, glob, search, outline, inspect images, patch, write, move, and delete files strictly inside the configured workspace",
        "scope_rw_2": "Run allowlisted dev tools (git, tests, build checks, worktrees), live async jobs & loopback HTTP probes",
        "scope_shell_on_strong": "Power Mode enabled (TASK_GATEWAY_ALLOW_SHELL=1):",
        "scope_shell_on_rest": "workspace-jailed shell commands (sync <=30s, async jobs <=600s) and persistent processes with clean env, secret redaction & automatic file snapshots",
        "scope_shell_off": "No arbitrary shell and automatic .env/.git isolation",
        "scope_desktop_on_strong": "Desktop Handoff enabled (TASK_GATEWAY_ALLOW_DESKTOP_HANDOFF=1):",
        "scope_desktop_on_rest": "open http(s) URLs or non-executable workspace files locally, show OS notifications, and clipboard handoff",
        "scope_desktop_off": "Zero desktop GUI control",
        "heading": "Authorize Remote MCP Access",
        "subtitle": "Approve this client to connect to your local GemBridge gateway.",
        "meta_client": "Client",
        "meta_callback": "Callback",
        "meta_workspace": "Workspace",
        "workspace_fallback": "configured-workspace",
        "token_label": "One-time Pairing Code ({code_fmt}) or Gateway Token",
        "token_hint": "Need a code? Open {ui_link} to generate a 2-minute pairing code (or copy token), or run {pair_cmd} / {token_cmd}.",
        "token_placeholder": "One-time Pairing Code (XXXX-XXXX) or Gateway Token",
        "alias_label": "Client Label (optional)",
        "alias_hint": "Label this browser or client for audit logs and collaboration (1-32 chars). Leave blank to inherit a pairing label or auto-name.",
        "alias_placeholder": "e.g. gemini-2 or web-architect",
        "replace_existing_label": "Replace existing authorization with the same label (prevents duplicate nodes on reconnect)",
        "btn_approve": "Approve Access",
        "btn_deny": "Deny",
        "err_csrf_expired": "Authorization session was expired or refreshed. Enter a fresh Pairing Code or TASK_GATEWAY_TOKEN and click Approve Access again.",
        "err_invalid_token": "Invalid Pairing Code or TASK_GATEWAY_TOKEN. Generate a fresh 2-minute code in /ui (or run `gembridge pair`), or paste your 64-hex token.",
        "err_alias_invalid": "Client label must be 1-32 characters (letters, digits, CJK/Kana/Hangul, '.', '_', '-').",
        "err_alias_reserved": "Client label '{alias}' is reserved and cannot be used.",
    },
    "zh": {
        "page_title": "授权 GemBridge MCP 访问",
        "lang_nav_aria": "语言",
        "badge_readonly": "只读 · {count} 个工具",
        "badge_power": "完整权限 · {count} 个工具",
        "badge_standard": "标准 · {count} 个工具",
        "scope_ro_1_strong": "只读审计模式 (TASK_GATEWAY_READ_ONLY=1)：",
        "scope_ro_1_rest": "严格在工作区内浏览、匹配、搜索、查看大纲、读取代码与检查图片",
        "scope_ro_2": "运行只读开发检查 (git status/diff/log, rg, 本机回环 GET 探测)",
        "scope_ro_3": "禁止写入文件、禁止执行 Shell、禁止桌面 GUI 控制，并自动隔离 .env/.git",
        "scope_rw_1": "严格在已配置工作区内读取、匹配、搜索、查看大纲、检查图片、补丁修改、写入、移动与删除文件",
        "scope_rw_2": "运行白名单开发工具 (git、测试、构建检查、worktree)、实时异步任务与回环 HTTP 探测",
        "scope_shell_on_strong": "已启用 Power 模式 (TASK_GATEWAY_ALLOW_SHELL=1)：",
        "scope_shell_on_rest": "工作区受限 Shell 命令 (同步 <=30s，异步任务 <=600s) 与常驻进程，具备纯净环境变量、密钥脱敏与改前自动快照",
        "scope_shell_off": "禁止任意 Shell 执行，并自动隔离 .env/.git",
        "scope_desktop_on_strong": "已启用桌面接力 (TASK_GATEWAY_ALLOW_DESKTOP_HANDOFF=1)：",
        "scope_desktop_on_rest": "在本地打开 http(s) 链接或非可执行工作区文件、发送系统通知与剪贴板接力",
        "scope_desktop_off": "无桌面 GUI 控制权限",
        "heading": "授权远程 MCP 访问",
        "subtitle": "批准此客户端连接到你的本地 GemBridge 网关。",
        "meta_client": "客户端",
        "meta_callback": "回调地址",
        "meta_workspace": "工作区",
        "workspace_fallback": "已配置工作区",
        "token_label": "一次性配对码 ({code_fmt}) 或网关令牌",
        "token_hint": "需要配对码？打开 {ui_link} 生成 2 分钟配对码 (或复制令牌)，或在终端运行 {pair_cmd} / {token_cmd}。",
        "token_placeholder": "一次性配对码 (XXXX-XXXX) 或网关令牌",
        "alias_label": "客户端名称 (可选)",
        "alias_hint": "为此浏览器或客户端命名，便于审计日志与协作区分 (1-32 个字符)。留空则沿用配对码名称或自动命名。",
        "alias_placeholder": "例如：gemini-2 或 web-architect",
        "replace_existing_label": "若已存在同名客户端授权，自动替换旧授权 (重连防重复节点)",
        "btn_approve": "批准访问",
        "btn_deny": "拒绝",
        "err_csrf_expired": "授权会话已过期或已刷新。请重新输入新的配对码或 TASK_GATEWAY_TOKEN，然后再次点击「批准访问」。",
        "err_invalid_token": "配对码或 TASK_GATEWAY_TOKEN 无效。请在 /ui 生成新的 2 分钟配对码 (或运行 `gembridge pair`)，或粘贴 64 位十六进制令牌。",
        "err_alias_invalid": "客户端名称需为 1-32 个字符 (支持字母、数字、中日韩文、'.'、'_'、'-')。",
        "err_alias_reserved": "客户端名称 '{alias}' 为系统保留名称，无法使用。",
    },
    "zh-TW": {
        "page_title": "授權 GemBridge MCP 存取",
        "lang_nav_aria": "語言",
        "badge_readonly": "唯讀 · {count} 個工具",
        "badge_power": "完整權限 · {count} 個工具",
        "badge_standard": "標準 · {count} 個工具",
        "scope_ro_1_strong": "唯讀稽核模式 (TASK_GATEWAY_READ_ONLY=1)：",
        "scope_ro_1_rest": "嚴格於工作區內瀏覽、比對、搜尋、檢視大綱、讀取程式碼與檢視圖片",
        "scope_ro_2": "執行唯讀開發檢查 (git status/diff/log, rg, 本機迴路 GET 探測)",
        "scope_ro_3": "禁止寫入檔案、禁止執行 Shell、禁止桌面 GUI 控制，並自動隔離 .env/.git",
        "scope_rw_1": "嚴格於已設定工作區內讀取、比對、搜尋、檢視大綱、檢視圖片、修補、寫入、移動與刪除檔案",
        "scope_rw_2": "執行白名單開發工具 (git、測試、建置檢查、worktree)、即時非同步工作與迴路 HTTP 探測",
        "scope_shell_on_strong": "已啟用 Power 模式 (TASK_GATEWAY_ALLOW_SHELL=1)：",
        "scope_shell_on_rest": "工作區受限 Shell 指令 (同步 <=30s，非同步工作 <=600s) 與常駐處理程序，具備純淨環境變數、機密遮罩與自動檔案快照",
        "scope_shell_off": "禁止任意 Shell 執行，並自動隔離 .env/.git",
        "scope_desktop_on_strong": "已啟用桌面接力 (TASK_GATEWAY_ALLOW_DESKTOP_HANDOFF=1)：",
        "scope_desktop_on_rest": "在本機開啟 http(s) 網址或非可執行工作區檔案、顯示系統通知與剪貼簿接力",
        "scope_desktop_off": "無桌面 GUI 控制權限",
        "heading": "授權遠端 MCP 存取",
        "subtitle": "核准此用戶端連線至您的本機 GemBridge 閘道。",
        "meta_client": "用戶端",
        "meta_callback": "回呼位址",
        "meta_workspace": "工作區",
        "workspace_fallback": "已設定工作區",
        "token_label": "一次性配對碼 ({code_fmt}) 或閘道權杖",
        "token_hint": "需要配對碼？開啟 {ui_link} 產生 2 分鐘配對碼 (或複製權杖)，或在終端機執行 {pair_cmd} / {token_cmd}。",
        "token_placeholder": "一次性配對碼 (XXXX-XXXX) 或閘道權杖",
        "alias_label": "用戶端標籤 (選填)",
        "alias_hint": "為此瀏覽器或用戶端命名，方便稽核日誌與協作辨識 (1-32 字元)。留空將沿用配對碼標籤或自動命名。",
        "alias_placeholder": "例如：gemini-2 或 web-architect",
        "replace_existing_label": "若已存在同名用戶端授權，自動替換舊授權 (重連防重複節點)",
        "btn_approve": "核准存取",
        "btn_deny": "拒絕",
        "err_csrf_expired": "授權工作階段已過期或已重新整理。請輸入新的配對碼或 TASK_GATEWAY_TOKEN，再按一次「核准存取」。",
        "err_invalid_token": "配對碼或 TASK_GATEWAY_TOKEN 無效。請在 /ui 產生新的 2 分鐘配對碼 (或執行 `gembridge pair`)，或貼上 64 位元十六進位權杖。",
        "err_alias_invalid": "用戶端標籤須為 1-32 個字元 (支援字母、數字、中日韓文、'.'、'_'、'-')。",
        "err_alias_reserved": "用戶端標籤 '{alias}' 為系統保留名稱，無法使用。",
    },
    "ja": {
        "page_title": "GemBridge MCP アクセスを認可",
        "lang_nav_aria": "言語",
        "badge_readonly": "読み取り専用 · {count} ツール",
        "badge_power": "Power · {count} ツール",
        "badge_standard": "Standard · {count} ツール",
        "scope_ro_1_strong": "読み取り専用監査モード (TASK_GATEWAY_READ_ONLY=1):",
        "scope_ro_1_rest": "ワークスペース内に限定して閲覧、glob、検索、アウトライン表示、コード読取、画像確認を行います",
        "scope_ro_2": "読み取り専用の開発検査 (git status/diff/log, rg, ローカル loopback GET プローブ) を実行します",
        "scope_ro_3": "ファイル書き込み不可、シェル実行不可、デスクトップ GUI 操作不可、.env/.git は自動隔離されます",
        "scope_rw_1": "設定済みワークスペース内に限定して読取、glob、検索、アウトライン、画像確認、パッチ適用、作成、移動、削除を行います",
        "scope_rw_2": "許可リスト済みの開発ツール (git、テスト、ビルド検証、worktree)、非同期ジョブ、loopback HTTP プローブを実行します",
        "scope_shell_on_strong": "Power モード有効 (TASK_GATEWAY_ALLOW_SHELL=1):",
        "scope_shell_on_rest": "ワークスペース制限付きシェルコマンド (同期 <=30s、非同期 <=600s) および常駐プロセスを実行可能 (クリーン環境変数、機密マスク、自動ファイルスナップショット付き)",
        "scope_shell_off": "任意シェル実行なし、.env/.git 自動隔離",
        "scope_desktop_on_strong": "デスクトップ連携有効 (TASK_GATEWAY_ALLOW_DESKTOP_HANDOFF=1):",
        "scope_desktop_on_rest": "ローカルで http(s) URL や非実行ワークスペースファイルを開き、OS 通知表示とクリップボード連携を行います",
        "scope_desktop_off": "デスクトップ GUI 操作なし",
        "heading": "リモート MCP アクセスを認可",
        "subtitle": "このクライアントがローカルの GemBridge ゲートウェイへ接続することを承認します。",
        "meta_client": "クライアント",
        "meta_callback": "コールバック",
        "meta_workspace": "ワークスペース",
        "workspace_fallback": "設定済みワークスペース",
        "token_label": "ワンタイムペアリングコード ({code_fmt}) またはゲートウェイトークン",
        "token_hint": "コードが必要ですか？ {ui_link} を開いて 2 分間のペアリングコードを生成 (またはトークンをコピー) するか、{pair_cmd} / {token_cmd} を実行してください。",
        "token_placeholder": "ワンタイムペアリングコード (XXXX-XXXX) またはトークン",
        "alias_label": "クライアントラベル (任意)",
        "alias_hint": "監査ログや協調作業向けにこのブラウザ/クライアントを識別します (1-32 文字)。空欄の場合はペアリング時のラベルまたは自動命名を使用します。",
        "alias_placeholder": "例: gemini-2 または web-architect",
        "replace_existing_label": "同じラベルの既存認可がある場合は自動的に置き換える (再接続時の重複防止)",
        "btn_approve": "アクセスを承認",
        "btn_deny": "拒否",
        "err_csrf_expired": "認可セッションが期限切れまたは更新されました。新しいペアリングコードまたは TASK_GATEWAY_TOKEN を入力し、もう一度「アクセスを承認」をクリックしてください。",
        "err_invalid_token": "ペアリングコードまたは TASK_GATEWAY_TOKEN が無効です。/ui で新しい 2 分間のコードを生成する (または `gembridge pair` を実行) か、64 桁の 16 進トークンを貼り付けてください。",
        "err_alias_invalid": "クライアントラベルは 1-32 文字で指定してください (英数字、日本語/韓国語/漢字、'.'、'_'、'-' が使用可能)。",
        "err_alias_reserved": "クライアントラベル '{alias}' は予約語のため使用できません。",
    },
    "es": {
        "page_title": "Autorizar acceso MCP de GemBridge",
        "lang_nav_aria": "Idioma",
        "badge_readonly": "Solo lectura · {count} herramientas",
        "badge_power": "Power · {count} herramientas",
        "badge_standard": "Estándar · {count} herramientas",
        "scope_ro_1_strong": "Modo de auditoría solo lectura (TASK_GATEWAY_READ_ONLY=1):",
        "scope_ro_1_rest": "explorar, filtrar con glob, buscar, ver esquemas, leer código e inspeccionar imágenes estrictamente dentro del espacio de trabajo",
        "scope_ro_2": "Ejecutar inspecciones de desarrollo de solo lectura (git status/diff/log, rg, sondas GET en loopback local)",
        "scope_ro_3": "Sin escritura de archivos, sin ejecución de shell, sin control GUI de escritorio y aislamiento automático de .env/.git",
        "scope_rw_1": "Leer, filtrar con glob, buscar, ver esquemas, inspeccionar imágenes, aplicar parches, escribir, mover y eliminar archivos estrictamente dentro del espacio de trabajo configurado",
        "scope_rw_2": "Ejecutar herramientas de desarrollo permitidas (git, pruebas, compilación, worktrees), trabajos asíncronos y sondas HTTP en loopback",
        "scope_shell_on_strong": "Modo Power activado (TASK_GATEWAY_ALLOW_SHELL=1):",
        "scope_shell_on_rest": "comandos de shell confinados al espacio de trabajo (síncronos <=30s, trabajos asíncronos <=600s) y procesos persistentes con entorno limpio, ocultación de secretos y instantáneas automáticas",
        "scope_shell_off": "Sin shell arbitrario y aislamiento automático de .env/.git",
        "scope_desktop_on_strong": "Transferencia de escritorio activada (TASK_GATEWAY_ALLOW_DESKTOP_HANDOFF=1):",
        "scope_desktop_on_rest": "abrir URLs http(s) o archivos no ejecutables del espacio de trabajo localmente, mostrar notificaciones del sistema y transferir al portapapeles",
        "scope_desktop_off": "Sin control GUI de escritorio",
        "heading": "Autorizar acceso remoto MCP",
        "subtitle": "Aprueba este cliente para conectarse a tu pasarela local de GemBridge.",
        "meta_client": "Cliente",
        "meta_callback": "Callback",
        "meta_workspace": "Espacio",
        "workspace_fallback": "espacio-configurado",
        "token_label": "Código de emparejamiento único ({code_fmt}) o token de pasarela",
        "token_hint": "¿Necesitas un código? Abre {ui_link} para generar un código de 2 minutos (o copiar el token), o ejecuta {pair_cmd} / {token_cmd}.",
        "token_placeholder": "Código único (XXXX-XXXX) o token de pasarela",
        "alias_label": "Etiqueta del cliente (opcional)",
        "alias_hint": "Etiqueta este navegador o cliente para los registros de auditoría y colaboración (1-32 caracteres). Déjalo vacío para heredar la etiqueta o asignar un nombre automático.",
        "alias_placeholder": "ej. gemini-2 o web-architect",
        "replace_existing_label": "Reemplazar la autorización existente con la misma etiqueta (evita nodos duplicados al reconectar)",
        "btn_approve": "Aprobar acceso",
        "btn_deny": "Denegar",
        "err_csrf_expired": "La sesión de autorización expiró o se actualizó. Introduce un código de emparejamiento nuevo o TASK_GATEWAY_TOKEN y pulsa «Aprobar acceso» de nuevo.",
        "err_invalid_token": "Código de emparejamiento o TASK_GATEWAY_TOKEN no válido. Genera un código nuevo de 2 minutos en /ui (o ejecuta `gembridge pair`), o pega tu token hexadecimal de 64 caracteres.",
        "err_alias_invalid": "La etiqueta del cliente debe tener 1-32 caracteres (letras, dígitos, CJK/Kana/Hangul, '.', '_', '-').",
        "err_alias_reserved": "La etiqueta del cliente '{alias}' está reservada y no se puede usar.",
    },
    "ko": {
        "page_title": "GemBridge MCP 접근 승인",
        "lang_nav_aria": "언어",
        "badge_readonly": "읽기 전용 · {count}개 도구",
        "badge_power": "Power · {count}개 도구",
        "badge_standard": "표준 · {count}개 도구",
        "scope_ro_1_strong": "읽기 전용 감사 모드 (TASK_GATEWAY_READ_ONLY=1):",
        "scope_ro_1_rest": "워크스페이스 내부로 엄격히 제한된 탐색, glob, 검색, 아웃라인, 코드 읽기 및 이미지 확인",
        "scope_ro_2": "읽기 전용 개발 검사 실행 (git status/diff/log, rg, 로컬 루프백 GET 프로브)",
        "scope_ro_3": "파일 쓰기 금지, 셸 실행 금지, 데스크톱 GUI 제어 금지, .env/.git 자동 격리",
        "scope_rw_1": "설정된 워크스페이스 내부로 엄격히 제한된 읽기, glob, 검색, 아웃라인, 이미지 확인, 패치, 쓰기, 이동 및 삭제",
        "scope_rw_2": "허용 목록 개발 도구 (git, 테스트, 빌드 검사, worktree), 실시간 비동기 작업 및 루프백 HTTP 프로브 실행",
        "scope_shell_on_strong": "Power 모드 활성화됨 (TASK_GATEWAY_ALLOW_SHELL=1):",
        "scope_shell_on_rest": "워크스페이스 격리 셸 명령 (동기 <=30s, 비동기 작업 <=600s) 및 상주 프로세스 실행 (클린 환경변수, 비밀 마스킹, 자동 파일 스냅샷 포함)",
        "scope_shell_off": "임의 셸 실행 없음 및 .env/.git 자동 격리",
        "scope_desktop_on_strong": "데스크톱 핸드오프 활성화됨 (TASK_GATEWAY_ALLOW_DESKTOP_HANDOFF=1):",
        "scope_desktop_on_rest": "로컬에서 http(s) URL 또는 비실행 워크스페이스 파일 열기, OS 알림 표시 및 클립보드 핸드오프",
        "scope_desktop_off": "데스크톱 GUI 제어 없음",
        "heading": "원격 MCP 접근 승인",
        "subtitle": "이 클라이언트가 로컬 GemBridge 게이트웨이에 연결하도록 승인합니다.",
        "meta_client": "클라이언트",
        "meta_callback": "콜백",
        "meta_workspace": "워크스페이스",
        "workspace_fallback": "설정된 워크스페이스",
        "token_label": "일회용 페어링 코드 ({code_fmt}) 또는 게이트웨이 토큰",
        "token_hint": "코드가 필요하신가요? {ui_link} 에서 2분 페어링 코드를 생성 (또는 토큰 복사)하거나 {pair_cmd} / {token_cmd} 명령을 실행하세요.",
        "token_placeholder": "일회용 페어링 코드 (XXXX-XXXX) 또는 게이트웨이 토큰",
        "alias_label": "클라이언트 라벨 (선택)",
        "alias_hint": "감사 로그와 협업을 위해 이 브라우저나 클라이언트에 이름을 붙입니다 (1-32자). 비워 두면 페어링 라벨을 상속하거나 자동 명명됩니다.",
        "alias_placeholder": "예: gemini-2 또는 web-architect",
        "replace_existing_label": "같은 라벨의 기존 승인이 있으면 자동으로 교체 (재연결 시 중복 방지)",
        "btn_approve": "접근 승인",
        "btn_deny": "거부",
        "err_csrf_expired": "인증 세션이 만료되었거나 새로 고침되었습니다. 새 페어링 코드 또는 TASK_GATEWAY_TOKEN을 입력하고 '접근 승인'을 다시 클릭하세요.",
        "err_invalid_token": "페어링 코드 또는 TASK_GATEWAY_TOKEN이 올바르지 않습니다. /ui 에서 새 2분 코드를 생성 (또는 `gembridge pair` 실행)하거나 64자리 16진수 토큰을 붙여 넣으세요.",
        "err_alias_invalid": "클라이언트 라벨은 1-32자여야 합니다 (문자, 숫자, 한중일 문자, '.', '_', '-').",
        "err_alias_reserved": "클라이언트 라벨 '{alias}'은(는) 예약어이므로 사용할 수 없습니다.",
    },
}


HUB_OAUTH_CALLBACK_STRINGS: dict[str, dict[str, str]] = {
    "en": {
        "title": "GemBridge MCP OAuth",
        "succeeded": "GemBridge MCP authorization succeeded. You may close this tab and return to GemBridge.",
        "invalid_state": "Invalid OAuth state parameter.",
        "expired_state": "Invalid or expired OAuth state parameter.",
        "issuer_mismatch": "OAuth issuer mismatch in authorization response.",
        "missing_code": "Missing authorization code.",
        "invalid_host": "Invalid Host header.",
        "auth_failed": "Authorization failed: {detail}",
        "exchange_failed": "Token exchange failed ({exc_type}). Check GemBridge logs and retry.",
        "callback_error": "OAuth callback error ({exc_type}).",
    },
    "zh": {
        "title": "GemBridge MCP 授权",
        "succeeded": "GemBridge MCP 授权成功。你可以关闭此标签页并返回 GemBridge。",
        "invalid_state": "无效的 OAuth state 参数。",
        "expired_state": "OAuth state 参数无效或已过期。",
        "issuer_mismatch": "授权响应中的 OAuth issuer 不匹配。",
        "missing_code": "缺少授权码 (code)。",
        "invalid_host": "无效的 Host 请求头。",
        "auth_failed": "授权失败：{detail}",
        "exchange_failed": "令牌交换失败 ({exc_type})。请检查 GemBridge 日志后重试。",
        "callback_error": "OAuth 回调错误 ({exc_type})。",
    },
    "zh-TW": {
        "title": "GemBridge MCP 授權",
        "succeeded": "GemBridge MCP 授權成功。您可以關閉此分頁並返回 GemBridge。",
        "invalid_state": "無效的 OAuth state 參數。",
        "expired_state": "OAuth state 參數無效或已過期。",
        "issuer_mismatch": "授權回應中的 OAuth issuer 不符。",
        "missing_code": "缺少授權碼 (code)。",
        "invalid_host": "無效的 Host 標頭。",
        "auth_failed": "授權失敗：{detail}",
        "exchange_failed": "權杖交換失敗 ({exc_type})。請檢查 GemBridge 日誌後重試。",
        "callback_error": "OAuth 回呼錯誤 ({exc_type})。",
    },
    "ja": {
        "title": "GemBridge MCP 認証",
        "succeeded": "GemBridge MCP の認可が完了しました。このタブを閉じて GemBridge に戻ることができます。",
        "invalid_state": "OAuth state パラメータが無効です。",
        "expired_state": "OAuth state パラメータが無効または期限切れです。",
        "issuer_mismatch": "認可レスポンスの OAuth issuer が一致しません。",
        "missing_code": "認可コード (code) がありません。",
        "invalid_host": "Host ヘッダーが無効です。",
        "auth_failed": "認可に失敗しました: {detail}",
        "exchange_failed": "トークン交換に失敗しました ({exc_type})。GemBridge のログを確認して再試行してください。",
        "callback_error": "OAuth コールバックエラー ({exc_type})。",
    },
    "es": {
        "title": "GemBridge MCP OAuth",
        "succeeded": "Autorización de GemBridge MCP completada. Ya puedes cerrar esta pestaña y volver a GemBridge.",
        "invalid_state": "Parámetro state de OAuth no válido.",
        "expired_state": "Parámetro state de OAuth no válido o expirado.",
        "issuer_mismatch": "El issuer de OAuth no coincide en la respuesta de autorización.",
        "missing_code": "Falta el código de autorización.",
        "invalid_host": "Cabecera Host no válida.",
        "auth_failed": "Error de autorización: {detail}",
        "exchange_failed": "Error al intercambiar el token ({exc_type}). Revisa los registros de GemBridge e inténtalo de nuevo.",
        "callback_error": "Error en el callback de OAuth ({exc_type}).",
    },
    "ko": {
        "title": "GemBridge MCP 인증",
        "succeeded": "GemBridge MCP 인증에 성공했습니다. 이 탭을 닫고 GemBridge로 돌아가셔도 됩니다.",
        "invalid_state": "잘못된 OAuth state 매개변수입니다.",
        "expired_state": "OAuth state 매개변수가 잘못되었거나 만료되었습니다.",
        "issuer_mismatch": "인증 응답의 OAuth issuer가 일치하지 않습니다.",
        "missing_code": "인증 코드가 누락되었습니다.",
        "invalid_host": "잘못된 Host 헤더입니다.",
        "auth_failed": "인증 실패: {detail}",
        "exchange_failed": "토큰 교환에 실패했습니다 ({exc_type}). GemBridge 로그를 확인하고 다시 시도하세요.",
        "callback_error": "OAuth 콜백 오류 ({exc_type}).",
    },
}

_EXCHANGE_FAIL_RE = re.compile(r"^Token exchange failed \(([^)]+)\)\.")
_CALLBACK_ERR_RE = re.compile(r"^OAuth callback error \(([^)]+)\)\.")


def get_oauth_consent_strings(lang: str) -> dict[str, str]:
    """Return the consent string table for an allowlisted locale (default 'en')."""
    eff = resolve_oauth_lang(lang, None)
    return OAUTH_CONSENT_STRINGS[eff]


def localize_alias_error(lang: str, raw_alias: str, exc: Exception) -> str:
    """Return a localized plain-text error message for `validate_client_alias` failures."""
    strings = get_oauth_consent_strings(lang)
    msg = str(exc or "")
    if "reserved" in msg.lower():
        clean = (raw_alias or "").strip()[:32]
        return strings["err_alias_reserved"].replace("{alias}", clean)
    return strings["err_alias_invalid"]


def localize_hub_oauth_callback_message(msg: str, lang: str) -> str:
    """Translate known English hub OAuth callback messages into the target locale."""
    eff = resolve_oauth_lang(lang, None)
    table = HUB_OAUTH_CALLBACK_STRINGS[eff]
    raw = str(msg or "").strip()
    if eff == "en":
        return raw or table["succeeded"]

    if raw.startswith("GemBridge MCP authorization succeeded"):
        return table["succeeded"]
    if raw == "Invalid OAuth state parameter.":
        return table["invalid_state"]
    if raw == "Invalid or expired OAuth state parameter.":
        return table["expired_state"]
    if raw == "OAuth issuer mismatch in authorization response.":
        return table["issuer_mismatch"]
    if raw == "Missing authorization code.":
        return table["missing_code"]
    if raw == "Invalid Host header.":
        return table["invalid_host"]
    if raw.startswith("Authorization failed: "):
        detail = raw[len("Authorization failed: "):]
        return table["auth_failed"].replace("{detail}", detail)
    m_ex = _EXCHANGE_FAIL_RE.match(raw)
    if m_ex:
        return table["exchange_failed"].replace("{exc_type}", m_ex.group(1))
    m_cb = _CALLBACK_ERR_RE.match(raw)
    if m_cb:
        return table["callback_error"].replace("{exc_type}", m_cb.group(1))
    return raw


def render_hub_oauth_callback_html(
    status_code: int,
    msg: str,
    *,
    accept_language: str | None = None,
    lang: str | None = None,
) -> str:
    """Render zero-JS localized HTML for MCP Hub OAuth callback responses."""
    eff_lang = resolve_oauth_lang(lang, accept_language)
    html_lang = HTML_LANG_ATTR[eff_lang]
    table = HUB_OAUTH_CALLBACK_STRINGS[eff_lang]
    localized_msg = localize_hub_oauth_callback_message(msg, eff_lang)
    is_ok = 200 <= int(status_code) < 300
    accent = "#15803d" if is_ok else "#be123c"
    return (
        "<!doctype html>"
        f'<html lang="{html.escape(html_lang, quote=True)}">'
        "<head>"
        '<meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light dark">'
        f'<link rel="icon" type="image/svg+xml" href="{FAVICON_SVG_DATA_URI}">'
        f"<title>{html.escape(table['title'])}</title>"
        "<style>"
        "body{font-family:system-ui,-apple-system,sans-serif;padding:2rem;max-width:520px;margin:auto;line-height:1.5;color:#18181b;background:#fafafa}"
        ".brand{display:inline-flex;align-items:center;gap:8px;font-size:.88rem;font-weight:600;margin-bottom:.75rem}"
        ".mark{width:20px;height:20px;border-radius:5px;background:#18181b;color:#fafafa;display:inline-grid;place-items:center}"
        ".mark svg{width:12px;height:12px;display:block}"
        f"h2{{font-size:1.1rem;font-weight:600;margin:.25rem 0 0;color:{accent}}}"
        "@media(prefers-color-scheme:dark){body{background:#0c0d10;color:#f4f4f5}.mark{background:#f4f4f5;color:#09090b}}"
        "</style>"
        "</head>"
        f'<body><div class="brand"><span class="mark" aria-hidden="true">{BRAND_MARK_SVG}</span><span>{BRAND_TITLE}</span></div>'
        f"<h2>{html.escape(localized_msg)}</h2></body></html>"
    )
