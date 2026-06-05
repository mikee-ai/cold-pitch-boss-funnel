#!/usr/bin/env python3
"""Bridge: leads-relay CSV → coldpitch drip enrollment.

The shared leads-relay service appends every successful POST to
/api/leads/coldpitch into:

    /home/mikeeshattuk/.local/var/lib/leads-relay/coldpitch.csv

This script reads that CSV and idempotently enrolls every email
into the coldpitch drip schedule. Re-runs are safe — `drip.enroll`
is INSERT OR IGNORE.

Designed to run from a systemd-user timer every 10 minutes.
"""
from __future__ import annotations

import csv
import json
import os
import sys
import time
from pathlib import Path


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

LEADS_CSV = Path(
    os.environ.get(
        "COLDPITCH_LEADS_CSV",
        "/home/mikeeshattuk/.local/var/lib/leads-relay/coldpitch.csv",
    )
)


def main() -> int:
    if not LEADS_CSV.exists():
        print(json.dumps({"ok": True, "enrolled": 0, "note": "no_leads_csv_yet"}))
        return 0

    drip.init_db()

    new_count = 0
    seen_count = 0
    bad_count = 0
    t0 = time.time()

    with LEADS_CSV.open(encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            email = (row.get("email") or "").strip().lower()
            source = (row.get("source") or "csv-backfill").strip()[:120]
            if not email or "@" not in email:
                bad_count += 1
                continue
            # Never enroll obvious test addresses — protects against my own
            # audit traffic, smoketests, and fake submissions.
            if email.endswith("@example.com") or email.endswith("@example.org")                     or email.endswith("@test.com") or "+audit" in email                     or "+smoketest" in email:
                bad_count += 1
                continue
            try:
                if drip.enroll(email, source=source):
                    new_count += 1
                else:
                    seen_count += 1
            except Exception as e:
                bad_count += 1
                print(f"enroll failed for {email}: {e}", file=sys.stderr)

    elapsed = round(time.time() - t0, 3)
    print(json.dumps({
        "ok": True,
        "enrolled_new": new_count,
        "already_enrolled": seen_count,
        "bad_rows": bad_count,
        "elapsed_seconds": elapsed,
        "leads_csv": str(LEADS_CSV),
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
