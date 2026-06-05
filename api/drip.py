"""coldpitch.mikee.ai — 5-email SOAP-opera drip.

A tiny, dependency-light email drip:

  - SQLite enrollment + sends tracking
  - Each email is a YAML-fronted text file in emails/dayNN.md
  - Sender uses Resend's REST API; never blocks on network errors
  - Idempotent: re-running `process_due` on the same day is a no-op
  - HMAC-signed unsubscribe tokens

Public API:
  init_db()                       — create tables (idempotent)
  enroll(email, source)           — add a contact at day 0 (no-op if exists)
  unsubscribe(email)              — flag a contact as opted-out
  is_unsubscribed(email) -> bool
  process_due(dry_run=False)      — send everything due; returns a summary dict
  make_unsubscribe_token(email)   — HMAC-signed token for the footer link
  verify_unsubscribe_token(email, tok) -> bool

Env vars (loaded by the caller via dotenv):
  RESEND_API_KEY        Resend secret
  RESEND_FROM           e.g. "Mikee <mikee@mikee.ai>"
  RESEND_REPLY_TO       optional, defaults to RESEND_FROM mailbox
  DRIP_DB               sqlite path (default ~/.local/var/lib/coldpitch/drip.sqlite)
  DRIP_SECRET           32+ chars used for HMAC unsubscribe tokens
  DRIP_BASE_URL         https://coldpitch.mikee.ai
  DRIP_MAX_DAY          int (default 8) — cap so accidental future-days don't fire
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html as html_lib
import json
import logging
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

log = logging.getLogger("drip")

# ---------------------------------------------------------------------------
# config

def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def db_path() -> Path:
    p = Path(_env("DRIP_DB",
                  str(Path.home() / ".local/var/lib/coldpitch/drip.sqlite")))
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


MAX_DAY = int(_env("DRIP_MAX_DAY", "8"))
BASE_URL = _env("DRIP_BASE_URL", "https://coldpitch.mikee.ai").rstrip("/")

EMAIL_DIR = Path(__file__).resolve().parent / "emails"


# ---------------------------------------------------------------------------
# DB

SCHEMA = """
CREATE TABLE IF NOT EXISTS enrollments (
    email          TEXT PRIMARY KEY,
    enrolled_at    INTEGER NOT NULL,
    last_day_sent  INTEGER NOT NULL DEFAULT 0,
    unsubscribed   INTEGER NOT NULL DEFAULT 0,
    source         TEXT
);
CREATE TABLE IF NOT EXISTS sends (
    email     TEXT NOT NULL,
    day       INTEGER NOT NULL,
    sent_at   INTEGER NOT NULL,
    resend_id TEXT,
    PRIMARY KEY (email, day)
);
CREATE INDEX IF NOT EXISTS idx_enr_active
    ON enrollments(unsubscribed, enrolled_at);
