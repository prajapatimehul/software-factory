# Measuring the harness: escapes per week

The harness has many hooks and reviews. Some stop real mistakes. Some only add time. This page says how we
measure that, and when a middle hook may go. Nothing is removed by this page.

## What we count

An **escape** is a mistake that got out: a row in `learning/mistakes.tsv` whose `reached` is one of
`ESCAPE_REACHED` in `factory.conf`. The default is `prod client-sent client-draft public`. A fork for your own
company adds the values that mean a prospect, the public site or a post (for example `prospect site post`).

For each ISO week the command prints the entries, the escapes, and who caught them:

- **gate**: `hook-or-script`
- **person**: `owner`, `client`, `reviewer-agent`
- **other**: the agent itself, a subagent, a control query, unknown

```
python3 scripts/mistakes.py escapes --weeks 8
```

## Baseline, 2026-12-09

Real output in this repo on 2026-12-09. This public template ships with an empty mistake table, so every week is
0. The table is a format example only: with a zero baseline, "did not rise" below cannot fail. A fork runs the
same command in its own checkout and pastes its own numbers here.

```
escape = reached one of: client-draft client-sent prod public
week	entries	escapes	caught_by_gate	caught_by_person	caught_other	escapes_caught_by_gate	escapes_caught_by_person
2026-W43	0	0	0	0	0	0	0
2026-W44	0	0	0	0	0	0	0
2026-W45	0	0	0	0	0	0	0
2026-W46	0	0	0	0	0	0	0
2026-W47	0	0	0	0	0	0	0
2026-W48	0	0	0	0	0	0	0
2026-W49	0	0	0	0	0	0	0
2026-W50	0	0	0	0	0	0	0
```

## The decision on 2026-12-23

On or after **2026-12-23** run `python3 scripts/mistakes.py escapes --weeks 4 --until 2026-12-27` and compare
the two new weeks (2026-W51, 2026-W52) with the baseline weeks above. 2026-12-23 is the Wednesday of 2026-W52, so
without `--until 2026-12-27` that week would count only three days against full baseline weeks.

These middle hooks and reviews are the candidates:

- `subagent-start.py` (context for subagents)
- `subagent-stop.py`, the report check only. Its run log stays: the merge, deploy and mail gates read it.
- `empty-result.py` (reminder after an empty query result)
- `prompt-context.py` (ledger rows added to a pasted mail)
- `claim-gate` and `number-gate`, only while they are on `warn` in `.claude/gates.conf`

A candidate may be removed only when all three hold:

1. Escapes per week did not rise compared with the baseline.
2. Nothing that candidate caught in the last two weeks was an escape. Check each escape row of those weeks with
   `scripts/mistakes.py show N`, and read the candidate's lines in `<state dir>/gate-warnings.log`. The log lines
   carry no date, so read it as "anything it flagged recently", not as an exact two-week window.
   `subagent-start.py`, `empty-result.py` and `prompt-context.py` never write to that log (they add context or a
   reminder and never block), so for these three, condition 2 cannot be checked from the log. For them, the
   mistake rows and the owner's yes (condition 3) carry the decision.
3. The owner says yes to that removal. The agent does not decide this alone, because a hook that looks idle may be
   the reason a mistake did not happen.

The security hooks, the `deny` gates, `permissions.deny` and the owner's yes before send, push or prod are not
candidates. They stay whatever the numbers say.

## Gates not built yet

These two gates were planned and are not built. They are recorded here on purpose, so a later review can see the
choice.

- **Unrecorded inbound mail before a draft** (`scripts/draft.py`). The plan was to refuse a draft on a thread that
  has an inbound message not yet recorded in `ledger/mail.tsv`, so a reply never misses a newer client mail.
  draft.py has no inbox or thread check today. Building it needs a mail read inside draft.py (one more `MAIL_CLI`
  call per draft) and a rule for threads the sweep has not seen yet. Until then, `/task` step 3 runs
  `scripts/inbox-sweep.py --record` and `stop-check.py` flags a mail row of today that neither STATE.md nor a task file picked up after it.
- The direct push to the production branch, also planned here, is built: `pr-merge-gate.py` refuses a `git push`
  that writes `PROD_BRANCH` from a `CLIENT_REPOS` checkout (docs/harness.md, the merge and release row).
