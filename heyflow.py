#!/usr/bin/env python3
"""
heyflow-cli - Unofficial Heyflow API client via Playwright CDP.

Connects to a running Chromium instance over the Chrome DevTools Protocol
and makes authenticated API calls to Heyflow's internal endpoints using
the browser's session. This sidesteps the lack of a public Heyflow API.

Authentication flow:
  1. The browser holds a session cookie (7-day TTL) from a prior login.
  2. On each page load, the app mints a short-lived JWT (1-hour TTL)
     stored in localStorage as 'heyflow-auth-token'.
  3. API calls send both the JWT (Authorization header) and the session
     cookie (credentials: include). If the JWT expires mid-session,
     the script reloads the page to trigger a fresh mint.
  4. If the session cookie itself has expired, the script performs a
     full email/password login using HEYFLOW_EMAIL and HEYFLOW_PASSWORD
     environment variables.

Requirements:
  - Python 3.10+
  - playwright (pip install playwright)
  - A Chromium instance running with remote debugging enabled (--remote-debugging-port)

API endpoints were reverse-engineered from the Heyflow production JS
bundles (builder v2.163.0, June 2025). Payload shapes are verified
against the minified source; see inline comments on each handler.
"""

import asyncio
import argparse
import base64
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# CDP endpoint for the running Chromium instance.
# Override with HEYFLOW_CDP_URL if your browser is on a different host/port.
CDP_URL = os.environ.get("HEYFLOW_CDP_URL", "http://127.0.0.1:9222")

# Heyflow service URLs (production).
APP_URL = "https://app.heyflow.com"
BUILDER_API = "https://builder.prd.heyflow.com"
AUTH_API = "https://auth.prd.heyflow.com"

# Login credentials, only needed when the session cookie has expired.
CREDENTIALS = {
    "email": os.environ.get("HEYFLOW_EMAIL", ""),
    "password": os.environ.get("HEYFLOW_PASSWORD", ""),
}

# ---------------------------------------------------------------------------
# Browser connection
# ---------------------------------------------------------------------------


async def get_page():
    """Connect to the running Chromium instance via CDP and return an active page.

    Reuses the first existing browser context and page if available,
    otherwise creates a new page in the default context.
    """
    from playwright.async_api import async_playwright

    pw = await async_playwright().start()
    browser = await pw.chromium.connect_over_cdp(CDP_URL)
    context = browser.contexts[0]
    page = context.pages[0] if context.pages else await context.new_page()
    return pw, browser, page


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------


async def ensure_logged_in(page, force=False):
    """Ensure the browser has a valid Heyflow session.

    Checks for an active session by hitting the /health endpoint. If the
    session is invalid or `force=True`, navigates to the login page and
    performs email/password authentication.

    Returns True on success, False on failure.
    """
    if not force:
        # Quick check: if we're already on the app and the API responds, skip login.
        url = page.url
        if "app.heyflow.com" in url and "login" not in url:
            valid = await api_call(page, "/health")
            if valid and isinstance(valid, dict) and valid.get("message", "").startswith("200"):
                return True

    await page.goto(f"{APP_URL}/login", wait_until="domcontentloaded", timeout=30000)
    await asyncio.sleep(2)

    text = await page.evaluate("() => document.body.innerText")
    if "Log in to Heyflow" in text or "Work Email" in text:
        if not CREDENTIALS["email"] or not CREDENTIALS["password"]:
            print("Set HEYFLOW_EMAIL and HEYFLOW_PASSWORD env vars", file=sys.stderr)
            return False

        await page.locator(
            'input[type="email"], input[name="email"], input[placeholder*="mail"]'
        ).fill(CREDENTIALS["email"])
        await asyncio.sleep(0.3)

        await page.locator('input[type="password"]').fill(CREDENTIALS["password"])
        await asyncio.sleep(0.3)

        await page.locator('button:has-text("Log in with Email")').click()
        await asyncio.sleep(5)

        if "login" in page.url:
            print("Login failed -- check credentials or CAPTCHA", file=sys.stderr)
            return False

    # Navigate to dashboard so the app fully initialises its JWT.
    await page.goto(APP_URL, wait_until="domcontentloaded", timeout=30000)
    await asyncio.sleep(3)
    return True


# ---------------------------------------------------------------------------
# Core API caller
# ---------------------------------------------------------------------------


