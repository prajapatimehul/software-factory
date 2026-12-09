#!/usr/bin/env python3
"""PreToolUse on Bash: a write against production needs the owner's live consent.

A command counts as production when it contains one of PROD_MARKERS (a profile name, an account id, a
hostname). When one of its parts also carries a write verb, the command must contain PROD_CONSENT_TOKEN AND the
owner must have typed that token in their own prompt within CONSENT_TTL_MIN (consent-capture.py). Parts with
--dry-run / --dryrun / --help, and plan / diff commands, pass. Any error in the consent check = no consent.
Write verbs are the cloud verb-noun calls (delete-bucket), SQL that changes data, and the plain-word writes of deploy
and storage tools after their own name (TOOL_WRITE: kubectl set / edit / rollout restart|undo, helm install, pulumi up,
terraform destroy, gsutil rm, gcloud ... stop ...). Some calls only look like writes and pass: a SELECT through
athena start-query-execution (judged by its SQL, below), logs start-query, and a copy from a bucket to a local path.

Second rule (mode `env-explicit` in gates.conf): a cloud CLI command that names neither a PROD nor a DEV marker
is ambiguous: a default profile can be the wrong account, and a wrong account returns an empty result, not an error.

Third rule, the release gate at the deploy exit: a production write that deploys or releases (deploy,
update-function-code, apply, upgrade, rollout, release, publish-version, ...) or runs a write batch (helm install / rollback, pulumi up, kubectl set image or
a kubectl write to a deployment; a job or load:
start-job-run, start-*-job, create-*-job, submit-job, run-task, lambda invoke / invoke-async, stepfunctions
start-execution / start-sync-execution, bq load / insert / cp, dbt run, migrate; an item or record write: put-item,
batch-write-item, put-records; an s3 cp/sync/mv INTO a bucket, an s3 rm --recursive; SQL that changes data or schema,
inline or as a .sql file given to a database client) also needs a clean end review, even with live consent.
A command that runs SQL text it is given (bq query, execute-statement, batch-execute-statement, execute-transaction,
athena start-query-execution)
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
SQL_RUNNER = re.compile(r"(?<![\w-])(?:execute-statement|batch-execute-statement|execute-transaction|bq\s+query|"
                        r"start-query-execution)(?![\w-])", re.I)
READ_SQL = re.compile(r"^\s*\(*\s*(?:select|with|show|describe|desc|explain|values)\b", re.I)
SQL_INTO = re.compile(r"\binto\b", re.I)   # SELECT ... INTO new_table creates a table (Postgres, Redshift)
BQ_DEST = re.compile(r"--(?:destination_table|destination_kms_key|replace|append_table|schedule|"
                     r"destination_schema|target_dataset)\b", re.I)
QUOTED = re.compile(r"\"((?:[^\"\\]|\\.)*)\"|'([^']*)'")
SQL_FLAG_BARE = re.compile(r"--(?:sql|statement|query-string)(?:=|\s+)([^\s\"'-][^\s\"']*)", re.I)
# A database client given a file of SQL (matched on the raw text: the flag is the signal).
SQL_FILE = re.compile(r"\b(?:psql|mysql|mariadb|sqlcmd|snowsql|sqlite3|clickhouse-client|cqlsh|mongosh)\b"
                      r"[^;&|]*(?:\s(?:-f|--file|-i|--source|--filename)[\s=]*\S+|<\s*\S+)", re.I)
S3_COPY = re.compile(r"\bs3\s+(?:cp|sync|mv)\s+(.*)$", re.I)
S3_BULK_RM = re.compile(r"\bs3\s+rm\s[^;&|\n]*--recursive\b", re.I)   # empties a prefix or a whole bucket
# Calls that look like writes by their name but only read. A CloudWatch Logs Insights query (`logs start-query`) starts
# a search of the logs and changes nothing; `logs stop-query` ends that search.
READ_CALL = re.compile(r"(?<![\w-])logs\s+(?:start-query|stop-query)(?![\w-])", re.I)
# Write commands of deploy and storage tools whose verb is a plain word (kubectl set, helm install, pulumi up). They
# count as writes only after their own tool name, so `set` or `up` in other text is not a verb.
TOOL_WRITE = re.compile(
    r"(?<![\w-])(?:"
    r"kubectl\b[^;&|\n]*?\s(?:set|edit|label|annotate|taint|create|expose|autoscale|run|cp|delete|apply|scale|patch|"
    r"replace|drain|cordon|uncordon|rollout\s+(?:restart|undo|resume|pause))"
    r"|helm\b[^;&|\n]*?\s(?:install|upgrade|uninstall|rollback|delete)"
    r"|pulumi\b[^;&|\n]*?\s(?:up|update|destroy|refresh|import|cancel)"
    r"|(?:terraform|tofu)\b[^;&|\n]*?\s(?:apply|destroy|import|taint|untaint|state\s+(?:rm|mv|push|replace-provider))"
    r"|gsutil\b[^;&|\n]*?\s(?:rm|rb|mb|mv|setmeta|acl\s+(?:set|ch)|iam\s+(?:set|ch))"
    r"|gcloud\b[^;&|\n]*?\s(?:stop|start|reset|suspend|resume|delete|create|update|deploy|rm|mv)"
    r"|az\b[^;&|\n]*?\s(?:stop|start|restart|delete|create|update|deploy|swap|scale)"
    r")(?![\w-])", re.I)
# The deploy and release commands among them: these also need the clean end review (third rule).
DEPLOY_TOOL = re.compile(
    r"(?<![\w-])(?:helm\b[^;&|\n]*?\s(?:install|rollback|uninstall)|pulumi\b[^;&|\n]*?\s(?:up|update|destroy)"
    r"|kubectl\b[^;&|\n]*?\sset\s+image|(?:terraform|tofu)\b[^;&|\n]*?\sdestroy"
    r"|kubectl\b[^;&|\n]*?\s(?:set|edit|patch|replace|scale|delete|label|annotate)\s[^;&|\n]*?"
    r"(?<![\w-])(?:deploy|deployments?|statefulsets?|sts|daemonsets?|ds)(?=/|\s|$))(?![\w-])", re.I)
# A copy that can go either way: a write when it lands in a bucket, a read when it downloads to a local path.
BUCKET_COPY = re.compile(r"(?<![\w-])(?:s3\s+(?:cp|sync)|gsutil\b[^;&|\n]*?\s(?:cp|rsync)|gcloud\s+storage\s+(?:cp|rsync))"
                         r"\s+(.*)$", re.I)
HARMLESS = re.compile(r"--dry-?run|--help|--version|\b(?:plan|diff)\b")


# `kubectl [flag values] get|describe|logs|rollout status ... deploy`: there `deploy` is the resource kind, not a verb.
# Matched after flag names are removed; at most four flag values may sit between kubectl and the read verb, none of
# them `--` or a subcommand that runs something (exec, run, debug, attach, cp), so `exec api -- get deploy` stays.
KUBECTL_READ_KIND = re.compile(
    r"((?<![\w-])kubectl(?:\s+(?!--(?:\s|$)|(?:exec|run|debug|attach|cp|plugin)(?:\s|$))[^\s;&|]+){0,4}?"
    r"\s+(?:get|describe|logs|top|explain|rollout\s+(?:status|history))\s+)deploy(?:ments?)?(?![\w/-])", re.I)


def stripped(seg):
    """Flag names (--start-time), path-like words (s3://x/delete-me/, restore-v4.json) and key=value or
    key:value words (Name=tag:delete-me) are not verbs, nor is `deploy` when it is the kind right after a kubectl
    read verb (`kubectl describe deploy api`). Anywhere else (`make deploy`, `exec api -- npm run deploy`) it stays."""
    seg = re.sub(r"(^|\s)--?[A-Za-z][\w-]*", r"\1", seg)
    seg = KUBECTL_READ_KIND.sub(r"\1 ", seg)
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


def copy_args(rest):
    """The paths of a copy command (`s3 cp`, `gsutil cp` ...): its words without flags and without flag values."""
    rest = re.split(r"\s#", rest)[0]
    args = [a.strip("'\"") for a in rest.split() if a == "-" or not a.startswith("-")]   # "-" is stdin/stdout
    prev_flag = re.findall(r"(?:^|\s)(--?[\w-]+)\s+(\S+)", rest)
    values = {v.strip("'\"") for f, v in prev_flag if f in ("--profile", "--region", "--exclude", "--include",
                                                              "--acl", "--storage-class", "--sse", "--endpoint-url",
                                                              "--project", "-x")}
    return [a for a in args if a not in values]


def is_download(seg):
    """True only when the part is a bucket copy (s3 cp|sync, gsutil cp|rsync, gcloud storage cp|rsync) whose every
    source is in a bucket and whose destination is a local path. Anything less clear is not a download."""
    m = BUCKET_COPY.search(seg)
    if not m or len(re.findall(r"(?<![\w-])(?:s3|gsutil|storage)\s", seg)) > 1:
        return False
    args = copy_args(m.group(1))
    bucket = ("s3://", "gs://")
    return (len(args) >= 2 and all(a.startswith(bucket) for a in args[:-1])
            and not args[-1].startswith(bucket) and "://" not in args[-1])


def is_write(seg):
    """A part of a production command that changes something: a cloud write verb, or SQL / a SQL file applied."""
    if SQL_RUNNER.search(seg):
        writes, seg = sql_run_writes(seg)
        if writes:
            return True
    if (TOOL_WRITE.search(stripped(seg)) or BUCKET_COPY.search(seg)) and not is_download(seg):
        return True
    if is_download(seg):   # a copy from a prod bucket to a local path reads; the copy words are not write verbs here
        seg = BUCKET_COPY.sub(" ", seg)
    seg = READ_CALL.sub(" ", seg)
    return bool(VERBS.search(stripped(seg)) or SQL_APPLY.search(flags_only(seg)) or SQL_FILE.search(seg)
                or BATCH.search(stripped(seg)) or BQ_WRITE.search(seg))


def is_batch(seg):
    """A deploy, a release or a write batch (a job, a load, an item or SQL write): needs the full end review."""
    if SQL_RUNNER.search(seg):
        writes, seg = sql_run_writes(seg)
        if writes:
            return True
    if is_download(seg):
        return False
    if DEPLOY.search(stripped(seg)) or DEPLOY_TOOL.search(flags_only(seg)) or BATCH.search(stripped(seg)) or SQL_APPLY.search(flags_only(seg)) \
            or SQL_FILE.search(seg) or S3_BULK_RM.search(seg):
        return True
    m = S3_COPY.search(seg) or BUCKET_COPY.search(seg)
    if m:   # an upload into a bucket writes; a download from one only reads
        args = copy_args(m.group(1))
        return len(args) >= 2 and args[-1].startswith(("s3://", "gs://"))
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
                      f"count. Reads pass with no token: describe/get/list calls, a SELECT through a SQL runner (bq query, "
                      f"athena start-query-execution, execute-statement), logs start-query, and a copy from a bucket to a "
                      f"local path; so do --dry-run, --help, plan and diff. If this part only reads, or the marker and the "
                      f"write word are only text (a commit message, a grep pattern), run the read as its own command or "
                      f"keep the marker out of that text. If it really writes, ask {OWNER} to type {token}; do not retry "
                      f"or reword it.", file=sys.stderr)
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
