#!/usr/bin/env python3
"""PreToolUse on Bash: the release gate. `gh pr merge` and `gh release create` need a clean end review on record.
Passing tests do not show that every user-visible surface is still there; that question belongs to a review, and a
habit is not a record.

A merge of PR N is refused unless:
  - a recorded reviewer run (SubagentStop log, REVIEWER_AGENTS, signed) of today or yesterday has the PR as its own
    subject (the scope line of its final message, at the review block's sha when both name one) and says pass, and no
    reviewer run of the PR that finished after it started says fail (_lib.run_verdict). A run id reused for another
    subject does not count for that second subject, and a review block that cites `run: <id>` must cite a run of this PR only
    (_lib.cited_runs_problem). The task file alone does not carry a pass: its author can type one;
  - the latest `## Review` block naming the PR (`PR #12` or `owner/repo#12`) in each task file carries a verdict line
    dated today or yesterday (UTC; the date is on the verdict line or on the heading), and that verdict is pass.
    The LAST dated verdict for the PR in a file is that file's verdict: a later `fail` blocks, a later `pass` clears.
    When the command names the repo (--repo), the block must name that repo, so #12 of one repo never passes for another;
  - no finding is open and no 'not checked' / 'unverified' / 'could not check' line is unresolved, for this PR or
    for ANY other PR of the same repo. A finding raised on a feature PR rides into the release that carries it, and
    this hook cannot see offline which PRs a release carries, so every open item in the repo blocks every merge.
A release (`gh release create|edit`, or `gh api` POST/PATCH on repos/<o>/<r>/releases with or without the leading
slash) is refused while any item is open in that repo (every repo when --repo is absent). Not seen: a pushed tag
that starts a release workflow, a release made in the web UI.
A `git push` from a CLIENT_REPOS checkout that writes PROD_BRANCH (factory.conf, default main) is refused: `main`,
`HEAD:main`, `+main`, `refs/heads/main`, `:main`, `--force`, `--all`, `--mirror`, and a bare `git push` while main is
checked out. The production branch moves only through `gh pr merge`, which checks the review. The checkout is the
payload's cwd, any `cd`/`pushd` earlier in the command (in a subshell or a group too), `git -C`, `--git-dir`,
`--work-tree` or GIT_DIR=/GIT_WORK_TREE=; `bash|sh|zsh -c '...'` and `eval` are read as commands. Not seen (listed in
docs/harness.md): aliases, functions, scripts, a directory or refspec in a variable, xargs/find -exec/timeout/env -C.
How an item closes: _lib.CLOSE_HOW. Fails closed on an unparseable payload or a broken import."""
import datetime
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
try:
    from _lib import (CLOSE_HOW, CONF, OWNER, ROOT, VERDICT_RX, _conf, _same, _subjects, cited_runs_problem,
                      describe_open, file_text, is_pass, open_items, read_payload, review_blocks, run_verdict)
except Exception as exc:   # a broken shared module must refuse, not wave the merge through
    print(f"pr-merge-gate: cannot load its helpers ({exc!r}); refusing.", file=sys.stderr)
    sys.exit(2)

MERGE = re.compile(r"\bgh\s+pr\s+merge\b|pulls/\d+/merge\b")
# `gh api` takes the path with or without a leading slash: repos/o/r/releases and /repos/o/r/releases. A plain GET of
# that path reads; POST (or any -f/-F field, which makes gh POST) creates a release and PATCH can publish a draft one.
RELEASE = re.compile(r"\bgh\s+release\s+(?:create|edit)\b|(?:^|[\s/\"'])repos/[\w.-]+/[\w.-]+/releases\b")
API_WRITE = re.compile(r"(?:-X|--method)[\s=]*[\"']?(?:POST|PATCH|PUT)\b|\s(?:-f|-F|--field|--raw-field|--input)[\s=]", re.I)
GH_RELEASE = re.compile(r"\bgh\s+release\s+(?:create|edit)\b")


def is_release(cmd):
    return bool(GH_RELEASE.search(cmd) or (RELEASE.search(cmd) and API_WRITE.search(cmd)))
PRNUM = re.compile(r"\bgh\s+pr\s+merge\s+(?:[^\d\s#][^\s]*\s+)*?#?(\d+)\b|pulls/(\d+)/merge")
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _git_branch(d):
    import subprocess
    try:
        return subprocess.run(["git", "-C", d, "symbolic-ref", "--short", "-q", "HEAD"], capture_output=True,
                              text=True, timeout=10).stdout.strip()
    except Exception:
        return ""


SHELLS = ("bash", "sh", "zsh", "dash", "ksh")
WRAP = ("env", "nohup", "command", "exec", "time", "sudo", "builtin")
SEP = set("();|&<>")


