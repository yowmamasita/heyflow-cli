# heyflow-cli

Unofficial CLI for the [Heyflow](https://heyflow.app) form builder. Since Heyflow doesn't offer a public API, this tool connects to a running Chromium instance via the Chrome DevTools Protocol (CDP) and makes authenticated calls to Heyflow's internal endpoints from within the browser session.

**55 commands** covering flows, responses, webhooks, domains, A/B tests, backups, integrations, media, organization, billing, and more.

> **Disclaimer:** This is an unofficial tool. It relies on internal APIs that may change without notice. Use at your own risk.

## How it works

```
┌──────────┐     CDP      ┌──────────────┐   fetch()   ┌──────────────────────┐
│ heyflow  │────────────►  │   Chromium    │────────────►│  builder.prd.        │
│   .py    │  (port 9222)  │  (logged in)  │  + cookie   │  heyflow.com         │
└──────────┘               └──────────────┘   + JWT      └──────────────────────┘
```

1. You log into Heyflow in a Chromium browser with remote debugging enabled.
2. The script connects over CDP and runs `fetch()` calls inside the page context.
3. The browser's session cookie (7-day TTL) and JWT (1-hour, auto-refreshed) handle auth.
4. If the session expires, the script can re-login using env var credentials.

## Prerequisites

- **Python 3.10+**
- **Playwright**: `pip install playwright`
- **Chromium with remote debugging**:
  ```bash
  # Option 1: Launch Chrome/Chromium with debugging
  chromium --remote-debugging-port=9222

  # Option 2: Docker (e.g. linuxserver/chromium with KasmVNC)
  # See docker-compose.example.yml
  ```

## Setup

```bash
# Clone the repo
git clone https://github.com/yowmamasita/heyflow-cli.git
cd heyflow-cli

# Install dependency
pip install playwright

# Set credentials (only needed for auto-login when session expires)
export HEYFLOW_EMAIL="you@example.com"
export HEYFLOW_PASSWORD="your-password"

# Optional: custom CDP endpoint (default: http://127.0.0.1:9222)
export HEYFLOW_CDP_URL="http://your-host:9222"
```

## Usage

```bash
# List all flows
python heyflow.py flows

# Get full flow JSON
python heyflow.py flow FLOW_ID --json

# Get last 7 days of form submissions
python heyflow.py responses FLOW_ID --days 7

# Export responses as CSV
python heyflow.py responses-export FLOW_ID

# Create a webhook
python heyflow.py webhook-create FLOW_ID https://my-api.com/hook \
  --name "My Webhook" \
  --headers '{"X-API-Key": "secret"}'

# List webhooks
python heyflow.py webhooks FLOW_ID

# Delete a webhook
python heyflow.py webhook-delete FLOW_ID WEBHOOK_ID

# Duplicate a flow (--source is required, use internal flow ID not slug)
# Find IDs with: python heyflow.py flows --json | jq '.[].id'
python heyflow.py flow-create "My New Flow" --source tO7sk2vgtq2m8hgiI8Vh
python heyflow.py flow-create "Copy With Hooks" --source ID --with-integrations

# Publish a flow to production
python heyflow.py flow-publish FLOW_ID

# Go live / take offline
python heyflow.py flow-activate FLOW_ID
python heyflow.py flow-deactivate FLOW_ID

# Check session status
python heyflow.py session

# All commands support --json for raw JSON output
python heyflow.py account --json | jq .
```

## Commands

| Category | Commands |
|----------|----------|
| **Flows** | `flows`, `flow`, `flow-meta`, `flow-meta-update`, `flow-slug`, `flow-create`, `flow-delete`, `flow-activate`, `flow-deactivate`, `flow-save`, `flow-publish` |
| **Responses** | `responses`, `responses-export`, `responses-options` |
| **Folders** | `folders`, `folder-create`, `folder-update`, `folder-delete` |
| **Backups** | `backups`, `backup-restore`, `backup-publish`, `backup-note` |
| **A/B Testing** | `ab-create`, `ab-start`, `ab-finish`, `ab-cancel` |
| **Variant Rules** | `variant-rules`, `variant-rule-create`, `variant-rule-update`, `variant-rule-delete` |
| **Domains** | `domains`, `domain-add`, `domain-connect`, `domain-delete` |
| **Webhooks** | `webhooks`, `webhook-create`, `webhook-update`, `webhook-delete` |
| **Integrations** | `integrations`, `integration-flags`, `integration-add`, `integration-delete` |
| **Media** | `media`, `media-folders` |
| **Organization** | `org`, `org-members` |
| **Account** | `account`, `features`, `limits`, `billing`, `invoices`, `customer`, `usage` |
| **Auth** | `session`, `login`, `token` |
| **System** | `health`, `app-settings`, `products` |

Run `python heyflow.py COMMAND --help` for detailed usage of any command.

## API Reference

All endpoints were reverse-engineered from the Heyflow production JS bundle (builder v2.163.0). Each command handler in `heyflow.py` documents the exact HTTP method, path, and payload shape as a docstring.

### Services

| Service | Base URL | Purpose |
|---------|----------|---------|
| Builder | `builder.prd.heyflow.com` | Main API (flows, responses, webhooks, etc.) |
| Auth | `auth.prd.heyflow.com` | Session management, OAuth, organization |
| Deploy | `builder.prd.heyflow.com/deploy` | Publishing flows |

### Authentication

- **Session cookie** (`__Secure-better-auth.session_token`): 7-day TTL, set on login
- **JWT** (`heyflow-auth-token` in localStorage): 1-hour TTL, auto-minted on page load
- Both are required for API calls; the JWT alone is insufficient

## License

MIT
