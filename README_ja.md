<div align="center">

<img src="https://raw.githubusercontent.com/mingzi206-gh/GemBridge/main/assets/logo.png?v=0.14.1" alt="GemBridge Logo" width="88" height="88" />

# GemBridge

[English](https://github.com/mingzi206-gh/GemBridge/blob/main/README.md) | [简体中文](https://github.com/mingzi206-gh/GemBridge/blob/main/README_zh.md) | [繁體中文](https://github.com/mingzi206-gh/GemBridge/blob/main/README_zh-TW.md) | **日本語** | [Español](https://github.com/mingzi206-gh/GemBridge/blob/main/README_es.md) | [한국어](https://github.com/mingzi206-gh/GemBridge/blob/main/README_ko.md) | [Security Policy](https://github.com/mingzi206-gh/GemBridge/blob/main/SECURITY.md) | [Changelog](https://github.com/mingzi206-gh/GemBridge/blob/main/CHANGELOG.md)

</div>

---

GemBridge は、**Gemini Web**・**Claude Web**・**Meta Muse** などのクラウド AI クライアントから HTTPS 経由でローカルリポジトリを直接操作できるローカル MCP サーバー（`/mcp`、OAuth 2.1 + Bearer 認証）兼非同期タスクゲートウェイ（`/v1/*`、`/jobs`）です。
独自ドメイン不要・わずか 2 つの Python 依存パッケージ（`starlette`、`uvicorn`）で動作し、ローカル `stdio` MCP とリモート Streamable HTTP MCP を単一エンドポイントに統合します。
ファイル変更前の自動スナップショットとワンクリックロールバックに加え、60fps ドラッグ対応オービタル星図トポロジー、5 ツールのローカル IDE `stdio` ブリッジ（`gembridge mcp setup`）、OAuth ゼロリーク同名置換、ライブ権限切替、ローカルコンソール（`/ui`）を備えています。

## クイックスタート

Python 3.11+ と HTTPS トンネル（Tailscale Funnel または `cloudflared`）が必要です。

```bash
# インストール不要ですぐに起動
uvx gembridge up --workspace /path/to/your/code

# 読み取り専用モードで起動（書き込み・シェル実行を無効化）
uvx gembridge up --workspace /path/to/your/code --read-only

# ヘッドレス Linux / LAN / Tailscale 向けコンソール（プライベート CIDR + トークン認証）
uvx gembridge up --workspace /path/to/your/code --ui-lan
```

ローカルコントロールセンター（`/ui`）と OAuth 同意画面は**日本語**にネイティブ対応しており、ブラウザ言語を自動検出します。

## ドキュメント（英語・正本）

- 完全なガイドとクライアント設定スニペット：[`README.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/README.md)
- プロバイダー規約とアカウント保護ポリシー：[`docs/PROVIDER-POLICY.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/PROVIDER-POLICY.md)
- マルチデバイス連携・フェデレーション：[`docs/MULTI-DEVICE-FEDERATION.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/MULTI-DEVICE-FEDERATION.md)
- Tailscale プライベート接続のみでの運用（`tailscale serve`）：[`docs/tailscale-only.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/docs/tailscale-only.md)
- 変更履歴：[`CHANGELOG.md`](https://github.com/mingzi206-gh/GemBridge/blob/main/CHANGELOG.md)
