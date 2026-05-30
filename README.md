# Stargazer Outreach Agent

An autonomous agent that:

1. Fetches GitHub stargazers from one or more repos
2. Looks up each person's LinkedIn profile (via blog/bio or a Browser Use Google search)
3. Verifies the match (name + company/role must align)
4. Sends a personalised connection request or DM via the [Browser Use](https://browser-use.com) cloud API
5. Logs every action to a Google Sheet via an Apps Script webhook
6. Persists state in `stargazer_tracker.json` so re-runs are safe and idempotent

## Quick start

```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. Copy the example env file and fill in your values
cp .env.example .env
$EDITOR .env

# 3. Dry-run first (SEND_ENABLED=false in .env)
python agent.py

# 4. Enable sends when you're happy
# Set SEND_ENABLED=true in .env, then:
python agent.py
```

## Configuration

All configuration is driven by environment variables — see [`.env.example`](.env.example) for the full list.

| Variable | Required | Description |
|---|---|---|
| `BROWSER_USE_API_KEY` | yes | Browser Use cloud API key |
| `LINKEDIN_PROFILE_ID` | yes | Pre-authenticated LinkedIn profile UUID (from Browser Use) |
| `GITHUB_TOKEN` | no | GitHub PAT — raises API rate limit from 60 → 5 000 req/hr |
| `GSHEET_WEBHOOK_URL` | yes | Apps Script web-app URL |
| `GSHEET_WEBHOOK_SECRET` | yes | Shared secret validated by Apps Script |
| `STARGAZER_REPOS` | yes | Comma-separated `owner/repo` list |
| `DM_TEMPLATE` | yes | Message template with `{first}`, `{repo}`, `{company}` placeholders (≤ 300 chars after substitution) |
| `DO_NOT_CONTACT` | no | Comma-separated handles or display names to skip |
| `GSHEET_TAB` | no | Sheet tab name (default: `contributors`) |
| `PER_RUN_CAP` | no | Max sends per invocation (default: `5`) |
| `PACING_MIN_SECONDS` | no | Min sleep between sends (default: `60`) |
| `PACING_MAX_SECONDS` | no | Max sleep between sends (default: `120`) |
| `SEND_ENABLED` | no | Set to `false` for a dry-run (default: `true`) |
| `MAX_CONSEC_FAILURES` | no | Stop after N consecutive failures (default: `3`) |
| `PROXY_COUNTRY_CODE` | no | Browser Use proxy country (default: `us`) |

## Guardrails

- **Verified matches only** — name AND (company OR role) must match; uncertain results go to `needs_review` and are never sent.
- **Dedup is sacred** — `stargazer_tracker.json` is checked before every send; nobody is contacted twice.
- **No recent-message spam** — skips people messaged within the last 30 days.
- **Cross-repo dedup** — one message per person regardless of how many repos they starred.
- **Pacing** — random sleep between `PACING_MIN_SECONDS` and `PACING_MAX_SECONDS` between sends.
- **Hard cap** — stops after `PER_RUN_CAP` sends.
- **Failure circuit-breaker** — stops after `MAX_CONSEC_FAILURES` consecutive failures and prints `RE-AUTH NEEDED`.
- **DO_NOT_CONTACT is absolute** — checked against both GitHub handle and display name.

## State file

`stargazer_tracker.json` stores per-handle state. Terminal statuses (`sent`, `skipped`, `blocked`) are never re-processed. The file is gitignored because it may contain PII.

## Google Sheets webhook

The Apps Script handler should accept a POST with the following JSON body:

```json
{
  "secret": "<GSHEET_WEBHOOK_SECRET>",
  "sheet": "<tab name>",
  "headers": ["github_handle", "name", "linkedin_url", "status", "invitation_note", "sent_at", "notes"],
  "rows": [["...", "...", ...]]
}
```

Validate `secret` server-side and append the rows to the named sheet.

## Re-authentication

If the Browser Use LinkedIn session expires the agent prints:

```
RE-AUTH NEEDED — LinkedIn session expired.
```

and stops. Re-authenticate via the Browser Use dashboard to refresh `LINKEDIN_PROFILE_ID`, update your `.env`, and re-run.
