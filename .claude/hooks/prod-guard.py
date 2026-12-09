#!/usr/bin/env python3
"""PreToolUse on Bash: a write against production needs the owner's live consent.

A command counts as production when it contains one of PROD_MARKERS (a profile name, an account id, a
hostname). When one of its parts also carries a write verb, the command must contain PROD_CONSENT_TOKEN AND the
owner must have typed that token in their own prompt within CONSENT_TTL_MIN (consent-capture.py). Parts with
--dry-run / --dryrun / --help, and plan / diff commands, pass. Any error in the consent check = no consent.

Second rule (mode `env-explicit` in gates.conf): a cloud CLI command that names neither a PROD nor a DEV marker
is ambiguous: a default profile can be the wrong account, and a wrong account returns an empty result, not an error.

Third rule, the release gate at the deploy exit: a production write that deploys or releases (deploy,
update-function-code, apply, upgrade, rollout, release, publish-version, ...) or runs a write batch (a job or load:
start-job-run, start-*-job, create-*-job, submit-job, run-task, lambda invoke / invoke-async, stepfunctions
start-execution / start-sync-execution, bq load / insert / cp, dbt run, migrate; an item or record write: put-item,
batch-write-item, put-records; an s3 cp/sync/mv INTO a bucket, an s3 rm --recursive; SQL that changes data or schema,
inline or as a .sql file given to a database client) also needs a clean end review, even with live consent.
A command that runs SQL text it is given (bq query, execute-statement, batch-execute-statement, execute-transaction)
is judged by that text (sql_run_writes): a plain SELECT / WITH / SHOW / DESCRIBE / EXPLAIN is a read and needs
nothing; any other SQL, SQL from a file or stdin, SELECT ... INTO, or a bq result sent into a table is a write batch.
bq rm / mk / update change one object: a write that needs consent, not a batch. The command names its task (`T-012`, e.g. as a trailing `# T-012`); the latest `## Review` block of that
task file must carry a verdict line dated today or yesterday that says pass, a recorded reviewer run of today or
yesterday must name the task and say pass (_lib.run_verdict), and no review item may be open: not in that task and
not on any PR (a finding on a feature PR ships with the deploy that carries it). See _lib.open_items.
Any other production write that names a task (`# T-012`) is refused while that task has an open review item.

Markers are plain substrings of the whole command, so each one must be distinctive: a full profile name, an account
id, a full hostname. A short word (`main`, `prod`) also matches inside `domain` or `src/main.py`."""
import datetime
import glob
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
try:
    from _lib import (CLOSE_HOW, CONF, OWNER, ROOT, _conf, cited_runs_problem, describe_open, gate, is_pass, open_items,
                      read_payload, review_blocks, run_verdict)
except Exception as exc:   # a broken shared module must refuse, not wave a prod write through
    print(f"prod-guard: cannot load its helpers ({exc!r}); refusing.", file=sys.stderr)
    sys.exit(2)

CLOUD = re.compile(r"(?:^|[;&|(\s])(?:aws|gcloud|az|kubectl|helm|terraform|tofu|cdk|pulumi)\s")
# Cloud-CLI subcommands are verb-noun (delete-bucket, put-object); the rest are whole words.
VERBS = re.compile(
    r"\b(?:delete|terminate|put|create|update|modify|start|stop|remove|attach|detach|authorize|revoke|reboot|restore|"
    r"reset|rotate|associate|disassociate|enable|disable|register|deregister|add|set|send|execute|cancel|purge|run|"
    r"tag|untag|batch-write)-[a-z]"
    r"|\b(?:s3 (?:rm|rb|mv|cp|sync)|invoke|publish|deploy|destroy|apply|import|migrate|rollback|uninstall|upgrade|"
    r"scale|patch|replace|drain|cordon|exec|push|delete|"
    r"insert into|delete from|drop (?:table|database|schema|index|view)|truncate|alter table|update \w+ set)\b", re.I)
DEPLOY = re.compile(r"\b(?:deploy|update-function-code|update-service|update-stack|create-deployment|publish-version|"
                    r"apply|upgrade|rollout|release)\b", re.I)
