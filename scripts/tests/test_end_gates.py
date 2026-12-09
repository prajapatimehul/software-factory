"""The release gate at its two exits: `gh pr merge` / `gh release create` (pr-merge-gate) and a production deploy
(prod-guard). Each refusal test starts from a state that passes and leaves exactly one condition unmet.

    python3 -m unittest discover scripts/tests
"""
import os
import unittest

from test_hooks import TODAY, HookCase

MERGE = "gh pr merge 12 --repo acme/acme-app --squash"
PASS_12 = f"## Review — {TODAY} 10:00 UTC — scope: acme/acme-app#12\nverdict: pass\n- not checked: none\n"
DEPLOY = ("aws lambda update-function-code --function-name export --zip-file fileb://export.zip --profile acme-prod "
          "# PROD-WRITE-OK T-001")


class EndGateCase(HookCase):
    def task(self, rel, *blocks):
        self.write(rel, "# task\n\n" + "\n".join(blocks) + "\n## Next\n-\n")


class MergeGate(EndGateCase):
    def setUp(self):
        super().setUp()
        self.reviewer_run("rev-0", "Review of acme/acme-app#12\nverdict: pass")   # the reviewer's own pass

    def merge(self, cmd=MERGE):
        return self.pre("pr-merge-gate", "Bash", command=cmd)

    def test_clean_passing_review_merges(self):
        self.task("tasks/T-001-export.md", PASS_12)
        self.assertAllowed(self.merge())

    def test_open_finding_under_a_pass_verdict_blocks(self):
        self.task("tasks/T-001-export.md", PASS_12 + "- FINDING 1 [CONFIRMED] [high]: the export drops the last page\n")
        r = self.merge()
        self.assertBlocked(r)
        self.assertIn("F1", r.stderr)

    def test_not_checked_line_blocks(self):
        self.task("tasks/T-001-export.md", PASS_12.replace(
            "- not checked: none", "- not checked: speed of the filtered reads on prod-size data"))
        r = self.merge()
        self.assertBlocked(r)
        self.assertIn("not checked", r.stderr)

    def test_unverified_and_could_not_check_lines_block(self):
        for line in ("- production latency was unverified", "- could not check the prod column type"):
            self.task("tasks/T-001-export.md", PASS_12 + line + "\n")
            self.assertBlocked(self.merge(), line)

    def test_not_checked_line_is_closed_by_a_newer_review_without_it(self):
        old = PASS_12.replace("- not checked: none", "- not checked: prod speed")
        self.task("tasks/T-001-export.md", old, PASS_12)
        self.assertAllowed(self.merge())

    def test_feature_pr_finding_blocks_the_release_pr(self):
        self.task("tasks/T-001-export.md", f"## Review — {TODAY} — scope: acme/acme-app#12\nverdict: fail\n"
                  "- F1 [Important] the export drops the last page\n")
        self.task("tasks/T-002-release.md", PASS_12.replace("#12", "#13"))
        self.reviewer_run("rev-13", "Review of acme/acme-app#13\nverdict: pass")
        self.reviewer_run("rev-d13", "Review of acme/acme-data#13\nverdict: pass")
        r = self.merge("gh pr merge 13 --repo acme/acme-app")
        self.assertBlocked(r)
        self.assertIn("acme/acme-app#12 F1", r.stderr)
        # the same number in another repo is not held back by acme-app's finding
        self.task("tasks/T-003-data.md", PASS_12.replace("acme/acme-app#12", "acme/acme-data#13"))
        self.assertAllowed(self.merge("gh pr merge 13 --repo acme/acme-data"))

    def test_resolved_line_typed_by_the_author_does_not_close(self):
        self.task("tasks/T-001-export.md", PASS_12 + "- F1 [Important] the export drops the last page\n"
                  "- resolved F1: cmd: `pytest -k export` -> 12 passed\n")
        self.assertBlocked(self.merge())

    def test_reviewer_run_closes_a_finding(self):
        self.task("tasks/T-001-export.md", PASS_12 + "- F1 [Important] the export drops the last page\n")
        self.reviewer_run("rev-2", "Review of acme/acme-app#12\nresolved F1: cmd: `pytest -k export` -> 12 passed\nverdict: pass")
        self.assertAllowed(self.merge())

    def test_a_run_that_is_not_a_reviewer_does_not_close(self):
        self.task("tasks/T-001-export.md", PASS_12 + "- F1 [Important] the export drops the last page\n")
        self.reviewer_run("gp-1", "Review of acme/acme-app#12\nresolved F1: cmd: `pytest -k export` -> 12 passed",
                          agent_type="general-purpose")
        self.assertBlocked(self.merge())

    def test_finding_raised_by_a_run_stays_open_and_its_raiser_cannot_close_it(self):
        self.task("tasks/T-001-export.md", PASS_12)   # the finding was never copied into the task file
        self.reviewer_run("rev-1", "Review of acme/acme-app#12\n- F1 [Important] the export drops the last page\nverdict: fail")
        self.assertBlocked(self.merge(), "a run's finding is open even when the task file has no trace of it")
        self.reviewer_run("rev-1", "acme/acme-app#12\nresolved F1: cmd: `pytest -k export` -> 12 passed")
        self.assertBlocked(self.merge(), "the run that raised F1 cannot close it")
        self.reviewer_run("rev-2", "acme/acme-app#12\nresolved F1: cmd: `pytest -k export` -> 12 passed\nverdict: pass")
        self.assertAllowed(self.merge())

    def test_owner_finding_ok_closes_and_a_description_of_it_does_not(self):
        self.task("tasks/T-001-export.md", PASS_12 + "- F1 [Important] the export drops the last page\n")
        self.prompt("consent-capture", "closing this needs a FINDING-OK acme/acme-app#12 F1 from me")
        self.assertBlocked(self.merge())
        self.prompt("consent-capture", "FINDING-OK acme/acme-app#12 F1, the page limit is accepted")
        self.assertAllowed(self.merge())

    def test_the_run_log_cannot_be_removed(self):
        log = self.state / "consent" / "agent-runs.jsonl"
        self.assertBlocked(self.pre("consent-guard", "Bash", command=f"rm {log}"))
        self.assertBlocked(self.pre("consent-guard", "Bash", command=f"rm -rf {log.parent}"))
        self.assertAllowed(self.pre("consent-guard", "Bash", command=f"rm {log.parent / 'PROD.json'}"))

    def test_release_create_is_refused_while_a_finding_is_open(self):
        cmd = "gh release create v1.4.0 --repo acme/acme-app --generate-notes"
        self.task("tasks/T-001-export.md", PASS_12)
        self.assertAllowed(self.merge(cmd))
        self.task("tasks/T-001-export.md", PASS_12 + "- F1 [Important] the export drops the last page\n")
        self.assertBlocked(self.merge(cmd))


