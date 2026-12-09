"""Shared code for the hooks: config, the hook payload, deny/warn, and the token and claim rules.

Evidence is what this session's tools printed and what the owner typed. evidence-log.py records it per
session under the state directory, so the gates can tell a copied number from a typed one."""
import glob
import json
import os
import re
import sys

# realpath: .claude may be reached through a symlink, and the scripts directory is found from here.
HOOKS = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, os.path.join(HOOKS, "..", "..", "scripts"))
import _conf  # noqa: E402

CONF = _conf.load()
ROOT = str(_conf.root())
STATE = str(_conf.state_dir(CONF))
EVID = os.path.join(STATE, "evidence")
OWNER = CONF.get("OWNER_NAME") or "the owner"


# --- payload and answers -----------------------------------------------------

def read_payload():
    try:
        return json.load(sys.stdin)
    except Exception:
        return None


def deny(reason):
    """PreToolUse: refuse the call; the reason goes back to the model."""
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": reason}}))
    sys.exit(0)


def context(event, text):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}))


def gate_mode(name, default="warn"):
    """deny | warn | off, from .claude/gates.conf."""
    try:
        with open(os.path.join(ROOT, ".claude", "gates.conf")) as f:
            for line in f:
                k, _, v = line.split("#")[0].strip().partition("=")
                if k.strip() == name and v.strip() in ("warn", "deny", "off"):
                    return v.strip()
    except OSError:
        pass
    return default


def warn(hook, session_id, reason):
    """warn mode: log what deny mode would have refused. session-start.py prints the count."""
    os.makedirs(STATE, exist_ok=True)
    with open(os.path.join(STATE, "gate-warnings.log"), "a") as f:
        f.write(f"{hook}\t{session_id}\t{reason.replace(chr(10), ' ')}\n")
    sys.exit(0)


def gate(name, payload, reason, default="warn"):
    mode = gate_mode(name, default)
    if mode == "deny":
        deny(reason)
    if mode == "warn":
        warn(name, payload.get("session_id"), reason)


# --- files -------------------------------------------------------------------

def rel_path(file_path):
    """Path relative to the repo root, or None when the file is outside it."""
    try:
        rp, root = os.path.realpath(file_path), os.path.realpath(ROOT)
        if rp.startswith(root + os.sep):
            return os.path.relpath(rp, root)
    except Exception:
        pass
    return None


def new_text(tool_name, tool_input):
    """The text a Write/Edit adds: the whole content for Write, the new lines for Edit."""
    if tool_name == "Write":
        return tool_input.get("content", "") or ""
    if tool_name == "Edit":
        old = set((tool_input.get("old_string", "") or "").split("\n"))
        return "\n".join(l for l in (tool_input.get("new_string", "") or "").split("\n") if l not in old)
    return ""


def file_text(path):
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except Exception:
        return ""


def response_text(payload):
    """A tool response as plain text: every string and number inside it, one per line. json.dumps would turn a
    newline into the two characters \\n, and then "\\n4821" no longer reads as the number 4821."""
    def walk(v):
        if isinstance(v, str):
            return [v]
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return [str(v)]
        if isinstance(v, dict):
            v = list(v.values())
        return [s for x in v for s in walk(x)] if isinstance(v, list) else []
    return "\n".join(walk(payload.get("tool_response")))


def read_tsv(rel):
    import csv
    try:
        with open(os.path.join(ROOT, rel), newline="") as f:
            return list(csv.DictReader(f, delimiter="\t"))
    except OSError:
        return []


# --- numbers and ids ---------------------------------------------------------

# Our own ids, dates and years are not evidence tokens: T-029, P4, #12, "step 3", 2026.
STRIP = re.compile(r"\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}(?::\d{2})?Z?)?"
                   r"|\b[A-Z]{1,3}-?\d{1,4}[a-z]?\b"
                   r"|#\d+\b"
                   r"|\b(?:mistake|learning|entry|entries|item|items|step|steps|rule|round|phase|part|section|§|hook)\s*\d+[a-z]?\b"
                   r"|\b(?:19|20)\d{2}\b", re.I)
