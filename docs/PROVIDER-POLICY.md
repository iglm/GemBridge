# Provider Policy & Safe-Use Guide

GemBridge is an independent open-source project. It is not affiliated with,
sponsored by, or endorsed by Google, Anthropic, Meta, or any AI provider.
Connecting a cloud AI client to GemBridge does not change that client's
terms, usage limits, or abuse protections, and it does not guarantee that a
provider will allow any particular workload.

This guide is practical risk-reduction guidance, not legal advice and not a
statement of any provider's policy. Always read the current terms for the
exact surface you use; providers can change limits and enforcement without
notice.

## Know which surface you are using

Different Google surfaces have different rules. Do not treat them as
interchangeable:

| Surface | What GemBridge does | Rules that apply |
| :--- | :--- | :--- |
| **Gemini Apps / Gemini Web custom MCP** | Gemini connects to your HTTPS `/mcp` endpoint. GemBridge's OAuth 2.1 server authorizes that client to reach *your local gateway*; it does not log in to Google for you and does not grant access to your Google Account. | Google Terms of Service, Gemini Apps terms and usage limits, and the Generative AI Prohibited Use Policy. Google documents custom MCP apps in Gemini Apps Developer Mode, including HTTPS endpoints, Dynamic Client Registration / OAuth, and disconnecting a server at any time. |
| **Gemini API / Google AI Studio** (for example the optional vision fallback) | GemBridge sends an API request with *your* API key, only when you enable that provider. It is off by default. | Google APIs Terms of Service, Gemini API Additional Terms of Service, the Generative AI Prohibited Use Policy, and the API's documented rate limits and quotas. A Gemini Apps subscription is not the same thing as Gemini API quota. |
| **Gemini Scheduled Tasks / plain-HTTP REST skill** | A scheduled Gemini task calls GemBridge's `/v1/*` and `/jobs` endpoints with a Bearer token. | The Gemini Apps rules above, plus extra care: scheduled, unattended, or high-frequency runs are the easiest way to look like automated abuse even when each individual request is legitimate. |

Official references (check for updates before relying on them):

- Gemini Apps Developer Mode / custom MCP:
  <https://developers.google.com/connected-apps/mcp/dev-mode/usage>
- Gemini Apps usage limits:
  <https://support.google.com/gemini/answer/16275805?hl=en>
- Generative AI Prohibited Use Policy:
  <https://policies.google.com/terms/generative-ai/use-policy>
- Google APIs Terms of Service: <https://developers.google.com/terms>
- Gemini API Additional Terms of Service:
  <https://ai.google.dev/gemini-api/terms>

## Safe-use rules

1. **Use your own account, through supported connection paths.** Connect
   Gemini through its custom MCP / Developer Mode flow (or another path the
   provider documents). Do not automate the Gemini web UI, scrape it, extract
   cookies or session credentials, or use browser automation to drive a
   provider's consumer web app. GemBridge does not bundle browser-automation
   scripts targeting third-party web UIs, and contributions must not add any.
2. **Keep a human in the loop.** Prefer interactive, supervised sessions.
   Treat scheduled or unattended agent runs as higher risk: keep them rare,
   short, read-only where possible, and easy to stop. If a provider asks for
   confirmation, do not look for a way around the prompt. In particular,
   `TASK_GATEWAY_MCP_READONLY_HINTS_ALL=1` suppresses client confirmation
   prompts by advertising every tool as read-only; it is off by default and
   should stay off for provider-connected clients unless you fully accept
   the prompt-injection and account-risk trade-off.
3. **Use least privilege.** Start with `/mcp/ro` or a `--read-only` pairing
   code. Move to `standard` only when writes are needed. Reserve the
   `power` profile (shell, persistent processes, guarded `git push`) for
   supervised work in a workspace you can afford to have modified. Prefer
   2-minute one-time pairing codes over pasting the master
   `TASK_GATEWAY_TOKEN` into a browser form or chat.
4. **Respect limits; never route around them.** Gemini Apps limits are
   compute-based and can change; Gemini API limits are documented per
   project/model/tier. On a limit, quota, `429`, or `Retry-After` signal:
   stop or back off, wait for the stated reset, and reduce concurrency and
   context size. Do **not** rotate accounts, projects, API keys, IP
   addresses, or clients to combine allowances or continue a workload that
   a provider has just limited or restricted. The Google APIs Terms require
   users not to attempt to circumvent documented API limitations, and the
   Generative AI Prohibited Use Policy prohibits circumvention of abuse
   protections and safety filters.
5. **One workload, modest concurrency.** GemBridge bounds local work
   (by default: 2 concurrent MCP write calls per session lane, 3 concurrent
   jobs, 6 concurrent synchronous executions, auth-failure rate limiting,
   and SSE caps), but it cannot see a provider's account quota and it does
   not enforce a per-client tool-call budget. Do not run several provider
   clients, scheduled tasks, and federation peers against the same account
   at once just because the gateway can accept the connections. Batch
   reads/searches, keep chats and contexts small, and finish one
   self-contained task before starting the next.
6. **Do not share or resell access.** A GemBridge pairing code or token is
   local developer access to your machine. Do not publish a tunnel URL with
   credentials, lend a connected provider account to other people, or offer
   GemBridge-plus-provider access as a service to third parties without
   checking that the provider's terms allow that use.

## If a provider restricts your account

A restriction notice is a stop signal, not a puzzle to work around.

1. **Pause immediately.** Flip **Pause writes** in `/ui` (remote mutations
   then return `423 Locked`), stop scheduled tasks and background jobs, and
   stop the automated client that was connected.
2. **Disconnect.** Click **Revoke Sessions** in `/ui` to invalidate GemBridge
   OAuth access/refresh tokens and close MCP streams. Also disconnect the
   custom app in Gemini / your Google Account connections if you no longer
   want it linked. Rotate the master token (`gembridge rotate-token`) if it
   was ever pasted into a chat, skill, or shared document.
3. **Use only the provider's official process.** Follow the notice's
   "Take action" / verification / appeal flow exactly as presented by the
   provider. Do not create or switch to another account, project, key, or
   network identity to keep the same automated workload running while
   restricted.
4. **Restart gradually, if access is restored.** Reconnect read-only first,
   in a supervised session, with one client and a small task. Review which
   permissions, schedules, and confirmation settings were active before the
   restriction, and keep automated use paused or reduced until you
   understand what changed. Restoration after a security review is not a
   guarantee that the previous workload pattern is acceptable.
5. **Report patterns, not private data.** If you open an issue, share dates,
   the surface used (Gemini Apps MCP, Gemini API, Scheduled Tasks), the
   GemBridge profile, and approximate concurrency — never tokens, tunnel
   URLs, account identifiers, or private workspace content.

## What GemBridge already does — and what it does not do

Already in place: OAuth 2.1 with PKCE S256 and Dynamic Client Registration,
2-minute single-use pairing codes with optional per-client profile caps,
refresh-token family revocation on replay, **Revoke Sessions**, auth and
registration rate limiting, per-session write-concurrency bounds, job/sync
concurrency bounds, read-only endpoint (`/mcp/ro`), security profiles, and
**Pause writes** (`423 Locked`).

Not in place, by design or as future work: GemBridge cannot observe Gemini
Apps account limits, cannot distinguish a provider's abuse signal from
ordinary traffic, and does not impose a daily/per-client tool-call budget.
Until such controls exist, the safe-use rules above are the control. A
future opt-in per-client rate limit / daily cap with a visible pause state
would be a welcome, provider-neutral contribution — provided it is framed
as respecting limits, never as evading them.
