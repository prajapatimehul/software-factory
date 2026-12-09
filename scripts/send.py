#!/usr/bin/env python3
"""Sends a draft that draft.py created. Only on the owner's word.

  send.py --draft-id <id>

It needs a live SEND consent: a record written by the consent hook from the owner's own prompt (one of
SEND_CONSENT_PHRASES, or /send <id>), or by `scripts/consent.py from-ask SEND` from an answer the owner picked.
A flag typed by the agent is not consent, so there is no such flag. When the consent names draft ids, this draft must
be one of them. Then it reads the draft from Gmail and refuses unless its text body has the same sha256 as the body
draft.py saved (a draft edited in Gmail afterwards is not the one the gates passed), runs draft.py's claim gates and
the banned-claims check again on that body (a prod proof must be dated today on the day of the send, and the
reviewer's prod check must be today's too), re-checks the thread for the same content sent today, sends, and replaces
the ledger row draft:<id> with the real message id."""
import base64
import email
import email.policy
import json
import os
import sys
import types

sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.abspath(__file__)))
from _common import (MailUnavailable, conf, consent_module, die, mail, now_utc, overlap, path, read_tsv,  # noqa: E402
                     rewrite_tsv, today)


def consent_ok(draft_id):
    c = consent_module()
    if c is None or not hasattr(c, "live"):
        return False, "the consent helper (.claude/hooks/_consent.py) is missing, so nothing can prove consent"
    try:
        if c.live("SEND", draft_id):
            return True, ""
    except Exception:
        pass
    owner = conf("OWNER_NAME") or "the owner"
    return False, (f"no live send consent for draft {draft_id}. It counts only when {owner} gave it in the last "
                   f"{conf('CONSENT_TTL_MIN')} min: typed in their own prompt ({conf('SEND_CONSENT_PHRASES')}, or /send <id>) "
                   "or picked in an answer recorded by `python3 scripts/consent.py from-ask SEND`. Ask; do not retry.")


def gmail_body(did):
    """The text/plain body of the draft as Gmail holds it now. Refuses on an HTML part or more than one text part:
    those could carry words the gates never saw."""
    try:
        d = mail("gmail", "users", "drafts", "get", "--params", json.dumps({"userId": "me", "id": did, "format": "raw"}))
    except MailUnavailable as e:
        die(f"REFUSED: could not read draft {did} back from the mail tool ({e}), so the text about to be sent is unchecked.")
    raw = (d.get("message") or {}).get("raw") or ""
    if not raw:
        die(f"REFUSED: the mail tool returned no raw message for draft {did}.")
    msg = email.message_from_bytes(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)), policy=email.policy.default)
    texts = [p for p in msg.walk() if p.get_content_maintype() == "text" and p.get_content_disposition() != "attachment"]
    if len(texts) != 1 or texts[0].get_content_subtype() != "plain":
        die(f"REFUSED: draft {did} has {len(texts)} text part(s) ({', '.join(p.get_content_type() for p in texts)}); "
            "draft.py makes exactly one text/plain part. It was changed after draft.py; make it again with draft.py.")
    return texts[0].get_content()


def recheck_claims(did, c):
    """Checks that Gmail's draft is the body draft.py gated, then runs draft.py's claim gates and the banned-claims
    check again on it. They exit 2 with REFUSED on a failure."""
    copy = c.draft_copy(did) if hasattr(c, "draft_copy") else None
    if not copy:
        die(f"REFUSED: no saved body for draft {did} (or its record does not verify), so its claims cannot be checked "
            "again before sending. Make the draft again with draft.py.")
    live_sha = c.body_sha(gmail_body(did))
    if live_sha != copy.get("sha256"):
        die(f"REFUSED: draft {did} in Gmail is not the body draft.py checked (sha256 {live_sha[:12]} vs "
            f"{(copy.get('sha256') or '')[:12]}). It was edited after draft.py; make it again with draft.py so the "
            "gates see the text that goes out.")
    import draft
    tf = sorted(f for f in os.listdir(path("tasks")) if f.startswith(copy["task"] + "-") and f.endswith(".md"))
    if not tf:
        die(f"REFUSED: the task file of {copy['task']} is gone, so the claims of draft {did} cannot be checked again.")
    with open(path("tasks", tf[0])) as f:
        task_text = f.read()
    a = types.SimpleNamespace(task=copy["task"], body_file=copy["body_file"])
    draft.gate_claims(a, copy["body"], task_text)
    draft.gate_banned(copy["body"])


def main():
    if len(sys.argv) != 3 or sys.argv[1] != "--draft-id":
        die(__doc__)
    did = sys.argv[2]
    ok, why = consent_ok(did)
    if not ok:
        die("REFUSED: " + why)
    rows = read_tsv("ledger/mail.tsv")
    row = next((r for r in rows if r["msgid"] == f"draft:{did}"), None)
    if not row:
        die("REFUSED: this draft id is not in ledger/mail.tsv — it was not made by draft.py.")
    recheck_claims(did, consent_module())
    for r in rows:
        if (r["thread"] == row["thread"] and r["dir"] == "out" and not r["msgid"].startswith("draft:")
                and r["date_utc"][:10] == today() and (r.get("note") or "").startswith("body:")
                and overlap(r["note"][5:], (row.get("note") or "")[5:]) > 0.8):
            die(f"REFUSED: the same content was already sent today on this thread (msgid {r['msgid']}).")
    try:
        d = mail("gmail", "users", "drafts", "send", "--params", json.dumps({"userId": "me"}), "--json", json.dumps({"id": did}))
    except MailUnavailable as e:
        die(f"REFUSED: {e}")
    mid = d.get("id", "?")
    row["msgid"] = mid
    row["date_utc"] = now_utc()
    if d.get("threadId"):
        row["thread"] = d["threadId"]
    rewrite_tsv("ledger/mail.tsv", rows)
    asks = read_tsv("ledger/asks.tsv")
    ask_ids = set((row.get("asks") or "").replace(",", " ").split())
    for a in asks:
        # A withdrawn "(draft)" row belongs to a draft that was never sent; leave it alone.
        if a["first_msgid"] == "(draft)" and a["ask_id"] in ask_ids and a.get("status") != "withdrawn":
            a["first_msgid"] = mid
            a["note"] = "sent"
    rewrite_tsv("ledger/asks.tsv", asks)
    ps = read_tsv("ledger/promises.tsv")
    for p in ps:
        if p["msgid"] == "(draft)" and p["task"] == row["task"] and p.get("status") != "withdrawn":
            p["msgid"] = mid
    rewrite_tsv("ledger/promises.tsv", ps)
    print(f"SENT msgid {mid} on thread {row['thread']}; ledger updated. Now /checkpoint (task file 'Sent / drafted', STATE.md).")


if __name__ == "__main__":
    main()
