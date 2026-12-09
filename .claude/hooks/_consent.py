#!/usr/bin/env python3
"""Consent with human provenance. The production token and a send instruction count only when the owner
typed them, not when the model typed the word into a command.

consent-capture.py (UserPromptSubmit) is the only writer: it calls detect() on the owner's own prompt text
and write() for what it finds. Files: <state dir>/consent/PROD.json and SEND.json
{token, excerpt, created, expires, source, session_id, draft_ids}, live for CONSENT_TTL_MIN minutes.
The gates still need the token in the command AND a live file.

Token names: "PROD" (or the configured PROD_CONSENT_TOKEN itself), "SEND", "REVIEW-ROUNDS-OK" (one more
review round past MAX_REVIEW_ROUNDS; its own word, so one yes never opens two doors), and "FINDING-OK" (the owner
closes review findings by name, e.g. "FINDING-OK acme/app#12 F2"; that line is also kept in owner-closed.tsv, since a
closed finding stays closed after the TTL).

The same directory holds more records that the hooks and draft.py write:
  agent-runs.jsonl   one line per finished subagent (SubagentStop): id, type, time, final message. A reviewer's
                     "resolved F<n>", "prod-check: pass" or "verdict: pass" counts only when it is in one of these.
  owner-closed.tsv   the owner's FINDING-OK lines.
  drafts/<id>.json   the body draft.py put into a draft, so send.py can check the Gmail draft against it.
  .hmac-key          a random key. Every record line above carries an HMAC made with it, and a line without a valid
                     HMAC is ignored, so `echo ... >> agent-runs.jsonl` adds nothing the gates read.
Only hooks (and draft.py for its draft copies) write these records. consent-guard refuses the plain routes to them
(a Bash write shape or a Write/Edit that names the directory or a record file, running a hook by hand, inline Python
that imports this module), and the files are kept read-only (0400) between hook writes.
The agent runs as the same OS user as the hooks, so a determined agent can still forge a record; the guard stops honest
slips, and the end gates catch honest mistakes (docs/harness.md, "What a local guard cannot prevent").

Each stop record holds the subject the reviewer's own final message names (subject_of): its `scope:` line, else the
first owner/repo#N, PR #N or T-NNN in the message, plus a sha when the scope names one. A run id that stops a second
time naming another subject (a resumed reviewer reused for a new PR) is marked reused, and the gates ignore its
verdicts and its "resolved" lines.

CLI:  _consent.py check TOKEN [--draft ID]   exit 0 = live consent, 1 = none (any error = none)
      _consent.py status                     print live consents
"""
import datetime
import hashlib
import hmac
import json
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "scripts"))
import _conf  # noqa: E402

CONF = _conf.load()
PROD_TOKEN = CONF["PROD_CONSENT_TOKEN"]
TOKENS = ("PROD", "SEND")
TTL_MIN = _conf.number("CONSENT_TTL_MIN", CONF)
OWNER = CONF.get("OWNER_NAME") or "the owner"

# Blocks inside a prompt that the owner did not type: task results, other sessions, pasted text.
FOREIGN = re.compile(r"<(task-notification|cross-session-message|teammate-message|pasted_content|system-reminder)\b[^>]*>.*?</\1>",
                     re.S | re.I)
FOREIGN_MARKERS = ("<task-notification", "[SYSTEM NOTIFICATION", "<cross-session-message", "<teammate-message", "<pasted_content")
# "It needs a PROD-WRITE-OK for each step" describes the token; it does not give it.
NOT_CONSENT = re.compile(r"\b(needs?|needing|needed|require[sd]?|requiring|without|no|not|never|don'?t|do not|ask(?:ed|ing)?|"
                         r"wait(?:ing)? for)\b", re.I)
# "prod-write-ok", "PROD WRITE OK" and "prod_write_ok" are the same word.
def _word(token):
    return re.compile(r"(?<![\w-])" + r"[\s_-]*".join(re.escape(p) for p in re.split(r"[\s_-]+", token) if p) + r"(?![\w-])", re.I)


WORDS = {"PROD": _word(PROD_TOKEN), "REVIEW-ROUNDS-OK": _word("REVIEW-ROUNDS-OK"), "FINDING-OK": _word("FINDING-OK")}
# A send instruction is a line that STARTS with one of the phrases (or /send), after an optional "ok", "yes", "please".
_PHRASES = [re.escape(p.strip()).replace(r"\ ", r"\s+") for p in CONF["SEND_CONSENT_PHRASES"].split("|") if p.strip()]
SEND_LINE = re.compile(r"^\s*(?:(?:ok(?:ay)?|yes|yep|yeah|sure|go ahead(?: and)?|please|pls|then|now|and|so)[\s,.!]+)*"
                       r"(?:/send\b|(?:" + "|".join(_PHRASES or ["send it"]) + r")\b)", re.I)
