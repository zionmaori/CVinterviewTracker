"""Job-application email sorter.

Every N minutes: pulls new Gmail messages, asks Claude whether each one is about
a job application and what stage it signals, applies a Gmail label
(Jobs/Interview, Jobs/Declined, Jobs/Not Relevant, Jobs/Under Review), and
records it in SQLite. It also picks flight bookings out of Gmail and reads the
Google Calendar so both show on the dashboard calendar.
A local dashboard is served at http://localhost:8765.
"""

import argparse
import atexit
import base64
import gzip
import hmac
import socket
import html
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

import anthropic
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "jobmail.db"
CREDENTIALS_PATH = ROOT / "credentials.json"  # OAuth client from Google Cloud Console
TOKEN_PATH = ROOT / "token.json"
ENV_PATH = ROOT / ".env"
DASHBOARD_PATH = ROOT / "dashboard.html"
DAILY_ALERT_STATE = ROOT / ".daily_alert"  # date the daily alert was last shown
PHONE_URL = None  # dashboard link opened by tapping a phone notification (set in main)

SCOPES = ["https://www.googleapis.com/auth/gmail.modify",
          "https://www.googleapis.com/auth/calendar.readonly"]
MODEL = "claude-opus-5-5"

CATEGORIES = {
    "interview": "Jobs/Interview",
    "declined": "Jobs/Declined",
    "not_relevant": "Jobs/Not Relevant",
    "under_review": "Jobs/Under Review",
}
COMPANY_LABEL_PREFIX = "Jobs/Companies/"
CATEGORY_NAMES = {"interview": "Interview", "declined": "Declined",
                  "not_relevant": "Not relevant", "under_review": "Under review"}

# Gmail-side prefilter so we don't send every newsletter to Claude.
# Claude still makes the final call on whether a message is job-related.
GMAIL_QUERY = (
    "-in:sent -in:chats -from:jobalerts-noreply@linkedin.com ("  # alerts go to the job search
    "application OR applied OR applying OR candidacy OR candidate OR interview OR "
    "recruiter OR recruiting OR hiring OR position OR role OR opportunity OR "
    '"thank you for your interest" OR "next steps" OR assessment OR '
    "greenhouse OR lever OR workday OR ashby OR smartrecruiters)"
)

# Flight bookings, confirmations, check-in and change/cancel emails. Promotions are skipped
# (airline ads); Claude decides whether a message is really a booking.
FLIGHT_QUERY = (
    "-in:sent -in:chats -category:promotions ("
    "flight OR flights OR boarding OR itinerary OR \"e-ticket\" OR eticket OR "
    "\"booking reference\" OR \"booking confirmation\" OR \"confirmation number\" OR PNR OR "
    "\"check-in\" OR \"check in\" OR טיסה OR טיסות)"
)
FLIGHT_DAYS = 365  # flights are often booked months ahead

# Bodies are capped so a huge HTML email can't blow up cost; job-status emails
# are short, and the status is almost always in the first few paragraphs.
MAX_BODY_CHARS = 15000

# Interview times are stored in this Mac's local time zone, e.g. "Asia/Jerusalem".
LOCAL_TZ = os.path.realpath("/etc/localtime").split("zoneinfo/")[-1]
if "/" not in LOCAL_TZ or LOCAL_TZ.startswith("/"):  # /etc/localtime is a copy, not a link (some Linux)
    LOCAL_TZ = Path("/etc/timezone").read_text().strip() if Path("/etc/timezone").exists() else "UTC"

# Notifications and the daily pop-up use macOS AppleScript; elsewhere (e.g. a Raspberry Pi) they're off.
IS_MAC = sys.platform == "darwin"

SYSTEM_PROMPT = """You sort a job seeker's incoming email. Decide whether the email \
is about one of their own job applications, and if so which stage it signals:

- interview: an invitation to interview, schedule a call, take an assessment or \
home assignment, or any other request to move forward in the process. Also offers.
- declined: the company rejected the application or chose other candidates.
- not_relevant: the position was filled, closed, put on hold, or cancelled, or the \
candidate withdrew — the application is dead but not because of a rejection.
- under_review: application received/confirmation, "we're reviewing", status \
updates without a decision.

Set is_job_related=false for job alerts, job-board newsletters, marketing, cold \
recruiter spam about roles they never applied to, and anything unrelated. Also for \
requests for the candidate's feedback — candidate-experience surveys, "how did your \
interview go?", "rate your experience" (e.g. from Spark Hire, Greenhouse or Comeet) — \
since they say nothing about where the application stands. An email that does carry a \
decision or next step is still classified normally, even if it also mentions feedback. When \
is_job_related is false, set category to "under_review" (it is ignored).

company: the company's short common name without legal suffixes (e.g. "Claroty", \
not "Claroty Ltd."); if it matches one of the companies already seen, reuse that \
exact spelling. role: the job title. Use "" for either if unknown. summary: one short \
sentence a person can skim. next_step: what the candidate should do or expect \
next (e.g. "Pick an interview slot by Friday"), or "" if nothing.

interview_at: if the email states a specific scheduled date and time for an \
interview, call, or assessment, give it as "YYYY-MM-DDTHH:MM" in the candidate's \
time zone (convert if the email names another zone; resolve "tomorrow" etc. from the \
email's date). Use "" if no exact time is fixed yet (e.g. "pick a slot"). \
interview_details: for a scheduled interview, a short line like "Phone screen with \
Dana (HR), 30 min, Zoom" — otherwise ""."""

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "is_job_related": {"type": "boolean"},
        "category": {"type": "string", "enum": list(CATEGORIES)},
        "company": {"type": "string"},
        "role": {"type": "string"},
        "summary": {"type": "string"},
        "next_step": {"type": "string"},
        "interview_at": {"type": "string"},
        "interview_details": {"type": "string"},
    },
    "required": ["is_job_related", "category", "company", "role", "summary", "next_step",
                 "interview_at", "interview_details"],
    "additionalProperties": False,
}

FLIGHT_PROMPT = """You read one email and pull out the flights in it, if it is a booking, \
e-ticket, itinerary, check-in, boarding pass, schedule change or cancellation for an actual \
trip (the reader's own, or one they booked). Set is_flight_booking=false and flights=[] for \
airline ads, price alerts, newsletters, loyalty statements and anything else.

For each flight segment: airline name; flight_number as carrier code + number like "LY 315"; \
from_code / to_code as IATA airport codes; from_city / to_city; depart_at as the departure's \
local time at the origin airport with that airport's UTC offset on that date, \
"YYYY-MM-DDTHH:MM+HH:MM"; arrive_at the same way at the destination airport. Resolve a \
missing year from the email's date. Use "" for anything not stated. status: "cancelled" if \
the email cancels that flight, otherwise "booked". confirmation: the booking reference / PNR, \
or ""."""