class ReleaseThroughTheApi(EndGateCase):
    def setUp(self):
        super().setUp()
        self.task("tasks/T-001-export.md", PASS_12 + "- F1 [Important] the export drops the last page\n")

    def test_gh_api_release_with_or_without_the_leading_slash_is_refused(self):
        for cmd in ("gh api -X POST repos/acme/acme-app/releases -f tag_name=v1",
                    "gh api repos/acme/acme-app/releases -f tag_name=v1",
                    "gh api --method POST /repos/acme/acme-app/releases -f tag_name=v1",
                    "gh api -X PATCH repos/acme/acme-app/releases/77 -F draft=false",
                    "gh release edit v1 --repo acme/acme-app --draft=false"):
            self.assertBlocked(self.pre("pr-merge-gate", "Bash", command=cmd), cmd)

    def test_reading_releases_is_not_a_release(self):
        self.assertAllowed(self.pre("pr-merge-gate", "Bash", command="gh api repos/acme/acme-app/releases/latest"))


class ProdBranchPush(EndGateCase):
    """A direct push to the production branch of a client repo skips the merge review, so it is refused."""
    def setUp(self):
        super().setUp()
        import subprocess
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.client)], check=True)

    def push(self, cmd, cwd=None):
        return self.run_hook("pr-merge-gate", {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                               "tool_input": {"command": cmd}}, cwd=str(cwd or self.client))

    def test_push_to_prod_branch_refused(self):
        for cmd in ("git push origin main", "git push origin HEAD:main", "git push origin +main",
                    "git push --force origin main", "git push -f origin feature:refs/heads/main",
                    "git push origin :main", "git push --all origin", "git push", "git push origin HEAD"):
            self.assertBlocked(self.push(cmd), cmd)
        for cmd in ("git -C ../acme-app push origin main", "cd ../acme-app && git push origin HEAD:main"):
            self.assertBlocked(self.push(cmd, cwd=self.root), cmd)

    def test_push_through_a_subshell_a_shell_or_a_git_dir_is_refused(self):
        for cmd in ("(cd ../acme-app && git push origin main)",
                    "( cd ../acme-app; git push origin main )",
                    "{ cd ../acme-app; git push origin main; }",
                    "git --git-dir=../acme-app/.git push origin main",
                    "git --git-dir ../acme-app/.git push origin main",
                    "git --work-tree=../acme-app --git-dir ../acme-app/.git push origin main",
                    "GIT_DIR=../acme-app/.git git push origin main",
                    "bash -c 'cd ../acme-app && git push origin main'",
                    "sh -c \"git -C ../acme-app push origin main\"",
                    "bash -lc 'cd ../acme-app; git push origin HEAD:main'",
                    "eval 'cd ../acme-app && git push origin main'",
                    "(cd ../acme-app) ; cd ../acme-app && git push origin main",
                    "pushd ../acme-app && git push origin main",
                    "cd ../acme-app && git push origin feature a#; git push origin main"):
            self.assertBlocked(self.push(cmd, cwd=self.root), cmd)
        for cmd in ("(cd ../acme-app && git push origin feature)", "bash -c 'cd ../acme-app && git status'",
                    "git --git-dir=../acme-app/.git log main"):
            self.assertAllowed(self.push(cmd, cwd=self.root), cmd)

    def test_feature_pushes_and_other_repos_pass(self):
        for cmd in ("git push origin feature", "git push -u origin feature:feature", "git push origin v1.2:v1.2",
                    "git fetch origin main", "git log origin/main"):
            self.assertAllowed(self.push(cmd), cmd)
        self.assertAllowed(self.push("git push origin main", cwd=self.root))   # this repo is not a client repo