async def api_call(page, endpoint, method="GET", body=None, base=BUILDER_API):
    """Execute an authenticated fetch() inside the browser context.

    The call uses the JWT from localStorage and sends cookies so that
    both auth layers are satisfied. On a 401, the page is reloaded to
    refresh the JWT and the call is retried once.

    Returns the parsed JSON response body (or raw text on parse failure).
    """
    js = """async ([base, endpoint, method, body]) => {
        const token = localStorage.getItem('heyflow-auth-token');
        const opts = {
            method,
            headers: {
                'Authorization': 'Bearer ' + token,
                'Content-Type': 'application/json',
            },
            credentials: 'include',
        };
        if (body) opts.body = JSON.stringify(body);
        const resp = await fetch(base + endpoint, opts);
        const text = await resp.text();
        try { return { status: resp.status, data: JSON.parse(text) }; }
        catch { return { status: resp.status, data: text }; }
    }"""
    result = await page.evaluate(js, [base, endpoint, method, body])

    # JWT expired -- reload to mint a fresh one and retry.
    if result["status"] == 401:
        await page.reload(wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(3)
        result = await page.evaluate(js, [base, endpoint, method, body])

    if result["status"] >= 400:
        print(f"API error [{result['status']}]: {result.get('data', '')}", file=sys.stderr)

    return result.get("data")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def dump(data, _args=None):
    """Pretty-print data as JSON to stdout."""
    print(json.dumps(data, indent=2))


def read_stdin_json():
    """Read and parse a JSON object from stdin."""
    data = sys.stdin.read().strip()
    if not data:
        print("Expected JSON on stdin", file=sys.stderr)
        sys.exit(1)
    return json.loads(data)


# ===========================================================================
# Command handlers
#
# Each handler documents the exact HTTP method, endpoint path, and payload
# shape as extracted from the production JS bundle. The comment format is:
#
#   METHOD /path {bodyField: type, ...}
#
# Fields marked with ? are optional.
# ===========================================================================

# ---------------------------------------------------------------------------
# Flows
# ---------------------------------------------------------------------------


async def cmd_flows(page, args):
    """GET /flow-meta/list -> {owned: [...], shared: [...]}"""
    data = await api_call(page, "/flow-meta/list")
    flows = data.get("owned", []) + data.get("shared", [])
    flows.sort(key=lambda f: f.get("title", ""))

    if args.json:
        return dump(flows)

    print(f"{'Title':<55} {'Status':<12} {'Slug':<45} {'ID'}")
    print("-" * 150)
    for f in flows:
        title = f.get("title", "?")[:54]
        status = f.get("status", "?")
        slug = f.get("slug", "?")[:44]
        fid = f.get("id", "?")
        print(f"{title:<55} {status:<12} {slug:<45} {fid}")


async def cmd_flow(page, args):
    """GET /flow/{id}/json -> full flow object (screens, elements, config)"""
    dump(await api_call(page, f"/flow/{args.id}/json"))


async def cmd_flow_meta(page, args):
    """GET /flow-meta/{id} -> flow metadata (title, slug, status, dates)"""
    dump(await api_call(page, f"/flow-meta/{args.id}"))


async def cmd_flow_meta_update(page, args):
    """PUT /flow-meta/{id} <meta-object>"""
    dump(await api_call(page, f"/flow-meta/{args.id}", method="PUT", body=read_stdin_json()))


async def cmd_flow_slug(page, args):
    """POST /flow-meta/{id}/slug {slug: string}"""
    dump(await api_call(page, f"/flow-meta/{args.id}/slug", method="POST",
                        body={"slug": args.slug}))


async def cmd_flow_create(page, args):
    """POST /create {title: string, sourceFlowId: string,
                     shouldDuplicateIntegrations: bool, theme?: obj, logo?: obj}

    sourceFlowId is required -- Heyflow always creates from a source.
    Use an internal flow ID (e.g. tO7sk2vgtq2m8hgiI8Vh) not a slug.
    To find internal IDs, run: flows --json | jq '.[].id'

    If no --source is given, the flow list is shown to pick from."""
    source = args.source
    if not source:
        # Show available flows to pick from
        data = await api_call(page, "/flow-meta/list")
        flows = data.get("owned", []) + data.get("shared", [])
        flows.sort(key=lambda f: f.get("title", ""))
        print("No --source given. Available flows to duplicate from:\n", file=sys.stderr)
        for f in flows:
            print(f"  {f.get('id'):<25} {f.get('title', '?')}", file=sys.stderr)
        print(f"\nUsage: flow-create \"{args.title}\" --source FLOW_ID", file=sys.stderr)
        sys.exit(1)

    body = {
        "title": args.title,
        "sourceFlowId": source,
        "shouldDuplicateIntegrations": args.with_integrations,
    }
    result = await api_call(page, "/create", method="POST", body=body)

    if isinstance(result, dict) and "flowID" in result:
        fid = result["flowID"]
        # Set the slug to match the title
        slug = args.title.lower().replace(" ", "-")
        await api_call(page, f"/flow-meta/{fid}/slug", method="POST", body={"slug": slug})
        result["slug"] = slug

    dump(result)


async def cmd_flow_delete(page, args):
    """POST /flow/{id}/delete (no body)"""
    dump(await api_call(page, f"/flow/{args.id}/delete", method="POST"))


async def cmd_flow_activate(page, args):
    """POST /flow/{id}/activate (no body) -- sets status to 'live'"""
    dump(await api_call(page, f"/flow/{args.id}/activate", method="POST"))


async def cmd_flow_deactivate(page, args):
    """POST /flow/{id}/deactivate (no body) -- sets status to 'draft'"""
    dump(await api_call(page, f"/flow/{args.id}/deactivate", method="POST"))


async def cmd_flow_save(page, args):
    """POST /flow/{id} {flow: <flow-object>}"""
    with open(args.file, "r") as f:
        flow_json = json.load(f)
    dump(await api_call(page, f"/flow/{args.id}", method="POST", body={"flow": flow_json}))


async def cmd_flow_publish(page, args):
    """POST /deploy/cloudstorage/{id} {shouldCheckSensitiveFields: bool}

    The server resolves which variants to publish automatically.
    The UI also fires a post-publish insights trigger, but it's optional."""
    body = {"shouldCheckSensitiveFields": True}
    dump(await api_call(page, f"/deploy/cloudstorage/{args.id}", method="POST", body=body))


# ---------------------------------------------------------------------------
# Responses (form submissions)
# ---------------------------------------------------------------------------


async def cmd_responses(page, args):
    """POST /flow/{id}/responses/data
       {query: {filter: {conditions: {conditions: [], connector: "and"}},
                sorting: {orderBy: string, direction: "asc"|"desc"}},
        limit: number}"""
    conditions = []
    if args.days:
        since = datetime.now(timezone.utc) - timedelta(days=args.days)
        conditions.append({
            "field": "createdAt",
            "operator": "isAfter",
            "value": since.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        })

    body = {
        "query": {
            "filter": {"conditions": {"conditions": conditions, "connector": "and"}},
            "sorting": {"orderBy": "createdAt", "direction": "desc"},
        },
        "limit": args.limit,
    }
    data = await api_call(page, f"/flow/{args.id}/responses/data", method="POST", body=body)

    if args.json:
        return dump(data)

    if not data or not isinstance(data, list):
        print("No responses found")
        return

    for resp in data:
        print("---")
        ts = resp.get("createdAt", resp.get("submittedAt", ""))
        if ts:
            print(f"  Submitted: {ts}")
        for field in resp.get("fields", []):
            label = field.get("label") or field.get("name", "?")
            answers = [v.get("answer", v.get("name", "")) for v in field.get("values", [])]
            answer_str = ", ".join(str(a) for a in answers if a)
            if answer_str:
                print(f"  {label}: {answer_str}")


async def cmd_responses_export(page, args):
    """POST /flow/{id}/responses/export (no body) -> CSV download
       POST /flow/{id}/responses/export-with-date-range {dateRange: {start, end}}"""
    if args.date_range and len(args.date_range) == 2:
        body = {"dateRange": {"start": args.date_range[0], "end": args.date_range[1]}}
        data = await api_call(page, f"/flow/{args.id}/responses/export-with-date-range",
                              method="POST", body=body)
    else:
        data = await api_call(page, f"/flow/{args.id}/responses/export", method="POST")
    dump(data)


async def cmd_responses_options(page, args):
    """GET /flow/{id}/responses/options -> field labels and distinct values"""
    dump(await api_call(page, f"/flow/{args.id}/responses/options"))


# ---------------------------------------------------------------------------
# Folders
# ---------------------------------------------------------------------------


async def cmd_folders(page, args):
    """GET /flow-folders/list -> {folders: [...]}"""
    data = await api_call(page, "/flow-folders/list")
    if args.json:
        return dump(data)

    for folder in data.get("folders", []):
        flow_count = len(folder.get("flows", []))
        print(f"  {folder.get('label', '?'):<40} ({flow_count} flows)  id={folder.get('id', '?')}")


async def cmd_folder_create(page, args):
    """POST /flow-folders {label: string, flows: string[]}"""
    dump(await api_call(page, "/flow-folders", method="POST",
                        body={"label": args.label, "flows": []}))


async def cmd_folder_update(page, args):
    """PUT /flow-folders/{id} {label?: string, flows?: string[]}"""
    dump(await api_call(page, f"/flow-folders/{args.id}", method="PUT",
                        body=read_stdin_json()))


async def cmd_folder_delete(page, args):
    """DELETE /flow-folders/{id} (no body)"""
    dump(await api_call(page, f"/flow-folders/{args.id}", method="DELETE"))


# ---------------------------------------------------------------------------
# Backups (version history)
# ---------------------------------------------------------------------------


async def cmd_backups(page, args):
    """GET /flow/{id}/backups -> [{id, date}, ...]"""
    dump(await api_call(page, f"/flow/{args.id}/backups"))


async def cmd_backup_restore(page, args):
    """POST /flow/{id}/backup/{backupId}/restore (optional body)"""
    dump(await api_call(page, f"/flow/{args.id}/backup/{args.backup}/restore", method="POST"))


async def cmd_backup_publish(page, args):
    """POST /flow/{id}/backup/{backupId}/publish (no body)"""
    dump(await api_call(page, f"/flow/{args.id}/backup/{args.backup}/publish", method="POST"))


async def cmd_backup_note(page, args):
    """POST /flow/{id}/backup/{backupId}/note {note: string}"""
    dump(await api_call(page, f"/flow/{args.id}/backup/{args.backup}/note", method="POST",
                        body={"note": args.note}))


# ---------------------------------------------------------------------------
# A/B testing
# ---------------------------------------------------------------------------


async def cmd_ab_create(page, args):
    """POST /flow/{id}/create-ab-test (no body) -- creates variant B"""
    dump(await api_call(page, f"/flow/{args.id}/create-ab-test", method="POST"))


async def cmd_ab_start(page, args):
    """POST /flow/{id}/start-ab-test {baselineAllocation: number}
       baselineAllocation is the traffic percentage for variant A (e.g. 50)."""
    dump(await api_call(page, f"/flow/{args.id}/start-ab-test", method="POST",
                        body={"baselineAllocation": args.baseline}))


async def cmd_ab_finish(page, args):
    """POST /flow/{id}/finish-ab-test {result: string}
       result is the winning variant ID."""
    dump(await api_call(page, f"/flow/{args.id}/finish-ab-test", method="POST",
                        body={"result": args.result}))


async def cmd_ab_cancel(page, args):
    """POST /flow/{id}/cancel-ab-test (no body)"""
    dump(await api_call(page, f"/flow/{args.id}/cancel-ab-test", method="POST"))


# ---------------------------------------------------------------------------
# Variant routing rules (conditional logic)
# ---------------------------------------------------------------------------


async def cmd_variant_rules(page, args):
    """GET /flow/{id}/variant/{variantId}/rules -> [rule, ...]"""
    dump(await api_call(page, f"/flow/{args.id}/variant/{args.variant}/rules"))


async def cmd_variant_rule_create(page, args):
    """POST /flow/{id}/variant/{variantId}/rules <rule-object>
       The body is the rule object directly (not wrapped)."""
    dump(await api_call(page, f"/flow/{args.id}/variant/{args.variant}/rules",
                        method="POST", body=read_stdin_json()))


async def cmd_variant_rule_update(page, args):
    """PUT /flow/{id}/variant/{variantId}/rule/{ruleId} <rule-object>
       Body is the full rule object; ruleId in the URL must match."""
    rule = read_stdin_json()
    rule_id = rule.get("id", args.rule_id)
    dump(await api_call(page, f"/flow/{args.id}/variant/{args.variant}/rule/{rule_id}",
                        method="PUT", body=rule))


async def cmd_variant_rule_delete(page, args):
    """DELETE /flow/{id}/variant/{variantId}/rule/{ruleId} (no body)"""
    dump(await api_call(page, f"/flow/{args.id}/variant/{args.variant}/rule/{args.rule_id}",
                        method="DELETE"))


# ---------------------------------------------------------------------------
# Custom domains
# ---------------------------------------------------------------------------


async def cmd_domains(page, args):
    """GET /flow/{id}/domains -> {domainName: {ownerID, service, ...}, ...}"""
    dump(await api_call(page, f"/flow/{args.id}/domains"))


async def cmd_domain_add(page, args):
    """POST /flow/{id}/domain {domain: string} -- registers the domain"""
    dump(await api_call(page, f"/flow/{args.id}/domain", method="POST",
                        body={"domain": args.domain}))


async def cmd_domain_connect(page, args):
    """POST /flow/{id}/domain/{domain}/connect (no body)
       Activates the domain after DNS records are configured."""
    dump(await api_call(page, f"/flow/{args.id}/domain/{args.domain}/connect", method="POST"))


async def cmd_domain_delete(page, args):
    """DELETE /flow/{id}/domain/{domain} (no body)"""
    dump(await api_call(page, f"/flow/{args.id}/domain/{args.domain}", method="DELETE"))


# ---------------------------------------------------------------------------
# Webhooks
#
# Heyflow webhooks fire on form submission events. All CRUD operations
# use POST (not REST-style PUT/DELETE).
#
# Payload structure (verified by UI capture):
#   CREATE:  {flowID: string, data: {pushURL, method, event, sendFields,
#             fieldsKey, headers?, displayName?, active, creator}}
#   UPDATE:  {flowID: string, hookID: string, data: {<full webhook obj>}}
#   DELETE:  {flowID: string, hookID: string}
#
# The webhook data object fields:
#   pushURL:      string        -- target URL to receive the POST
#   method:       string        -- HTTP method (usually "POST")
#   event:        string        -- trigger event ("response.created")
#   sendFields:   bool          -- include form field data in payload
#   fieldsKey:    "label"|"name"-- how field keys are formatted
#   headers:      object        -- custom HTTP headers (e.g. API keys)
#   displayName:  string        -- human-readable label
#   active:       bool          -- whether the webhook is enabled
#   creator:      string        -- "user" (set on create)
#   id:           string        -- webhook ID (set by server, used as hookID)
# ---------------------------------------------------------------------------


async def cmd_webhooks(page, args):
    """GET /webhook/list/{flowId} -> {webhookId: {pushURL, ...}, ...}"""
    data = await api_call(page, f"/webhook/list/{args.id}")
    if args.json or not isinstance(data, dict):
        return dump(data)

    if not data:
        print("No webhooks configured")
        return

    print(f"{'Name':<30} {'URL':<55} {'Active':<8} {'ID'}")
    print("-" * 130)
    for wid, wh in data.items():
        name = wh.get("displayName", "?")[:29]
        url = wh.get("pushURL", "?")[:54]
        active = "yes" if wh.get("active") else "no"
        print(f"{name:<30} {url:<55} {active:<8} {wid}")


async def cmd_webhook_create(page, args):
    """POST /webhook/create {flowID: string, data: {pushURL, method, event, ...}}
       Convenience args build the object; use --stdin for full control."""
    if args.stdin:
        body = read_stdin_json()
    else:
        webhook_data = {
            "pushURL": args.url,
            "method": "POST",
            "event": "response.created",
            "sendFields": True,
            "fieldsKey": "label",
            "displayName": args.name or args.url,
            "active": True,
            "creator": "user",
        }
        if args.headers:
            webhook_data["headers"] = json.loads(args.headers)
        body = {"flowID": args.flow_id, "data": webhook_data}
    dump(await api_call(page, "/webhook/create", method="POST", body=body))


async def cmd_webhook_update(page, args):
    """POST /webhook/update {flowID: string, hookID: string, data: {<fields>}}
       Reads full webhook data from stdin. Must include all fields."""
    dump(await api_call(page, "/webhook/update", method="POST", body=read_stdin_json()))


async def cmd_webhook_delete(page, args):
    """POST /webhook/delete {flowID: string, hookID: string}"""
    dump(await api_call(page, "/webhook/delete", method="POST",
                        body={"flowID": args.flow_id, "hookID": args.webhook_id}))


# ---------------------------------------------------------------------------
# Integrations (OAuth connections, API keys)
# ---------------------------------------------------------------------------


async def cmd_integrations(page, args):
    """GET /integration/auth-entities -> {authEntities: [...]}
       Lists all connected services (Google Sheets, HubSpot, Salesforce, etc.)."""
    data = await api_call(page, "/integration/auth-entities")
    if args.json:
        return dump(data)

    for entity in data.get("authEntities", []):
        provider = entity.get("provider", "?")
        etype = entity.get("type", "?")
        eid = entity.get("id", "?")
        ts = entity.get("createdAt", {}).get("_seconds", "")
        print(f"  {provider:<25} type={etype:<10} id={eid}  created={ts}")


async def cmd_integration_flags(page, args):
    """GET /feature-flags/integrations -> {data: {provider: bool, ...}}"""
    dump(await api_call(page, "/feature-flags/integrations"))


async def cmd_integration_add(page, args):
    """POST /integration/{provider}/auth-entity {data: {identifier: string, ...}}
       Body fields depend on the provider (apiKey for keys, OAuth fields for OAuth)."""
    body = read_stdin_json()
    body.setdefault("identifier", args.provider)
    dump(await api_call(page, f"/integration/{args.provider}/auth-entity", method="POST",
                        body={"data": body}))


async def cmd_integration_delete(page, args):
    """DELETE /integration/{provider}/auth-entity/{entityId} (no body)"""
    dump(await api_call(page, f"/integration/{args.provider}/auth-entity/{args.entity_id}",
                        method="DELETE"))


# ---------------------------------------------------------------------------
# Brand & modules
# ---------------------------------------------------------------------------


async def cmd_brandfetch(page, args):
    """POST /brandfetch {domain: string}
       Extracts brand colors, logos, and fonts from a domain via Brandfetch."""
    data = await api_call(page, "/brandfetch", method="POST", body={"domain": args.domain})
    if args.json:
        return dump(data)

    if not isinstance(data, dict):
        return dump(data)

    print("Colors:")
    for c in data.get("colors", []):
        print(f"  {c.get('hex', '?'):<10} {c.get('type', '?')}")
    print("\nLogos:")
    for logo in data.get("logos", []):
        print(f"  [{logo.get('theme', '?')}] {logo.get('src', '?')}")
    print("\nFonts:")
    for font in data.get("fonts", []):
        print(f"  {font.get('name', '?'):<20} type={font.get('type', '?'):<10} origin={font.get('origin', '?')}")


async def cmd_modules(page, args):
    """GET /flows/{id}/modules -> [{moduleID, isActive}, ...]
       Lists active add-on modules (e.g. phone number validation) for a flow."""
    dump(await api_call(page, f"/flows/{args.id}/modules"))


# ---------------------------------------------------------------------------
# Media library
# ---------------------------------------------------------------------------


async def cmd_media(page, args):
    """GET /media/all -> [{id, url, createdAt, folderIDs}, ...]"""
    dump(await api_call(page, "/media/all"))


async def cmd_media_folders(page, args):
    """GET /media-folders/all -> [{id, label}, ...]"""
    dump(await api_call(page, "/media-folders/all"))


# ---------------------------------------------------------------------------
# Organization
# ---------------------------------------------------------------------------


async def cmd_org(page, args):
    """GET /iam/api/organization/get-full-organization (auth service)
       Returns org name, members, teams, and invitations."""
    data = await api_call(page, "/iam/api/organization/get-full-organization", base=AUTH_API)
    if args.json:
        return dump(data)

    print(f"Name:    {data.get('name', '?')}")
    print(f"Slug:    {data.get('slug', '?')}")
    print(f"ID:      {data.get('id', '?')}")
    print(f"Created: {data.get('createdAt', '?')}")
    print(f"\nMembers:")
    for m in data.get("members", []):
        user = m.get("user", {})
        print(f"  {user.get('email', '?'):<40} role={m.get('role', '?')}")
    print(f"\nTeams:")
    for t in data.get("teams", []):
        print(f"  {t.get('name', '?'):<40} id={t.get('id', '?')}")


async def cmd_org_members(page, args):
    """GET /iam/api/organization/get-full-organization (auth service) -- raw JSON"""
    dump(await api_call(page, "/iam/api/organization/get-full-organization", base=AUTH_API))


# ---------------------------------------------------------------------------
# Account
# ---------------------------------------------------------------------------


async def cmd_account(page, args):
    """GET /account/data -> {email, onboarding, stripeCustomerID, ...}"""
    data = await api_call(page, "/account/data")
    if args.json:
        return dump(data)

    print(f"Email:    {data.get('email', '?')}")
    onb = data.get("onboarding", {})
    print(f"Name:     {onb.get('firstname', '')} {onb.get('lastname', '')}")
    print(f"Industry: {onb.get('industry', '?')}")
    print(f"Goal:     {onb.get('goal', '?')}")
    print(f"Stripe:   {data.get('stripeCustomerID', '?')}")


async def cmd_features(page, args):
    """GET /account/features -> {featureName: bool|string, ...}"""
    data = await api_call(page, "/account/features")
    if args.json:
        return dump(data)
    for k, v in sorted(data.items()):
        print(f"  {k:<30} {v}")


async def cmd_limits(page, args):
    """GET /account/usage-limits -> {maxFlows, maxMonthlyVisits, ...}"""
    data = await api_call(page, "/account/usage-limits")
    if args.json:
        return dump(data)
    for k, v in sorted(data.items()):
        print(f"  {k:<30} {v}")


async def cmd_billing(page, args):
    """GET /account/billing-summary -> {planID, featureSet, status, ...}"""
    dump(await api_call(page, "/account/billing-summary"))


async def cmd_invoices(page, args):
    """GET /account/invoices -> Stripe invoice list"""
    data = await api_call(page, "/account/invoices")
    if args.json:
        return dump(data)

    invoices = data if isinstance(data, list) else (
        data.get("invoices", data) if isinstance(data, dict) else []
    )

    print(f"{'Date':<12} {'Amount':>10} {'Status':<15} {'ID'}")
    print("-" * 70)
    for inv in invoices[:20]:
        created = inv.get("created", 0)
        date_str = (datetime.fromtimestamp(created, tz=timezone.utc).strftime("%Y-%m-%d")
                    if created else "?")
        amount = inv.get("amount_due", 0) / 100
        currency = inv.get("currency", "eur").upper()
        print(f"{date_str:<12} {amount:>8.2f} {currency} {inv.get('status', '?'):<15} "
              f"{inv.get('id', '?')}")


async def cmd_customer(page, args):
    """GET /account/customer -> Stripe customer object"""
    dump(await api_call(page, "/account/customer"))


async def cmd_usage(page, args):
    """GET /users/user-usage/by-billing-period/{periodId}"""
    dump(await api_call(page, f"/users/user-usage/by-billing-period/{args.period}"))


# ---------------------------------------------------------------------------
# Auth / session management
# ---------------------------------------------------------------------------


async def cmd_session(page, args):
    """GET /iam/api/get-session (auth service)
       Returns session details including expiry, IP, and active org."""
    data = await api_call(page, "/iam/api/get-session", base=AUTH_API)
    if args.json:
        return dump(data)

    sess = data.get("session", {})
    user = data.get("user", {})
    print(f"User:      {user.get('email', '?')}")
    print(f"User ID:   {user.get('id', '?')}")
    print(f"Org ID:    {sess.get('activeOrganizationId', '?')}")
    print(f"Created:   {sess.get('createdAt', '?')}")
    print(f"Expires:   {sess.get('expiresAt', '?')}")
    print(f"IP:        {sess.get('ipAddress', '?')}")


async def cmd_token(page, args):
    """Read and decode the JWT from localStorage for debugging."""
    token = await page.evaluate("() => localStorage.getItem('heyflow-auth-token')")
    if not token:
        print("No token found in localStorage", file=sys.stderr)
        return

    payload = json.loads(base64.b64decode(token.split(".")[1] + "=="))
    now = int(time.time())
    remaining = payload["exp"] - now

    print(f"Token:     {token[:60]}...")
    print(f"User:      {payload.get('email', '?')}")
    print(f"User ID:   {payload.get('id', '?')}")
    print(f"Issued:    {datetime.fromtimestamp(payload['iat'], tz=timezone.utc).isoformat()}")
    print(f"Expires:   {datetime.fromtimestamp(payload['exp'], tz=timezone.utc).isoformat()}")
    print(f"Remaining: {remaining // 60}m {remaining % 60}s")
    if remaining < 0:
        print("WARNING: Token expired -- will refresh on next API call")


async def cmd_login(page, args):
    """Force a fresh login, ignoring any existing session."""
    if await ensure_logged_in(page, force=True):
        print("Logged in successfully")
    else:
        print("Login failed", file=sys.stderr)
        sys.exit(1)


# ---------------------------------------------------------------------------
# System / diagnostics
# ---------------------------------------------------------------------------


async def cmd_health(page, args):
    """GET /health -> {name, environment, version, message}"""
    dump(await api_call(page, "/health"))


async def cmd_app_settings(page, args):
    """GET /app-settings -> global feature toggles and config"""
    dump(await api_call(page, "/app-settings"))


async def cmd_products(page, args):
    """GET /checkout/products -> available plans with pricing and limits"""
    dump(await api_call(page, "/checkout/products"))


# ===========================================================================
# CLI argument parser
# ===========================================================================


async def main():
    parser = argparse.ArgumentParser(
        description="Unofficial Heyflow CLI via Playwright CDP",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""environment variables:
  HEYFLOW_EMAIL       Login email (required for initial auth)
  HEYFLOW_PASSWORD    Login password (required for initial auth)
  HEYFLOW_CDP_URL     CDP endpoint (default: http://127.0.0.1:9222)

examples:
  %(prog)s flows                          # list all flows
  %(prog)s responses FLOW_ID --days 7     # last 7 days of submissions
  %(prog)s webhook-create FLOW_ID URL     # add a webhook
  %(prog)s flow FLOW_ID --json | jq .     # full flow config as JSON
""",
    )
    parser.add_argument("--json", action="store_true", help="Output raw JSON")
    sub = parser.add_subparsers(dest="command")

    # -- Flows --
    sub.add_parser("flows", help="List all flows")
    p = sub.add_parser("flow", help="Get full flow JSON")
    p.add_argument("id")
    p = sub.add_parser("flow-meta", help="Get flow metadata")
    p.add_argument("id")
    p = sub.add_parser("flow-meta-update", help="Update flow metadata (JSON from stdin)")
    p.add_argument("id")
    p = sub.add_parser("flow-slug", help="Set a flow's URL slug")
    p.add_argument("id")
    p.add_argument("slug")
    p = sub.add_parser("flow-create", help="Create a new flow (always duplicates from source)")
    p.add_argument("title", help="Title for the new flow")
    p.add_argument("--source", help="Source flow ID to duplicate (internal ID, not slug)")
    p.add_argument("--with-integrations", action="store_true",
                   help="Also copy integrations/webhooks from source")
    p = sub.add_parser("flow-delete", help="Delete a flow")
    p.add_argument("id")
    p = sub.add_parser("flow-activate", help="Activate (go live)")
    p.add_argument("id")
    p = sub.add_parser("flow-deactivate", help="Deactivate (take offline)")
    p.add_argument("id")
    p = sub.add_parser("flow-save", help="Save flow JSON from file")
    p.add_argument("id")
    p.add_argument("file", help="Path to flow JSON file")
    p = sub.add_parser("flow-publish", help="Deploy/publish a flow")
    p.add_argument("id")

    # -- Responses --
    p = sub.add_parser("responses", help="Get response/submission data")
    p.add_argument("id")
    p.add_argument("--days", type=int, help="Only responses from last N days")
    p.add_argument("--limit", type=int, default=100, help="Max responses (default: 100)")
    p = sub.add_parser("responses-export", help="Export responses as CSV")
    p.add_argument("id")
    p.add_argument("--date-range", nargs=2, metavar=("START", "END"),
                   help="ISO date range (e.g. 2025-01-01 2025-12-31)")
    p = sub.add_parser("responses-options", help="Get response field options")
    p.add_argument("id")

    # -- Folders --
    sub.add_parser("folders", help="List folders")
    p = sub.add_parser("folder-create", help="Create a folder")
    p.add_argument("label")
    p = sub.add_parser("folder-update", help="Update a folder (JSON from stdin)")
    p.add_argument("id")
    p = sub.add_parser("folder-delete", help="Delete a folder")
    p.add_argument("id")

    # -- Backups --
    p = sub.add_parser("backups", help="List flow backups")
    p.add_argument("id")
    p = sub.add_parser("backup-restore", help="Restore a backup")
    p.add_argument("id")
    p.add_argument("backup", help="Backup ID (ISO timestamp)")
    p = sub.add_parser("backup-publish", help="Publish a specific backup")
    p.add_argument("id")
    p.add_argument("backup", help="Backup ID (ISO timestamp)")
    p = sub.add_parser("backup-note", help="Set a note on a backup")
    p.add_argument("id")
    p.add_argument("backup", help="Backup ID (ISO timestamp)")
    p.add_argument("note", help="Note text")

    # -- A/B Testing --
    p = sub.add_parser("ab-create", help="Create an A/B test")
    p.add_argument("id")
    p = sub.add_parser("ab-start", help="Start an A/B test")
    p.add_argument("id")
    p.add_argument("baseline", type=int, help="Baseline variant traffic %% (e.g. 50)")
    p = sub.add_parser("ab-finish", help="Finish an A/B test")
    p.add_argument("id")
    p.add_argument("result", help="Winning variant ID")
    p = sub.add_parser("ab-cancel", help="Cancel an A/B test")
    p.add_argument("id")

    # -- Variant Rules --
    p = sub.add_parser("variant-rules", help="List rules for a variant")
    p.add_argument("id")
    p.add_argument("variant", help="Variant ID")
    p = sub.add_parser("variant-rule-create", help="Create a rule (JSON from stdin)")
    p.add_argument("id")
    p.add_argument("variant", help="Variant ID")
    p = sub.add_parser("variant-rule-update", help="Update a rule (JSON from stdin)")
    p.add_argument("id")
    p.add_argument("variant", help="Variant ID")
    p.add_argument("rule_id", help="Rule ID")
    p = sub.add_parser("variant-rule-delete", help="Delete a rule")
    p.add_argument("id")
    p.add_argument("variant", help="Variant ID")
    p.add_argument("rule_id", help="Rule ID")

    # -- Domains --
    p = sub.add_parser("domains", help="List domains for a flow")
    p.add_argument("id")
    p = sub.add_parser("domain-add", help="Register a custom domain")
    p.add_argument("id")
    p.add_argument("domain")
    p = sub.add_parser("domain-connect", help="Activate domain (after DNS setup)")
    p.add_argument("id")
    p.add_argument("domain")
    p = sub.add_parser("domain-delete", help="Remove a custom domain")
    p.add_argument("id")
    p.add_argument("domain")

    # -- Webhooks --
    p = sub.add_parser("webhooks", help="List webhooks for a flow")
    p.add_argument("id")
    p = sub.add_parser("webhook-create", help="Create a webhook")
    p.add_argument("flow_id", help="Flow ID")
    p.add_argument("url", nargs="?", help="Webhook URL")
    p.add_argument("--name", help="Display name")
    p.add_argument("--headers", help='JSON headers (e.g. \'{"X-Key": "val"}\')')
    p.add_argument("--stdin", action="store_true",
                   help="Read full webhook JSON from stdin instead")
    p = sub.add_parser("webhook-update",
                       help="Update a webhook (JSON from stdin: {flowID, hookID, data: {...}})")
    p = sub.add_parser("webhook-delete", help="Delete a webhook")
    p.add_argument("flow_id", help="Flow ID")
    p.add_argument("webhook_id", help="Webhook ID (hookID)")

    # -- Integrations --
    sub.add_parser("integrations", help="List connected integrations")
    sub.add_parser("integration-flags", help="Integration feature flags")
    p = sub.add_parser("integration-add",
                       help="Add integration auth entity (JSON from stdin)")
    p.add_argument("provider", help="Provider (e.g. googleSheetsV2, hubspotV2, salesforce)")
    p = sub.add_parser("integration-delete", help="Delete integration auth entity")
    p.add_argument("provider", help="Provider name")
    p.add_argument("entity_id", help="Auth entity ID")

    # -- Brand & Modules --
    p = sub.add_parser("brandfetch", help="Extract brand colors/logos/fonts from a domain")
    p.add_argument("domain", help="Domain name (e.g. enter.de)")
    p = sub.add_parser("modules", help="List active add-on modules for a flow")
    p.add_argument("id")

    # -- Media --
    sub.add_parser("media", help="List media files")
    sub.add_parser("media-folders", help="List media folders")

    # -- Organization --
    sub.add_parser("org", help="Full organization details")
    sub.add_parser("org-members", help="Organization members (raw JSON)")

    # -- Account --
    sub.add_parser("account", help="Account info")
    sub.add_parser("features", help="Feature flags")
    sub.add_parser("limits", help="Usage limits")
    sub.add_parser("billing", help="Billing summary")
    sub.add_parser("invoices", help="List invoices")
    sub.add_parser("customer", help="Stripe customer details")
    p = sub.add_parser("usage", help="Usage by billing period")
    p.add_argument("period", help="Billing period ID")

    # -- Auth --
    sub.add_parser("session", help="Current session details")
    sub.add_parser("login", help="Force re-login")
    sub.add_parser("token", help="Show current JWT info")

    # -- System --
    sub.add_parser("health", help="API health check")
    sub.add_parser("app-settings", help="App-wide settings")
    sub.add_parser("products", help="Available plans/products")

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        sys.exit(1)

    pw, browser, page = await get_page()
    try:
        if args.command != "login":
            if not await ensure_logged_in(page):
                sys.exit(1)

        handlers = {
            "flows": cmd_flows,
            "flow": cmd_flow,
            "flow-meta": cmd_flow_meta,
            "flow-meta-update": cmd_flow_meta_update,
            "flow-slug": cmd_flow_slug,
            "flow-create": cmd_flow_create,
            "flow-delete": cmd_flow_delete,
            "flow-activate": cmd_flow_activate,
            "flow-deactivate": cmd_flow_deactivate,
            "flow-save": cmd_flow_save,
            "flow-publish": cmd_flow_publish,
            "responses": cmd_responses,
            "responses-export": cmd_responses_export,
            "responses-options": cmd_responses_options,
            "folders": cmd_folders,
            "folder-create": cmd_folder_create,
            "folder-update": cmd_folder_update,
            "folder-delete": cmd_folder_delete,
            "backups": cmd_backups,
            "backup-restore": cmd_backup_restore,
            "backup-publish": cmd_backup_publish,
            "backup-note": cmd_backup_note,
            "ab-create": cmd_ab_create,
            "ab-start": cmd_ab_start,
            "ab-finish": cmd_ab_finish,
            "ab-cancel": cmd_ab_cancel,
            "variant-rules": cmd_variant_rules,
            "variant-rule-create": cmd_variant_rule_create,
            "variant-rule-update": cmd_variant_rule_update,
            "variant-rule-delete": cmd_variant_rule_delete,
            "domains": cmd_domains,
            "domain-add": cmd_domain_add,
            "domain-connect": cmd_domain_connect,
            "domain-delete": cmd_domain_delete,
            "webhooks": cmd_webhooks,
            "webhook-create": cmd_webhook_create,
            "webhook-update": cmd_webhook_update,
            "webhook-delete": cmd_webhook_delete,
            "integrations": cmd_integrations,
            "integration-flags": cmd_integration_flags,
            "integration-add": cmd_integration_add,
            "integration-delete": cmd_integration_delete,
            "brandfetch": cmd_brandfetch,
            "modules": cmd_modules,
            "media": cmd_media,
            "media-folders": cmd_media_folders,
            "org": cmd_org,
            "org-members": cmd_org_members,
            "account": cmd_account,
            "features": cmd_features,
            "limits": cmd_limits,
            "billing": cmd_billing,
            "invoices": cmd_invoices,
            "customer": cmd_customer,
            "usage": cmd_usage,
            "session": cmd_session,
            "token": cmd_token,
            "login": cmd_login,
            "health": cmd_health,
            "app-settings": cmd_app_settings,
            "products": cmd_products,
        }

        await handlers[args.command](page, args)
    finally:
        await pw.stop()


if __name__ == "__main__":
    asyncio.run(main())