ISO_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T(\d{2}:\d{2}(?::\d{2})?)Z?")
CLASSES = {
    "time": re.compile(r"(?<![\w:])\d{1,2}:\d{2}(?::\d{2})?Z?(?![\w:])"),
    "uuid": re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"),
    "hexid": re.compile(r"\b[0-9a-f]{7,40}\b"),
    "decimal": re.compile(r"(?<![\w.])\d[\d,]*\.\d+(?![\w.])"),
    "integer": re.compile(r"(?<![\w.,:-])(?:\d{1,3}(?:,\d{3})+|\d{2,})(?![\w.,:-])"),
}


def tokens(text):
    """[(class, original, normalised)] for every time, id, decimal and integer of two or more digits."""
    out = [("time", m.group(1), m.group(1)) for m in ISO_TIME.finditer(text)]
    text = STRIP.sub(" ", text)
    for cls, rx in CLASSES.items():
        for m in rx.finditer(text):
            t = m.group(0)
            if cls == "hexid" and (t.isdigit() or t.isalpha()):
                continue
            out.append((cls, t, t.replace(",", "").rstrip("Z")))
    return out


def evidence_forms(text):
    """Every normalised token in text, plus HH:MM for each HH:MM:SS (a minute-precision copy is a copy)."""
    forms = set()
    for cls, _, n in tokens(text):
        forms.add(n)
        if cls == "time" and n.count(":") == 2:
            forms.add(n.rsplit(":", 1)[0])
    return forms


def unmatched_tokens(text, known):
    out = []
    for _, o, n in tokens(text):
        if n in known or (n.count(":") == 1 and any(k.startswith(n + ":") for k in known)):
            continue
        if o not in [x[0] for x in out]:
            out.append((o, n))
    return out


def session_files(session_id):
    sid = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id or "unknown")
    os.makedirs(EVID, mode=0o700, exist_ok=True)
    return os.path.join(EVID, sid + ".log"), os.path.join(EVID, sid + ".tokens")


def evidence_set(session_id):
    return set(file_text(session_files(session_id)[1]).split())


# --- claims ------------------------------------------------------------------

CLAIM = re.compile(r"\b(works|working now|fixed|tested|done|runs now|is empty|is missing|blocked|cannot|can't|not possible|"
                   r"verified|confirmed|deleted|restored|live|clean|identical|no path|absent|none|zero|passed|succeeded|"
                   r"unchanged|completed?|all of them|every one of them|nothing (?:else|to do|left)|in place|is up|are up|"
                   r"is running|are running|healthy|no errors?|no failures?|resolved|released|merged|deployed)\b", re.I)
EVIDENCE = re.compile(r"\bcmd:|`[^`]{3,}`\s*(?:→|->|=>|⇒|=|gave|returned|printed|shows|showed|says|said)"
                      r"|\bexit(?:ed)?\s*(?:code)?\s*=?\s*\d|\b(?:stdout|output):", re.I)
EXEMPT = re.compile(r"^\s*(#|\|?\s*-{3,}|-?\s*\*{0,2}(Next|Open|TODO|Plan|Not verified|Unverified)\b)|\?\s*$"
                    r"|\bnot (?:yet )?(?:checked|verified|confirmed|tested|done)\b|\bunverified\b", re.I)


def unsupported_claims(lines):
    """Lines that make a claim with no command on the line before or within the three after."""
    bad = []
    for i, line in enumerate(lines):
        if not CLAIM.search(line) or EXEMPT.search(line):
            continue
        if EVIDENCE.search("\n".join(lines[max(0, i - 1): i + 4])):
            continue
        bad.append(line.strip()[:110])
    return bad


