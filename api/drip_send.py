#!/usr/bin/env python3
"""CLI to send any due drip emails. Run from systemd timer (daily) or by hand:

  python drip_send.py             # send everything due, real Resend calls
  python drip_send.py --dry-run   # show what would be sent, send nothing
  python drip_send.py --enroll alice@example.com
  python drip_send.py --send alice@example.com --day 1     # force one send
  python drip_send.py --status
  python drip_send.py --preview 5                          # print rendered day 5
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

# Load .env from the script dir so this works under systemd.
def _load_dotenv(path: Path) -> None:
    try:
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except FileNotFoundError:
        pass


_HERE = Path(__file__).resolve().parent
_load_dotenv(_HERE / ".env")
sys.path.insert(0, str(_HERE))

import drip  # noqa: E402


def cmd_send(args) -> int:
    s = drip.process_due(dry_run=args.dry_run)
    print(json.dumps({k: v for k, v in s.items() if k != "rows"}, indent=2))
    if args.verbose:
        for r in s["rows"]:
            print(f"  day{r['day']:02d}  {r['email']:36s}  {r['subject']}")
    return 0 if s["errors"] == 0 else 1


def cmd_enroll(args) -> int:
    ok = drip.enroll(args.email, source=args.source or "manual")
    print("enrolled" if ok else "already enrolled")
    return 0


def cmd_one(args) -> int:
    s = drip.process_due(dry_run=args.dry_run, only_email=args.email,
                        force_day=args.day)
    print(json.dumps(s, indent=2))
    return 0


def cmd_status(args) -> int:
    import sqlite3
    drip.init_db()
    with sqlite3.connect(drip.db_path()) as c:
        n = c.execute("SELECT COUNT(*) FROM enrollments").fetchone()[0]
        unsub = c.execute("SELECT COUNT(*) FROM enrollments WHERE unsubscribed=1").fetchone()[0]
        sends = c.execute("SELECT COUNT(*) FROM sends").fetchone()[0]
        per_day = dict(c.execute(
            "SELECT day, COUNT(*) FROM sends GROUP BY day ORDER BY day").fetchall())
    print(json.dumps({"enrollments": n, "unsubscribed": unsub,
                      "total_sends": sends, "sends_per_day": per_day}, indent=2))
    return 0


def cmd_preview(args) -> int:
    em = drip.load_email(args.day)
    paras = drip.split_paragraphs(em["body"])
    print(f"--- day {args.day:02d} ---")
    print(f"Subject: {em['subject']}")
    print(f"Preview: {em['preview']}")
    print(f"Paragraphs: {len(paras)}")
    print()
    html = drip.render_html(args.day, args.recipient or "preview@example.com", paras)
    text = drip.render_text(paras, args.recipient or "preview@example.com", args.day)
    if args.html:
        print(html)
    else:
        print(text)
    return 0


def cmd_test(args) -> int:
    """Send a single test message to RESEND_REPLY_TO (or override) for vibe-check."""
    to = args.to
    em = drip.load_email(args.day)
    paras = drip.split_paragraphs(em["body"])
    html = drip.render_html(args.day, to, paras)
    text = drip.render_text(paras, to, args.day)
    import urllib.parse
    unsub_token = drip.make_unsubscribe_token(to)
    unsub_url = f"{drip.BASE_URL}/api/unsubscribe?e={urllib.parse.quote(to)}&t={unsub_token}"
    rid = drip.send_via_resend(to=to, subject=f"[TEST] {em['subject']}",
                              html=html, text=text, list_unsub_url=unsub_url)
    print(json.dumps({"to": to, "day": args.day, "subject": em["subject"],
                      "resend_id": rid}, indent=2))
    return 0 if rid else 2


def main() -> int:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd")

    s_send = sub.add_parser("send", help="send everything due")
    s_send.add_argument("--dry-run", action="store_true")
    s_send.add_argument("--verbose", action="store_true")
    s_send.set_defaults(func=cmd_send)

    s_enr = sub.add_parser("enroll", help="enroll an email")
    s_enr.add_argument("email")
    s_enr.add_argument("--source", default="manual")
    s_enr.set_defaults(func=cmd_enroll)

    s_one = sub.add_parser("send-one", help="send to a single recipient (force day)")
    s_one.add_argument("--email", required=True)
    s_one.add_argument("--day", type=int)
    s_one.add_argument("--dry-run", action="store_true")
    s_one.set_defaults(func=cmd_one)

    s_status = sub.add_parser("status", help="DB stats")
    s_status.set_defaults(func=cmd_status)

    s_pv = sub.add_parser("preview", help="print one rendered email")
    s_pv.add_argument("day", type=int)
    s_pv.add_argument("--html", action="store_true")
    s_pv.add_argument("--recipient", default="preview@example.com")
    s_pv.set_defaults(func=cmd_preview)

    s_t = sub.add_parser("test", help="send one test email")
    s_t.add_argument("--to", required=True)
    s_t.add_argument("--day", type=int, default=1)
    s_t.set_defaults(func=cmd_test)

    # default: send
    if len(sys.argv) == 1:
        sys.argv.append("send")

    args = p.parse_args()
    return args.func(args) if hasattr(args, "func") else 0


if __name__ == "__main__":
    sys.exit(main())
