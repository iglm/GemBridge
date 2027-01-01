<div align="center">

<img src="https://raw.githubusercontent.com/mingzi206-gh/GemBridge/main/assets/logo.png?v=0.14.1" alt="GemBridge Logo" width="88" height="88" />

# GemBridge

[English](https://github.com/mingzi206-gh/GemBridge/blob/main/README.md) | [简体中文](https://github.com/mingzi206-gh/GemBridge/blob/main/README_zh.md) | **繁體中文** | [日本語](https://github.com/mingzi206-gh/GemBridge/blob/main/README_ja.md) | [Español](https://github.com/mingzi206-gh/GemBridge/blob/main/README_es.md) | [한국어](https://github.com/mingzi206-gh/GemBridge/blob/main/README_ko.md) | [安全政策](https://github.com/mingzi206-gh/GemBridge/blob/main/SECURITY.md) | [更新日誌](https://github.com/mingzi206-gh/GemBridge/blob/main/CHANGELOG.md)

</div>

---

GemBridge 是一個本機 MCP 伺服器（`/mcp`，支援 OAuth 2.1 與 Bearer 權杖）與非同步任務閘道（`/v1/*`、`/jobs`），讓 **Gemini 網頁版**、**Claude 網頁版**、**Meta Muse** 等雲端 AI 透過 HTTPS 直接存取並操作你的本機儲存庫與工作區。
無需自訂網域、僅依賴 2 個 Python 套件（`starlette`、`uvicorn`），即可在本機與遠端之間安全執行檔案讀寫、測試與本機 `stdio` / 遠端 Streamable HTTP MCP 整合。
每次修改檔案前皆會自動建立快照並支援一鍵還原，同時提供 60fps 可拖曳軌道星圖拓樸、精簡 5 工具本機 IDE `stdio` 橋接（`gembridge mcp setup`）、OAuth 零洩露同名替換、即時權限切換與本機控制台（`/ui`）。

## 快速開始

需要 Python 3.11+ 與 HTTPS 通道（Tailscale Funnel 或 `cloudflared`）：

```bash
# 直接啟動（首次執行會自動初始化工作區權杖與本機設定）
uvx gembridge up --workspace /path/to/your/code

# 唯讀模式啟動（僅允許檢視與搜尋，禁止任何寫入與指令執行）
uvx gembridge up --workspace /path/to/your/code --read-only

# 無頭 Linux / 區域網路 / Tailscale 控制台模式（私網 CIDR + 主權杖登入）
uvx gembridge up --workspace /path/to/your/code --ui-lan
```

本機控制台（`/ui`）與 OAuth 授權頁原生支援**繁體中文**，並會依瀏覽器語言自動切換。

## 完整文件

- 完整英文主文件與用戶端設定範例：[`README.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/README.md)
- 服務商政策與帳號安全指引：[`docs/PROVIDER-POLICY.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/PROVIDER-POLICY.md)
- 多機聯邦與遠端 MCP 串接：[`docs/MULTI-DEVICE-FEDERATION.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/MULTI-DEVICE-FEDERATION.md)
- 僅限 Tailscale 內網部署（`tailscale serve`）：[`docs/tailscale-only.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/tailscale-only.md)
- 版本更新日誌：[`CHANGELOG.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/CHANGELOG.md)