# --- end review: verdicts, open findings, not-checked lines ---------------------
# One review at the end of the work leaves a `## Review` block in a task file. The merge, release and deploy gates
# read those blocks. A finding stays open until a reviewer run (a different agent from the one that raised it, of a
# type in REVIEWER_AGENTS, recorded by the SubagentStop hook) says "resolved F<n>" for that subject, or the owner types
# "FINDING-OK <subject> F<n>" (or "... all"). A "resolved" line typed into the task file by the author does not count.

DATE_RX = re.compile(r"\d{4}-\d{2}-\d{2}")
VERDICT_RX = re.compile(r"verdict\W{0,4}(pass with nits|pass|fail|nits|findings|merge|do-not-merge|do not merge|blocked|"
                        r"incomplete)\b(?!\s*\|)", re.I)


def is_pass(word):
    """pass, pass with nits, and a swarm lane's 'nits' (its rows are all Nit or Pre-existing, which do not fail a
    review). 'merge' is in neither output contract (work-reviewer: pass | fail; a lane: pass | nits | fail), so it
    is not a pass. An Important row under any verdict is still an open item (open_items)."""
    return (word or "").lower() in ("pass", "pass with nits", "nits")


FAILISH = ("fail", "findings", "do-not-merge", "do not merge", "blocked", "incomplete")


def as_subject(subj, sha=None):
    """A gate's subject tuple (('pr', repo, num) or ('task', id)) as the dict _consent.subject_of returns."""
    if subj[0] == "pr":
        return {"kind": "pr", "repo": subj[1], "num": str(subj[2]), "task": None, "sha": sha, "file": None}
    return {"kind": "task", "repo": None, "num": None, "task": subj[1], "sha": sha, "file": None}


def run_verdict(subject, fresh_days, sha=None):
    """(ok, reason) from the recorded reviewer runs (SubagentStop, signed) whose recorded subject (taken from the
    reviewer's own final message, _consent.subject_of) is this subject (('pr', repo, num) or ('task', id); sha, when
    the task file's review names one, must agree) and that carry a verdict line, finished on one of fresh_days
    ('YYYY-MM-DD', UTC). A message that only mentions the subject among others does not count, and a run id reused for
    another subject (a resumed reviewer) does not count for the later subject.
    ok needs a passing run P, and no failing run of the subject that finished after P started: the lanes of one swarm
    round run side by side, so lane 2's fail that lands after lane 3's pass still blocks. The verdict a task file
    shows is the author's copy; this is the reviewer's own word."""
    import _consent
    want = as_subject(subject, sha)
    found = []
    for r in _consent.reviewer_runs(reviewer_types()):
        msg = r.get("message") or ""
        if r["utc"].strftime("%Y-%m-%d") not in fresh_days or r.get("reused") \
                or not _consent.same_subject(r.get("subject"), want):
            continue
        words = [m.group(1).lower() for ln in msg.split("\n") for m in [VERDICT_RX.search(ln)] if m]
        if not words:
            continue
        v = "fail" if any(not is_pass(w) for w in words) else "pass"
        # No start record (the SubagentStart hook did not run): assume it started at once, so every fail counts.
        found.append((r["started"] if r.get("started") is not None else float("-inf"), r["t"], v, r.get("agent_id")))
    passes = sorted((f for f in found if f[2] == "pass"), key=lambda f: (f[0], f[1]))
    if not passes:
        fails = [f for f in found if f[2] == "fail"]
        return False, (f"the latest recorded reviewer run says fail ({fails[-1][3]})" if fails else
                       "no recorded reviewer run (REVIEWER_AGENTS, SubagentStop log) of today or yesterday has it as its "
                       "subject (its scope line, or the first PR or task it names) with a verdict line")
    start = passes[-1][0]
    late = [f for f in found if f[2] == "fail" and f[1] >= start]
    if late:
        return False, f"reviewer run {late[-1][3]} says fail and finished after the passing run started"
    return True, ""


RUN_CITE = re.compile(r"\brun(?:[ _-]?id)?\s*[:=]\s*`?([\w.:-]{3,})`?", re.I)
BLOCK_SHA = re.compile(r"\bat\s+([0-9a-f]{7,40})\b")