# A write batch: a job, a load, a function run, a bulk item write or SQL that changes data. It goes through the same end
# review as a deploy (CLAUDE.md, work-reviewer.md: "a production release or write batch"). A SELECT through
# start-query-execution is not here; the SQL write words are (SQL_APPLY, matched on the text with quotes kept, so
# `update db.sales set` counts although `db.sales` is path-like).
BATCH = re.compile(r"(?<![\w-])(?:start-job-run|start-workflow-run|start-crawler|start-execution|start-sync-execution|"
                   r"start-pipeline-execution|invoke-async|"
                   r"start-[a-z-]*job[a-z-]*|create-[a-z-]*job|submit-job|run-task|run-job-flow|add-steps|invoke|"
                   r"put-item|batch-write-item|transact-write-items|"
                   r"import-table|start-import|start-replication-task|put-records?|put-record-batch|"
                   r"send-message-batch|create-export-task|restore-db-[a-z-]+|"
                   r"jobs\s+(?:run|submit|execute|create)|create\s+job|"
                   r"bq\s+(?:load|insert|cp)|"
                   r"dbt\s+(?:run|build|seed|snapshot)|flyway\s+migrate|liquibase\s+update|migrate|load)(?![\w-])", re.I)
SQL_APPLY = re.compile(r"(?<![\w-])(?:insert\s+(?:into|overwrite)|update\s+[\w.\"`\[\]]+\s+set|delete\s+from|merge\s+into|"
                       r"create\s+(?:or\s+replace\s+)?(?:table|view|schema|index|function|procedure)|copy\s+[\w.\"]+\s+"
                       r"(?:from|into)|copy\s+into|unload|load\s+data|truncate|drop\s+(?:table|database|schema|index|"
                       r"view)|alter\s+table|grant|revoke)(?![\w-])|\\copy\b", re.I)
# bq commands that change a dataset or table one object at a time: writes that need consent, not batches.
BQ_WRITE = re.compile(r"(?<![\w-])bq\s+(?:rm|update|mk|set-iam-policy|add-iam-policy-binding|remove-iam-policy-binding|"
                      r"cancel|truncate)(?![\w-])", re.I)
# Commands that run SQL text they are given. They read or write depending on that text, so the SQL decides:
# the part is a read only when every SQL text in it is a plain read (READ_SQL, no write word, one statement) and,
# for bq query, no flag sends the result into a table. Anything else (a write word, a CALL, SQL from a file, a
# quoted value that is not a read) counts as a write and a write batch.
SQL_RUNNER = re.compile(r"(?<![\w-])(?:execute-statement|batch-execute-statement|execute-transaction|bq\s+query)(?![\w-])",
                        re.I)
READ_SQL = re.compile(r"^\s*\(*\s*(?:select|with|show|describe|desc|explain|values)\b", re.I)
SQL_INTO = re.compile(r"\binto\b", re.I)   # SELECT ... INTO new_table creates a table (Postgres, Redshift)
BQ_DEST = re.compile(r"--(?:destination_table|destination_kms_key|replace|append_table|schedule|"
                     r"destination_schema|target_dataset)\b", re.I)
QUOTED = re.compile(r"\"((?:[^\"\\]|\\.)*)\"|'([^']*)'")
SQL_FLAG_BARE = re.compile(r"--(?:sql|statement)(?:=|\s+)([^\s\"'-][^\s\"']*)", re.I)
# A database client given a file of SQL (matched on the raw text: the flag is the signal).
SQL_FILE = re.compile(r"\b(?:psql|mysql|mariadb|sqlcmd|snowsql|sqlite3|clickhouse-client|cqlsh|mongosh)\b"
                      r"[^;&|]*(?:\s(?:-f|--file|-i|--source|--filename)[\s=]*\S+|<\s*\S+)", re.I)
S3_COPY = re.compile(r"\bs3\s+(?:cp|sync|mv)\s+(.*)$", re.I)
S3_BULK_RM = re.compile(r"\bs3\s+rm\s[^;&|\n]*--recursive\b", re.I)   # empties a prefix or a whole bucket
HARMLESS = re.compile(r"--dry-?run|--help|--version|\b(?:plan|diff)\b")


