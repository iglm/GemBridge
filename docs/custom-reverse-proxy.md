# Custom Domain & Self-Managed Reverse Proxy (Nginx / Caddy / frp)

If Tailscale Funnel or `cloudflared` is slow or unavailable in your region and you already own a domain, you can expose GemBridge behind your own HTTPS reverse proxy (Nginx, Caddy, frp HTTP/HTTPS, etc.) while keeping the local `/ui` admin console strictly unreachable from the public internet.

## 1. Configure GemBridge

Start GemBridge with your **root origin** (dedicated subdomain, **no** `/mcp` suffix and **no** subpath):

```bash
gembridge up --workspace /path/to/your/code --public-url https://mcp.yourdomain.com
```

Or open `http://127.0.0.1:8787/ui`, click **Custom domain** next to the `MCP` URL in **Overview**, enter `https://mcp.yourdomain.com`, and save.

- `TASK_GATEWAY_PUBLIC_URL` is persisted to `~/.local-agent-gateway/gateway.env`.
- Under `--tunnel auto`, GemBridge automatically skips starting Tailscale Funnel / `cloudflared` whenever a custom public origin is configured, and never overwrites it.
- **Why root origin only?** OAuth 2.1 Protected Resource Metadata (RFC 9728 `/.well-known/oauth-protected-resource`) and Authorization Server Metadata (RFC 8414 `/.well-known/oauth-authorization-server`) are discovered at the origin root. Use a dedicated subdomain such as `https://mcp.yourdomain.com`, not `https://yourdomain.com/gembridge`.

## 2. Hardened Reverse-Proxy Templates

### Critical Security Rules

1. **Explicitly block `/ui` and `/_local/` with `404` at the reverse proxy.**
2. **Always forward `Host`, `X-Forwarded-For`, and `X-Forwarded-Proto`.**
   - Stock Nginx (`location / { proxy_pass http://127.0.0.1:8787; }` without `X-Forwarded-*` or `Host`) rewrites `Host` to `127.0.0.1:8787` over loopback, which can bypass loopback-only admin isolation!
   - **Never expose port `8787` via raw L4 TCP forwarding** (e.g. `frp` `type = "tcp"` or `ssh -R` directly to the internet) without an L7 reverse proxy that injects `X-Forwarded-*` headers and blocks `/ui` and `/_local/`.
3. **Disable buffering/gzip for SSE & Streamable HTTP**, raise body limit to `8m` (GemBridge supports up to `4 MiB` patches/images), raise read timeout to `300s`, and **do not add duplicate CORS headers** (GemBridge sets its own).

### Caddy (Recommended, Automatic HTTPS)

```caddyfile
mcp.yourdomain.com {
    # Hard-block local admin console on public origin
    @admin path /ui /ui/* /_local /_local/*
    respond @admin 404

    # Only expose public MCP, OAuth 2.1, and health endpoints
    @public path /.well-known/* /oauth/* /mcp /mcp/* /health
    handle @public {
        reverse_proxy 127.0.0.1:8787 {
            flush_interval -1
            header_up Host {host}
            header_up X-Forwarded-Proto {scheme}
            header_up X-Forwarded-For {remote_host}
        }
    }

    handle {
        respond 404
    }
}
```

### Nginx

```nginx
server {
    listen 443 ssl http2;
    server_name mcp.yourdomain.com;

    # ssl_certificate /etc/letsencrypt/live/mcp.yourdomain.com/fullchain.pem;
    # ssl_certificate_key /etc/letsencrypt/live/mcp.yourdomain.com/privkey.pem;

    client_max_body_size 8m;

    # Hard-block local admin console and internal APIs
    location ^~ /ui { return 404; }
    location ^~ /_local { return 404; }

    # Allow only public OAuth 2.1, MCP, and health endpoints
    location ~ ^/(\.well-known/|oauth/|mcp(/ro)?$|health$) {
        proxy_pass http://127.0.0.1:8787;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-Host $host;

        # Required for Streamable HTTP / SSE streaming
        proxy_buffering off;
        proxy_cache off;
        gzip off;
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;
    }

    location / {
        return 404;
    }
}
```

### frp (VPS + Home Machine)

Terminate TLS with **Caddy or Nginx on your VPS** (using the hardened config above so `/ui` and `/_local/` return `404` and `X-Forwarded-*` headers are injected), and forward from your VPS to your home machine via an internal `frp` tunnel:

```toml
# frpc.toml (home machine): bind VPS side to 127.0.0.1 only, put Nginx/Caddy in front!
serverAddr = "your-vps-ip"
serverPort = 7000

[[proxies]]
name = "gembridge-http"
type = "http"
localIP = "127.0.0.1"
localPort = 8787
customDomains = ["mcp.yourdomain.com"]
```

If your VPS runs `Nginx/Caddy -> frps (127.0.0.1) -> frpc -> 127.0.0.1:8787`, ensure the VPS Nginx/Caddy layer explicitly blocks `/ui` and `/_local/` with `return 404` and forwards `X-Forwarded-For` + `X-Forwarded-Proto`.

### Cloudflare Named Tunnel (Zero Port-Forwarding, Fixed Domain)

If you are behind symmetric NAT, see high Tailscale Funnel DERP latency (`>2s`), or want a permanent custom subdomain without running a VPS, use a **Cloudflare Named Tunnel** (`cloudflared` connects outbound over HTTP/2 to the nearest Cloudflare PoP).

1. **Install `cloudflared` and create a named tunnel**:
   - macOS: `brew install cloudflared`
   - Windows: `winget install --id Cloudflare.cloudflared -e`
   ```bash
   cloudflared tunnel login
   cloudflared tunnel create gembridge
   cloudflared tunnel route dns gembridge mcp.yourdomain.com
   ```
2. **Write a path-restricted `~/.cloudflared/config.yml`** (explicitly allowlisting public endpoints so `/ui`, `/_local/*`, and `/` return `404` at the tunnel edge as well as in `local_ui.py`):
   ```yaml
   tunnel: <TUNNEL_UUID>
   credentials-file: /absolute/path/to/.cloudflared/<TUNNEL_UUID>.json
   protocol: http2
   edge-ip-version: "4"

   ingress:
     - hostname: mcp.yourdomain.com
       path: '^/(\.well-known/|oauth/|mcp(/|$)|health$|v1/|jobs(/|$)|favicon\.(svg|png|ico)$|apple-touch-icon\.png$)'
       service: http://127.0.0.1:8787
       originRequest:
         connectTimeout: 30s
         keepAliveTimeout: 5m
         tcpKeepAlive: 30s
         noHappyEyeballs: true
     - service: http_status:404
   ```
   Validate before starting: `cloudflared tunnel --config ~/.cloudflared/config.yml ingress validate`.
3. **Disable Cloudflare Browser Integrity Check (`browser_check`) on the zone**:
   Cloudflare's default `browser_check` can reject non-browser MCP clients and Python probes with `HTTP 403` / Error `1010`. Turn it off in **Cloudflare Dashboard -> Security -> Settings -> Browser Integrity Check**, or via Cloudflare CLI (`cf zones settings edit browser_check -z <ZONE_ID> --body '{"value":"off"}'`).
4. **Run persistently**:
   - macOS: `cloudflared service install` (or manage a `~/Library/LaunchAgents/` plist with `KeepAlive = true`).
   - Windows: register a Task Scheduler job (`schtasks /Create ...`). Note that `%USERPROFILE%` under `/RU SYSTEM` does not resolve to your user profile; always use absolute paths or run under your own Windows user account.
5. **Point GemBridge at the new origin** (`gembridge up --public-url https://mcp.yourdomain.com`, or update **Custom domain** in `/ui -> Overview` and run `gembridge restart`). You can keep Tailscale Funnel running as a non-conflicting fallback while migrating clients.
6. **Cloudflare edge limits**: Cloudflare enforces a **100-second** origin/idle timeout (HTTP `524`). Use `job_submit` + `job_status(wait_sec=15)` for long builds or tests (GemBridge's `GET /mcp` SSE stream emits 15s keep-alive pings and `retry: 3000`).

## 3. Mandatory Verification

Run GemBridge's live 4-point ingress & security check right after configuring your proxy:

```bash
gembridge doctor --live
```

Confirm all three live checks pass:
- `tunnel.live_probe`: `GET https://mcp.yourdomain.com/health -> HTTP 200`
- `tunnel.live_oauth_metadata`: `GET /mcp -> 401`, `/.well-known/oauth-protected-resource` & `/.well-known/oauth-authorization-server` match `https://mcp.yourdomain.com`
- `security.public_ui_isolation`: **both `/ui` and `/_local/api/overview` return `HTTP 404`**

If `security.public_ui_isolation` fails, stop your reverse proxy immediately and add the `/ui` + `/_local` 404 rules above before connecting clients.