def cited_runs_problem(subject):
    """A review block may cite the reviewer run it copies (`run: <agent id>`). For every block of this subject that
    does: the run must be a recorded reviewer run whose own subject is this one, must not be a reused run id, and no
    block of another subject may cite the same id. None when all hold, else the reason."""
    import _consent
    runs = {}
    for r in _consent.runs():
        runs.setdefault(r.get("agent_id"), []).append(r)
    kinds = set(reviewer_types())
    want = as_subject(subject)
    blocks = review_blocks()
    for b in blocks:
        if not any(_same(subject, x) for x in _subjects(b)):
            continue
        for rid in b["runs"]:
            rs = runs.get(rid) or []
            if not rs:
                return f"{b['file']} cites run {rid}, which is not in the run log"
            if any((r.get("agent_type") or "").lower() not in kinds for r in rs):
                return f"{b['file']} cites run {rid}, which is not a reviewer run ({', '.join(sorted(kinds))})"
            if any(r.get("reused") for r in rs) or not all(_consent.same_subject(r.get("subject"), want, sha=False)
                                                          for r in rs):
                return (f"{b['file']} cites run {rid} for {_label(subject)}, but that run's own subject is "
                        f"{_subject_text(rs[0].get('subject'))}; one reviewer run counts for one subject")
            for o in blocks:
                if rid in o["runs"] and not any(_same(subject, x) for x in _subjects(o)):
                    return f"run {rid} is cited for {_label(subject)} and also in {o['file']} for another subject"
    return None


def _subject_text(d):
    if not d or d.get("kind") == "none":
        return "nothing"
    if d["kind"] == "pr":
        return f"{d['repo']}#{d['num']}" if d.get("repo") else f"PR #{d['num']}"
    return d.get("task") or d.get("file") or "nothing"


PR_REF = re.compile(r"([\w.-]+/[\w.-]+)#(\d+)\b|\bPR\s*#(\d+)\b", re.I)
TASK_REF = re.compile(r"\bT-\d+\b")
FID = re.compile(r"^\s*[-*|]?\s*\**\s*(?:F-?|FINDING\s+)(\d+)\b", re.I)
UNCHECKED = re.compile(r"\b(not checked|unchecked|unverified|not verified|not checkable|"
                       r"could(?:n't| not) (?:be )?(?:check|verif)\w*)\b", re.I)
# "not checked: none" is an empty list, not an item. "latency was unverified" is an item.
EMPTY_REST = re.compile(r"^\**\s*[:\-–—]\s*\**\s*(?:none|nothing|n/?a|-|—)?[\s.*]*$", re.I)
SKIP_LINE = re.compile(r"^\s*[-*]?\s*\**\s*(?:resolved|noise dropped|pre-existing|checks run)\b", re.I)
MINOR = re.compile(r"\b(nit|pre-existing|preexisting)\b", re.I)


# swarm-review.py writes one '## Review — <date> <repo>#<n> at <sha7> — reviewer N (<lens>)' block per lane and closes
# the round with a '### Swarm verdict' line inside the last lane's block. All lanes of one round count together.
LANE_HEAD = re.compile(r"—\s*reviewer\s+(\d+)\s*\(", re.I)


def reviewer_types():
    return [t.lower() for t in (CONF.get("REVIEWER_AGENTS") or "work-reviewer").split()]


def _pr_refs(text):
    return [((m.group(1) or "").lower() or None, m.group(2) or m.group(3)) for m in PR_REF.finditer(text)]


def block_items(text):
    """[(finding id or None, 'finding' | 'not checked', line)] for one review block or one reviewer message."""
    out = []
    for ln in text.split("\n"):
        s = ln.strip()
        if not s or SKIP_LINE.search(s):
            continue
        fid = FID.search(s)
        unchecked = UNCHECKED.search(s)
        if unchecked and EMPTY_REST.match(s[unchecked.end():]):
            unchecked = None
        if unchecked:
            out.append(("F" + fid.group(1) if fid else None, "not checked", s[:140]))
        elif fid and not (MINOR.search(s) and not re.search(r"\bimportant\b", s, re.I)):
            out.append(("F" + fid.group(1), "finding", s[:140]))
        elif s.startswith("|") and any(c.strip().strip("*").lower() == "important" for c in s.strip("|").split("|")):
            out.append((None, "finding", s[:140]))
    return out


