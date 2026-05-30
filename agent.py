"""LinkedIn Stargazer Outreach Agent.

Processes GitHub stargazers, finds LinkedIn profiles, and sends personalized
connection requests or DMs via Browser Use cloud API. Logs results to Google Sheets.
"""

import asyncio
import json
import os
import random
import time
from datetime import datetime
from pathlib import Path

import requests
from browser_use_sdk.v3 import AsyncBrowserUse
from pydantic import BaseModel

# ---------------------------------------------------------------------------
# Configuration (all sensitive values from environment variables)
# ---------------------------------------------------------------------------

# Comma-separated list of repos to process, e.g. "owner/repo1,owner/repo2"
REPOS: list[str] = [
    r.strip() for r in os.environ["STARGAZER_REPOS"].split(",") if r.strip()
]

# Personalised message template.
# Available placeholders: {first}, {repo}, {company}
DM_TEMPLATE: str = os.environ["DM_TEMPLATE"]

# Comma-separated GitHub handles OR display names to never contact
DO_NOT_CONTACT: set[str] = {
    h.strip() for h in os.environ.get("DO_NOT_CONTACT", "").split(",") if h.strip()
}

PER_RUN_CAP: int = int(os.environ.get("PER_RUN_CAP", "5"))
PACING_MIN: int = int(os.environ.get("PACING_MIN_SECONDS", "60"))
PACING_MAX: int = int(os.environ.get("PACING_MAX_SECONDS", "120"))
SEND_ENABLED: bool = os.environ.get("SEND_ENABLED", "true").lower() == "true"
MAX_CONSEC_FAILURES: int = int(os.environ.get("MAX_CONSEC_FAILURES", "3"))
PROXY_COUNTRY_CODE: str = os.environ.get("PROXY_COUNTRY_CODE", "us")
GSHEET_TAB: str = os.environ.get("GSHEET_TAB", "contributors")

TRACKER_FILE = Path("stargazer_tracker.json")

# ---------------------------------------------------------------------------
# Pydantic models for Browser Use structured output
# ---------------------------------------------------------------------------


class ProfileCheck(BaseModel):
    is_connected: bool
    connect_available: bool
    has_recent_messages: bool
    last_message_date: str | None
    hit_checkpoint: bool
    notes: str


class SendResult(BaseModel):
    sent: bool
    already_connected: bool
    pending: bool
    connect_available: bool
    hit_checkpoint: bool
    notes: str


# ---------------------------------------------------------------------------
# Google Sheets logging
# ---------------------------------------------------------------------------


def write_to_sheet(rows: list[dict]) -> dict:
    url = os.environ["GSHEET_WEBHOOK_URL"]
    secret = os.environ["GSHEET_WEBHOOK_SECRET"]
    headers = [
        "github_handle",
        "name",
        "linkedin_url",
        "status",
        "invitation_note",
        "sent_at",
        "notes",
    ]
    payload = {
        "secret": secret,
        "sheet": GSHEET_TAB,
        "headers": headers,
        "rows": [[r.get(h, "") for h in headers] for r in rows],
    }
    resp = requests.post(url, json=payload, timeout=30)
    resp.raise_for_status()
    return resp.json()


# ---------------------------------------------------------------------------
# Tracker helpers
# ---------------------------------------------------------------------------


def load_tracker() -> dict:
    if TRACKER_FILE.exists():
        return json.loads(TRACKER_FILE.read_text())
    return {}


def save_tracker(tracker: dict) -> None:
    TRACKER_FILE.write_text(json.dumps(tracker, indent=2))


TERMINAL_STATUSES = {"sent", "skipped", "blocked"}


# ---------------------------------------------------------------------------
# GitHub helpers
# ---------------------------------------------------------------------------