def stripped(seg):
    """Flag names (--start-time), path-like words (s3://x/delete-me/, restore-v4.json) and key=value or
    key:value words (Name=tag:delete-me) are not verbs."""
    seg = re.sub(r"(^|\s)--?[A-Za-z][\w-]*", r"\1", seg)
    return re.sub(r"[^\s\"']*[/.=:][^\s\"']*", " ", seg)


def flags_only(seg):
    """The segment with flag names removed but quoted text and dotted names kept (for SQL words)."""
    return re.sub(r"(^|\s)--?[A-Za-z][\w-]*", r"\1", seg)


def sql_run_writes(seg):
    """For a part that runs SQL text (SQL_RUNNER): (writes, rest). writes is False only when every SQL text is a
    plain read; rest is the part with the runner word and its quoted SQL removed, checked like any other part."""
    texts = [m.group(1) if m.group(1) is not None else m.group(2) for m in QUOTED.finditer(seg)]
    texts += SQL_FLAG_BARE.findall(QUOTED.sub(" ", seg))
    rest = SQL_RUNNER.sub(" ", QUOTED.sub(" ", seg))
    reads = bool(texts) and "file://" not in seg and all(
        READ_SQL.search(t) and not SQL_APPLY.search(t) and not SQL_INTO.search(t) and not re.search(r";\s*\S", t)
        for t in texts)
    if re.search(r"(?<![\w-])bq\s+query(?![\w-])", seg, re.I) and BQ_DEST.search(seg):
        reads = False
    return not reads, rest


def is_write(seg):
    """A part of a production command that changes something: a cloud write verb, or SQL / a SQL file applied."""
    if SQL_RUNNER.search(seg):
        writes, seg = sql_run_writes(seg)
        if writes:
            return True
    return bool(VERBS.search(stripped(seg)) or SQL_APPLY.search(flags_only(seg)) or SQL_FILE.search(seg)
                or BATCH.search(stripped(seg)) or BQ_WRITE.search(seg))


def is_batch(seg):
    """A deploy, a release or a write batch (a job, a load, an item or SQL write): needs the full end review."""
    if SQL_RUNNER.search(seg):
        writes, seg = sql_run_writes(seg)
        if writes:
            return True
    if DEPLOY.search(stripped(seg)) or BATCH.search(stripped(seg)) or SQL_APPLY.search(flags_only(seg)) \
            or SQL_FILE.search(seg) or S3_BULK_RM.search(seg):
        return True
    m = S3_COPY.search(seg)
    if m:   # an upload into a bucket writes; a download from one only reads
        rest = re.split(r"\s#", m.group(1))[0]
        args = [a.strip("'\"") for a in rest.split() if not a.startswith("-")]
        prev_flag = re.findall(r"(?:^|\s)(--?[\w-]+)\s+(\S+)", rest)
        values = {v.strip("'\"") for f, v in prev_flag if f in ("--profile", "--region", "--exclude", "--include",
                                                                  "--acl", "--storage-class", "--sse", "--endpoint-url")}
        args = [a for a in args if a not in values]
        return len(args) >= 2 and args[-1].startswith("s3://")
    return False


def task_items_open(cmd):
    """For any other prod write that names a task: that task's open review items. None when clean or no task."""
    tasks = sorted(set(re.findall(r"\bT-\d+\b", cmd)))
    if not tasks:
        return None
    items = open_items(lambda s: s[0] == "task" and s[1] in tasks)
    return f"{len(items)} review item(s) of {', '.join(tasks)} are still open.\n{describe_open(items)}\n  {CLOSE_HOW}" \
        if items else None