SEND_CMD_TAG = re.compile(r"<command-name>\s*/?send\s*</command-name>", re.I)
DRAFT_ID = re.compile(r"\b(?:[A-Za-z]{1,3}-?\d{6,}|[0-9a-f]{12,})\b")


def canonical(token):
    return "PROD" if token in ("PROD", PROD_TOKEN) else token


def consent_dir() -> str:
    return os.path.join(str(_conf.state_dir(CONF)), "consent")


def now():
    return datetime.datetime.now(datetime.timezone.utc)


def _iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(s):
    return datetime.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)


def human_text(prompt: str) -> str:
    """The part of a prompt the owner typed: foreign blocks and quoted ('> ') lines removed."""
    if not prompt:
        return ""
    t = FOREIGN.sub("", prompt)
    if any(m in t for m in FOREIGN_MARKERS):   # an unclosed foreign block: trust nothing in this prompt
        return ""
    return "\n".join(ln for ln in t.splitlines() if not ln.lstrip().startswith(">"))


def detect(text: str) -> dict:
    """{token: (excerpt, draft_ids)} for the consents carried by already-cleaned human text."""
    out = {}
    lines = text.splitlines()
    for tok, rx in WORDS.items():
        for ln in lines:
            m = rx.search(ln)
            if m and not NOT_CONSENT.search(ln[:m.start()]) and not ln.rstrip().endswith("?"):
                out[tok] = (ln.strip()[:240], [])
                break
    sends = []
    for ln in lines:
        m = SEND_LINE.search(ln)
        if m and not ln.rstrip().endswith("?") and not NOT_CONSENT.search(ln[:m.end()]):
            sends.append(ln.strip())
    if SEND_CMD_TAG.search(text):
        sends.append(text.strip()[:240])
    if sends:
        out["SEND"] = (" | ".join(sends)[:240], sorted(set(DRAFT_ID.findall(" ".join(sends)))))
    return out


def write(token: str, excerpt: str, source: str = "prompt", session_id: str = "", draft_ids=None) -> str:
    token = canonical(token)
    d = consent_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    t = now()
    rec = {"token": token, "excerpt": excerpt, "created": _iso(t), "expires": _iso(t + datetime.timedelta(minutes=TTL_MIN)),
           "source": source, "session_id": session_id or "", "draft_ids": list(draft_ids or [])}
    path = os.path.join(d, f"{token}.json")
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(rec, f, indent=1)
    os.replace(tmp, path)
    return path


def live(token: str, draft_id: str = None):
    """The live consent record for token (and draft id, when the record names drafts), else None. Never raises."""
    try:
        token = canonical(token)
        with open(os.path.join(consent_dir(), f"{token}.json")) as f:
            rec = json.load(f)
        if rec.get("token") != token:
            return None
        created, expires, t = _parse(rec["created"]), _parse(rec["expires"]), now()
        # A hand-made file with a far expiry or a future creation time is not live either.
        if not (created - datetime.timedelta(seconds=60) <= t < expires):
            return None
        if expires - created > datetime.timedelta(minutes=TTL_MIN, seconds=5):
            return None
        if draft_id and rec.get("draft_ids") and draft_id not in rec["draft_ids"]:
            return None
        return rec
    except Exception:
        return None


# --- owner closures, agent runs, draft copies ----------------------------------
# Each line carries an HMAC keyed by .hmac-key, so a line appended by hand (no key) is ignored by every reader.

KEY_NAME = ".hmac-key"


def _key() -> bytes:
    d = consent_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    path = os.path.join(d, KEY_NAME)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
        with os.fdopen(fd, "w") as f:
            f.write(os.urandom(32).hex())
    except FileExistsError:
        pass
    with open(path) as f:
        key = f.read().strip()
    if len(key) < 32:
        raise ValueError("the record key is too short")
    return key.encode()


def _mac(text: str, key: bytes = None) -> str:
    return hmac.new(key or _key(), text.encode("utf-8"), hashlib.sha256).hexdigest()


def _ok(text: str, mac: str, key: bytes) -> bool:
    return bool(mac) and hmac.compare_digest(_mac(text, key), mac)


def _writable(path):
    """Record files stay 0400 between hook writes; a hook opens them for the moment it writes."""
    try:
        os.chmod(path, 0o600)
    except FileNotFoundError:
        pass