FLIGHT_SCHEMA = {
    "type": "object",
    "properties": {
        "is_flight_booking": {"type": "boolean"},
        "confirmation": {"type": "string"},
        "flights": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {k: {"type": "string"} for k in (
                    "airline", "flight_number", "from_code", "from_city", "to_code", "to_city",
                    "depart_at", "arrive_at")} | {"status": {"type": "string", "enum": ["booked", "cancelled"]}},
                "required": ["airline", "flight_number", "from_code", "from_city", "to_code", "to_city",
                             "depart_at", "arrive_at", "status"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["is_flight_booking", "confirmation", "flights"],
    "additionalProperties": False,
}

state_lock = threading.Lock()
state = {"last_run": None, "next_run": None, "running": False, "error": None, "interval": None,
         "events": [], "calendar_error": None, "signin_needed": False, "signin_needed_since": None,
         "signin_expires_at": None, "google_ok": None, "error_detail": None, "error_since": None}
CALENDAR_DAYS_AHEAD = 90
run_now = threading.Event()


def load_env():
    """Load KEY=value lines from .env into os.environ (real env vars win)."""
    if not ENV_PATH.exists():
        return
    for line in ENV_PATH.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


# ---------- storage ----------

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS emails (
                id TEXT PRIMARY KEY,
                thread_id TEXT,
                received_at TEXT,
                sender TEXT,
                subject TEXT,
                is_job_related INTEGER,
                category TEXT,
                company TEXT,
                role TEXT,
                summary TEXT,
                next_step TEXT,
                processed_at TEXT
            )"""
        )
        conn.execute("CREATE TABLE IF NOT EXISTS company_labeled (id TEXT PRIMARY KEY)")
        conn.execute("CREATE TABLE IF NOT EXISTS flight_emails (id TEXT PRIMARY KEY, is_flight INTEGER, processed_at TEXT)")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS flights (
                email_id TEXT, idx INTEGER, thread_id TEXT, received_at TEXT, airline TEXT,
                flight_number TEXT, from_code TEXT, from_city TEXT, to_code TEXT, to_city TEXT,
                depart_at TEXT, arrive_at TEXT, status TEXT, confirmation TEXT,
                PRIMARY KEY (email_id, idx)
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS company_briefs (
                company TEXT PRIMARY KEY, brief TEXT, roles_key TEXT, updated_at TEXT
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS matches (
                id TEXT PRIMARY KEY, found_at TEXT, company TEXT, role TEXT, location TEXT,
                work_mode TEXT, url TEXT, posted TEXT, score INTEGER, why TEXT, gap TEXT,
                gaming_note TEXT, dismissed INTEGER DEFAULT 0
            )"""
        )
        if "source" not in {r["name"] for r in conn.execute("PRAGMA table_info(matches)")}:
            conn.execute("ALTER TABLE matches ADD COLUMN source TEXT")
        conn.execute("CREATE TABLE IF NOT EXISTS held_pushes (title TEXT, message TEXT, url TEXT)")
        conn.execute("CREATE TABLE IF NOT EXISTS listings_seen (id TEXT PRIMARY KEY, seen_at TEXT)")
        conn.execute("CREATE TABLE IF NOT EXISTS alert_emails (id TEXT PRIMARY KEY, jobs INTEGER)")
        conn.execute("CREATE TABLE IF NOT EXISTS search_runs (ran_at TEXT, found INTEGER, error TEXT)")
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(emails)")}
        for col in ("interview_at", "interview_details"):
            if col not in columns:  # added after the first version; NULL = not extracted yet
                conn.execute(f"ALTER TABLE emails ADD COLUMN {col} TEXT")


def seen_ids():
    with db() as conn:
        return {r["id"] for r in conn.execute("SELECT id FROM emails")}


def save(row):
    with db() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO emails
               (id, thread_id, received_at, sender, subject, is_job_related, category, company,
                role, summary, next_step, processed_at, interview_at, interview_details)
               VALUES (:id, :thread_id, :received_at, :sender, :subject, :is_job_related,
                :category, :company, :role, :summary, :next_step, :processed_at,
                :interview_at, :interview_details)""",
            row,
        )


def known_companies():
    with db() as conn:
        return sorted({r["company"] for r in conn.execute(
            "SELECT DISTINCT company FROM emails WHERE is_job_related = 1 AND company != ''"
        )})


def mark_company_labeled(msg_id):
    with db() as conn:
        conn.execute("INSERT OR IGNORE INTO company_labeled VALUES (?)", (msg_id,))


# ---------- gmail ----------

def google_creds():
    creds = None
    if TOKEN_PATH.exists():
        # Load with the token's own saved scopes (passing SCOPES would just overwrite them).
        creds = Credentials.from_authorized_user_file(str(TOKEN_PATH))
        if not creds.has_scopes(SCOPES):  # token from before a permission was added: sign in again
            creds = None
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except RefreshError:  # revoked, or expired (Testing-mode apps lose it after ~7 days): sign in again
                creds = None
        if not creds or not creds.valid:
            if not CREDENTIALS_PATH.exists():
                raise SystemExit(f"Missing {CREDENTIALS_PATH.name} — see README.md for Gmail setup.")
            if os.environ.get("DISPLAY") or IS_MAC:
                flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_PATH), SCOPES)
                creds = flow.run_local_server(port=0)
                record_sign_in()
            elif sys.stdin.isatty():
                creds = headless_sign_in()
                record_sign_in()
            else:  # background service: ask for a one-click sign-in through the dashboard
                with state_lock:
                    if not state["signin_needed"]:
                        state.update(signin_needed=True, signin_needed_since=time.time())
                    state["google_ok"] = False
                alert_sign_in()
                raise SignInNeeded("Google sign-in expired. Click \"Sign in to Google\" on the dashboard to renew it.")
        TOKEN_PATH.write_text(creds.to_json())
    with state_lock:
        state.update(signin_needed=False, signin_needed_since=None)
        state["signin_expires_at"] = sign_in_expires_at()
    return creds


SIGNIN_STAMP = ROOT / ".google_signin"  # when the current Google sign-in was made


def record_sign_in():
    SIGNIN_STAMP.write_text(str(time.time()))


def sign_in_expires_at():
    """When Google will cancel the sign-in, or None. Testing-mode apps: 7 days after signing in.
    Set GOOGLE_SIGNIN_DAYS=0 in .env once the app is published (then it doesn't expire)."""
    days = float(os.environ.get("GOOGLE_SIGNIN_DAYS", "7") or 0)
    try:
        return float(SIGNIN_STAMP.read_text()) + days * 86400 if days else None
    except (OSError, ValueError):
        return None


def friendly_error(e):
    """A sentence a person can act on, instead of a Python repr."""
    from googleapiclient.errors import HttpError
    retry = f"Will try again in {state.get('interval') or 15} min."
    if isinstance(e, SignInNeeded):
        return "Google sign-in expired. Email sorting is paused until you sign in again."
    if isinstance(e, HttpError):
        code = e.resp.status
        if code in (401, 403):
            return f"Google refused access (error {code}). Try signing in to Google again."
        if code == 429:
            return f"Google is rate-limiting requests. {retry}"
        if code >= 500:
            return f"Google is having trouble right now (error {code}). {retry}"
        return f"Google returned error {code}. {retry}"
    if isinstance(e, anthropic.AuthenticationError):
        return "Your Anthropic API key was rejected. Check ANTHROPIC_API_KEY in .env."
    if isinstance(e, anthropic.RateLimitError):
        return f"Claude is rate-limiting requests. {retry}"
    if isinstance(e, anthropic.APIConnectionError):
        return f"Couldn't reach Claude. Check your internet connection. {retry}"
    if isinstance(e, anthropic.APIStatusError):
        return f"Claude returned an error ({e.status_code}). {retry}"
    import httplib2
    if isinstance(e, (httplib2.ServerNotFoundError, ConnectionError, TimeoutError, socket.gaierror)):
        return f"Couldn't reach Google. Check your internet connection. {retry}"
    if isinstance(e, OSError) and e.errno is not None:
        return f"Network problem ({e.strerror or e}). {retry}"
    return f"Something went wrong ({type(e).__name__}). {retry}"


class SignInNeeded(RuntimeError):
    """Google sign-in expired while running in the background."""


LOCAL_URL = "http://localhost:8765"  # this machine's dashboard address (set in main)
signin_lock = threading.Lock()
signin_flow = None  # sign-in started from the dashboard, waiting for Google to send the user back
signin_alerted = False  # notified about this expiry already
expiry_warned = False  # sent the "expires tomorrow" heads-up for this sign-in


def warn_if_expiring():
    """Heads-up a day before Google cancels the sign-in, so sorting never pauses."""
    global expiry_warned
    at = sign_in_expires_at()
    if expiry_warned or not at or not 0 < at - time.time() < 86400:
        return
    expiry_warned = True
    msg = "Renew it now from the dashboard so email sorting doesn't pause."
    if PHONE_URL:
        phone_push("Google sign-in expires tomorrow", msg, PHONE_URL.split("/?")[0] + "/")
    if shutil.which("notify-send"):
        subprocess.Popen(["notify-send", "-a", "JobMail", "Google sign-in expires tomorrow", msg],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=desktop_env())


def desktop_env():
    """Environment for notify-send / xdg-open. A system service isn't in the desktop session, so point at it."""
    env = dict(os.environ)
    run = Path(f"/run/user/{os.getuid()}")
    env.setdefault("XDG_RUNTIME_DIR", str(run))
    if "DBUS_SESSION_BUS_ADDRESS" not in env and (run / "bus").exists():
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={run}/bus"
    if "WAYLAND_DISPLAY" not in env:
        sockets = sorted(p.name for p in run.glob("wayland-*") if not p.name.endswith(".lock"))
        if sockets:
            env["WAYLAND_DISPLAY"] = sockets[0]
    return env


def alert_sign_in():
    """Tell the user once per expiry: desktop notification with a Sign in button, plus a phone push."""
    global signin_alerted
    if signin_alerted:
        return
    signin_alerted = True
    url = LOCAL_URL + "/signin"
    msg = "Click to sign in again so JobMail keeps sorting your email."
    if PHONE_URL:
        phone_push("Google sign-in expired", "Tap to sign in again.", PHONE_URL.split("/?")[0] + "/signin")
    if shutil.which("notify-send"):
        def ask():
            r = subprocess.run(["notify-send", "-u", "critical", "-a", "JobMail", "-A", "signin=Sign in",
                                "Google sign-in expired", msg], capture_output=True, text=True, env=desktop_env())
            if r.stdout.strip() == "signin":
                subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 env=desktop_env())
        threading.Thread(target=ask, daemon=True).start()


def start_dashboard_sign_in():
    """Begin a sign-in from the dashboard; Google sends the browser back to this dashboard with a code."""
    global signin_flow
    flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_PATH), SCOPES, redirect_uri=LOCAL_URL + "/")
    auth_url, _ = flow.authorization_url(prompt="consent", access_type="offline")  # consent: get a refresh token
    with signin_lock:
        signin_flow = flow
    return auth_url


def finish_dashboard_sign_in(callback_url):
    global signin_flow, signin_alerted, expiry_warned
    with signin_lock:
        flow, signin_flow = signin_flow, None
    if not flow:
        raise ValueError("No sign-in in progress. Click \"Sign in to Google\" again.")
    # oauthlib refuses plain-http redirects; it's only a loopback address, same as run_local_server does.
    flow.fetch_token(authorization_response=callback_url.replace("http://", "https://", 1))
    TOKEN_PATH.write_text(flow.credentials.to_json())
    record_sign_in()
    signin_alerted = expiry_warned = False
    with state_lock:
        state.update(signin_needed=False, signin_needed_since=None, signin_expires_at=sign_in_expires_at(),
                     google_ok=True, error=None, error_detail=None, error_since=None, calendar_error=None)
    run_now.set()  # check Gmail right away


def headless_sign_in():
    """Sign in with no browser here: open the link on any device, then paste back where Google sent you."""
    flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_PATH), SCOPES,
                                                     redirect_uri="http://localhost:8099")
    auth_url, _ = flow.authorization_url(prompt="consent")  # "consent" makes Google return a refresh token
    print("\nGoogle sign-in needed. Open this link on any device with a browser:\n\n" + auth_url + "\n")
    print("After you allow access, the browser goes to a localhost page that won't load. That's expected.")
    pasted = input("Copy that page's full address from the address bar and paste it here: ").strip()
    while not pasted.startswith("http://localhost") or "code=" not in pasted:
        pasted = input("That's not it. Paste the address starting with http://localhost:8099/?state=... : ").strip()
    # oauthlib refuses plain-http redirects; it's only a loopback address, same as run_local_server does.
    flow.fetch_token(authorization_response=pasted.replace("http://", "https://", 1))
    return flow.credentials


def gmail_service():
    return build("gmail", "v1", credentials=google_creds(), cache_discovery=False)


def ensure_labels(svc):
    # Keyed by lowercase name: Gmail label names are case-insensitive.
    labels = {l["name"].lower(): l["id"] for l in svc.users().labels().list(userId="me").execute()["labels"]}
    for name in ["Jobs", COMPANY_LABEL_PREFIX.rstrip("/"), *CATEGORIES.values()]:
        label_id(svc, name, labels)
    return labels


def label_id(svc, name, labels):
    if name.lower() not in labels:
        labels[name.lower()] = svc.users().labels().create(
            userId="me",
            body={"name": name, "labelListVisibility": "labelShow", "messageListVisibility": "show"},
        ).execute()["id"]
    return labels[name.lower()]