"""


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(db_path())
    c.row_factory = sqlite3.Row
    return c


def init_db() -> None:
    with _conn() as c:
        c.executescript(SCHEMA)


def enroll(email: str, source: str = "") -> bool:
    """Insert a new enrollment. Returns True if newly added, False if already present."""
    email = (email or "").strip().lower()
    if not email or "@" not in email:
        return False
    init_db()
    now = int(time.time())
    with _conn() as c:
        cur = c.execute(
            "INSERT OR IGNORE INTO enrollments (email, enrolled_at, source) VALUES (?, ?, ?)",
            (email, now, source[:120] if source else None),
        )
        return cur.rowcount > 0


def unsubscribe(email: str) -> None:
    email = (email or "").strip().lower()
    if not email:
        return
    init_db()
    with _conn() as c:
        c.execute("UPDATE enrollments SET unsubscribed = 1 WHERE email = ?", (email,))


def is_unsubscribed(email: str) -> bool:
    init_db()
    with _conn() as c:
        row = c.execute("SELECT unsubscribed FROM enrollments WHERE email = ?",
                         ((email or "").strip().lower(),)).fetchone()
    return bool(row and row["unsubscribed"])


# ---------------------------------------------------------------------------
# unsubscribe token (HMAC, base64url)

def _secret() -> bytes:
    s = _env("DRIP_SECRET")
    if not s:
        raise RuntimeError("DRIP_SECRET is not set")
    return s.encode()


def make_unsubscribe_token(email: str) -> str:
    sig = hmac.new(_secret(), email.strip().lower().encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(sig).decode().rstrip("=")[:32]


def verify_unsubscribe_token(email: str, token: str) -> bool:
    expected = make_unsubscribe_token(email)
    return hmac.compare_digest(expected, token or "")


# ---------------------------------------------------------------------------
# email files

_PARA_SEP = re.compile(r"\n\s*\n")
_FRONTMATTER = re.compile(r"\A---\n(.*?)\n---\n(.*)", re.S)


def parse_email_file(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    m = _FRONTMATTER.search(text)
    if not m:
        raise ValueError(f"{path.name}: missing YAML frontmatter")
    import yaml
    meta = yaml.safe_load(m.group(1)) or {}
    body = m.group(2).strip()
    return {"subject": meta.get("subject", "").strip(),
            "preview": (meta.get("preview", "") or "").strip(),
            "body":    body}


def load_email(day: int) -> dict:
    path = EMAIL_DIR / f"day{day:02d}.md"
    if not path.exists():
        raise FileNotFoundError(path)
    return parse_email_file(path)


def render_html(day: int, email: str, body_paragraphs: list[str]) -> str:
    """Wrap body paragraphs in the email shell."""
    tpl_path = EMAIL_DIR / "template.html"
    tpl = tpl_path.read_text(encoding="utf-8")
    paras = "\n".join(f"      <p>{p}</p>" for p in body_paragraphs)
    unsub_token = make_unsubscribe_token(email)
    unsub_url = f"{BASE_URL}/api/unsubscribe?e={urllib.parse.quote(email)}&t={unsub_token}"
    return (tpl
            .replace("{{BODY}}", paras)
            .replace("{{UNSUB_URL}}", html_lib.escape(unsub_url))
            .replace("{{DAY}}", f"{day:02d}")
            .replace("{{BASE_URL}}", BASE_URL))


def render_text(body_paragraphs: list[str], email: str, day: int) -> str:
    paras = "\n\n".join(_strip_inline_html(p) for p in body_paragraphs)
    unsub_token = make_unsubscribe_token(email)
    unsub_url = f"{BASE_URL}/api/unsubscribe?e={urllib.parse.quote(email)}&t={unsub_token}"
    footer = (
        f"\n\n---\ncoldpitch.mikee.ai — email {day:02d} of 5\n"
        f"Unsubscribe: {unsub_url}\n"
    )
    return paras + footer


_TAG_RE = re.compile(r"<[^>]+>")
def _strip_inline_html(s: str) -> str:
    s = _TAG_RE.sub("", s)
    return html_lib.unescape(s)


# ---------------------------------------------------------------------------
# Resend

import urllib.parse


def send_via_resend(*, to: str, subject: str, html: str, text: str,
                    list_unsub_url: str) -> Optional[str]:
    api_key = _env("RESEND_API_KEY")
    sender = _env("RESEND_FROM") or "Mikee <mikee@mikee.ai>"
    reply_to = _env("RESEND_REPLY_TO") or ""
    if not api_key:
        log.warning("RESEND_API_KEY missing — would have sent to %s", to)
        return None
    payload = {
        "from":    sender,
        "to":      [to],
        "subject": subject,
        "html":    html,
        "text":    text,
        "headers": {
            "List-Unsubscribe":      f"<{list_unsub_url}>, <mailto:mikee@mikee.ai?subject=unsubscribe>",
            "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        },
        "tags": [
            {"name": "site",   "value": "coldpitch"},
            {"name": "kind",   "value": "drip"},
        ],
    }
    if reply_to:
        payload["reply_to"] = reply_to
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type":  "application/json",
            "User-Agent":    "coldpitch-drip/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read())
            return data.get("id") or data.get("data", {}).get("id")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")[:400]
        log.warning("resend %s %s: %s", e.code, e.reason, body)
        return None
    except Exception as e:
        log.warning("resend error %s", e)
        return None


# ---------------------------------------------------------------------------
# core loop

def compute_due_day(enrolled_at_unix: int, now_unix: int) -> int:
    """Day 1 = the moment they signed up (so first email goes out immediately
    on the next timer tick). Cap at MAX_DAY."""
    elapsed_days = (now_unix - enrolled_at_unix) // 86400
    return min(MAX_DAY, max(1, int(elapsed_days) + 1))


def already_sent(c: sqlite3.Connection, email: str, day: int) -> bool:
    r = c.execute("SELECT 1 FROM sends WHERE email = ? AND day = ?",
                   (email, day)).fetchone()
    return r is not None


def split_paragraphs(body: str) -> list[str]:
    return [p.strip() for p in _PARA_SEP.split(body.strip()) if p.strip()]


def process_due(*, dry_run: bool = False, only_email: Optional[str] = None,
                force_day: Optional[int] = None) -> dict:
    """Send any due day-N emails. Idempotent. Returns a summary dict."""
    init_db()
    now = int(time.time())
    summary = {"checked": 0, "sent": 0, "skipped_unsub": 0, "errors": 0,
               "dry_run": dry_run, "rows": []}
    with _conn() as c:
        q = "SELECT email, enrolled_at, last_day_sent, unsubscribed FROM enrollments"
        params: tuple = ()
        if only_email:
            q += " WHERE email = ?"
            params = (only_email.lower(),)
        for row in c.execute(q, params):
            summary["checked"] += 1
            email = row["email"]
            if row["unsubscribed"]:
                summary["skipped_unsub"] += 1
                continue
            due = force_day or compute_due_day(row["enrolled_at"], now)
            start = (row["last_day_sent"] or 0) + 1
            for day in range(start, due + 1):
                if already_sent(c, email, day):
                    continue
                try:
                    em = load_email(day)
                except FileNotFoundError:
                    # Soap-opera schedule: not every day has an email file.
                    # Mark the day as "done" so we don't retry on each tick.
                    if not dry_run:
                        c.execute(
                            "UPDATE enrollments SET last_day_sent = MAX(last_day_sent, ?) WHERE email = ?",
                            (day, email),
                        )
                    continue
                paras = split_paragraphs(em["body"])
                unsub_token = make_unsubscribe_token(email)
                unsub_url = f"{BASE_URL}/api/unsubscribe?e={urllib.parse.quote(email)}&t={unsub_token}"
                html_body = render_html(day, email, paras)
                text_body = render_text(paras, email, day)
                rid = None
                if not dry_run:
                    rid = send_via_resend(
                        to=email,
                        subject=em["subject"],
                        html=html_body,
                        text=text_body,
                        list_unsub_url=unsub_url,
                    )
                    c.execute(
                        "INSERT OR IGNORE INTO sends (email, day, sent_at, resend_id) VALUES (?, ?, ?, ?)",
                        (email, day, int(time.time()), rid),
                    )
                    c.execute(
                        "UPDATE enrollments SET last_day_sent = MAX(last_day_sent, ?) WHERE email = ?",
                        (day, email),
                    )
                summary["sent"] += 1
                summary["rows"].append({"email": email, "day": day, "subject": em["subject"],
                                        "resend_id": rid, "dry_run": dry_run})
    return summary