def review_blocks():
    """Every `## Review` block under tasks/, in file order: file, task, position, date, PR refs, verdict, items."""
    out = []
    for path in sorted(glob.glob(os.path.join(ROOT, "tasks", "**", "*.md"), recursive=True)):
        if os.path.basename(path) in ("TEMPLATE.md", "TASKS.md"):
            continue
        tm = TASK_REF.match(os.path.basename(path))
        for i, block in enumerate(re.split(r"(?m)^(?=## )", file_text(path))):
            if not block.startswith("## Review"):
                continue
            verdicts = [m.group(1).lower() for ln in block.split("\n") for m in [VERDICT_RX.search(ln)] if m]
            dates = DATE_RX.findall(block)
            head = block.split("\n", 1)[0]
            refs = _pr_refs(head) or _pr_refs(block)
            out.append({"file": os.path.relpath(path, ROOT), "task": tm.group(0) if tm else os.path.basename(path),
                        "pos": i, "date": max(dates) if dates else "", "refs": refs,
                        "runs": RUN_CITE.findall(block), "sha": (BLOCK_SHA.search(head) or [None, None])[1],
                        "verdict": verdicts[-1] if verdicts else None, "items": block_items(block),
                        "lane": (LANE_HEAD.search(head) or [None, None])[1], "round_end": "### Swarm verdict" in block})
    return out


def _subjects(b):
    """('pr', repo or None, num) for each PR the block names, or ('task', task id) when it names none."""
    return [("pr", r, n) for r, n in b["refs"]] or [("task", b["task"])]


def _label(subj):
    if subj[0] == "task":
        return subj[1]
    return f"{subj[1]}#{subj[2]}" if subj[1] else f"PR #{subj[2]}"


def _token(subj):
    return re.compile(rf"\b{re.escape(subj[1])}\b" if subj[0] == "task" else rf"#{subj[2]}\b")


def _same(a, b):
    """Two subjects are the same; a PR named without its repo matches that number in any repo."""
    if a[0] != b[0]:
        return False
    if a[0] == "task":
        return a[1] == b[1]
    return a[2] == b[2] and (a[1] is None or b[1] is None or a[1] == b[1])


def latest_round(blocks, subj):
    """The blocks of the latest review round of subj in each file. A plain review block is a round by itself. Swarm
    lane blocks (LANE_HEAD) belong to one round up to the block that holds '### Swarm verdict', so a finding or a
    not-checked line in lane 1 or 2 is not dropped because lane 3 came last. Lane blocks after the last closed round
    (a lane re-run, or a round still being written) replace only the same lane of that round; the other lanes' items
    stay."""
    by_file = {}
    for b in blocks:
        if any(_same(subj, x) for x in _subjects(b)):
            by_file.setdefault(b["file"], []).append(b)
    out = []
    for fblocks in by_file.values():
        rounds, cur = [], []
        for b in fblocks:
            cur.append(b)
            if not b["lane"] or b["round_end"]:
                rounds.append(cur)
                cur = []
        closed = [r for r in rounds if any(b["verdict"] for b in r)]
        last = closed[-1] if closed else []
        rerun = [b for b in cur if b["verdict"] or b["items"]]
        redone = {b["lane"] for b in rerun if b["verdict"]}
        out += [b for b in last if not (b["lane"] and b["lane"] in redone)] + rerun
    return out