def company_label(company):
    # "/" would create a nested label, so replace it.
    return COMPANY_LABEL_PREFIX + company.replace("/", "-").strip()[:100]


def backfill_company_labels(svc, labels):
    """Add company labels to emails sorted before company labels existed."""
    with db() as conn:
        rows = conn.execute(
            """SELECT id, company FROM emails WHERE is_job_related = 1 AND company != ''
               AND id NOT IN (SELECT id FROM company_labeled)"""
        ).fetchall()
    for r in rows:
        svc.users().messages().modify(
            userId="me", id=r["id"],
            body={"addLabelIds": [label_id(svc, company_label(r["company"]), labels)]},
        ).execute()
        mark_company_labeled(r["id"])
    if rows:
        print(f"  added company labels to {len(rows)} earlier emails")


def list_new_message_ids(svc, days, base_query=GMAIL_QUERY):
    query = f"{base_query} newer_than:{days}d"
    ids, page = [], None
    while True:
        resp = svc.users().messages().list(userId="me", q=query, pageToken=page, maxResults=100).execute()
        ids += [m["id"] for m in resp.get("messages", [])]
        page = resp.get("nextPageToken")
        if not page:
            return ids


def _decode(data):
    return base64.urlsafe_b64decode(data.encode()).decode("utf-8", errors="replace")


def _html_to_text(s):
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"[ \t]+", " ", html.unescape(s))


def extract_body(payload):
    plain, html_parts = [], []

    def walk(part):
        mime = part.get("mimeType", "")
        data = part.get("body", {}).get("data")
        if data and mime == "text/plain":
            plain.append(_decode(data))
        elif data and mime == "text/html":
            html_parts.append(_decode(data))
        for p in part.get("parts", []):
            walk(p)

    walk(payload)
    text = "\n".join(plain) if plain else _html_to_text("\n".join(html_parts))
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    return text[:MAX_BODY_CHARS]


def fetch_message(svc, msg_id):
    msg = svc.users().messages().get(userId="me", id=msg_id, format="full").execute()
    headers = {h["name"].lower(): h["value"] for h in msg["payload"].get("headers", [])}
    return {
        "id": msg_id,
        "thread_id": msg["threadId"],
        "received_at": datetime.fromtimestamp(int(msg["internalDate"]) / 1000, timezone.utc).isoformat(),
        "sender": headers.get("from", ""),
        "subject": headers.get("subject", ""),
        "body": extract_body(msg["payload"]),
    }


# ---------- google calendar ----------

def fetch_calendar_events():
    """Upcoming events from the primary Google Calendar (read-only), kept in memory for the dashboard."""
    svc = build("calendar", "v3", credentials=google_creds(), cache_discovery=False)
    now = datetime.now(timezone.utc)
    events, page = [], None
    while True:
        resp = svc.events().list(
            calendarId="primary", singleEvents=True, orderBy="startTime", pageToken=page, maxResults=250,
            timeMin=(now - timedelta(days=1)).isoformat(),
            timeMax=(now + timedelta(days=CALENDAR_DAYS_AHEAD)).isoformat(),
        ).execute()
        for e in resp.get("items", []):
            if e.get("status") == "cancelled" or "start" not in e:
                continue
            all_day = "date" in e["start"]
            events.append({
                "id": e["id"],
                "title": e.get("summary", "(no title)"),
                "start": e["start"]["date"] if all_day else e["start"]["dateTime"],
                "end": e["end"]["date"] if all_day else e["end"]["dateTime"],
                "all_day": all_day,
                "location": e.get("location", ""),
                "link": e.get("htmlLink", ""),
                "meet": e.get("hangoutLink", ""),
            })
        page = resp.get("nextPageToken")
        if not page:
            return events


def sync_calendar():
    try:
        events = fetch_calendar_events()
    except Exception as e:  # the Gmail sorting keeps working without the calendar
        print(f"Calendar sync failed: {e!r}")
        with state_lock:
            state["calendar_error"] = friendly_error(e)
        return
    with state_lock:
        state.update(events=events, calendar_error=None)
    print(f"  {len(events)} calendar events")


# ---------- claude ----------

def classify(client, email, companies):
    response = client.beta.messages.create(
        model=MODEL,
        max_tokens=2048,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA}},
        system=SYSTEM_PROMPT,
        messages=[{
            "role": "user",
            "content": (
                f"Companies already seen: {', '.join(companies) or '(none yet)'}\n"
                f"Candidate's time zone: {LOCAL_TZ}\n\n"
                f"From: {email['sender']}\nSubject: {email['subject']}\n"
                f"Date: {email['received_at']}\n\n{email['body']}"
            ),
        }],
    )
    if response.stop_reason == "refusal":
        return None
    text = next(b.text for b in response.content if b.type == "text")
    return json.loads(text)


def extract_flights(client, email):
    response = client.beta.messages.create(
        model=MODEL,
        max_tokens=2048,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": FLIGHT_SCHEMA}},
        system=FLIGHT_PROMPT,
        messages=[{
            "role": "user",
            "content": f"From: {email['sender']}\nSubject: {email['subject']}\n"
                       f"Date: {email['received_at']}\n\n{email['body']}",
        }],
    )
    if response.stop_reason == "refusal":
        return None
    return json.loads(next(b.text for b in response.content if b.type == "text"))


# ---------- flights ----------

def sync_flights():
    """Pull flight bookings out of new Gmail messages. Each email is read only once."""
    svc = gmail_service()
    client = anthropic.Anthropic()
    with db() as conn:
        seen = {r["id"] for r in conn.execute("SELECT id FROM flight_emails")}
    new_ids = [i for i in list_new_message_ids(svc, FLIGHT_DAYS, FLIGHT_QUERY) if i not in seen]
    if new_ids:
        print(f"  {len(new_ids)} new possible flight emails")
    for msg_id in new_ids:
        email = fetch_message(svc, msg_id)
        try:
            result = extract_flights(client, email) or {"is_flight_booking": False, "flights": [], "confirmation": ""}
        except anthropic.RateLimitError:
            print("  rate limited; will look for the remaining flights next run")
            break
        except anthropic.APIStatusError as e:
            print(f"  Claude error on {email['subject']!r}: {e.status_code}; will retry next run")
            continue
        with db() as conn:
            for idx, f in enumerate(result["flights"] if result["is_flight_booking"] else []):
                conn.execute(
                    """INSERT OR REPLACE INTO flights VALUES
                       (:email_id, :idx, :thread_id, :received_at, :airline, :flight_number, :from_code,
                        :from_city, :to_code, :to_city, :depart_at, :arrive_at, :status, :confirmation)""",
                    {**f, "email_id": msg_id, "idx": idx, "thread_id": email["thread_id"],
                     "received_at": email["received_at"], "confirmation": result["confirmation"]},
                )
                print(f"  flight {f['flight_number']} {f['from_code']}→{f['to_code']} {f['depart_at']} ({f['status']})")
            conn.execute("INSERT INTO flight_emails VALUES (?, ?, ?)",
                         (msg_id, int(result["is_flight_booking"]), datetime.now(timezone.utc).isoformat()))


# ---------- the sorting run ----------

def applescript_str(s):
    # AppleScript string literal; unlike json.dumps this keeps Hebrew, emoji and dashes intact.
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def phone_configured():
    return bool(os.environ.get("HA_TOKEN") and os.environ.get("HA_NOTIFY"))


def in_quiet_hours(now=None):
    """True during QUIET_HOURS, e.g. "00:00-08:00" in this machine's time zone. It may cross midnight."""
    value = os.environ.get("QUIET_HOURS", "").strip()
    if not value:
        return False
    times = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)", value)
    if not times:
        print(f"  QUIET_HOURS should look like 00:00-08:00, not {value!r}; ignoring it", flush=True)
        return False
    start, end, clock = value[:5], value[6:], (now or datetime.now()).strftime("%H:%M")
    return start <= clock < end if start <= end else clock >= start or clock < end


def send_held_pushes():
    """Send what quiet hours held back: up to three as they were, more as one combined push."""
    if in_quiet_hours():
        return
    with db() as conn:
        held = conn.execute("SELECT rowid, title, message, url FROM held_pushes ORDER BY rowid").fetchall()
        if not held:
            return
        conn.execute("DELETE FROM held_pushes WHERE rowid <= ?", (held[-1]["rowid"],))
    if len(held) <= 3:
        for h in held:
            phone_push(h["title"], h["message"], h["url"])
        return
    lines = [f"• {h['title']}" for h in held[:8]]
    if len(held) > 8:
        lines.append(f"…and {len(held) - 8} more")
    phone_push(f"💼 {len(held)} notifications from last night", "\n".join(lines), PHONE_URL)


def held_pushes_loop():
    while True:
        try:
            send_held_pushes()
        except Exception as e:
            print(f"Sending held notifications failed: {e!r}", flush=True)
        time.sleep(30)


def phone_push(title, message, url=None):
    """Push to the phone through Home Assistant's mobile_app notify service. Held until quiet hours end."""
    if not phone_configured():
        return
    if in_quiet_hours():
        with db() as conn:
            conn.execute("INSERT INTO held_pushes (title, message, url) VALUES (?, ?, ?)", (title, message, url))
        return
    import urllib.request
    body = {"title": title, "message": message}
    if url:
        body["data"] = {"url": url, "clickAction": url}  # url: iOS, clickAction: Android
    ha_url = os.environ.get("HA_URL", "http://127.0.0.1:8123").rstrip("/")
    req = urllib.request.Request(
        f"{ha_url}/api/services/notify/{os.environ['HA_NOTIFY']}", method="POST",
        data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {os.environ['HA_TOKEN']}", "Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as e:
        print(f"  phone push failed: {e}", flush=True)


def notify(title, message, url=None):
    if not IS_MAC:
        phone_push(title, message, url or PHONE_URL)
        return
    script = f"display notification {applescript_str(message)} with title {applescript_str(title)}"
    subprocess.run(["osascript", "-e", script], check=False)


# ---------- daily alert ----------

def recent_emails(hours=24):
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    with db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM emails WHERE is_job_related = 1 AND received_at >= ? ORDER BY received_at DESC",
            (since,),
        )]