def _segments(cmd):
    """The command split into simple commands with shlex: a word made only of ( ) ; | & < > ends one, and so do the
    braces of a group. A command that does not split keeps the old plain-text split."""
    import shlex
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ""   # shlex would drop `a#;git push` as a comment; the shell runs it
        words = list(lex)
    except ValueError:
        return [seg.split() for seg in re.split(r"&&|\|\||[;|\n()]", cmd)]
    out, cur = [], []
    for w in words:
        if (w and set(w) <= SEP) or w in ("{", "}"):
            if cur:
                out.append(cur)
            cur = []
        else:
            cur.append(w)
    if cur:
        out.append(cur)
    return out


def prod_push(cmd, cwd, _bases=None, _depth=0):
    """(checkout, why) when the command pushes the production branch of a client repo, else None.

    Every directory the command could be in is kept: the cwd and each `cd`/`pushd` target, also one made inside a
    subshell, so a push after `(cd x)` is checked in both places (a guess that refuses more, never less). `bash -c`,
    `sh -c` and `eval` are read again as commands. `git -C`, `--git-dir`, `--work-tree` and GIT_DIR=/GIT_WORK_TREE=
    name the checkout."""
    branches = set(_conf.words("PROD_BRANCH", CONF))
    clients = {str(r) for r in _conf.repos(CONF)}
    if not branches or not clients or _depth > 4:
        return None
    bases = list(_bases or [os.path.realpath(cwd or ROOT)])
    for words in _segments(cmd):
        env_dirs = []
        while words and (os.path.basename(words[0]) in WRAP or re.match(r"^\w+=", words[0])):
            m = re.match(r"^GIT_(?:DIR|WORK_TREE)=(.+)$", words[0])
            if m:
                env_dirs.append(m.group(1))
            words = words[1:]
        while words and words[0].startswith("-") and not env_dirs and words[:1] != ["-"]:   # env -i, sudo -E ...
            words = words[1:]
        words = words[:next((k for k, w in enumerate(words) if w.startswith("#")), len(words))]   # a shell comment
        if not words:
            continue
        name = os.path.basename(words[0])
        if name in ("cd", "pushd") and len(words) > 1:
            seen = bases + [os.path.realpath(os.path.join(b, os.path.expanduser(words[1]))) for b in bases]
            bases = list(dict.fromkeys(seen))[-64:]
            continue
        if name == "eval" and len(words) > 1:
            hit = prod_push(" ".join(words[1:]), cwd, bases, _depth + 1)
            if hit:
                return hit
            continue
        if name in SHELLS:
            for k, w in enumerate(words[1:], 1):
                if re.match(r"^-[a-zA-Z]*c[a-zA-Z]*$", w) and k + 1 < len(words):
                    hit = prod_push(words[k + 1], cwd, bases, _depth + 1)
                    if hit:
                        return hit
                    break
            continue
        if name != "git":
            continue
        dirs, i, explicit = list(bases), 1, []
        while i < len(words) and words[i].startswith("-"):   # git's own options before the subcommand
            w = words[i]
            opt, eq, val = w.partition("=")
            if opt in ("-C", "--git-dir", "--work-tree") and (eq or i + 1 < len(words)):
                if not eq:
                    val, i = words[i + 1], i + 1
                if opt == "-C":
                    dirs = [os.path.join(d, os.path.expanduser(val)) for d in dirs]
                else:
                    explicit += [os.path.join(d, os.path.expanduser(val)) for d in dirs]
            elif w in ("-c", "--namespace", "--config-env", "--exec-path", "--super-prefix") and not eq:
                i += 1
            i += 1
        if i >= len(words) or words[i] != "push":
            continue
        explicit += [os.path.join(b, os.path.expanduser(e)) for e in env_dirs for b in dirs]
        hits = [os.path.realpath(d) for d in (explicit or dirs)]
        hits = [d for d in hits if any(d == c or d.startswith(c + os.sep) for c in clients)]
        if not hits:
            continue
        d = hits[0]
        heads = {h: _git_branch(h) for h in hits}
        args, pos, j = words[i + 1:], [], 0
        while j < len(args):
            a = args[j]
            if a in ("--all", "--mirror"):
                return d, f"`git push {a}` writes every branch, {'/'.join(sorted(branches))} too"
            if a in ("-o", "--push-option", "--repo", "--receive-pack", "--exec"):
                j += 2
                continue
            if not a.startswith("-"):
                pos.append(a)
            j += 1
        refspecs = pos[1:]
        if not refspecs:
            for h, cur in heads.items():
                if cur in branches:
                    return h, f"a bare `git push` with {cur} checked out"
            continue
        for r in refspecs:
            dst = r.lstrip("+").split(":")[-1]
            dst = re.sub(r"^refs/heads/", "", dst)
            for h, cur in heads.items():
                if dst in branches or (dst == "HEAD" and ":" not in r and cur in branches):
                    return h, f"the refspec {r!r} writes {dst if dst != 'HEAD' else cur}"
    return None