def gh_headers() -> dict:
    token = os.environ.get("GITHUB_TOKEN")
    h = {"Accept": "application/vnd.github+json"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def list_stargazers(repo: str) -> list[str]:
    """Return list of GitHub login handles for all stargazers (oldest first)."""
    logins: list[str] = []
    page = 1
    while True:
        url = f"https://api.github.com/repos/{repo}/stargazers?per_page=100&page={page}"
        resp = requests.get(url, headers=gh_headers(), timeout=30)
        resp.raise_for_status()
        data = resp.json()
        if not data:
            break
        logins.extend(item["login"] for item in data)
        page += 1
    return logins


def fetch_github_profile(login: str) -> dict:
    url = f"https://api.github.com/users/{login}"
    resp = requests.get(url, headers=gh_headers(), timeout=30)
    resp.raise_for_status()
    return resp.json()


# ---------------------------------------------------------------------------
# LinkedIn helpers (Browser Use)
# ---------------------------------------------------------------------------


async def find_linkedin_url(name: str, company: str) -> str | None:
    """Search Google for the person's LinkedIn profile and verify the match."""
    client = AsyncBrowserUse()
    session = await client.sessions.create(
        profile_id=os.environ["LINKEDIN_PROFILE_ID"],
        proxy_country_code=PROXY_COUNTRY_CODE,
    )

    class LinkedInResult(BaseModel):
        linkedin_url: str | None
        confidence: str  # "high" | "low"
        notes: str

    try:
        result = await client.run(
            f"""Search Google for '{name} LinkedIn {company}'.
            Find the LinkedIn profile URL (linkedin.com/in/...) that matches this person.
            Verify the name AND (company OR role) match before returning.
            Return confidence='high' only if both name and company/role match clearly.
            Return confidence='low' if uncertain.""",
            output_schema=LinkedInResult,
            session_id=session.id,
            allowed_domains=["google.com", "linkedin.com", "*.linkedin.com"],
            max_steps=10,
        )
        if result.confidence == "high":
            return result.linkedin_url
        return None
    finally:
        await client.sessions.stop(session.id)


async def check_profile(linkedin_url: str) -> ProfileCheck:
    """Navigate to the LinkedIn profile and check connection/message status."""
    client = AsyncBrowserUse()
    session = await client.sessions.create(
        profile_id=os.environ["LINKEDIN_PROFILE_ID"],
        proxy_country_code=PROXY_COUNTRY_CODE,
    )
    try:
        result = await client.run(
            f"""1. Navigate to linkedin.com/feed/ and confirm you are logged in.
2. Navigate to {linkedin_url}.
3. Check:
   - Are you already connected?
   - Is a 'Connect' button available?
   - Click 'Message' if present and inspect the conversation:
     are there any messages sent within the last 30 days?
   - Did you hit a security checkpoint or CAPTCHA?
4. Return the structured result.""",
            output_schema=ProfileCheck,
            session_id=session.id,
            allowed_domains=["linkedin.com", "*.linkedin.com"],
            max_steps=15,
        )
        return result
    finally:
        await client.sessions.stop(session.id)


async def send_outreach(
    linkedin_url: str, note: str, is_connected: bool
) -> SendResult:
    """Send a connection request with note, or a DM if already connected."""
    client = AsyncBrowserUse()
    session = await client.sessions.create(
        profile_id=os.environ["LINKEDIN_PROFILE_ID"],
        proxy_country_code=PROXY_COUNTRY_CODE,
    )
    if is_connected:
        task = f"""1. Navigate to linkedin.com/feed/ and confirm login.
2. Navigate to {linkedin_url}.
3. Click 'Message' to open the chat.
4. Type the following message exactly:\n{note}
5. Click Send.
6. Return the structured result."""
    else:
        task = f"""1. Navigate to linkedin.com/feed/ and confirm login.
2. Navigate to {linkedin_url}.
3. Click 'Connect' (or More -> Connect).
4. Click 'Add a note'.
5. Type the following note exactly (max 300 chars):\n{note}
6. Click 'Send invitation'.
7. Return the structured result."""

    try:
        result = await client.run(
            task,
            output_schema=SendResult,
            session_id=session.id,
            allowed_domains=["linkedin.com", "*.linkedin.com"],
            max_steps=15,
        )
        return result
    finally:
        await client.sessions.stop(session.id)


# ---------------------------------------------------------------------------
# Main workflow
# ---------------------------------------------------------------------------


async def run_agent() -> None:
    print("=" * 60)
    print(f"Stargazer Outreach Agent — {datetime.utcnow().isoformat()} UTC")
    print(f"Repos: {REPOS}")
    print(f"SEND_ENABLED={SEND_ENABLED}  PER_RUN_CAP={PER_RUN_CAP}")
    print("=" * 60)

    tracker = load_tracker()

    # --- Step 3: Collect stargazers from all repos ---
    handle_to_repo: dict[str, str] = {}
    for repo in REPOS:
        print(f"Fetching stargazers for {repo} ...")
        for handle in list_stargazers(repo):
            if handle not in handle_to_repo:
                handle_to_repo[handle] = repo
    print(f"Total unique stargazers: {len(handle_to_repo)}")

    counts = {"sent": 0, "drafted": 0, "needs_review": 0, "skipped": 0}
    consec_failures = 0

    for handle, repo in handle_to_repo.items():
        if counts["sent"] >= PER_RUN_CAP:
            break

        if consec_failures >= MAX_CONSEC_FAILURES:
            print("RE-AUTH NEEDED — LinkedIn session expired.")
            break

        entry = tracker.get(handle, {})

        # --- Step 4: Dedup + do-not-contact ---
        if entry.get("status") in TERMINAL_STATUSES:
            continue

        if handle in DO_NOT_CONTACT:
            tracker[handle] = {**entry, "status": "blocked", "notes": "do-not-contact"}
            save_tracker(tracker)
            counts["skipped"] += 1
            continue

        # --- Step 5: Fetch GitHub profile ---
        try:
            profile = fetch_github_profile(handle)
        except Exception as exc:
            print(f"  [{handle}] GitHub fetch error: {exc}")
            continue

        name: str = profile.get("name") or ""
        if not name:
            tracker[handle] = {**entry, "status": "skipped", "notes": "no GitHub name"}
            save_tracker(tracker)
            counts["skipped"] += 1
            continue

        if name in DO_NOT_CONTACT:
            tracker[handle] = {**entry, "status": "blocked", "notes": "do-not-contact"}
            save_tracker(tracker)
            counts["skipped"] += 1
            continue

        company: str = (profile.get("company") or "your company").strip().lstrip("@")
        first_name: str = name.split()[0]

        entry.update(
            {
                "name": name,
                "company": company,
                "repo": repo,
                "status": "new",
            }
        )
        tracker[handle] = entry
        save_tracker(tracker)

        # --- Step 6: Find LinkedIn ---
        linkedin_url: str | None = entry.get("linkedin_url")
        if not linkedin_url:
            # Check blog / bio first
            blog = profile.get("blog") or ""
            bio = profile.get("bio") or ""
            for text in (blog, bio):
                if "linkedin.com/in/" in text:
                    linkedin_url = text.strip()
                    break

            if not linkedin_url:
                print(f"  [{handle}] Searching LinkedIn for '{name}' ...")
                linkedin_url = await find_linkedin_url(name, company)

        if not linkedin_url:
            entry["status"] = "needs_review"
            tracker[handle] = entry
            save_tracker(tracker)
            counts["needs_review"] += 1
            print(f"  [{handle}] needs_review — LinkedIn not found")
            continue

        entry["linkedin_url"] = linkedin_url
        entry["status"] = "found"
        tracker[handle] = entry
        save_tracker(tracker)

        # --- Step 7: Draft note ---
        note = DM_TEMPLATE.format(
            first=first_name,
            repo=repo.split("/")[-1],  # just the repo name, not owner
            company=company,
        )[:300]
        entry["note"] = note
        entry["status"] = "drafted"
        tracker[handle] = entry
        save_tracker(tracker)
        counts["drafted"] += 1

        if not SEND_ENABLED:
            print(f"  [{handle}] dry-run — drafted, SEND_ENABLED=false")
            continue

        # --- Step 8: Check profile ---
        print(f"  [{handle}] Checking LinkedIn profile ...")
        try:
            check = await check_profile(linkedin_url)
        except Exception as exc:
            print(f"  [{handle}] Profile check error: {exc}")
            consec_failures += 1
            continue

        if check.hit_checkpoint:
            print("RE-AUTH NEEDED — LinkedIn session expired.")
            consec_failures += 1
            break

        if check.is_connected and check.has_recent_messages:
            entry["status"] = "skipped"
            entry["notes"] = "recently messaged"
            tracker[handle] = entry
            save_tracker(tracker)
            counts["skipped"] += 1
            counts["drafted"] -= 1
            print(f"  [{handle}] skipped — recently messaged")
            continue

        if not check.is_connected and not check.connect_available:
            entry["status"] = "skipped"
            entry["notes"] = "no connect button"
            tracker[handle] = entry
            save_tracker(tracker)
            counts["skipped"] += 1
            counts["drafted"] -= 1
            print(f"  [{handle}] skipped — no connect button")
            continue

        # --- Step 9: Send ---
        print(f"  [{handle}] Sending outreach ...")
        try:
            result = await send_outreach(linkedin_url, note, check.is_connected)
        except Exception as exc:
            print(f"  [{handle}] Send error: {exc}")
            consec_failures += 1
            if consec_failures >= MAX_CONSEC_FAILURES:
                print("RE-AUTH NEEDED — LinkedIn session expired.")
                break
            continue

        if result.hit_checkpoint:
            consec_failures += 1
            print(f"  [{handle}] checkpoint hit ({consec_failures}/{MAX_CONSEC_FAILURES})")
            if consec_failures >= MAX_CONSEC_FAILURES:
                print("RE-AUTH NEEDED — LinkedIn session expired.")
                break
            continue

        if result.sent or result.already_connected or result.pending:
            entry["status"] = "sent"
            entry["sent_at"] = datetime.utcnow().isoformat()
            entry["notes"] = result.notes
            tracker[handle] = entry
            save_tracker(tracker)
            counts["sent"] += 1
            counts["drafted"] -= 1
            consec_failures = 0

            write_to_sheet(
                [
                    {
                        "github_handle": handle,
                        "name": name,
                        "linkedin_url": linkedin_url,
                        "status": "sent",
                        "invitation_note": note,
                        "sent_at": entry["sent_at"],
                        "notes": result.notes,
                    }
                ]
            )
            print(f"  [{handle}] sent")
        elif not result.connect_available:
            entry["status"] = "skipped"
            entry["notes"] = "no connect button after attempt"
            tracker[handle] = entry
            save_tracker(tracker)
            counts["skipped"] += 1
            counts["drafted"] -= 1
            print(f"  [{handle}] skipped")
        else:
            consec_failures += 1
            print(f"  [{handle}] send failed ({consec_failures}/{MAX_CONSEC_FAILURES})")

        # --- Step 10: Pace ---
        if counts["sent"] < PER_RUN_CAP:
            sleep_s = random.randint(PACING_MIN, PACING_MAX)
            print(f"  Pacing: sleeping {sleep_s}s ...")
            time.sleep(sleep_s)

    # --- Step 12: Summary ---
    remaining = sum(
        1
        for h, e in tracker.items()
        if e.get("status") not in TERMINAL_STATUSES and h in handle_to_repo
    )
    print()
    print(
        f"Summary — sent={counts['sent']} drafted={counts['drafted']} "
        f"needs_review={counts['needs_review']} skipped={counts['skipped']} "
        f"remaining~{remaining}"
    )


if __name__ == "__main__":
    asyncio.run(run_agent())