def _append(name, line):
    d = consent_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    path = os.path.join(d, name)
    _writable(path)
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    finally:
        os.chmod(path, 0o400)


# --- the subject of a reviewer run -------------------------------------------
SUBJ_PR = re.compile(r"([\w.-]+/[\w.-]+)#(\d+)\b|\bPR\s*#(\d+)\b", re.I)
SUBJ_TASK = re.compile(r"\bT-\d+\b")
SUBJ_SCOPE = re.compile(r"\bscope\s*:\s*(.+)$", re.I | re.M)
SUBJ_SHA = re.compile(r"\b(?:at|sha|head|commit)[\s:=]+([0-9a-f]{7,40})\b", re.I)
SUBJ_FILE = re.compile(r"[\w./-]+\.(?:md|txt|eml|html)\b")


def subject_of(message: str) -> dict:
    """The one subject a reviewer's final message is about: {kind: pr|task|file|none, repo, num, task, sha, file}.
    The `scope:` line decides when there is one; otherwise the first PR or task reference in the message. Taken from
    the reviewer's own words, so an author cannot point one pass at two subjects."""
    m = SUBJ_SCOPE.search(message or "")
    text = m.group(1) if m else (message or "")
    pr, task, f = SUBJ_PR.search(text), SUBJ_TASK.search(text), SUBJ_FILE.search(text)
    head = (message or "").lstrip().split("\n", 1)[0]
    sha = SUBJ_SHA.search(m.group(1) if m else head)   # only the scope line or the heading names the sha
    out = {"kind": "none", "repo": None, "num": None, "task": None, "sha": sha.group(1).lower() if sha else None,
           "file": os.path.basename(f.group(0)) if f else None}
    first = min((x for x in (pr, task) if x), key=lambda x: x.start(), default=None)
    if first is not None and first is pr:
        out.update(kind="pr", repo=(pr.group(1) or "").lower() or None, num=pr.group(2) or pr.group(3))
    elif first is not None:
        out.update(kind="task", task=task.group(0))
    elif f:
        out["kind"] = "file"
    return out


def same_subject(a: dict, b: dict, sha: bool = True) -> bool:
    """Two subjects are the same. A PR named without its repo matches that number in any repo; two shas must agree
    on their common prefix when both are named (unless sha=False: a re-review of the same PR at a newer sha is the
    same subject for the reuse rule)."""
    if not a or not b or a.get("kind") != b.get("kind") or a.get("kind") == "none":
        return False
    if sha and a.get("sha") and b.get("sha") and not (a["sha"].startswith(b["sha"]) or b["sha"].startswith(a["sha"])):
        return False
    if a["kind"] == "pr":
        return a.get("num") == b.get("num") and (not a.get("repo") or not b.get("repo") or a["repo"] == b["repo"])
    if a["kind"] == "task":
        return a.get("task") == b.get("task")
    return a.get("file") == b.get("file")


def _signed_json(rec: dict) -> str:
    body = json.dumps(rec, ensure_ascii=False, sort_keys=True)
    return json.dumps(dict(rec, sig=_mac(body)), ensure_ascii=False, sort_keys=True)


def _verified_json(text: str, key: bytes):
    """The record without its sig when the sig is valid, else None."""
    rec = json.loads(text)
    sig = rec.pop("sig", "")
    return rec if _ok(json.dumps(rec, ensure_ascii=False, sort_keys=True), sig, key) else None


def record_owner_closure(excerpt: str, session_id: str = ""):
    """The owner's FINDING-OK line, kept for good: a finding the owner closed does not reopen after the TTL."""
    line = "\t".join((_iso(now()), session_id or "", excerpt.replace("\t", " ").replace("\n", " ")))
    _append("owner-closed.tsv", line + "\t" + _mac(line))


def owner_closures():
    """[(utc datetime, excerpt)] of every signed FINDING-OK line the owner typed. Never raises."""
    out = []
    try:
        key = _key()
        with open(os.path.join(consent_dir(), "owner-closed.tsv"), encoding="utf-8") as f:
            for ln in f:
                line, _, mac = ln.rstrip("\n").rpartition("\t")
                parts = line.split("\t", 2)
                if len(parts) != 3 or not _ok(line, mac, key):
                    continue
                try:
                    out.append((_parse(parts[0]), parts[2]))
                except ValueError:
                    continue
    except (OSError, ValueError):
        pass
    return out