def deploy_review_missing(cmd):
    """None when the deploy's task has a fresh passing end review and no review item is open; else the reason."""
    tasks = sorted(set(re.findall(r"\bT-\d+\b", cmd)))
    if len(tasks) != 1:
        return ("name exactly one task in the command (for example a trailing `# T-012`), so the gate can read that "
                "task's end review." if not tasks else f"it names {len(tasks)} tasks ({', '.join(tasks)}); name one.")
    task = tasks[0]
    if not glob.glob(os.path.join(ROOT, "tasks", "**", task + "-*.md"), recursive=True):
        return f"there is no task file for {task} under tasks/."
    blocks = [b for b in review_blocks() if b["task"] == task and b["verdict"]]
    if not blocks:
        return f"{task} has no `## Review` block with a verdict line. Run the end review (work-reviewer) first."
    last = blocks[-1]
    today = datetime.datetime.now(datetime.timezone.utc).date()
    if last["date"] not in (str(today), str(today - datetime.timedelta(days=1))):
        return f"the latest review of {task} is dated {last['date'] or 'nowhere'}; it must be from today or yesterday (UTC)."
    if not is_pass(last["verdict"]):
        return f"the latest review of {task} says verdict: {last['verdict']}, not pass."
    ok, why = run_verdict(("task", task), {str(today), str(today - datetime.timedelta(days=1))})
    if not ok:
        return (f"the task file says pass, but {why}. The pass must come from the reviewer run itself: its final "
                f"message has {task} as its scope and ends with a verdict line.")
    why = cited_runs_problem(("task", task))
    if why:
        return why
    items = open_items(lambda s: s[0] == "pr" or (s[0] == "task" and s[1] == task))
    if items:
        return f"{len(items)} review item(s) are still open.\n{describe_open(items)}\n  {CLOSE_HOW}"
    return None


def main():
    p = read_payload()
    if p is None:
        print("prod-guard: could not parse the tool payload; refusing.", file=sys.stderr)
        sys.exit(2)
    if p.get("tool_name") != "Bash":
        return
    cmd = (p.get("tool_input") or {}).get("command", "") or ""
    prod = [m for m in _conf.words("PROD_MARKERS", CONF) if m in cmd]
    dev = [m for m in _conf.words("DEV_MARKERS", CONF) if m in cmd]
    if prod:
        writes = [s.strip() for s in re.split(r"&&|\|\||;|\n", cmd)
                  if not HARMLESS.search(s) and is_write(s)]
        if writes:
            token = CONF["PROD_CONSENT_TOKEN"]
            try:
                import _consent
                ok = token in cmd and bool(_consent.live("PROD"))
            except Exception:
                ok = False
            if not ok:
                print(f"prod-guard: this is a WRITE against PRODUCTION (marker {prod[0]!r}): {writes[0][:120]!r}. "
                      f"It needs {token} in the same command, and {token} counts only when {OWNER} typed it in their own "
                      f"prompt in the last {CONF['CONSENT_TTL_MIN']} min. The word typed by the agent or a script does not "
                      f"count. Reads, --dry-run, --help, plan and diff pass. Ask {OWNER}; do not retry.", file=sys.stderr)
                sys.exit(2)
            deploys = [w for w in writes if is_batch(w)]
            why = deploy_review_missing(cmd) if deploys else None
            if why:
                print(f"prod-guard: BLOCKED - a production deploy, release or write batch ({deploys[0][:100]!r}) needs a "
                      f"clean end review, and consent does not replace it: {why}", file=sys.stderr)
                sys.exit(2)
            why = None if deploys else task_items_open(cmd)
            if why:
                print(f"prod-guard: BLOCKED - a production write for a task with open review findings: {why}",
                      file=sys.stderr)
                sys.exit(2)
        return
    if CLOUD.search(cmd) and not dev and not HARMLESS.search(cmd) \
            and _conf.words("PROD_MARKERS", CONF) and _conf.words("DEV_MARKERS", CONF):
        gate("env-explicit", p, "prod-guard: say which environment. This cloud command names neither a DEV marker "
             f"({CONF['DEV_MARKERS']}) nor a PROD marker ({CONF['PROD_MARKERS']}); a default profile can be the wrong "
             "account, and a wrong account returns empty, not an error.")


try:
    main()
except SystemExit:
    raise
except Exception as exc:   # fail closed: a broken prod guard must not wave a write through
    print(f"prod-guard: internal error {exc!r}; refusing.", file=sys.stderr)
    sys.exit(2)
sys.exit(0)