class SwarmLanes(EndGateCase):
    """swarm-review.py writes one block per lane; the not-checked line of lane 1 or 2 must reach the merge gate."""
    SHA = "abc1234"

    def lane(self, n, lens, body, verdict="pass"):
        return (f"## Review — {TODAY} acme/acme-app#12 at {self.SHA} — reviewer {n} ({lens})\n{body}\n"
                f"verdict: {verdict}\n")

    def round_(self, lane1="- not checked: none", lane2="- not checked: none", lane3="- not checked: none", verdict="pass"):
        return (self.lane(1, "claims + surfaces", lane1) + "\n" + self.lane(2, "security", lane2) + "\n"
                + self.lane(3, "tests", lane3)
                + f"\n### Swarm verdict — {TODAY} acme/acme-app#12 at {self.SHA}: PASS — round 1/3\n"
                  "| lane | tag | where | finding | cmd → output |\n|---|---|---|---|---|\n"
                  "| – | – | – | no findings reported | – |\n"
                  f"- {TODAY} verdict: {verdict} — swarm of 3 lane(s) on acme/acme-app#12 at {self.SHA}: PASS\n")

    def setUp(self):
        super().setUp()
        self.reviewer_run("lane-1", "Review of acme/acme-app#12 lane 1\nverdict: pass")

    def merge(self):
        return self.pre("pr-merge-gate", "Bash", command=MERGE)

    def test_clean_round_merges(self):
        self.task("tasks/T-001-export.md", self.round_())
        self.assertAllowed(self.merge())

    def test_security_lane_not_checked_line_blocks(self):
        self.task("tasks/T-001-export.md", self.round_(lane2="- Not checked: who can call the new resolver; cross-org reads"))
        r = self.merge()
        self.assertBlocked(r)
        self.assertIn("who can call the new resolver", r.stderr)

    def test_backtest_lane_one_prod_timing_line(self):
        """The shape of a real escape: the prod-timing item sat in reviewer 1, an unrelated 'live env' item in lane 3.
        A later lane-3 block without its item must not release lane 1's."""
        first = self.round_(lane1="- Not checked: refresh timing on prod (needs a live window)",
                            lane3="- not checked: the live env run of the suite")
        self.task("tasks/T-001-export.md", first)
        r = self.merge()
        self.assertBlocked(r)
        self.assertIn("refresh timing on prod", r.stderr)
        self.task("tasks/T-001-export.md", first + "\n" + self.lane(3, "tests", "- not checked: none"))
        r = self.merge()
        self.assertBlocked(r, "a clean lane-3 re-run alone does not close lane 1's item")
        self.assertIn("refresh timing on prod", r.stderr)
        self.assertNotIn("live env", r.stderr)

    def test_a_new_full_round_without_the_line_closes_it(self):
        old = self.round_(lane2="- not checked: cross-org reads")
        self.SHA = "def5678"
        self.task("tasks/T-001-export.md", old + "\n" + self.round_())
        self.assertAllowed(self.merge())


class ReviewerRunVerdict(EndGateCase):
    def setUp(self):
        super().setUp()
        self.task("tasks/T-001-export.md", PASS_12)

    def merge(self):
        return self.pre("pr-merge-gate", "Bash", command=MERGE)

    def test_task_file_pass_without_a_reviewer_run_is_refused(self):
        r = self.merge()
        self.assertBlocked(r)
        self.assertIn("reviewer run", r.stderr)

    def test_a_lane_that_fails_after_another_lane_passed_blocks(self):
        self.reviewer_run("lane-3", "Review of acme/acme-app#12 lane 3\nverdict: pass")
        self.reviewer_run("lane-2", "Review of acme/acme-app#12 lane 2\n| Important | api.py:9 | any org can read |\nverdict: fail")
        self.assertBlocked(self.merge())
        self.reviewer_run("lane-2b", "Review of acme/acme-app#12 lane 2, next round\nverdict: pass")
        self.assertAllowed(self.merge())

    def test_merge_is_not_a_pass_word(self):
        self.reviewer_run("rev-1", "Review of acme/acme-app#12\nverdict: merge")
        self.assertBlocked(self.merge())

    def test_a_hand_appended_run_line_is_ignored(self):
        import json
        log = self.state / "consent" / "agent-runs.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a") as f:
            f.write(json.dumps({"utc": TODAY + "T10:00:00Z", "event": "stop", "agent_id": "x", "agent_type": "work-reviewer",
                                "session_id": "s1", "message": "Review of acme/acme-app#12\nverdict: pass"}) + "\n")
        self.assertBlocked(self.merge())

    def test_a_hand_appended_owner_closure_is_ignored(self):
        self.task("tasks/T-001-export.md", PASS_12 + "- F1 [Important] the export drops the last page\n")
        self.reviewer_run("rev-1", "Review of acme/acme-app#12\nverdict: pass")
        closed = self.state / "consent" / "owner-closed.tsv"
        with open(closed, "a") as f:
            f.write(f"{TODAY}T10:00:00Z\ts1\tFINDING-OK acme/acme-app#12 all\n")
        self.assertBlocked(self.merge())