def push_daily_alert(url, max_lines=6):
    """Daily phone push: job updates received today and interviews scheduled today (skipped when neither)."""
    now = datetime.now().astimezone()
    today = now.date().isoformat()
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()
    with db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM emails WHERE is_job_related = 1 AND category != 'not_relevant' AND received_at >= ? "
            "ORDER BY received_at DESC", (midnight,))]
        interviews = [dict(r) for r in conn.execute(
            "SELECT company, sender, interview_at FROM emails WHERE is_job_related = 1 "
            "AND category = 'interview' AND substr(interview_at, 1, 10) = ? ORDER BY interview_at", (today,))]
    # the same interview often appears in several emails (invite, reminder): one line per company + time
    seen, todays = set(), []
    for i in interviews:
        key = ((i["company"] or i["sender"]).lower(), i["interview_at"])
        if key not in seen:
            seen.add(key)
            todays.append(i)
    if not rows and not todays:
        print("Daily alert: no job updates or interviews today, nothing pushed", flush=True)
        return
    lines = [f"🗓 {i['interview_at'][11:16]} interview: {i['company'] or i['sender']}" for i in todays]
    lines += [f"• {CATEGORY_NAMES[r['category']]}: {r['company'] or r['sender']}" for r in rows[:max_lines]]
    if len(rows) > max_lines:
        lines.append(f"…and {len(rows) - max_lines} more")
    parts = []
    if todays:
        parts.append(f"{len(todays)} interview{'s' if len(todays) > 1 else ''} today")
    if rows:
        parts.append(f"{len(rows)} new update{'s' if len(rows) > 1 else ''}")
    phone_push("💼 " + " · ".join(parts), "\n".join(lines), url)


def show_daily_alert(url, max_lines=10):
    """Pop up a window listing the last 24 hours of job emails."""
    if not IS_MAC:
        return push_daily_alert(f"{PHONE_URL or url}")
    rows = recent_emails()
    if rows:
        counts = {}
        for r in rows:
            counts[r["category"]] = counts.get(r["category"], 0) + 1
        head = ", ".join(f"{n} {CATEGORY_NAMES[c].lower()}" for c, n in counts.items())
        lines = [f"• {CATEGORY_NAMES[r['category']]} — {r['company'] or r['sender']}: {r['summary']}"
                 for r in rows[:max_lines]]
        if len(rows) > max_lines:
            lines.append(f"…and {len(rows) - max_lines} more")
        text = f"{len(rows)} job email{'s' if len(rows) > 1 else ''}: {head}\n\n" + "\n".join(lines)
    else:
        text = "No new job emails in the last 24 hours."
    script = (f"display dialog {applescript_str(text)} with title {applescript_str('Job emails — last 24 hours')} "
              'buttons {"Close", "Open dashboard"} default button "Open dashboard"')
    out = subprocess.run(["osascript", "-e", "activate", "-e", script], capture_output=True, text=True)
    if "Open dashboard" in out.stdout:
        webbrowser.open(f"{url}/?view=recent")


def daily_alert_loop(at, url):
    hour, minute = map(int, at.split(":"))
    if not DAILY_ALERT_STATE.exists() and (datetime.now().hour, datetime.now().minute) >= (hour, minute):
        DAILY_ALERT_STATE.write_text(datetime.now().date().isoformat())  # first start after today's time: begin tomorrow
    while True:
        now = datetime.now()
        today = now.date().isoformat()
        last = DAILY_ALERT_STATE.read_text().strip() if DAILY_ALERT_STATE.exists() else ""
        # ">=" rather than "==" so an alert missed while the Mac slept shows on wake.
        if (now.hour, now.minute) >= (hour, minute) and last != today:
            DAILY_ALERT_STATE.write_text(today)
            threading.Thread(target=show_daily_alert, args=(url,), daemon=True).start()
        time.sleep(30)


def backfill_interview_times(svc, client, companies):
    """Pull interview times out of interview emails sorted before the calendar existed."""
    with db() as conn:
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM emails WHERE category = 'interview' AND is_job_related = 1 AND interview_at IS NULL"
        )]
    for msg_id in ids:
        result = classify(client, fetch_message(svc, msg_id), companies) or {}
        with db() as conn:
            conn.execute(
                "UPDATE emails SET interview_at = ?, interview_details = ? WHERE id = ?",
                (result.get("interview_at", ""), result.get("interview_details", ""), msg_id),
            )
    if ids:
        print(f"  looked for interview times in {len(ids)} earlier emails")


def push_updates(updates):
    """Phone push for each new job update; a burst (e.g. after downtime) becomes one combined push."""
    if IS_MAC or not updates:
        return
    if len(updates) > 3:
        lines = [f"• {CATEGORY_NAMES[r['category']]}: {r['company'] or e['sender']}" for r, e in updates[:6]]
        if len(updates) > 6:
            lines.append(f"…and {len(updates) - 6} more")
        return phone_push(f"💼 {len(updates)} new job updates", "\n".join(lines), PHONE_URL)
    for r, e in updates:
        title = f"💼 {CATEGORY_NAMES[r['category']]}: {r['company'] or e['sender']}"
        msg = r["summary"]
        if r["category"] == "interview" and r.get("interview_at"):
            msg = f"{r['interview_at'].replace('T', ' ')} — {msg}"
        phone_push(title, msg, PHONE_URL)


def run_once(days):
    svc = gmail_service()
    labels = ensure_labels(svc)
    backfill_company_labels(svc, labels)
    client = anthropic.Anthropic()
    companies = known_companies()
    backfill_interview_times(svc, client, companies)

    seen = seen_ids()
    new_ids = [i for i in list_new_message_ids(svc, days) if i not in seen]
    print(f"[{datetime.now():%H:%M:%S}] {len(new_ids)} new candidate emails")

    updates = []  # new job updates this run, pushed to the phone at the end
    for msg_id in new_ids:
        email = fetch_message(svc, msg_id)
        try:
            result = classify(client, email, companies)
        except anthropic.RateLimitError:
            print("  rate limited; will retry the rest next run")
            break
        except anthropic.APIStatusError as e:
            print(f"  Claude error on {email['subject']!r}: {e.status_code}; will retry next run")
            continue
        if result is None:
            result = {"is_job_related": False, "category": "under_review", "company": "",
                      "role": "", "summary": "Not classified (declined by model)", "next_step": "",
                      "interview_at": "", "interview_details": ""}

        if result["is_job_related"]:
            label = CATEGORIES[result["category"]]
            add = [label_id(svc, "Jobs", labels), label_id(svc, label, labels)]
            if result["company"]:
                add.append(label_id(svc, company_label(result["company"]), labels))
                if result["company"] not in companies:
                    companies.append(result["company"])
            svc.users().messages().modify(userId="me", id=msg_id, body={"addLabelIds": add}).execute()
            print(f"  {label:20} {result['company'] or '?'} — {email['subject']}")
            if result["category"] != "not_relevant":
                updates.append((result, email))
            if result["category"] == "interview" and IS_MAC:
                when = result["interview_at"].replace("T", " ")
                notify(f"Interview: {result['company'] or 'new'}", f"{when} — {result['summary']}" if when else result["summary"])

        save({
            **{k: email[k] for k in ("id", "thread_id", "received_at", "sender", "subject")},
            **result,
            "is_job_related": int(result["is_job_related"]),
            "processed_at": datetime.now(timezone.utc).isoformat(),
        })
        if result["is_job_related"] and result["company"]:
            mark_company_labeled(msg_id)
    push_updates(updates)


def poll_loop(interval_min, days):
    while True:
        with state_lock:
            state.update(running=True, error=None)
        try:
            run_once(days)
            with state_lock:
                state.update(google_ok=True, error_detail=None, error_since=None)
        except Exception as e:  # keep the loop (and dashboard) alive; surface the error in the UI
            print(f"Run failed: {e!r}")
            with state_lock:
                state.update(error=friendly_error(e), error_detail=repr(e))
                state["error_since"] = state["error_since"] or time.time()
                if isinstance(e, RefreshError) or getattr(getattr(e, "resp", None), "status", 0) in (401, 403):
                    state["google_ok"] = False
        warn_if_expiring()
        try:
            sync_flights()
        except Exception as e:  # flights are extra; don't stop the job sorting over them
            print(f"Flight sync failed: {e!r}")
        sync_calendar()
        try:
            sync_briefs()
        except Exception as e:  # briefs are extra too
            print(f"Company briefs failed: {e!r}")
        now = time.time()
        with state_lock:
            state.update(running=False, last_run=now, next_run=now + interval_min * 60)
        run_now.wait(timeout=interval_min * 60)
        run_now.clear()


# ---------- company briefs ----------

BRIEF_PROMPT = """You prepare a job seeker for an interview. Use web search to research the company \
(official site, LinkedIn, recent news, the job posting if you can find it), then write a short, factual \
brief. Use plain, everyday words. If something can't be found, leave that field empty rather than guess.

- about: 2-3 sentences on what the company does and who its customers are.
- product: one sentence on the main product or service.
- industry, headquarters, size (rough headcount), founded (year), website (URL), stage (e.g. public, \
Series C, acquired by X).
- news: up to 3 short recent items (funding, launches, layoffs, acquisitions), newest first, each with a month/year.
- roles: one entry per role listed in the request. role = the role's name; if the emails don't name it, \
give your best short guess (based on the context and the kinds of roles the candidate applies for) \
followed by " (guessed)". summary = 2-3 sentences on what the job likely \
involves day to day; stack = likely tools/technologies (from the posting if found, otherwise the \
company's known stack); talking_points = 2-3 things worth bringing up or asking about in the interview."""