def verdicts(num, repo):
    """[(file, verdict, line)] : the last fresh verdict for this PR in each task file."""
    import glob
    today = datetime.datetime.now(datetime.timezone.utc).date()
    fresh = {str(today), str(today - datetime.timedelta(days=1))}
    ref = re.compile(rf"(?:PR\s*#{num}\b|{re.escape(repo)}#{num}\b)" if repo else rf"(?:PR\s*|[\w.-]+/[\w.-]+)#{num}\b", re.I)
    out, rounds = [], 0
    for path in sorted(glob.glob(os.path.join(ROOT, "tasks", "**", "*.md"), recursive=True)):
        if os.path.basename(path) == "TEMPLATE.md":
            continue
        last = None
        for block in re.split(r"(?m)^(?=## )", file_text(path)):
            if not block.startswith("## Review") or not ref.search(block):
                continue
            head_dates = set(DATE.findall(block.split("\n", 1)[0]))
            for line in block.split("\n"):
                m = VERDICT_RX.search(line)
                if m and (set(DATE.findall(line)) or head_dates) & fresh:
                    rounds += m.group(1).lower() in ("pass", "fail")   # a lane's own nits/findings line is not a round
                    last = (os.path.relpath(path, ROOT), "pass" if is_pass(m.group(1)) else m.group(1).lower(),
                            line.strip()[:110])
        if last:
            out.append(last)
    return out, rounds


def repo_arg(cmd):
    rm = re.search(r"(?:--repo|-R)[\s=]+([\w.-]+/[\w.-]+)|repos/([\w.-]+/[\w.-]+)/(?:pulls|releases)", cmd)
    return next((g for g in (rm.groups() if rm else ()) if g), None)


def in_repo(repo):
    r = repo.lower() if repo else None
    return lambda s: s[0] == "pr" and (r is None or s[1] is None or s[1] == r)


def refuse_open(what, items):
    print(f"pr-merge-gate: BLOCKED - {what}: {len(items)} review item(s) still open.\n{describe_open(items)}\n"
          f"  {CLOSE_HOW}", file=sys.stderr)
    return 2


def main() -> int:
    p = read_payload()
    if p is None:
        print("pr-merge-gate: could not parse the tool payload; refusing.", file=sys.stderr)
        return 2
    cmd = (p.get("tool_input") or {}).get("command", "") or ""
    if p.get("tool_name") != "Bash":
        return 0
    pushed = prod_push(cmd, p.get("cwd"))
    if pushed:
        print(f"pr-merge-gate: BLOCKED - a direct push to the production branch of {pushed[0]}: {pushed[1]}. "
              "The production branch moves only through `gh pr merge <n> --repo <owner/repo>`, which checks the end "
              "review. Push a feature branch and open a PR.", file=sys.stderr)
        return 2
    repo = repo_arg(cmd)
    if is_release(cmd) and not MERGE.search(cmd):
        items = open_items(in_repo(repo))
        return refuse_open(f"a release of {repo or 'any repo'}", items) if items else 0
    if not MERGE.search(cmd):
        return 0
    m = PRNUM.search(cmd)
    num = next((g for g in (m.groups() if m else ()) if g), None)
    if not num:
        print("pr-merge-gate: BLOCKED - could not read the PR number; merge with an explicit number "
              "(`gh pr merge <n> --repo <owner/repo>`).", file=sys.stderr)
        return 2
    found, rounds = verdicts(num, repo)
    fails = [f for f in found if f[1] != "pass"]
    name = f"{repo}#{num}" if repo else f"PR #{num}"
    if found and not fails:
        today = datetime.datetime.now(datetime.timezone.utc).date()
        subj = ("pr", repo.lower() if repo else None, num)
        shas = [b["sha"] for b in review_blocks() if b.get("sha") and any(_same(subj, x) for x in _subjects(b))]
        ok, why = run_verdict(subj, {str(today), str(today - datetime.timedelta(days=1))}, sha=shas[-1] if shas else None)
        if ok:
            why = cited_runs_problem(subj)
            ok = why is None
        if not ok:
            print(f"pr-merge-gate: BLOCKED - the task file says pass for {name}, but {why}. The task file is the "
                  f"author's copy; the pass must also come from the reviewer run itself, whose final message names "
                  f"{repo + '#' + num if repo else 'owner/repo#' + num} and ends with a verdict line.", file=sys.stderr)
            return 2
        items = open_items(in_repo(repo))
        return refuse_open(f"the review of {name} passed, but the repo is not clean", items) if items else 0
    out = [f"pr-merge-gate: BLOCKED - no passing review on record for {name}."]
    for f in fails:
        out.append(f"  latest verdict is {f[1].upper()} in {f[0]}: {f[2]}")
    limit = _conf.number("MAX_REVIEW_ROUNDS", CONF)
    if fails and rounds >= limit:
        out.append(f"  {rounds} review rounds are on record (MAX_REVIEW_ROUNDS={limit}). Stop the loop and take what "
                   f"keeps failing to {OWNER}.")
    else:
        out.append(f"  Needed: a `## Review` block in the task file that names {name}, written by the reviewer agent "
                   "(never the author), with a `verdict: pass` line dated today or yesterday (UTC). Fix the findings, "
                   "get the review, then merge.")
    print("\n".join(out), file=sys.stderr)
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:
        print(f"pr-merge-gate: internal error {exc!r}; refusing the merge.", file=sys.stderr)
        sys.exit(2)
