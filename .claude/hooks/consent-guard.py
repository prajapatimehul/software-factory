#!/usr/bin/env python3
"""PreToolUse (Bash|Write|Edit|NotebookEdit|Read|Grep): keeps consent and the gate records human- or hook-made.

Refuses:
  - a Write/Edit into the consent directory or into a session transcript (~/.claude/projects/**.jsonl);
  - a Read or Grep of the record key (.hmac-key), a Grep of the consent directory (it would read the key), and a
    Bash command that names the key;
  - a Bash command that sets FACTORY_STATE_DIR or FACTORY_ROOT (the tests' overrides: a command could point
    send.py at a fake consent directory);
  - a Bash command that names the consent directory, unless it only reads or removes (ls, cat, stat, head, tail, wc,
    grep, file, rm) or runs `_consent.py check|status`; rm there may name consent files only (PROD.json ...);
  - a Bash command that names the consent directory or a record file (agent-runs.jsonl, owner-closed.tsv, drafts/)
    together with a write shape (>, >>, tee, cp, mv, sed -i, rm, touch, truncate, chmod, ln);
  - a Bash command that runs a hook script directly (`python3 .claude/hooks/x.py`, `... | .claude/hooks/x.py`),
    except `_consent.py check|status`;
  - inline Python (`python3 -c`, a heredoc, a pipe into python) that imports _consent or _gates;
  - a Bash command that writes into a transcript .jsonl (a forged prompt would mint consent);
  - a run of scripts/send.py without a live SEND consent for that draft id (send.py checks again itself).
The message of a git or gh command (the one shlex word after -m, --message, --title, --body, --notes) is not checked
by the record rules: it is prose. So is a message written as a quoted heredoc (-m "$(cat <<'EOF' ... EOF)").
A git command that names a record and sets -c, --config-env, --exec, -x or a GIT_*=
variable is refused: those run a program the rules cannot read.
These are plain text rules. They stop the plain paths to the records, not a determined agent running as the same OS
user (docs/harness.md, "What a local guard cannot prevent"); the end gates are there for honest mistakes.
Fails closed on an unparseable payload."""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

READ_ONLY = ("ls", "cat", "stat", "rm", "head", "tail", "wc", "grep", "file")
RECORD_FILES = r"agent-runs\.jsonl|owner-closed\.tsv|consent/drafts\b"
WRITE_CMD = re.compile(r"(?<![\w./-])(?:tee|cp|mv|rm|touch|truncate|chmod|ln)(?![\w.-])|\bsed\b[^;&|\n]*\s-i")
CONSENT_JSON = re.compile(r"(?:^|/)[A-Z-]+\.json$")
HOOK_SCRIPT = re.compile(r"(?:^|/)\.claude/hooks/[\w-]+\.py$")
INTERP = re.compile(r"^(?:python\d?(?:\.\d+)?|pypy\d?|sh|bash|zsh)$")
WRAPPERS = ("env", "nohup", "sudo", "command", "exec", "time")
INLINE_PY = re.compile(r"\bpython[\d.]*(?:\s+-\w+)*\s+(?:-c\b|-(?:\s|$)|<<)|\|\s*python[\d.]*(?:\s+-u)?\s*(?:$|[;&|\n])")
IMPORT_RECORDS = re.compile(r"\b(?:import|from)\b[^\n;]*\b(?:_consent|_gates)\b|__import__\(\s*['\"](?:_consent|_gates)")
# The text of a commit, PR or release message. It names the records in prose and writes nothing, so it is taken out
# before the record rules run: only the one shell word (shlex) after one of these flags, or after `--flag=`.
# -F is left out on purpose: it names a file, and a file in the consent directory is not prose.
MESSAGE_FLAGS = ("-m", "--message", "--title", "--body", "--notes")
MESSAGE_GIT = ("commit", "tag", "notes", "merge")           # git commands whose -m is a message; git's own options first
MESSAGE_GH = ("create", "edit", "comment", "review", "merge")  # gh pr|issue|release <these>
# git options that run a program the record rules cannot read (an alias, a pager, an editor, an ssh command, --exec).
GIT_RUNS_CODE = re.compile(r"^(?:-c|--config-env|--exec|-x)(?:=|$)|^-c\S|^--exec=|^GIT_[A-Z_]*=")
CLI_OK = re.compile(r"_consent\.py\s+(?:check|status)\b|scripts/consent\.py\s")
SEND_RUN = re.compile(r"(?:^|[;&|(`\n\"'])\s*(?:(?:\w+=\S*|nohup|env|exec|command|time|sudo)\s+)*"
                      r"(?:python3?(?:\.\d+)?\s+(?:-\w+\s+)*)?[\"']?(?:\S*/)?scripts/send\.py\b([^;&|\n]*)")
TRANSCRIPT_WRITE = re.compile(r">>?\s*\S*\.jsonl|\btee\b[^|;&]*\.jsonl|\bsed\s+(?:-\w*\s+)*-i[^|;&]*\.jsonl"
                              r"|\b(?:cp|mv|dd)\b[^|;&]*\.jsonl\s*(?:$|[;&|])|\btruncate\b[^|;&]*\.jsonl")