BRIEF_SCHEMA = {
    "type": "object",
    "properties": {
        "about": {"type": "string"},
        "product": {"type": "string"},
        "industry": {"type": "string"},
        "headquarters": {"type": "string"},
        "size": {"type": "string"},
        "founded": {"type": "string"},
        "website": {"type": "string"},
        "stage": {"type": "string"},
        "news": {"type": "array", "items": {"type": "string"}},
        "roles": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "role": {"type": "string"},
                "summary": {"type": "string"},
                "stack": {"type": "array", "items": {"type": "string"}},
                "talking_points": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["role", "summary", "stack", "talking_points"],
            "additionalProperties": False,
        }},
    },
    "required": ["about", "product", "industry", "headquarters", "size", "founded", "website", "stage", "news", "roles"],
    "additionalProperties": False,
}
BRIEF_MAX_AGE_DAYS = 30  # refresh a company's brief after this long (news goes stale)


def interview_companies():
    """{company: {"roles": [...], "context": [...]}} for every company that sent an interview email."""
    out = {}
    with db() as conn:
        rows = conn.execute(
            "SELECT company, role, summary, interview_details, sender FROM emails "
            "WHERE is_job_related = 1 AND category = 'interview' AND company != '' ORDER BY received_at"
        ).fetchall()
    for r in rows:
        c = out.setdefault(r["company"], {"roles": [], "context": []})
        if r["role"] and r["role"] not in c["roles"]:
            c["roles"].append(r["role"])
        c["context"].append(" | ".join(x for x in (r["sender"], r["summary"], r["interview_details"]) if x))
    for c in out.values():
        if not c["roles"]:
            c["roles"] = ["(role not named in the emails — infer it from the context)"]
    return out


def applied_roles(limit=8):
    """The candidate's most common role titles, a hint for interviews whose emails don't name the role."""
    with db() as conn:
        return [r["role"] for r in conn.execute(
            "SELECT role, COUNT(*) n FROM emails WHERE is_job_related = 1 AND role != '' "
            "GROUP BY role ORDER BY n DESC LIMIT ?", (limit,))]


def write_brief(client, company, info):
    messages = [{"role": "user", "content": (
        f"Company: {company}\nRoles: {'; '.join(info['roles'])}\n"
        f"Roles the candidate applies for in general: {', '.join(applied_roles()) or '(unknown)'}\n\n"
        "What the interview emails say (for context and to tell which company this is):\n- "
        + "\n- ".join(info["context"][-8:])
    )}]
    for _ in range(4):  # web search can pause a long turn; continue it
        response = client.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": "medium", "format": {"type": "json_schema", "schema": BRIEF_SCHEMA}},
            tools=[{"type": "web_search_20260209", "name": "web_search", "max_uses": 6}],
            system=BRIEF_PROMPT,
            messages=messages,
        )
        if response.stop_reason != "pause_turn":
            break
        messages.append({"role": "assistant", "content": response.content})
    if response.stop_reason in ("refusal", "pause_turn", "max_tokens"):
        return None
    text = [b.text for b in response.content if b.type == "text"]
    return json.loads(text[-1]) if text else None


def sync_briefs():
    """Write a company + role brief for each company you have an interview with (new, new role, or stale)."""
    companies = interview_companies()
    with db() as conn:
        have = {r["company"]: r for r in conn.execute("SELECT company, roles_key, updated_at FROM company_briefs")}
    stale = (datetime.now(timezone.utc) - timedelta(days=BRIEF_MAX_AGE_DAYS)).isoformat()
    todo = [(c, info) for c, info in companies.items()
            if c not in have or have[c]["roles_key"] != json.dumps(sorted(info["roles"]))
            or (have[c]["updated_at"] or "") < stale]
    if not todo:
        return
    client = anthropic.Anthropic()
    for company, info in todo:
        try:
            brief = write_brief(client, company, info)
        except anthropic.RateLimitError:
            print("  rate limited writing briefs; will retry next run")
            return
        except (anthropic.APIStatusError, json.JSONDecodeError) as e:
            print(f"  couldn't write a brief for {company}: {e!r}")
            continue
        if brief is None:
            continue
        with db() as conn:
            conn.execute("INSERT OR REPLACE INTO company_briefs VALUES (?, ?, ?, ?)",
                         (company, json.dumps(brief), json.dumps(sorted(info["roles"])),
                          datetime.now(timezone.utc).isoformat()))
        print(f"  wrote company brief: {company}")


# ---------- job search ----------
# Every hour the app reads free public job sources and keeps the openings that suit job_search.json:
# company career boards (job_boards.txt), SecretHunter's index of Israeli jobs, and the job alerts
# LinkedIn emails you. No AI is used, so it costs nothing. It's off until job_search.json exists.
# Matches are kept apart from `emails`: they aren't applications, so they stay out of the pipeline.

SEARCH_PATH = ROOT / "job_search.json"
BOARDS_PATH = ROOT / "job_boards.txt"
MATCH_REPEAT_DAYS = 60  # the same role at the same company isn't reported again within this time
APPLIED_SKIP_DAYS = 180  # companies that emailed about an application this recently are skipped
INDEX_DAYS = 14  # how far back to look in SecretHunter's index
INDEX_EVERY = 6 * 3600  # its index is large and updated daily, so read it a few times a day
ALERT_QUERY = "from:jobalerts-noreply@linkedin.com"
SECRET_HUNTER = "https://secrethunter.io/sitemap.xml"

last_index_read = 0


def norm_name(s):
    return " ".join(re.sub(r"[\W_]+", " ", (s or "").lower()).split())


def company_key(s):
    """The same key for "Acme Labs", "acmelabs" and "Acme Labs Ltd."."""
    return re.sub(r"\b(inc|ltd|llc|gmbh)\b", "", norm_name(s)).replace(" ", "")


def has_term(term, text):
    """Whole words only, so "sre" isn't found in "presrelease" and "go" isn't found in "google"."""
    return re.search(rf"(?<!\w){re.escape(term)}(?!\w)", text, re.I) is not None


def web_get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "JobMail/1.0", "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=40) as r:
        body = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
    return body.decode("utf-8", errors="replace")


def load_search():
    """The settings in job_search.json, checked so that a typo gives a clear message."""
    want = json.loads(SEARCH_PATH.read_text(encoding="utf-8"))
    for key in ("titles", "skip_titles", "places", "skills", "flag"):
        if not isinstance(want.setdefault(key, []), list) or not all(isinstance(x, str) for x in want[key]):
            raise ValueError(f"{SEARCH_PATH.name}: \"{key}\" must be a list of words in quotes")
    if not want["titles"]:
        raise ValueError(f"{SEARCH_PATH.name}: \"titles\" is empty")
    want["min_skills"] = int(want.get("min_skills", 3))
    want["on_site"] = bool(want.get("on_site", False))
    return want


def title_fits(want, title):
    title = title.replace("-", " ")
    return any(has_term(t, title) for t in want["titles"]) and not any(has_term(t, title) for t in want["skip_titles"])


def place_fits(want, place, work_mode):
    """True for a wanted place. A listing that only says "Israel" or "remote" counts too."""
    name = norm_name(place)
    if not want["places"] or any(has_term(norm_name(p), name) for p in want["places"]):
        return True
    only_country = re.sub(r"\b(israel|il|remote|hybrid)\b", "", name).strip() == ""
    return only_country and (name != "" or work_mode == "Remote")


def guess_work_mode(text):
    """Hybrid, Remote or On-site if the listing says so in words, otherwise ""."""
    if re.search(r"\bhybrid\b", text, re.I):
        return "Hybrid"
    if re.search(r"\b(fully|100%|work(ing)?) remote(ly)?\b|\bremote[- ](first|position|role|work)\b|\bwork from home\b", text, re.I):
        return "Remote"
    if re.search(r"\b(fully|100%) on-?site\b|\b(5|five) days (a week )?(in|from|at) (the|our) office\b|\bon-?site (position|role|job)\b", text, re.I):
        return "On-site"
    return ""


def parse_board(line):
    """One line of job_boards.txt: "greenhouse <board>" or "comeet <name>/<id>"."""
    kind, _, name = line.partition(" ")
    name = name.strip()
    if (kind, bool(re.fullmatch(r"[\w-]+", name))) == ("greenhouse", True) or \
            (kind, bool(re.fullmatch(r"[\w.-]+/[\w.]+", name))) == ("comeet", True):
        return kind, name
    raise ValueError(f"{BOARDS_PATH.name}: can't read the line {line!r}")


def read_greenhouse(board, want, seen):
    """New listings with a fitting title and place, with their text. Only those are opened."""
    base = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs"
    for job in json.loads(web_get(base))["jobs"]:
        key, place = str(job["id"]), (job.get("location") or {}).get("name", "")
        if key in seen or not title_fits(want, job["title"]) or not place_fits(want, place, ""):
            continue
        text = _html_to_text(html.unescape(json.loads(web_get(f"{base}/{key}")).get("content") or ""))
        yield {"key": key, "company": (job.get("company_name") or board).strip(), "role": job["title"].strip(),
               "location": place, "work_mode": guess_work_mode(f"{place}\n{text}"), "url": job["absolute_url"],
               "posted": (job.get("first_published") or "")[:10], "text": text}


def read_comeet(name, want, seen):
    page, marker = web_get(f"https://www.comeet.com/jobs/{name}"), "COMPANY_POSITIONS_DATA = "
    if marker not in page:
        raise ValueError("no job list on the page")
    for job in json.JSONDecoder().raw_decode(page, page.index(marker) + len(marker))[0]:
        loc = job.get("location") or {}
        place = loc.get("city") or loc.get("name") or ""
        mode = job.get("workplace_type") or ""
        if job["uid"] in seen or loc.get("country") not in ("IL", None, "") \
                or not title_fits(want, job["name"]) or not place_fits(want, place, mode):
            continue
        details = (job.get("custom_fields") or {}).get("details") or []
        text = "\n".join(_html_to_text(d.get("value") or "") for d in details)
        yield {"key": job["uid"], "company": job.get("company_name") or name.split("/")[0], "role": job["name"].strip(),
               "location": place, "work_mode": mode, "url": job["url_comeet_hosted_page"],
               "posted": "", "text": text}


def title_from_slug(slug):
    words = unquote(slug).replace("-", " ").split()
    fixed = {"devops": "DevOps", "sre": "SRE", "ai": "AI", "ci": "CI", "cd": "CD", "ml": "ML", "llm": "LLM", "tlv": "TLV", "it": "IT",
             "aws": "AWS", "gcp": "GCP", "mlops": "MLOps", "and": "and", "of": "of"}
    return " ".join(fixed.get(w.lower(), w.capitalize()) for w in words)