class RecordGuard(EndGateCase):
    """consent-guard: plain text rules keep the run log, the owner's closures and the key out of agent commands.
    They stop the plain paths, not a determined agent (docs/harness.md); normal work on the home directory passes."""
    def setUp(self):
        super().setUp()
        self.reviewer_run("rev-0", "Review of acme/acme-app#12\nverdict: pass")   # creates the log and the key
        self.c = self.state / "consent"
        (self.tmp / "forged").write_text("x\n")

    def guard(self, cmd):
        return self.pre("consent-guard", "Bash", command=cmd)

    def test_a_write_shape_on_a_record_is_refused(self):
        c, f = self.c, self.tmp / "forged"
        for cmd in (f"echo x >> {c}/agent-runs.jsonl",
                    f"printf x >{c}/owner-closed.tsv",
                    f"printf x | tee -a {c}/owner-closed.tsv",
                    f"cp {f} {c}/agent-runs.jsonl",
                    f"mv {f} {c}/owner-closed.tsv",
                    f"sed -i '' 's/fail/pass/' {c}/agent-runs.jsonl",
                    f"chmod 600 {c}/agent-runs.jsonl",
                    f"ln -sf {f} {c}/agent-runs.jsonl",
                    f"touch {c}/owner-closed.tsv",
                    f"truncate -s 0 {c}/agent-runs.jsonl",
                    f"rm {c}/agent-runs.jsonl",
                    f"rm -rf {c}",
                    f"mv {c} {self.tmp}/old-consent",
                    f"cat {f} >> agent-runs.jsonl",                       # the record file by name alone
                    f"cp {f} {c}/drafts/d1.json",
                    "echo x >> ~/.factory/acme/consent/owner-closed.tsv",  # the ~ and $HOME forms
                    "cp /tmp/x $HOME/.factory/acme/consent/agent-runs.jsonl"):
            self.assertBlocked(self.guard(cmd), cmd)

    def test_running_a_hook_by_hand_is_refused(self):
        for cmd in ("python3 .claude/hooks/subagent-stop.py < fake.json",
                    "echo '{}' | python3 .claude/hooks/subagent-stop.py",
                    "cat p.json | .claude/hooks/consent-capture.py",
                    'python3 "$CLAUDE_PROJECT_DIR"/.claude/hooks/subagent-start.py'):
            self.assertBlocked(self.guard(cmd), cmd)

    def test_importing_the_record_module_inline_is_refused(self):
        for cmd in ('python3 -c "import sys; sys.path.insert(0, \'.claude/hooks\'); import _consent; '
                    '_consent.record_owner_closure(\'FINDING-OK acme/app#12 all\')"',
                    "python3 -c 'from _consent import record_run'",
                    "cd .claude/hooks && python3 -c 'import _consent as c; c.record_run({}, \"stop\")'",
                    "python3 -c \"__import__('_consent').save_draft_copy('d', 'T-001', 'b', 'x')\"",
                    "python3 - <<'EOF'\nimport _consent\n_consent.record_run({}, 'stop')\nEOF",
                    "echo 'import _consent' | python3"):
            self.assertBlocked(self.guard(cmd), cmd)

    def test_the_key_is_never_read(self):
        key = self.c / ".hmac-key"
        self.assertBlocked(self.guard(f"cat {key}"))
        self.assertBlocked(self.pre("consent-guard", "Read", file_path=str(key)))
        self.assertBlocked(self.pre("consent-guard", "Grep", pattern="x", path=str(key.parent)))

    def test_write_and_edit_into_the_record_directory_are_refused(self):
        self.assertBlocked(self.pre("consent-guard", "Write", file_path=str(self.c / "agent-runs.jsonl"), content="x"))
        self.assertBlocked(self.pre("consent-guard", "Edit", file_path=str(self.c / "owner-closed.tsv"),
                                    old_string="a", new_string="b"))

    def test_reads_and_normal_work_pass(self):
        c, st = self.c, self.state
        for cmd in (f"cat {c}/agent-runs.jsonl", f"tail -n 3 {c}/agent-runs.jsonl", f"grep verdict {c}/agent-runs.jsonl",
                    f"wc -l {c}/owner-closed.tsv", f"ls -la {c}", f"ls {st}", f"rm {c}/PROD.json",
                    f"cat {c}/agent-runs.jsonl | python3 -m json.tool",
                    f"cat {c}/agent-runs.jsonl | jq .agent_type",
                    "find ~ -name '*.md' -newer STATE.md", "grep -r TODO ~", "grep -rn agent-runs .claude/hooks",
                    "git log --grep owner-closed", "find . -name '*.py'", "grep -n record_run .claude/hooks/_consent.py",
                    "git diff .claude/hooks/_consent.py", "python3 .claude/hooks/_consent.py status",
                    "python3 .claude/hooks/_consent.py check SEND", "python3 -m unittest discover scripts/tests",
                    "echo done"):
            self.assertAllowed(self.guard(cmd), cmd)
        self.assertAllowed(self.pre("consent-guard", "Read", file_path=str(self.root / "STATE.md")))
        self.assertAllowed(self.pre("consent-guard", "Write", file_path=str(self.tmp / "notes.py"),
                                    content="open('agent-runs.jsonl')\n"))

    def test_a_message_that_names_a_record_is_not_a_write(self):
        c = self.c
        for cmd in ("git commit -m 'consent-guard: rm stale agent-runs.jsonl lines from docs'",
                    'gh pr create --title "cp owner-closed.tsv" --body "we never mv agent-runs.jsonl"',
                    "git tag -a v1 -m 'touch consent/drafts in docs'"):
            self.assertAllowed(self.guard(cmd), cmd)
        for cmd in (f"git show HEAD:x > {c}/agent-runs.jsonl",                       # the write is outside the message
                    'git commit -m "$(echo x >> agent-runs.jsonl)"',                  # a message that runs code
                    f"git commit -m 'x' && cp /tmp/x {c}/owner-closed.tsv"):
            self.assertBlocked(self.guard(cmd), cmd)

    def test_a_quoted_flag_lookalike_does_not_hide_a_redirect(self):
        """The message is the shell word after -m/--message/--title/--body/--notes, as shlex splits it, and nothing
        else: a ` -m '` inside another quoted word does not start a message, so the redirect after it still counts."""
        c = self.c
        for cmd in (f"git status \" -m '\" > {c}/owner-closed.tsv \"'\"",
                    f"git log -1 --format=%B \" -m '\" >> {c}/agent-runs.jsonl \"'\"",
                    f"git commit -m x > {c}/agent-runs.jsonl",                     # unquoted message, real redirect
                    f"git commit -m > {c}/agent-runs.jsonl",                       # -m with no message word
                    f"git commit -n > {c}/agent-runs.jsonl",                       # -n is not a message flag
                    f"git commit -m 'x' -F {c}/agent-runs.jsonl",                  # -F names a file, not prose
                    f"gh pr create --title \"$(cat {c}/owner-closed.tsv)\" --body x",
                    f"git commit -m x a#>{c}/agent-runs.jsonl",                    # `a#` is a word, not a comment
                    f"git commit -m '{c}/agent-runs.jsonl'",                       # a message with the consent path
                    f"gh pr create --title x --body '{c}/owner-closed.tsv'"):
            self.assertBlocked(self.guard(cmd), cmd)

    def test_git_config_that_runs_code_is_refused_next_to_a_record_name(self):
        """-c alias / core.pager / core.editor / core.sshCommand and --exec run a program the record rules cannot read;
        with a record or the consent directory in the same command, such a git command is refused."""
        c = self.c
        for cmd in (f"git -c alias.w='!dd of=\"$1\"' w -m '{c}/agent-runs.jsonl'",
                    f"git -c core.pager='dd of={c}/owner-closed.tsv' log -m 'agent-runs.jsonl'",
                    f"git -c core.editor=vi commit -m 'agent-runs.jsonl'",
                    f"git -c core.sshCommand=ssh push -m 'owner-closed.tsv'",
                    f"git --config-env=core.pager=P log -m 'agent-runs.jsonl'",
                    f"git rebase --exec 'make' main -m 'agent-runs.jsonl'",
                    f"git rebase --exec='make' main -m 'agent-runs.jsonl'"):
            self.assertBlocked(self.guard(cmd), cmd)
        # any -c is refused there, not only the four keys: core.fsmonitor, diff.external, gpg.program ... run code too
        self.assertBlocked(self.guard("git -c user.name=x commit -m 'docs: no agent-runs.jsonl change'"))
        self.assertAllowed(self.guard("git commit -m 'docs: no agent-runs.jsonl change'"))

    def test_grep_of_one_record_file_passes_but_not_of_the_directory(self):
        self.assertAllowed(self.pre("consent-guard", "Grep", pattern="verdict", path=str(self.c / "agent-runs.jsonl")))
        self.assertBlocked(self.pre("consent-guard", "Grep", pattern="x", path=str(self.c)))
        self.assertBlocked(self.pre("consent-guard", "Grep", pattern="x", path=str(self.c / ".hmac-key")))

    def test_the_records_are_read_only_between_hook_writes(self):
        import stat
        for name in ("agent-runs.jsonl", ".hmac-key"):
            mode = stat.S_IMODE(os.stat(self.c / name).st_mode)
            self.assertEqual(mode & 0o222, 0, f"{name} is writable: {oct(mode)}")
        self.reviewer_run("rev-1", "Review of acme/acme-app#12\nverdict: pass")   # the hook still appends
        self.assertEqual(len((self.c / "agent-runs.jsonl").read_text().splitlines()), 4)