def block(msg):
    print(f"consent-guard: BLOCKED - {msg}", file=sys.stderr)
    return 2


def without_message(seg, names=()):
    """The segment with its message words taken out, or the segment unchanged when that cannot be done safely.

    The segment is split with shlex; a message is the single word that follows a MESSAGE_FLAGS flag (or the value of
    `--flag=`). Nothing is taken out when the segment does not split, holds $ or a backtick (the message would run
    code), or when the word after the flag is a shell operator or names the consent directory (only a message that
    names a record file in prose is the shape that was refused by mistake). The rest is joined back as plain words, quotes
    removed, so a `>` that was quoted still counts as a write shape: that refuses more, never less."""
    import shlex
    if "$" in seg or "`" in seg:
        return seg
    try:
        lex = shlex.shlex(seg, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ""   # shlex would drop `a#>f` as a comment; the shell writes f. A real comment stays checked.
        words = list(lex)
    except ValueError:
        return seg
    ops = set("();<>|&")
    plain = [w for w in words if not re.match(r"^\w+=", w)]
    sub = [w for w in plain[1:] if not w.startswith("-")][:2]
    known = (plain[:1] == ["git"] and sub[:1] and sub[0] in MESSAGE_GIT
             or plain[:1] == ["gh"] and len(sub) == 2 and sub[0] in ("pr", "issue", "release") and sub[1] in MESSAGE_GH)
    if not known:   # an alias (git w, a '!' alias in ~/.gitconfig) could run its words: keep them
        return seg

    def prose(w):
        return not (set(w) <= ops) and not any(n in w for n in names) and not re.search(r"\.factory/[^\s/]+/consent", w)
    out, i, cut = [], 0, False
    while i < len(words):
        w = words[i]
        if w in MESSAGE_FLAGS and i + 1 < len(words) and prose(words[i + 1]):
            i, cut = i + 2, True
            continue
        if any(w.startswith(f + "=") for f in MESSAGE_FLAGS if f.startswith("--")) and prose(w):
            i, cut = i + 1, True
            continue
        out.append(w)
        i += 1
    return " ".join(out) if cut else seg


# A commit or PR message written as a quoted heredoc: -m "$(cat <<'EOF' ... EOF\n)". With the delimiter quoted the
# shell expands nothing inside, so the lines are plain text. Only this exact shape is recognised; anything else in
# the $( ) keeps the command as it is (and the record rules read every line of it).
HEREDOC_MESSAGE = re.compile(
    r"^(\s*(?:git\s+(?:commit|tag)|gh\s+(?:pr|issue|release)\s+(?:create|edit|comment|review|merge))(?:\s[^\n$`;&|<>()]*?)?"
    r"\s(?:-m|--message|--title|--body|--notes)\s+)\"\$\(cat\s+<<-?\s*'([A-Za-z_]\w*)'\n(.*?)\n\2\n\s*\)\"", re.S)


def heredoc_message_out(cmd):
    """The command with a heredoc commit or PR message replaced by the word MESSAGE, so its prose lines are not read as
    commands. Unchanged when the command has another shape or sets an option that runs a program."""
    m = HEREDOC_MESSAGE.match(cmd)
    if not m or git_runs_code(m.group(1)) or "\n" + m.group(2) + "\n" in "\n" + m.group(3) + "\n":
        return cmd
    return m.group(1) + "MESSAGE" + cmd[m.end():]


def git_runs_code(seg):
    """True when a git command carries an option that runs another program (-c ..., --config-env, --exec, -x, or a
    GIT_*= variable in front)."""
    import shlex
    try:
        words = shlex.split(seg)
    except ValueError:
        words = seg.split()
    return any(GIT_RUNS_CODE.search(w) for w in words) or bool(re.search(r"(?<!\S)-c\s|--config-env|--exec\b", seg))


def hook_run(seg):
    """The hook script a segment runs (as the command or as an interpreter's script), else None."""
    words = [w.strip("'\"") for w in seg.split()]
    while words and (words[0] in WRAPPERS or re.match(r"^\w+=", words[0])):
        words = words[1:]
    if not words:
        return None
    target = words[0]
    if INTERP.match(os.path.basename(words[0])):
        target = next((w for w in words[1:] if not w.startswith("-")), "")
    return target if HOOK_SCRIPT.search(target) else None


def main() -> int:
    try:
        p = json.load(sys.stdin)
    except Exception as exc:
        return block(f"could not parse the tool payload ({exc}).")
    import _consent
    tool, ti = p.get("tool_name", ""), p.get("tool_input") or {}
    cdir = os.path.realpath(_consent.consent_dir())
    projects = os.path.realpath(os.path.expanduser("~/.claude/projects"))
    key = os.path.join(cdir, _consent.KEY_NAME)
    if tool in ("Read", "Grep"):
        fp = ti.get("file_path") or ti.get("path") or ""
        rp = os.path.realpath(os.path.expanduser(fp)) if fp else ""
        if rp and rp == key:
            return block("the record key is not read by tools: with it any record line could be signed. "
                         "`python3 .claude/hooks/_consent.py status` shows live consents.")
        if tool == "Grep" and rp and os.path.isdir(rp) and (rp == cdir or rp.startswith(cdir + os.sep)):
            return block("a Grep of the consent directory would read the record key. Grep one record file instead "
                         "(agent-runs.jsonl, owner-closed.tsv), or run `grep` on it in Bash.")
        return 0
    if tool in ("Write", "Edit", "NotebookEdit", "MultiEdit"):
        fp = ti.get("file_path") or ti.get("notebook_path") or ""
        rp = os.path.realpath(os.path.expanduser(fp)) if fp else ""
        if rp and (rp == cdir or rp.startswith(cdir + os.sep)):
            return block(f"{fp} is a consent file or a gate record. Consent comes from the owner's prompt; the records "
                         "are written by hooks.")
        if rp.startswith(projects + os.sep) and rp.endswith(".jsonl"):
            return block(f"{fp} is a session transcript; it is never edited.")
        return 0
    if tool != "Bash":
        return 0
    cmd = ti.get("command", "") or ""
    if re.search(r"\bFACTORY_(?:STATE_DIR|ROOT)[\"']?\]?\s*=", cmd):
        return block("FACTORY_STATE_DIR and FACTORY_ROOT are the tests' overrides; a command may not set them. "
                     "Run the tests with `python3 -m unittest discover scripts/tests` (they set both themselves).")
    if _consent.KEY_NAME in cmd:
        return block("this command names the record key. Only the hooks and draft.py read it.")
    if INLINE_PY.search(cmd) and IMPORT_RECORDS.search(cmd):
        return block("this inline Python imports _consent. The record functions belong to the hooks; commands may run "
                     "`python3 .claude/hooks/_consent.py check|status`.")
    names = (cdir, _consent.consent_dir(), re.sub(r"^" + re.escape(os.path.expanduser("~")), "~", _consent.consent_dir()))
    for seg in re.split(r"&&|\|\||[;|\n]", heredoc_message_out(cmd)):
        h = hook_run(seg)
        if h and not CLI_OK.search(seg):
            return block(f"this command runs the hook {h} by hand. Hooks run from the harness; a hand-fed payload "
                         "would write gate records.")
        first = [w for w in seg.split() if not re.match(r"^\w+=", w)][:1]
        if first and first[0] in ("git", "gh"):
            raw_names = any(n in seg for n in names) or re.search(r"\.factory/[^\s/]+/consent|" + RECORD_FILES, seg)
            if raw_names and first[0] == "git" and git_runs_code(seg):
                return block("this git command sets an option that runs another program (-c alias/pager/editor/"
                             "sshCommand, --config-env, --exec, GIT_*=) and names the consent directory or a gate "
                             "record. Run the git command without that option, or name the record in another command.")
            seg = without_message(seg, names)
        names_dir = any(n in seg for n in names) or re.search(r"\.factory/[^\s/]+/consent", seg)
        names_rec = re.search(RECORD_FILES, seg)
        if not names_dir and not names_rec:
            continue
        if CLI_OK.search(seg) and ">" not in seg:
            continue
        words = seg.split()
        if words and words[0] == "rm":
            # rm revokes a consent file. The run log, the owner's closures and the draft copies are records the
            # release and mail gates read: removing them would reopen or drop findings.
            if names_rec or not all(CONSENT_JSON.search(w) for w in words[1:] if not w.startswith("-")):
                return block("rm in the consent directory may only revoke a consent file (PROD.json, SEND.json ...). The "
                             "run log, owner-closed.tsv and drafts/ are records the gates read.")
            continue
        if ">" in seg or WRITE_CMD.search(seg):
            return block("this command writes to the consent directory or a gate record. Consent comes from the "
                         "owner's prompt only, and the run log, owner-closed.tsv and drafts/ are written by hooks.")
        if names_dir and (not words or words[0] not in READ_ONLY):
            return block("this command touches the consent directory. Consent comes from the owner's prompt only; "
                         "reading (ls, cat) and revoking (rm) are the only things a command may do there.")
    if re.search(r"\.claude/projects|transcript", cmd, re.I) and ".jsonl" in cmd and TRANSCRIPT_WRITE.search(cmd):
        return block("this command writes into a session transcript (.jsonl); transcripts are never edited.")
    for m in SEND_RUN.finditer(cmd):
        args = m.group(1)
        if "--help" in args or re.search(r"(^|\s)-h(\s|$)", args):
            continue
        d = re.search(r"--draft(?:-id)?[\s=]+(\S+)", args)
        did = d.group(1).strip("'\"") if d else None
        if not _consent.live("SEND", did):
            return block("scripts/send.py needs the owner's send instruction. " + _consent.refusal("SEND"))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:   # a bug here must not stop all Bash; prod-guard and send.py check consent themselves
        print(f"consent-guard: internal error {exc!r}; passing", file=sys.stderr)
        sys.exit(0)
