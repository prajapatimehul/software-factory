#!/usr/bin/env python3
"""Checks one cold mail before the owner says yes to it. The send happens in an outside tool that the hooks cannot
see, so this check runs on our side, and its OK line (with the sha256 of the exact text) goes to the owner with it.

  outreach-check.py --row "<company>" --to <address> --body-file F    a mail to one tracker row
  outreach-check.py --files <path> [<path> ...]                       page or post text, banned claims only

Exit 1 with a one-line reason when:
  - OUTREACH_TRACKER is not set in factory.conf (outreach not configured), or the tracker file is missing
  - the row is not in the tracker (OUTREACH_KEY_COLUMN), or its OUTREACH_EMAIL_COLUMN cell is empty or holds
    more than one address
  - To is not exactly that address (case does not matter; a typed or guessed address is how mail goes astray)
  - a line of the body or of --files matches a row of BANNED_CLAIMS_FILE (a claim the product cannot back)
Exit 0 prints `OK <sha256 of the body> <to>`. Reads local files only; sends nothing."""
import argparse
import csv
import hashlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import addresses, banned_claims, banned_hits, conf, path  # noqa: E402


def refuse(msg):
    print(f"outreach-check: REFUSED - {msg}", file=sys.stderr)
    sys.exit(1)


def tracker_email(key):
    rel = conf("OUTREACH_TRACKER", "")
    if not rel:
        refuse("outreach not configured: set OUTREACH_TRACKER in factory.conf to the tracker file.")
    p = rel if os.path.isabs(rel) else path(rel)
    if not os.path.exists(p):
        refuse(f"the tracker {rel} (OUTREACH_TRACKER) does not exist.")
    key_col, mail_col = conf("OUTREACH_KEY_COLUMN", "company"), conf("OUTREACH_EMAIL_COLUMN", "email")
    with open(p, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f, delimiter="\t" if p.endswith(".tsv") else ","))
    if rows and (key_col not in rows[0] or mail_col not in rows[0]):
        refuse(f"the tracker has no '{key_col}' or '{mail_col}' column (OUTREACH_KEY_COLUMN / OUTREACH_EMAIL_COLUMN).")
    hit = [r for r in rows if (r.get(key_col) or "").strip().lower() == key.strip().lower()]
    if not hit:
        refuse(f"'{key}' is not a row of the tracker {rel}. Add the prospect there first.")
    if len(hit) > 1:
        refuse(f"'{key}' is in the tracker {len(hit)} times; keep one row per prospect.")
    cell = addresses(hit[0].get(mail_col) or "")
    if len(cell) != 1:
        refuse(f"the tracker's {mail_col} cell for '{key}' holds {len(cell)} addresses; it must hold exactly one.")
    return cell[0]


def check_banned(text, where, rows):
    hits = banned_hits(text, rows)
    if hits:
        ln, rx, why, src = hits[0]
        refuse(f"{where}: \"{ln[:80]}\" matches banned claim /{rx}/ ({why}; {src}).")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--row")
    ap.add_argument("--to")
    ap.add_argument("--body-file")
    ap.add_argument("--files", nargs="+", default=[])
    a = ap.parse_args()
    rows = banned_claims(required=True)
    for f in a.files:
        with open(f, encoding="utf-8", errors="replace") as fh:
            check_banned(fh.read(), f, rows)
    if not (a.row or a.to or a.body_file):
        if not a.files:
            refuse("nothing to check: give --row, --to and --body-file, or --files.")
        print(f"OK {len(a.files)} file(s): no banned claim")
        return 0
    if not (a.row and a.to and a.body_file):
        refuse("a mail check needs all three of --row, --to and --body-file.")
    body = open(a.body_file, encoding="utf-8").read()
    expected = tracker_email(a.row)
    to = addresses(a.to)
    if len(to) != 1:
        refuse(f"To holds {len(to)} addresses ({a.to!r}); a cold mail goes to the one tracker address.")
    if to[0].lower() != expected.lower():
        refuse(f"To {to[0]} is not the tracker address for '{a.row}' ({expected}). Copy it from the tracker.")
    check_banned(body, "body", rows)
    print(f"OK {hashlib.sha256(body.encode('utf-8')).hexdigest()} {to[0]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