def open_listing(company, number):
    """The full listing from the company's own public board, given SecretHunter's id for it. None if it isn't there."""
    def get(url):
        try:
            return json.loads(web_get(url))
        except urllib.error.HTTPError as e:
            if e.code in (400, 401, 403, 404, 410):  # not that company's board; anything else is tried again later
                return None
            raise

    name = company.replace("-", " ").title().replace("dotcom", ".com")
    if re.fullmatch(r"744\d{12}", number):  # SmartRecruiters
        job = get(f"https://api.smartrecruiters.com/v1/companies/{company.replace('-', '')}/postings/{number}")
        if job:
            loc, sections = job.get("location") or {}, (job.get("jobAd") or {}).get("sections") or {}
            text = "\n".join(_html_to_text(x.get("text") or "") for x in sections.values())
            mode = "Remote" if loc.get("remote") else "Hybrid" if loc.get("hybrid") else guess_work_mode(text)
            return {"company": (job.get("company") or {}).get("name") or name, "role": job["name"], "location": loc.get("city") or "",
                    "work_mode": mode, "url": job.get("postingUrl") or f"https://jobs.smartrecruiters.com/{company.replace('-', '')}/{number}",
                    "posted": (job.get("releasedDate") or "")[:10], "text": text}
    elif number.isdigit():  # Greenhouse
        job = get(f"https://boards-api.greenhouse.io/v1/boards/{company}/jobs/{number}")
        if job:
            place, text = (job.get("location") or {}).get("name", ""), _html_to_text(html.unescape(job.get("content") or ""))
            return {"company": job.get("company_name") or name, "role": job["title"], "location": place,
                    "work_mode": guess_work_mode(f"{place}\n{text}"), "url": job["absolute_url"],
                    "posted": (job.get("first_published") or "")[:10], "text": text}
    else:  # a long id with dashes: Lever or Ashby
        modes = {"hybrid": "Hybrid", "remote": "Remote", "onsite": "On-site"}
        job = get(f"https://api.lever.co/v0/postings/{company}/{number}")
        if job:
            text = "\n".join([job.get("descriptionPlain") or "", *(f"{x.get('text')}\n{_html_to_text(x.get('content') or '')}"
                                                                  for x in job.get("lists") or []), job.get("additionalPlain") or ""])
            return {"company": name, "role": job["text"], "location": (job.get("categories") or {}).get("location") or "",
                    "work_mode": modes.get((job.get("workplaceType") or "").replace("-", "").lower()) or guess_work_mode(text),
                    "url": job["hostedUrl"], "posted": "", "text": text}
        for board in dict.fromkeys((company, company.replace("dotcom", ".com"), f"{company}-careers")):  # usual Ashby names
            jobs = (get(f"https://api.ashbyhq.com/posting-api/job-board/{board}") or {}).get("jobs") or []
            job = next((x for x in jobs if x.get("id") == number), None)
            if not job:
                continue
            text = job.get("descriptionPlain") or ""
            return {"company": name, "role": job["title"], "location": job.get("location") or "",
                    "work_mode": modes.get((job.get("workplaceType") or "").lower()) or guess_work_mode(text),
                    "url": job["jobUrl"], "posted": (job.get("publishedAt") or "")[:10], "text": text}
    return None


def read_secret_hunter(want, seen):
    """New DevOps-like titles in SecretHunter's public index of job pages. The index holds no text or place,
    so listings that name a company's own board are opened there. The rest stay as titles only."""
    since = (datetime.now() - timedelta(days=INDEX_DAYS)).strftime("%Y-%m-%d")
    pages = re.findall(r"<loc>([^<]+)</loc>", web_get(SECRET_HUNTER))
    for page in (html.unescape(p) for p in pages if "type=jobs" in p):
        if not page.startswith("https://secrethunter.io/"):
            continue
        for url, day in re.findall(r"<loc>(https://secrethunter\.io/jobs/[^<?]+)</loc>\s*<lastmod>([\d-]{10})", web_get(page)):
            source_id, _, slug = url.removeprefix("https://secrethunter.io/jobs/").partition("/")
            number = re.search(r"-(\d{7,})$", source_id)  # the id on the company's own board, or on LinkedIn
            key = number.group(1) if number else source_id
            if day < since or key in seen or not title_fits(want, unquote(slug)):
                continue
            at = re.search(r"-at-(.+)-\d{7,}$", source_id)
            named = at or re.match(r"(.+?)-(?:\d{7,}|[0-9a-f]{8}-[0-9a-f-]{27})$", source_id)
            company = named.group(1) if named else ""
            full = None
            if company and not at:  # with "-at-" the number is LinkedIn's, and LinkedIn isn't read
                try:
                    full = open_listing(company, source_id[len(company) + 1:])
                except Exception as e:  # left out of listings_seen, so the next read tries again
                    print(f"  couldn't open {source_id}: {e!r}", flush=True)
                    continue
            yield {"company": company.replace("-", " ").title(), "role": title_from_slug(slug), "location": "", "work_mode": "",
                   "url": html.unescape(url), "posted": "", "text": None, **(full or {}), "key": key}


def parse_alert(text):
    """Jobs in the text of a LinkedIn job alert: title, company and place, then a link with the job's number."""
    lines = [l.strip() for l in text.splitlines()]
    for n, line in enumerate(lines):
        link = re.search(r"linkedin\.com/(?:comm/)?jobs/view/(?:[^/?\s]*-)?(\d+)", line)
        if not link:
            continue
        above = []
        for l in reversed(lines[:n]):
            if re.search(r"linkedin\.com/|^[-=_]{5,}$", l):  # the previous job, or a line between jobs
                break
            if l:
                above.insert(0, l)
            elif len(above) >= 3:
                break
        # Extra lines such as "Actively recruiting" come after the place, so the first three count.
        if len(above) >= 3:
            title, company, place = above[:3]
            mode = re.search(r"\((hybrid|remote|on-site)\)", place, re.I)
            yield {"key": link.group(1), "company": company, "role": title,
                   "location": re.sub(r"\s*\((hybrid|remote|on-site)\)", "", place, flags=re.I),
                   "work_mode": mode.group(1).capitalize() if mode else "",
                   "url": f"https://www.linkedin.com/jobs/view/{link.group(1)}/", "posted": "", "text": None}


def plain_text(payload):
    """The text/plain part of an email, uncut."""
    if payload.get("mimeType") == "text/plain" and payload.get("body", {}).get("data"):
        return _decode(payload["body"]["data"])
    return "\n".join(filter(None, map(plain_text, payload.get("parts", []))))


def read_linkedin_alerts(want, seen):
    svc = gmail_service()
    with db() as conn:
        done = {r["id"] for r in conn.execute("SELECT id FROM alert_emails")}
    for msg_id in list_new_message_ids(svc, 7, ALERT_QUERY):
        if msg_id in done:
            continue
        msg = svc.users().messages().get(userId="me", id=msg_id, format="full").execute()
        jobs = list(parse_alert(plain_text(msg["payload"])))
        if not jobs:
            print(f"  no jobs found in LinkedIn alert {msg_id}; its layout may have changed", flush=True)
        for job in jobs:
            if job["key"] not in seen and title_fits(want, job["role"]) and place_fits(want, job["location"], job["work_mode"]):
                yield job
        with db() as conn:
            conn.execute("INSERT OR IGNORE INTO alert_emails VALUES (?, ?)", (msg_id, len(jobs)))


def judge(want, job):
    """Fill in score, why and gap from the listing's words. None if it doesn't fit."""
    if job["work_mode"] == "On-site" and not want["on_site"]:
        return None
    if job["location"] and not place_fits(want, job["location"], job["work_mode"]):
        return None
    gaps = []
    if job["text"] is None:  # only a title, no listing text to compare with
        score, why = None, "The title fits. Open the listing to check the requirements."
    else:
        found = [s for s in want["skills"] if has_term(s, job["text"])]
        if len(found) < want["min_skills"]:
            return None
        score = round(100 * len(found) / len(want["skills"])) if want["skills"] else None
        why = f"Mentions {', '.join(found)}."
        flagged = [f for f in want["flag"] if has_term(f, job["text"])]
        if flagged:
            gaps.append(f"Also asks for {', '.join(flagged)}.")
    unknown = [n for n, v in (("place", job["location"]), ("work mode", job["work_mode"])) if not v]
    if unknown:
        gaps.append(f"Check the {' and '.join(unknown)}.")
    return {**job, "score": score, "why": why, "gap": " ".join(gaps), "gaming_note": ""}


def recent_applications():
    """{company: [(role, category), ...]} for companies that emailed about an application recently."""
    since = (datetime.now(timezone.utc) - timedelta(days=APPLIED_SKIP_DAYS)).isoformat()
    out = {}
    with db() as conn:
        for r in conn.execute("SELECT company, role, category FROM emails WHERE is_job_related = 1 AND company != '' "
                              "AND received_at >= ? ORDER BY received_at DESC", (since,)):
            out.setdefault(company_key(r["company"]), []).append((r["role"] or "", r["category"]))
    return out


def save_match(match):
    """Save a match unless you were already shown it. True if it's new."""
    company, role = company_key(match["company"]), norm_name(match["role"])
    if not re.match(r"https?://[^\s/]+", match["url"]):
        return False
    since = (datetime.now(timezone.utc) - timedelta(days=MATCH_REPEAT_DAYS)).isoformat()
    with db() as conn:
        for m in conn.execute("SELECT company, role FROM matches WHERE found_at >= ?", (since,)):
            if company and (company_key(m["company"]), norm_name(m["role"])) == (company, role):
                return False
        return bool(conn.execute(
            """INSERT OR IGNORE INTO matches (id, found_at, company, role, location, work_mode, url,
                posted, score, why, gap, gaming_note, source)
               VALUES (:key, :found_at, :company, :role, :location, :work_mode, :url,
                :posted, :score, :why, :gap, :gaming_note, :source)""",
            {**match, "found_at": datetime.now(timezone.utc).isoformat()}).rowcount)