def open_items(wanted):
    """Open findings and not-checked lines of every subject for which wanted(subject) is true:
    [(subject label, finding id or None, kind, line, where)]. Never raises on a bad record: it reads nothing as closed."""
    import _consent
    blocks = review_blocks()
    runs = _consent.reviewer_runs(reviewer_types())
    closures = _consent.owner_closures()
    found = {}   # (label, fid) -> item; fid None items are keyed by their line
    # 1. Every subject's latest review round per file (latest_round): the items of all its blocks.
    subjects = []
    for b in blocks:
        for s in _subjects(b):
            if wanted(s) and s not in subjects:
                subjects.append(s)
    for s in subjects:
        for b in latest_round(blocks, s):
            for fid, kind, line in b["items"]:
                found.setdefault((_label(s), fid or line), {"subj": s, "fid": fid, "kind": kind, "line": line,
                                                            "date": b["date"], "raiser": None, "where": b["file"]})
    # 2. A finding with an id stays open after newer reviews, until it is resolved.
    for b in blocks:
        subj = _subjects(b)[0]
        if not wanted(subj):
            continue
        for fid, kind, line in b["items"]:
            if fid:
                found.setdefault((_label(subj), fid), {"subj": subj, "fid": fid, "kind": kind, "line": line,
                                                       "date": b["date"], "raiser": None, "where": b["file"]})
    # 3. Findings a reviewer run raised: deleting them from the task file does not close them.
    for r in runs:
        msg = r.get("message") or ""
        rs = r.get("subject") or {}
        subj = ("pr", rs.get("repo"), rs.get("num")) if rs.get("kind") == "pr" else \
            (("task", rs["task"]) if rs.get("kind") == "task" else None)
        if not subj or not wanted(subj):
            continue
        resolved_here = {"F" + n for n in re.findall(r"resolved\s+(?:F-?|FINDING\s+)(\d+)\b", msg, re.I)}
        for fid, kind, line in block_items(msg):
            if fid and fid not in resolved_here:
                key = (_label(subj), fid)
                item = found.setdefault(key, {"subj": subj, "fid": fid, "kind": kind, "line": line, "where": "reviewer run"})
                item["raiser"], item["date"] = r["agent_id"], r["utc"].strftime("%Y-%m-%d")
    out = []
    for it in found.values():
        if _closed(it, runs, closures):
            continue
        out.append((_label(it["subj"]), it["fid"], it["kind"], it["line"], it["where"]))
    return out


def _closed(it, runs, closures):
    tok, day = _token(it["subj"]), it.get("date") or ""
    for when, excerpt in closures:
        if when.strftime("%Y-%m-%d") < day or not tok.search(excerpt):
            continue
        named = {"F" + n for n in re.findall(r"\b(?:F-?|FINDING\s+)(\d+)\b", excerpt, re.I)}
        if (it["fid"] and it["fid"] in named) or re.search(r"\ball\b", excerpt, re.I):
            return True
    if not it["fid"]:
        return False
    import _consent
    rx = re.compile(rf"resolved\s+(?:F-?|FINDING\s+){it['fid'][1:]}\b", re.I)
    want = as_subject(it["subj"])
    for r in runs:
        if r["agent_id"] == it.get("raiser") or r["utc"].strftime("%Y-%m-%d") < day or r.get("reused"):
            continue
        # The run's own subject must be this one: a run about #13 that also writes "resolved F1 (#12)" closes nothing.
        if rx.search(r.get("message") or "") and _consent.same_subject(r.get("subject"), want, sha=False):
            return True
    return False


def describe_open(items, limit=4):
    lines = [f"  open: {lbl}{' ' + fid if fid else ''} [{kind}] {line[:90]} ({where})"
             for lbl, fid, kind, line, where in items[:limit]]
    if len(items) > limit:
        lines.append(f"  … and {len(items) - limit} more")
    return "\n".join(lines)


CLOSE_HOW = ("A finding closes only when a reviewer run (REVIEWER_AGENTS, not the one that raised it) ends with "
             "'resolved F<n>: <cmd> -> <output>' naming the subject, or when the owner types 'FINDING-OK <subject> F<n>' "
             "(or '... all'). A 'resolved' line typed into the task file does not count. A not-checked line without an id "
             "closes when a newer review of that subject no longer has it.")