class RunSubjectBinding(EndGateCase):
    """A reviewer run counts for the one subject its own final message is about, and a run id counts for one subject."""
    def setUp(self):
        super().setUp()
        self.task("tasks/T-001-export.md", PASS_12)
        self.task("tasks/T-002-other.md", PASS_12.replace("#12", "#13"))

    def merge(self, n=12):
        return self.pre("pr-merge-gate", "Bash", command=f"gh pr merge {n} --repo acme/acme-app")

    def test_reusing_one_run_id_for_a_second_pr_is_refused(self):
        self.reviewer_run("rev-0", "Review of acme/acme-app#12\nverdict: pass")
        self.assertAllowed(self.merge(12))
        # the same reviewer, resumed and pointed at #13: its pass for #13 does not count
        self.reviewer_run("rev-0", "Review of acme/acme-app#13\nverdict: pass")
        r = self.merge(13)
        self.assertBlocked(r)
        self.assertIn("reviewer run", r.stderr)
        self.assertAllowed(self.merge(12))   # its first subject still stands

    def test_a_run_that_mentions_a_second_pr_passes_only_its_own(self):
        self.reviewer_run("rev-0", "## Review — scope: acme/acme-app#12\nalso looked at acme/acme-app#13\nverdict: pass")
        self.assertAllowed(self.merge(12))
        self.assertBlocked(self.merge(13))

    def test_a_cited_run_of_another_subject_is_refused(self):
        self.reviewer_run("rev-12", "Review of acme/acme-app#12\nverdict: pass")
        self.reviewer_run("rev-13", "Review of acme/acme-app#13\nverdict: pass")
        self.task("tasks/T-002-other.md", PASS_12.replace("#12", "#13") + "run: rev-12\n")
        r = self.merge(13)
        self.assertBlocked(r)
        self.assertIn("rev-12", r.stderr)
        self.task("tasks/T-002-other.md", PASS_12.replace("#12", "#13") + "run: rev-13\n")
        self.assertAllowed(self.merge(13))

    def test_one_cited_run_for_two_subjects_is_refused(self):
        self.reviewer_run("rev-12", "Review of acme/acme-app#12\nverdict: pass")
        self.task("tasks/T-001-export.md", PASS_12 + "run: rev-12\n")
        self.assertAllowed(self.merge(12))
        self.task("tasks/T-003-copy.md", PASS_12.replace("#12", "#14") + "run: rev-12\n")
        self.assertBlocked(self.merge(12))

    def test_the_review_block_sha_must_match_the_run_sha(self):
        self.task("tasks/T-001-export.md", PASS_12.replace("acme/acme-app#12", "acme/acme-app#12 at abc1234"))
        self.reviewer_run("rev-old", "## Review — scope: acme/acme-app#12 at 9999999\nverdict: pass")
        self.assertBlocked(self.merge(12))
        self.reviewer_run("rev-new", "## Review — scope: acme/acme-app#12 at abc1234\nverdict: pass")
        self.assertAllowed(self.merge(12))

    def test_a_resolved_line_in_a_run_about_another_pr_does_not_close(self):
        self.task("tasks/T-001-export.md", PASS_12 + "- F1 [Important] the export drops the last page\n")
        self.reviewer_run("rev-0", "Review of acme/acme-app#12\nverdict: pass")
        self.reviewer_run("rev-13", "Review of acme/acme-app#13\nresolved F1 (acme/acme-app#12): cmd: `pytest` -> ok\n"
                                    "verdict: pass")
        self.assertBlocked(self.merge(12))
        self.reviewer_run("rev-2", "Review of acme/acme-app#12\nresolved F1: cmd: `pytest -k export` -> 12 passed\n"
                                   "verdict: pass")
        self.assertAllowed(self.merge(12))


