# Tailnet-Only Mode with Tailscale Serve

`gembridge up` defaults to `--tunnel auto`, which tries Tailscale Funnel first and falls back to an ephemeral `cloudflared` tunnel if Funnel is unavailable. Both options publish local port `8787` to the public internet so anyone can reach `/mcp`. OAuth is still enforced, but the endpoint itself is publicly reachable. In `power` mode, shell execution runs with your local OS user privileges, so public endpoint exposure carries higher risk than it may appear.

The workflow below changes only how you start GemBridge (no code changes): turn off Funnel and use `tailscale serve` so the gateway is accessible only within your private tailnet.

> Applicability: This works only for clients inside the same tailnet (such as Cursor, Claude Code, Antigravity, or another GemBridge instance on a second device). Cloud web connectors such as Gemini Web and Claude Web connect back from the public internet and cannot reach private tailnet addresses; they still require Tailscale Funnel.

## Setup

```bash
tailscale funnel off
tailscale serve --bg --https=443 http://127.0.0.1:8787
```

Start GemBridge with `--tunnel none` instead of the default `auto`:

```bash
gembridge up --workspace ~/muse --tunnel none
```

The `tailscale serve` rule is stored in `tailscaled` state and persists across reboots. Continue passing `--tunnel none` on future starts. If the serve configuration is ever cleared, re-run the `tailscale serve` command above.

## Verification

```bash
tailscale serve status
```

The output should show `(tailnet only)` and must not show `Funnel on`. Trying to reach `https://<hostname>.<tailnet>.ts.net/mcp` from the public internet should fail to connect; from another device on the same tailnet, an unauthenticated request should return `401`, confirming tailnet connectivity with authentication intact.

## Why not `--tunnel auto`

When Funnel is unavailable, `--tunnel auto` silently falls back to a public `cloudflared` tunnel without failing startup. If you want strictly private tailnet access, pass `--tunnel none` explicitly and expose the gateway only via `tailscale serve` so no public internet entrypoint exists.

## Accessing `/ui` on a Headless Linux Host

`tailscale serve` attaches reverse-proxy headers, and GemBridge returns `404` for any `/ui` request carrying proxy headers (preventing accidental exposure of the admin console behind public proxies). To access `/ui` on a headless Linux host from your laptop, use one of these two methods:

1. **Lightweight, zero config changes (SSH port forwarding)**: Run on your laptop (the local port must match the gateway port):
   ```bash
   ssh -L 8787:127.0.0.1:8787 user@<linux-ip>
   ```
   Then open `http://127.0.0.1:8787/ui` directly in your browser.
2. **Direct Tailscale / LAN token-authenticated mode (`--ui-lan`)**: Start GemBridge on Linux with `--ui-lan` (or set `TASK_GATEWAY_UI_ALLOW_LAN=1` in `gateway.env`):
   ```bash
   gembridge up --workspace ~/muse --tunnel none --ui-lan
   ```
   This binds `0.0.0.0` while restricting access strictly to private LAN CIDRs and the Tailscale `100.64.0.0/10` range. Open `http://<tailscale-ip-or-lan-ip>:8787/ui` from your laptop and sign in with your master `TASK_GATEWAY_TOKEN` (requests carrying public proxy/tunnel headers still return `404`).