def applied_for(match, applied):
    """True if you applied for this role. "DevOps Engineer" and "Senior DevOps Engineer" count as the same role."""
    before = applied.get(company_key(match["company"]), []) if match["company"] else []
    named, role = [norm_name(r) for r, _ in before if r], norm_name(match["role"])
    # An application that doesn't name its role could be for any.
    return bool(before) and (not named or any(f" {r} " in f" {role} " or f" {role} " in f" {r} " for r in named))


def title_only(match):
    """True when nothing but the title is known. These are listed last and send no notification."""
    return match["score"] is None and not match["location"]


def notify_matches(matches):
    """One notification per match, or a combined one when several arrive together."""
    url = PHONE_URL and PHONE_URL.replace("view=recent", "view=matches")
    names = [f"{m['company']}: {m['role']}" if m["company"] else m["role"] for m in matches]
    if len(matches) > 3:
        lines = [f"• {n}" for n in names[:6]]
        if len(matches) > 6:
            lines.append(f"…and {len(matches) - 6} more")
        return notify(f"🔎 {len(matches)} new job matches", "\n".join(lines), url)
    for m, name in zip(matches, names):
        notify(f"🔎 {name}", " · ".join(filter(None, (m["location"], m["work_mode"], m["why"]))), url)


SOURCE_NAMES = {read_greenhouse: "Greenhouse", read_comeet: "Comeet", read_linkedin_alerts: "LinkedIn", read_secret_hunter: "SecretHunter"}


def run_job_search():
    """Read every source once. A source that fails is reported and doesn't stop the others."""
    global last_index_read
    want, applied = load_search(), recent_applications()
    with db() as conn:
        seen = {r["id"] for r in conn.execute("SELECT id FROM listings_seen")}
    lines = BOARDS_PATH.read_text(encoding="utf-8").splitlines() if BOARDS_PATH.exists() else []
    boards = [parse_board(l.strip()) for l in lines if l.strip() and not l.lstrip().startswith("#")]
    # Boards first: they give the full listing, and the index then skips the ones already read.
    sources = [(f"{kind} {name}", {"greenhouse": read_greenhouse, "comeet": read_comeet}[kind], (name,)) for kind, name in boards]
    sources.append(("LinkedIn alerts", read_linkedin_alerts, ()))
    if time.time() - last_index_read >= INDEX_EVERY:
        sources.append(("SecretHunter", read_secret_hunter, ()))

    kept, failed = [], []
    for name, read, args in sources:
        try:
            for job in read(*args, want, seen):
                match = judge(want, job)
                if match and save_match({**match, "source": SOURCE_NAMES[read]}):
                    kept.append(match)
                seen.add(job["key"])
                with db() as conn:
                    conn.execute("INSERT OR IGNORE INTO listings_seen VALUES (?, ?)",
                                 (job["key"], datetime.now(timezone.utc).isoformat()))
            if read is read_secret_hunter:
                last_index_read = time.time()
        except Exception as e:  # a site that is down or changed its layout
            failed.append(name)
            print(f"  couldn't read {name}: {e!r}", flush=True)
    error = f"Couldn't read {len(failed)} of {len(sources)} sources: {', '.join(failed[:5])}{'…' if len(failed) > 5 else ''}" if failed else None
    with db() as conn:
        conn.execute("INSERT INTO search_runs (ran_at, found, error) VALUES (?, ?, ?)",
                     (datetime.now(timezone.utc).isoformat(), len(kept), error))
    print(f"[{datetime.now():%H:%M:%S}] job search: {len(kept)} new matches from {len(sources) - len(failed)} sources", flush=True)
    known = [m for m in kept if not title_only(m) and not applied_for(m, applied)]
    if known:
        notify_matches(known)
    return kept


def next_search_at():
    """When the next search is due, counted from the last one so that a restart doesn't search again."""
    try:
        minutes = max(int(os.environ.get("JOB_SEARCH_INTERVAL") or 60), 30)
    except ValueError:
        minutes = 60
    with db() as conn:
        last = conn.execute("SELECT MAX(ran_at) FROM search_runs").fetchone()[0]
    return datetime.fromisoformat(last).timestamp() + minutes * 60 if last else 0


def job_search_loop():
    """Its own thread, so a slow site or an expired Google sign-in doesn't hold up the email sorting."""
    while True:
        try:
            if SEARCH_PATH.exists() and time.time() >= next_search_at():
                run_job_search()
        except Exception as e:  # e.g. a typo in the settings: show it on the Matches tab, try again next hour
            print(f"Job search failed: {e!r}", flush=True)
            with db() as conn:
                conn.execute("INSERT INTO search_runs (ran_at, found, error) VALUES (?, 0, ?)",
                             (datetime.now(timezone.utc).isoformat(), f"Job search failed: {e}"))
        time.sleep(60)


def job_search_data():
    with db() as conn:
        matches = [dict(r) for r in conn.execute(
            "SELECT * FROM matches WHERE dismissed = 0 ORDER BY score IS NULL AND location = '', substr(found_at, 1, 10) DESC, score DESC, found_at DESC LIMIT 200")]
        last = conn.execute("SELECT ran_at, error FROM search_runs ORDER BY ran_at DESC LIMIT 1").fetchone()
    return matches, {"on": SEARCH_PATH.exists(), "last_run": last and last["ran_at"], "error": last and last["error"]}


# ---------- dashboard ----------

def dashboard_data():
    with db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM emails WHERE is_job_related = 1 ORDER BY received_at DESC"
        )]
        flights = [dict(r) for r in conn.execute("SELECT * FROM flights WHERE depart_at != ''")]
        briefs = {r["company"]: {**json.loads(r["brief"]), "updated_at": r["updated_at"]}
                  for r in conn.execute("SELECT * FROM company_briefs")}
    with state_lock:
        s = dict(state)
    matches, search = job_search_data()
    return {"state": s, "emails": rows, "events": s.pop("events"), "flights": flights, "briefs": briefs,
            "matches": matches, "search": search}


def lan_ip():
    # The address other devices reach this Mac on (no packet is actually sent).
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("192.168.0.1", 80))
        return s.getsockname()[0]


def publish_local_name(name, port):
    """Announce <name>.local on the network (Bonjour on macOS, Avahi on Linux) so other devices can open it."""
    if IS_MAC:
        cmd = ["dns-sd", "-P", "Job Applications", "_http._tcp", "local", str(port), f"{name}.local", lan_ip()]
    elif shutil.which("avahi-publish"):
        cmd = ["avahi-publish", "-a", "-R", f"{name}.local", lan_ip()]
    else:
        print("Install avahi-utils to publish a .local name")
        return
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    atexit.register(proc.terminate)


# ---------- sign-in pages ----------