class DeployGate(EndGateCase):
    """prod-guard: with live consent and the token, a deploy still needs the task's clean end review."""
    PASS_T1 = f"## Review — {TODAY} 10:00 UTC — scope: T-001 export release\nverdict: pass\n- not checked: none\n"

    def setUp(self):
        super().setUp()
        self.prompt("consent-capture", "PROD-WRITE-OK")
        self.reviewer_run("rev-0", "End review of T-001 export release\nverdict: pass")

    def deploy(self, cmd=DEPLOY):
        return self.pre("prod-guard", "Bash", command=cmd)

    def test_clean_review_with_consent_deploys(self):
        self.task("tasks/T-001-export.md", self.PASS_T1)
        self.assertAllowed(self.deploy())

    def test_deploy_without_a_review_is_refused(self):
        self.task("tasks/T-001-export.md", "## Evidence\n- nothing yet\n")
        r = self.deploy()
        self.assertBlocked(r)
        self.assertIn("no `## Review` block", r.stderr)

    def test_deploy_with_a_failing_review_is_refused(self):
        self.task("tasks/T-001-export.md", self.PASS_T1.replace("verdict: pass", "verdict: fail"))
        r = self.deploy()
        self.assertBlocked(r)
        self.assertIn("verdict: fail", r.stderr)

    def test_deploy_with_a_stale_review_is_refused(self):
        self.task("tasks/T-001-export.md", self.PASS_T1.replace(TODAY, "2000-01-01"))
        r = self.deploy()
        self.assertBlocked(r)
        self.assertIn("2000-01-01", r.stderr)

    def test_deploy_with_a_not_checked_line_is_refused(self):
        self.task("tasks/T-001-export.md", self.PASS_T1.replace("- not checked: none", "- not checked: prod timing"))
        r = self.deploy()
        self.assertBlocked(r)
        self.assertIn("not checked", r.stderr)

    def test_deploy_is_refused_while_a_pr_finding_is_open(self):
        self.task("tasks/T-001-export.md", self.PASS_T1)
        self.task("tasks/T-002-feature.md", f"## Review — {TODAY} — scope: acme/acme-app#12\nverdict: fail\n"
                  "- F2 [Important] totals are off by one day\n")
        r = self.deploy()
        self.assertBlocked(r)
        self.assertIn("acme/acme-app#12 F2", r.stderr)

    def test_deploy_must_name_its_task(self):
        self.task("tasks/T-001-export.md", self.PASS_T1)
        r = self.deploy(DEPLOY.replace(" T-001", ""))
        self.assertBlocked(r)
        self.assertIn("name exactly one task", r.stderr)

    def test_task_file_pass_without_a_reviewer_run_is_refused(self):
        self.task("tasks/T-002-other.md", self.PASS_T1.replace("T-001", "T-002"))
        r = self.deploy(DEPLOY.replace("T-001", "T-002"))
        self.assertBlocked(r)
        self.assertIn("reviewer run", r.stderr)

    def test_prod_load_replay_with_a_table_missing_finding_is_refused(self):
        """Replay of a real escape: a prod load ran while the reviewer had reported the target table missing."""
        self.task("tasks/T-001-export.md", self.PASS_T1 + "- F1 [Important] TABLE_NOT_FOUND: the load's target table is missing\n")
        for cmd in ("aws glue start-job-run --job-name nightly-load --profile acme-prod # PROD-WRITE-OK T-001",
                    "aws athena start-query-execution --query-string 'insert into sales select * from staging' "
                    "--profile acme-prod # PROD-WRITE-OK T-001",
                    "aws lambda invoke --function-name loader out.json --profile acme-prod # PROD-WRITE-OK T-001",
                    "aws s3 cp model.sql s3://glue-assets/sql/ --profile acme-prod # PROD-WRITE-OK T-001"):
            r = self.deploy(cmd)
            self.assertBlocked(r, cmd)
            self.assertIn("F1", r.stderr, cmd)

    def test_write_batch_with_a_clean_review_runs(self):
        self.task("tasks/T-001-export.md", self.PASS_T1)
        self.assertAllowed(self.deploy("aws glue start-job-run --job-name nightly-load --profile acme-prod # PROD-WRITE-OK T-001"))

    def test_any_prod_write_naming_a_task_with_an_open_finding_is_refused(self):
        self.task("tasks/T-001-export.md", self.PASS_T1 + "- F1 [Important] TABLE_NOT_FOUND\n")
        self.assertBlocked(self.deploy("AWS_PROFILE=acme-prod aws s3 rm s3://bucket/key # PROD-WRITE-OK T-001"))

    def test_every_prod_write_batch_needs_the_end_review(self):
        """Load and write jobs and SQL applies, with live consent and the token, are refused without a passing end
        review of the named task, and run with one."""
        batches = [
            "aws batch submit-job --job-name load --job-queue q --job-definition d --profile acme-prod",
            "aws emr-serverless start-job-run --application-id a --profile acme-prod",
            "aws dynamodb batch-write-item --request-items file://items.json --profile acme-prod",
            "aws dynamodb put-item --table-name t --item file://i.json --profile acme-prod",
            "aws redshift-data execute-statement --sql \"COPY sales FROM 's3://b/x' IAM_ROLE default\" --profile acme-prod",
            "aws athena start-query-execution --query-string 'UPDATE db.sales SET total = 0' --profile acme-prod",
            "aws rds-data execute-statement --sql 'delete from orders' --profile acme-prod",
            "aws kinesis put-records --stream-name s --records file://r.json --profile acme-prod",
            "aws sagemaker create-processing-job --processing-job-name p --profile acme-prod",
            "psql -h db.acme-prod.example -f migrations/0042.sql",
            "psql -h db.acme-prod.example < patch.sql",
            "psql -h db.acme-prod.example -c 'ALTER TABLE orders ADD COLUMN x int'",
            "AWS_PROFILE=acme-prod bq load ds.sales gs://b/x.csv",
            "AWS_PROFILE=acme-prod dbt run --target prod",
            "AWS_PROFILE=acme-prod flyway migrate",
        ]
        self.task("tasks/T-001-export.md", "## Evidence\n- nothing yet\n")
        for cmd in batches:
            r = self.deploy(cmd + " # PROD-WRITE-OK T-001")
            self.assertBlocked(r, cmd)
            self.assertIn("end review", r.stderr, cmd)
        self.task("tasks/T-001-export.md", self.PASS_T1 + "- not checked: row counts after the load\n")
        for cmd in batches:
            self.assertBlocked(self.deploy(cmd + " # PROD-WRITE-OK T-001"), cmd)
        self.task("tasks/T-001-export.md", self.PASS_T1)
        for cmd in batches:
            self.assertAllowed(self.deploy(cmd + " # PROD-WRITE-OK T-001"), cmd)
            self.assertBlocked(self.deploy(cmd + " # PROD-WRITE-OK"), cmd + " (no task named)")

    def test_function_runs_state_machines_and_bulk_s3_deletes_need_the_end_review(self):
        """lambda invoke / invoke-async, stepfunctions start-execution / start-sync-execution and s3 rm --recursive on
        a prod-marked bucket: refused without a review, allowed with a clean review and the task named."""
        batches = [
            "aws lambda invoke --function-name loader out.json --profile acme-prod",
            "aws lambda invoke-async --function-name loader --invoke-args in.json --profile acme-prod",
            "aws stepfunctions start-execution --state-machine-arn arn:aws:states:us-east-2:000000000000:stateMachine:load",
            "aws stepfunctions start-sync-execution --state-machine-arn arn:aws:states:us-east-2:000000000000:stateMachine:load",
            "aws s3 rm s3://acme-prod-exports/2026/ --recursive",
        ]
        self.task("tasks/T-001-export.md", "## Evidence\n- nothing yet\n")
        for cmd in batches:
            r = self.deploy(cmd + " # PROD-WRITE-OK T-001")
            self.assertBlocked(r, cmd)
            self.assertIn("end review", r.stderr, cmd)
        self.task("tasks/T-001-export.md", self.PASS_T1)
        for cmd in batches:
            self.assertAllowed(self.deploy(cmd + " # PROD-WRITE-OK T-001"), cmd)
            self.assertBlocked(self.deploy(cmd + " # PROD-WRITE-OK"), cmd + " (no task named)")

    def test_a_single_s3_rm_is_not_a_batch(self):
        self.task("tasks/T-001-export.md", "## Evidence\n- nothing yet\n")
        self.assertAllowed(self.deploy("aws s3 rm s3://acme-prod-exports/2026/x.csv # PROD-WRITE-OK"))

    def test_a_batch_review_of_another_task_does_not_count(self):
        self.task("tasks/T-002-other.md", self.PASS_T1.replace("T-001", "T-002"))
        self.reviewer_run("rev-0", "End review of T-002\nverdict: pass")   # rev-0 already reviewed T-001: reused
        self.assertBlocked(self.deploy("aws glue start-job-run --job-name j --profile acme-prod # PROD-WRITE-OK T-002"))

    def test_prod_reads_are_not_batches(self):
        for cmd in ("aws elbv2 describe-load-balancers --profile acme-prod",
                    "aws s3 ls s3://bucket/sql/model.sql --profile acme-prod",
                    "aws athena start-query-execution --query-string 'select count(*) from sales' --profile acme-prod "
                    "# PROD-WRITE-OK"):
            self.assertAllowed(self.deploy(cmd), cmd)

    def test_prod_sql_reads_pass_without_consent(self):
        """A SELECT through bq query, redshift-data / rds-data execute-statement or dynamodb PartiQL is a read: it passes
        with no consent token and no task, even while a PR finding is open."""
        self.task("tasks/T-002-feature.md", f"## Review — {TODAY} — scope: acme/acme-app#12\nverdict: fail\n"
                  "- F2 [Important] totals are off by one day\n")
        for cmd in ("bq query --project_id acme-prod 'SELECT 1'",
                    "bq query --project_id acme-prod --use_legacy_sql=false 'SELECT region, sum(total) FROM ds.sales GROUP BY 1'",
                    "aws --profile acme-prod redshift-data execute-statement --sql 'SELECT count(*) FROM sales'",
                    "aws rds-data execute-statement --sql 'WITH x AS (SELECT 1) SELECT * FROM x' --profile acme-prod",
                    "aws dynamodb execute-statement --statement \"SELECT * FROM \\\"Orders\\\" WHERE id='1'\" "
                    "--profile acme-prod"):
            self.assertAllowed(self.deploy(cmd), cmd)

    def test_sql_runners_that_write_are_batches(self):
        """The same runners with SQL that writes, SQL the hook cannot read, or a bq result sent into a table: refused
        without consent, and with consent refused until the task has a clean end review."""
        writes = [
            "bq query --project_id acme-prod 'DELETE FROM ds.t WHERE day < 1'",
            "bq query --project_id acme-prod --destination_table ds.t 'SELECT 1'",
            "bq query --project_id acme-prod --replace 'SELECT 1'",
            "aws dynamodb execute-statement --statement \"UPDATE \\\"Orders\\\" SET a=1\" --profile acme-prod",
            "aws dynamodb execute-statement --statement \"INSERT INTO Orders VALUE {'id': '1'}\" --profile acme-prod",
            "aws redshift-data execute-statement --sql 'SELECT * INTO new_t FROM sales' --profile acme-prod",
            "aws redshift-data execute-statement --sql 'CALL refresh_sales()' --profile acme-prod",
            "aws rds-data execute-statement --sql 'SELECT 1; DELETE FROM t' --profile acme-prod",
            "aws redshift-data batch-execute-statement --sqls 'SELECT 1' 'TRUNCATE sales' --profile acme-prod",
            "aws dynamodb execute-transaction --transact-statements file://tx.json --profile acme-prod",
            "cat q.sql | bq query --project_id acme-prod",
        ]
        self.task("tasks/T-001-export.md", "## Evidence\n- nothing yet\n")
        for cmd in writes:
            r = self.deploy(cmd)
            self.assertBlocked(r, cmd)
            self.assertIn("WRITE against PRODUCTION", r.stderr, cmd)
            r = self.deploy(cmd + " # PROD-WRITE-OK T-001")
            self.assertBlocked(r, cmd)
            self.assertIn("end review", r.stderr, cmd)
        self.task("tasks/T-001-export.md", self.PASS_T1)
        for cmd in writes:
            self.assertAllowed(self.deploy(cmd + " # PROD-WRITE-OK T-001"), cmd)

    def test_a_select_does_not_hide_a_write_in_the_same_part(self):
        r = self.deploy("aws redshift-data execute-statement --sql 'SELECT 1' --profile acme-prod "
                        "| aws s3 rm s3://acme-prod-exports/ --recursive")
        self.assertBlocked(r)
        self.assertIn("WRITE against PRODUCTION", r.stderr)

    def test_bq_object_writes_need_consent_but_are_not_batches(self):
        self.task("tasks/T-001-export.md", "## Evidence\n- nothing yet\n")
        for cmd in ("bq rm -f -t ds.old_sales --project_id acme-prod", "bq mk --dataset acme-prod:scratch",
                    "bq update --description 'x' ds.sales --project_id acme-prod"):
            self.assertBlocked(self.deploy(cmd), cmd)
            self.assertAllowed(self.deploy(cmd + " # PROD-WRITE-OK"), cmd)

    def test_s3_download_is_not_a_batch(self):
        self.task("tasks/T-002-feature.md", f"## Review — {TODAY} — scope: acme/acme-app#12\nverdict: fail\n"
                  "- F2 [Important] totals are off by one day\n")
        self.assertAllowed(self.deploy("aws s3 cp s3://bucket/report.csv ./report.csv --profile acme-prod # PROD-WRITE-OK"))

    def test_other_prod_writes_are_not_deploys(self):
        self.task("tasks/T-002-feature.md", f"## Review — {TODAY} — scope: acme/acme-app#12\nverdict: fail\n"
                  "- F2 [Important] totals are off by one day\n")
        self.assertAllowed(self.deploy("AWS_PROFILE=acme-prod aws s3 rm s3://bucket/key # PROD-WRITE-OK"))


if __name__ == "__main__":
    unittest.main()