def record_run(payload: dict, event: str):
    """SubagentStart / SubagentStop: who ran, of which type, and (at stop) the final message. The harness supplies
    agent_id and agent_type in the hook payload."""
    aid = str(payload.get("agent_id") or "")
    if not aid:
        return
    t = now()
    rec = {"utc": _iso(t), "t": t.timestamp(), "event": event, "agent_id": aid,
           "agent_type": str(payload.get("agent_type") or ""), "session_id": str(payload.get("session_id") or "")}
    if event == "stop":
        rec["message"] = str(payload.get("last_assistant_message") or "")[:20000]
        rec["subject"] = subject_of(rec["message"])
    _append("agent-runs.jsonl", _signed_json(rec))


def runs():
    """Finished subagent runs with a valid signature: [{utc (datetime), t (epoch seconds), started (epoch seconds of
    its start record, or None), agent_id, agent_type, message, subject, reused}]. A stop without a type takes the type
    its start record gave. reused is True when an earlier stop of the same run id named another subject. Never raises."""
    starts, out, first_subject = {}, [], {}
    try:
        key = _key()
        with open(os.path.join(consent_dir(), "agent-runs.jsonl"), encoding="utf-8") as f:
            for ln in f:
                try:
                    r = _verified_json(ln, key)
                    if r is None:
                        continue
                    r["utc"] = _parse(r["utc"])
                except Exception:
                    continue
                r["t"] = float(r.get("t") or r["utc"].timestamp())
                if r.get("event") == "start":
                    starts[r.get("agent_id")] = (r.get("agent_type") or "", r["t"])
                elif r.get("event") == "stop":
                    st = starts.get(r.get("agent_id"))
                    r["agent_type"] = r.get("agent_type") or (st[0] if st else "")
                    r["started"] = st[1] if st else None
                    r["subject"] = r.get("subject") or subject_of(r.get("message") or "")
                    prev = first_subject.setdefault(r.get("agent_id"), r["subject"])
                    r["reused"] = prev is not r["subject"] and not same_subject(prev, r["subject"], sha=False)
                    out.append(r)
    except (OSError, ValueError):
        pass
    return out


def reviewer_runs(reviewer_types):
    """Finished runs whose type is one of reviewer_types (REVIEWER_AGENTS in factory.conf)."""
    kinds = {t.lower() for t in reviewer_types}
    return [r for r in runs() if (r.get("agent_type") or "").lower() in kinds]


def _draft_path(draft_id):
    return os.path.join(consent_dir(), "drafts", re.sub(r"[^\w.-]", "_", draft_id) + ".json")


def body_sha(body: str) -> str:
    """sha256 of a mail body after line-ending and edge-whitespace normalising (Gmail stores CRLF)."""
    return hashlib.sha256(body.replace("\r\n", "\n").strip().encode("utf-8")).hexdigest()


def save_draft_copy(draft_id: str, task: str, body_file: str, body: str):
    os.makedirs(os.path.dirname(_draft_path(draft_id)), mode=0o700, exist_ok=True)
    rec = {"draft_id": draft_id, "task": task, "body_file": body_file, "body": body, "sha256": body_sha(body),
           "saved": _iso(now())}
    path = _draft_path(draft_id)
    _writable(path)
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(_signed_json(rec))
    finally:
        os.chmod(path, 0o400)


def draft_copy(draft_id: str):
    """The saved copy when its signature and hash hold, else None."""
    try:
        with open(_draft_path(draft_id), encoding="utf-8") as f:
            rec = _verified_json(f.read(), _key())
        if rec is None or rec.get("draft_id") != draft_id or rec.get("sha256") != body_sha(rec.get("body") or ""):
            return None
        return rec
    except Exception:
        return None


def refusal(token: str) -> str:
    what = f"{PROD_TOKEN}" if canonical(token) == "PROD" else "A send instruction"
    return (f"{what} counts only when {OWNER} typed it in their own prompt within the last {TTL_MIN} min "
            f"(consent-capture.py records it). The same word typed by the agent or a script does not count. "
            f"Ask {OWNER}; do not retry.")


def main(argv) -> int:
    if len(argv) >= 2 and argv[0] == "check":
        draft = argv[argv.index("--draft") + 1] if "--draft" in argv else None
        return 0 if live(argv[1], draft) else 1
    if argv[:1] == ["status"]:
        for tok in TOKENS:
            rec = live(tok)
            name = PROD_TOKEN if tok == "PROD" else tok
            print(f"{name}: " + (f"live until {rec['expires']}: {rec['excerpt'][:100]}" if rec else "none"))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception:
        sys.exit(1)