PAGE_TEMPLATE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{{title}} · JobMail</title>
<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@400;500;600;700&family=JetBrains+Mono:wght@400;600&display=swap" rel="stylesheet">
<style>
  :root { color-scheme: dark; --bg:#05070d; --panel:rgba(16,24,40,.72); --text:#e6f1ff; --muted:#7d8ba6;
          --border:rgba(110,180,255,.16); --accent:#38e8ff; --interview:#2effb0; --declined:#ff3d8b; --tone:var(--{{tone}}); }
  * { box-sizing:border-box; }
  body { margin:0; min-height:100vh; display:grid; place-items:center; padding:24px 16px; color:var(--text);
         font:15px/1.55 "Space Grotesk",system-ui,sans-serif; background:
         radial-gradient(700px 400px at 50% -10%, color-mix(in srgb, var(--tone) 18%, transparent), transparent 70%),
         linear-gradient(rgba(110,180,255,.045) 1px,transparent 1px) 0 0/40px 40px,
         linear-gradient(90deg,rgba(110,180,255,.045) 1px,transparent 1px) 0 0/40px 40px, var(--bg); }
  .card { width:100%; max-width:440px; padding:32px 28px; border:1px solid var(--border); border-radius:20px;
          background:var(--panel); backdrop-filter:blur(14px); -webkit-backdrop-filter:blur(14px); text-align:center;
          box-shadow:0 20px 60px rgba(0,0,0,.45); animation:rise .35s ease-out; }
  @keyframes rise { from { opacity:0; transform:translateY(10px); } }
  .icon { width:64px; height:64px; margin:0 auto 18px; border-radius:50%; display:grid; place-items:center;
          font:700 30px/1 "Space Grotesk"; color:var(--tone); border:2px solid var(--tone);
          box-shadow:0 0 24px color-mix(in srgb, var(--tone) 45%, transparent); animation:pop .45s cubic-bezier(.2,1.6,.4,1); }
  @keyframes pop { from { transform:scale(.4); opacity:0; } }
  h1 { font-size:22px; margin:0 0 8px; letter-spacing:-.01em; }
  .muted { color:var(--muted); margin:0 0 22px; }
  .btn { display:block; width:100%; text-align:center; padding:14px 18px; border:0; border-radius:12px; cursor:pointer; text-decoration:none;
         font:600 16px "Space Grotesk",sans-serif; color:#04121a; background:linear-gradient(90deg,var(--accent),#7dd3fc);
         box-shadow:0 0 18px rgba(56,232,255,.35); }
  .btn.ghost { background:transparent; color:var(--accent); border:1px solid var(--border); box-shadow:none; }
  .btn:disabled { opacity:.45; cursor:default; }
  ol { text-align:left; padding:0; margin:0 0 4px; list-style:none; counter-reset:s; }
  ol li { counter-increment:s; position:relative; padding:0 0 22px 44px; }
  ol li::before { content:counter(s); position:absolute; left:0; top:-2px; width:30px; height:30px; border-radius:50%;
                  display:grid; place-items:center; font:600 14px "JetBrains Mono",monospace; color:var(--accent);
                  border:1px solid var(--border); background:rgba(56,232,255,.08); }
  ol li b { display:block; margin-bottom:8px; }
  .hint { color:var(--muted); font-size:13px; margin:0 0 10px; }
  .row { display:flex; gap:8px; }
  input { flex:1; min-width:0; padding:13px 14px; border-radius:12px; border:1px solid var(--border); background:rgba(5,7,13,.6);
          color:var(--text); font:13px "JetBrains Mono",monospace; }
  input:focus { outline:none; border-color:var(--accent); box-shadow:0 0 0 3px rgba(56,232,255,.15); }
  .row .btn { width:auto; flex:none; padding:13px 16px; font-size:14px; }
  code { font:12px "JetBrains Mono",monospace; color:var(--accent); }
</style></head><body><main class="card">{{body}}</main></body></html>"""

PASTE_STEPS = """<h1 style="margin-bottom:22px">Sign in to Google</h1><ol>
<li><b>Open Google and allow access</b><a class="btn" href="{{auth_url}}" target="_blank" rel="noopener">Open Google sign-in</a></li>
<li><b>Copy the address Google sends you to</b><p class="hint">It's a <code>localhost</code> page that won't load. That's expected.
Copy its full address from the address bar.</p></li>
<li><b>Paste it here</b><form method="post" action="signin" id="f"><div class="row">
<input name="url" id="u" placeholder="http://localhost/?state=…" autocomplete="off" autocapitalize="off" spellcheck="false" required>
<button type="button" class="btn ghost" id="paste" hidden>Paste</button></div>
<p style="margin:12px 0 0"><button class="btn" id="go" disabled>Finish sign-in</button></p></form></li></ol>
<script>
const u=document.getElementById("u"), go=document.getElementById("go"), f=document.getElementById("f"), p=document.getElementById("paste");
const ok=v=>/^http:\\/\\/localhost[^\\s]*code=/.test(v.trim());
u.addEventListener("input",()=>{go.disabled=!ok(u.value); if(ok(u.value)) f.requestSubmit();});
if(navigator.clipboard&&navigator.clipboard.readText){p.hidden=false;
  p.onclick=async()=>{try{u.value=await navigator.clipboard.readText();u.dispatchEvent(new Event("input"))}catch(e){u.focus()}};}
</script>"""



class Handler(BaseHTTPRequestHandler):
    password = ""

    def _authorized(self):
        # This Mac never needs the password; other devices on the network do.
        if not self.password or self.client_address[0] in ("127.0.0.1", "::1"):
            return True
        header = self.headers.get("Authorization", "")
        if header.startswith("Basic "):
            try:
                _, _, given = base64.b64decode(header[6:]).decode().partition(":")
            except ValueError:
                return False
            return hmac.compare_digest(given, self.password)
        return False

    def _deny(self):
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Job Applications"')
        self.end_headers()

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _local(self):
        # Through homedash's /jobs proxy the request comes from 127.0.0.1 but the browser is remote.
        return self.client_address[0] in ("127.0.0.1", "::1") and not self.headers.get("X-Forwarded-For")

    def _page(self, code, title, body_html, tone="accent"):
        page = PAGE_TEMPLATE.replace("{{title}}", html.escape(title)).replace("{{tone}}", tone) \
                            .replace("{{body}}", body_html)
        self._send(code, page.encode(), "text/html; charset=utf-8")

    def _finish_sign_in(self, callback_url):
        try:
            finish_dashboard_sign_in(callback_url)
        except Exception as e:
            msg = str(e) or repr(e)
            if "invalid_grant" in msg or "Mismatching" in type(e).__name__:
                msg = "That sign-in link was already used or has expired."
            return self._page(400, "Sign-in didn't work", f'<div class="icon">!</div><h1>Sign-in didn\'t work</h1>'
                              f'<p class="muted">{html.escape(msg)}</p>'
                              '<a class="btn" href="signin">Try again</a>', tone="declined")
        self._page(200, "Signed in", '<div class="icon">✓</div><h1>You\'re signed in</h1>'
                   '<p class="muted">JobMail is checking your email now. You can close this window.</p>'
                   '<a class="btn ghost" href="./">Open the dashboard</a>'
                   '<script>try{window.opener&&window.opener.postMessage("jobmail-signed-in","*")}catch(e){}'
                   'if(window.opener)setTimeout(()=>window.close(),1500)</script>', tone="interview")

    def do_GET(self):
        if not self._authorized():
            return self._deny()
        parts = urlsplit(self.path)
        path = parts.path
        if path == "/" and "code=" in parts.query and "state=" in parts.query and self._local():
            self._finish_sign_in(LOCAL_URL + self.path)  # Google sending the browser back after sign-in
        elif path == "/" and "error=" in parts.query and self._local():  # pressed Cancel at Google
            self._page(200, "Sign-in cancelled", '<div class="icon">×</div><h1>Sign-in cancelled</h1>'
                       '<p class="muted">Nothing changed. Email sorting stays paused until you sign in.</p>'
                       '<a class="btn" href="signin">Sign in to Google</a>', tone="declined")
        elif path == "/signin":
            auth_url = start_dashboard_sign_in()
            if self._local():
                self.send_response(302)
                self.send_header("Location", auth_url)
                self.end_headers()
            else:  # another device: Google can only send it back to localhost, so have the address pasted here
                self._page(200, "Sign in to Google", PASTE_STEPS.replace("{{auth_url}}", html.escape(auth_url)))
        elif path == "/":
            self._send(200, DASHBOARD_PATH.read_bytes(), "text/html; charset=utf-8")
        elif path == "/api/data":
            self._send(200, json.dumps(dashboard_data()).encode(), "application/json")
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self):
        if not self._authorized():
            return self._deny()
        if self.path == "/api/run":
            run_now.set()
            self._send(202, b"{}", "application/json")
        elif self.path == "/api/matches/dismiss":
            # JSON only: another website can't send that to this address from your browser
            if self.headers.get_content_type() != "application/json":
                return self._send(415, b"send JSON", "text/plain")
            try:
                match = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))["id"]
            except (ValueError, KeyError, TypeError):
                return self._send(400, b"bad request", "text/plain")
            with db() as conn:
                conn.execute("UPDATE matches SET dismissed = 1 WHERE id = ?", (str(match),))
            self._send(200, b"{}", "application/json")
        elif self.path == "/signin":
            from urllib.parse import parse_qs
            length = int(self.headers.get("Content-Length") or 0)
            pasted = parse_qs(self.rfile.read(length).decode()).get("url", [""])[0].strip()
            if not pasted.startswith("http://localhost") or "code=" not in pasted:
                return self._page(400, "Not the right address", '<div class="icon">!</div><h1>Not the right address</h1>'
                                  '<p class="muted">Paste the address that starts with <code>http://localhost</code> '
                                  'and contains <code>code=</code>.</p><a class="btn" href="signin">Start over</a>',
                                  tone="declined")
            self._finish_sign_in(pasted)
        else:
            self._send(404, b"not found", "text/plain")

    def log_message(self, *args):
        pass


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--interval", type=int, default=15, help="minutes between checks (default 15)")
    p.add_argument("--days", type=int, default=30, help="how far back to look in Gmail (default 30)")
    load_env()
    p.add_argument("--port", type=int, default=int(os.environ.get("DASHBOARD_PORT", 8765)))
    p.add_argument("--host", default=os.environ.get("DASHBOARD_HOST", "127.0.0.1"),
                   help="0.0.0.0 to allow other devices on your network")
    p.add_argument("--name", default=os.environ.get("DASHBOARD_NAME", ""),
                   help="publish the dashboard as <name>.local on your network")
    p.add_argument("--no-browser", action="store_true", help="don't open the dashboard on start")
    p.add_argument("--once", action="store_true", help="sort once and exit, no dashboard")
    p.add_argument("--search-once", action="store_true", help="search for new jobs once and exit")
    p.add_argument("--alert-time", default=os.environ.get("DAILY_ALERT_TIME", "09:00"),
                   help='daily "last 24 hours" pop-up, HH:MM (empty to turn off)')
    p.add_argument("--alert-now", action="store_true", help="show the daily pop-up now and exit")
    args = p.parse_args()

    if os.environ.get("ANTHROPIC_API_KEY", "sk-ant-...") == "sk-ant-...":
        raise SystemExit(f"Set ANTHROPIC_API_KEY in {ENV_PATH} — see README.md.")
    init_db()
    if args.alert_now:
        show_daily_alert(f"http://localhost{'' if args.port == 80 else f':{args.port}'}")
        return
    if args.search_once:
        if not SEARCH_PATH.exists():
            raise SystemExit(f"Missing {SEARCH_PATH.name}: copy job_search.example.json and edit it.")
        for m in run_job_search():
            print(f"  {m['company'] or '?'} - {m['role']} ({m['location'] or '?'}, {m['work_mode'] or '?'})\n    {m['url']}")
        return
    if args.once:
        run_once(args.days)
        return

    suffix = "" if args.port == 80 else f":{args.port}"
    global LOCAL_URL, PHONE_URL
    LOCAL_URL = f"http://localhost{suffix}"
    on_lan = args.host != "127.0.0.1"
    PHONE_URL = f"http://{lan_ip()}{suffix}/?view=recent" if on_lan else None
    try:
        google_creds()  # do the OAuth browser flow up front, before going into the background loop
    except SignInNeeded as e:  # keep running; the dashboard has a Sign in button
        print(e)
    state["interval"] = args.interval
    threading.Thread(target=poll_loop, args=(args.interval, args.days), daemon=True).start()
    threading.Thread(target=job_search_loop, daemon=True).start()
    if phone_configured():
        threading.Thread(target=held_pushes_loop, daemon=True).start()

    # Exit cleanly on `kill`/`systemctl stop` so atexit stops the .local announcer too.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    Handler.password = os.environ.get("DASHBOARD_PASSWORD", "")
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    url = LOCAL_URL
    print(f"Dashboard: {url}  (checking Gmail every {args.interval} min)")
    if args.alert_time and (IS_MAC or phone_configured()):
        threading.Thread(target=daily_alert_loop, args=(args.alert_time, url), daemon=True).start()
        print(f"Daily alert at {args.alert_time}")
    if on_lan:
        if args.name:
            publish_local_name(args.name, args.port)
            print(f"On your network: http://{args.name}.local{suffix}")
        print(f"On your network: http://{lan_ip()}{suffix}")
    if not args.no_browser:
        webbrowser.open(url)
    server.serve_forever()


if __name__ == "__main__":
    main()

