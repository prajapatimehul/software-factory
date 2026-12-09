"""draft.py's prod-claim gate and its re-run in send.py. Every fixture starts from a body that passes every gate
(today's cmd line that names the nouns, a same-day Review block of this body, a prod: line with a fails-if, and a
reviewer run that confirmed the prod check), and each refusal test takes away exactly one of those.

    python3 -m unittest discover scripts/tests
"""
import datetime
import json
import os
import subprocess
import sys
import unittest

from _fixture import read, run, write
import test_draft

HOOKS, TODAY = test_draft.HOOKS, test_draft.TODAY

YESTERDAY = str(datetime.datetime.now(datetime.timezone.utc).date() - datetime.timedelta(days=1))
BODY = "Hi Pat,\n\nThe export job is fixed.\n\nOwner"
CMD = f"- {TODAY} cmd: `pytest -k 'export job timeouts issue'` → 12 passed"
PROD = (f"- {TODAY} prod: `aws logs filter-log-events --profile acme-prod --log-group-name /aws/lambda/export` → 0 events "
        "in 24 h; fails-if: 'Task timed out' lines for the export job")
REVIEW = f"\n## Review — {TODAY} 10:00 UTC — scope: T-001-reply.txt\nverdict: pass\n"
CHECKED = ("Review of T-001-reply.txt\nprod-check: pass - the log query returns the 'Task timed out' lines on a "
           "known-bad day, and 0 since the fix\nverdict: pass")


class ProdClaims(test_draft.Draft):
    def setUp(self):
        super().setUp()
        write(self.root, "factory.conf", read(self.root, "factory.conf") + 'PROD_MARKERS="acme-prod"\nDEV_MARKERS="acme-dev"\n')
        self.env = dict(os.environ, FACTORY_ROOT=self.root, FACTORY_STATE_DIR=os.path.join(self.root, "state"))

    def reviewer_run(self, message=CHECKED, agent_type="work-reviewer", agent_id="rev-1"):
        payload = {"hook_event_name": "SubagentStop", "session_id": "s1", "agent_id": agent_id, "agent_type": agent_type,
                   "last_assistant_message": message}
        r = subprocess.run([sys.executable, os.path.join(HOOKS, "subagent-stop.py")], input=json.dumps(payload),
                           capture_output=True, text=True, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)

    def ready(self, evidence=CMD + "\n" + PROD, review=REVIEW, run_=True):
        self.task(evidence=evidence, review=review)
        if run_:
            self.reviewer_run()

    def refused(self, body=BODY, want="prod:"):
        r = self.draft(body, "--dry-run")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn(want, r.stderr)
        return r

    def test_everything_in_place_passes(self):
        self.ready()
        r = self.draft(BODY, "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_prod_query_id_without_a_marker_counts(self):
        self.ready(evidence=CMD + f"\n- {TODAY} prod: export job query id 1f2e3d4c-5b6a → 0 rows with status TIMEOUT; "
                   "fails-if: rows with status TIMEOUT after the fix time")
        r = self.draft(BODY, "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_dev_or_test_evidence_alone_is_refused(self):
        self.ready(evidence=CMD)
        self.refused(want="no 'prod:' line")

    def test_each_prod_state_wording_needs_prod_proof(self):
        self.ready(evidence=CMD)
        for sentence in ("The export job timeouts no longer happen.", "The export issue is resolved.",
                         "The export job is deployed.", "The export job is live.", "The export job is done.",
                         "The export job is working now."):
            self.refused(body=f"Hi Pat,\n\n{sentence}\n\nOwner", want="no 'prod:' line")


    def test_more_present_claims_need_prod_proof(self):
        self.ready(evidence=CMD)
        for sentence in ("The export job is working again.", "The export job is up and running.",
                         "The export job fix has been rolled out.", "We shipped the export job fix.",
                         "The export job should work now.", "The export job is back to normal."):
            self.refused(body=f"Hi Pat,\n\n{sentence}\n\nOwner", want="no 'prod:' line")

    def test_future_or_negated_wording_is_not_a_claim(self):
        self.ready(evidence=CMD)
        for sentence in ("The export job fix will be rolled out on Friday.",
                         "The export job is not up and running yet.",
                         "We have not shipped the export job fix.",
                         "Once the export job fix is shipped, the totals will match."):
            r = self.draft(f"Hi Pat,\n\n{sentence}\n\nOwner", "--dry-run")
            self.assertEqual(r.returncode, 0, sentence + "\n" + r.stdout + r.stderr)

    def test_a_negated_shipped_still_needs_evidence_that_names_it(self):
        # Verifier, 9 Dec: "shipped" was dropped from the nouns even when the sentence is not a prod claim.
        self.ready(evidence=CMD)
        for sentence in ("Works, not shipped yet.", "Tested, but not shipped yet."):
            self.refused(body=f"Hi Pat,\n\n{sentence}\n\nOwner", want="no Evidence line")

    def test_yesterdays_prod_line_is_refused(self):
        self.ready(evidence=CMD + "\n" + PROD.replace(TODAY, YESTERDAY, 1))
        self.refused(want="dated")

    def test_prod_line_that_names_no_prod_check_is_refused(self):
        self.ready(evidence=CMD + f"\n- {TODAY} prod: `pytest -k export` → 12 passed; fails-if: a failing export test")
        self.refused(want="names no prod check")

    def test_prod_line_on_a_dev_profile_is_refused(self):
        self.ready(evidence=CMD + "\n" + PROD.replace("acme-prod", "acme-dev"))
        self.refused(want="names no prod check")

    def test_prod_line_without_fails_if_is_refused(self):
        self.ready(evidence=CMD + "\n" + PROD.split("; fails-if")[0])
        self.refused(want="fails-if")

    def test_no_reviewer_run_is_refused(self):
        self.ready(run_=False)
        self.refused(want="no reviewer run")

    def test_prod_check_typed_by_the_author_is_refused(self):
        self.ready(review=REVIEW + "prod-check: pass\n", run_=False)
        self.refused(want="no reviewer run")

    def test_a_run_that_is_not_a_reviewer_is_refused(self):
        self.ready(run_=False)
        self.reviewer_run(agent_type="general-purpose", agent_id="gp-1")
        self.refused(want="no reviewer run")

    def test_reviewer_run_about_another_body_is_refused(self):
        self.ready(run_=False)
        self.reviewer_run(message=CHECKED.replace("T-001-reply.txt", "T-001-other.txt"))
        self.refused(want="no reviewer run")

    # --- send.py runs the gate again --------------------------------------

    def consent(self):
        code = "import sys; sys.path.insert(0, sys.argv[1]); import _consent; _consent.write('SEND', 'send it', 'test', '', [])"
        subprocess.run([sys.executable, "-c", code, HOOKS], env=self.env, check=True)

    def test_send_rechecks_and_refuses_a_proof_that_is_no_longer_todays(self):
        self.ready()
        r = self.draft(BODY)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.task(evidence=CMD + "\n" + PROD.replace(TODAY, YESTERDAY, 1), review=REVIEW)   # the day turned
        self.consent()
        s = run(self.root, "send.py", "--draft-id", "r-7000001")
        self.assertEqual(s.returncode, 2, s.stdout + s.stderr)
        self.assertIn("prod:", s.stderr)
        self.assertNotIn("drafts send", self.calls())

    def test_send_passes_while_the_proof_holds(self):
        self.ready()
        self.assertEqual(self.draft(BODY).returncode, 0)
        self.consent()
        s = run(self.root, "send.py", "--draft-id", "r-7000001")
        self.assertEqual(s.returncode, 0, s.stderr)
        self.assertIn("drafts send", self.calls())

    def edit_in_gmail(self, new_body):
        """What `gws gmail users drafts update` would do: the draft in Gmail now holds other text."""
        import base64
        from email.mime.text import MIMEText
        raw = base64.urlsafe_b64encode(MIMEText(new_body, "plain", "utf-8").as_bytes()).decode()
        with open(os.path.join(self.tmp.name, "draft.raw"), "w") as f:
            f.write(raw)

    def test_send_refuses_a_draft_edited_in_gmail_after_draft_py(self):
        self.ready()
        self.assertEqual(self.draft(BODY).returncode, 0)
        self.edit_in_gmail(BODY + "\n\nIt also runs under your agency's own name now.")
        self.consent()
        s = run(self.root, "send.py", "--draft-id", "r-7000001")
        self.assertEqual(s.returncode, 2, s.stdout + s.stderr)
        self.assertIn("is not the body draft.py checked", s.stderr)
        self.assertNotIn("drafts send", self.calls())

    def test_send_refuses_a_draft_given_an_html_part(self):
        import base64
        from email.mime.multipart import MIMEMultipart
        from email.mime.text import MIMEText
        self.ready()
        self.assertEqual(self.draft(BODY).returncode, 0)
        m = MIMEMultipart("alternative")
        m.attach(MIMEText(BODY, "plain", "utf-8"))
        m.attach(MIMEText("<p>The export job is fixed and runs under your own name.</p>", "html", "utf-8"))
        with open(os.path.join(self.tmp.name, "draft.raw"), "w") as f:
            f.write(base64.urlsafe_b64encode(m.as_bytes()).decode())
        self.consent()
        s = run(self.root, "send.py", "--draft-id", "r-7000001")
        self.assertEqual(s.returncode, 2, s.stdout + s.stderr)
        self.assertIn("text part", s.stderr)

    def test_send_runs_the_banned_claims_check_again(self):
        self.ready()
        body = BODY.replace("fixed.", "fixed under your agency's own name.")
        self.assertEqual(self.draft(body).returncode, 0)
        write(self.root, "learning/banned-claims.tsv", "regex\twhy\tsource\n"
              "own name\tno own-name support in the product\tfixture\n")   # the row was added after the draft
        self.consent()
        s = run(self.root, "send.py", "--draft-id", "r-7000001")
        self.assertEqual(s.returncode, 2, s.stdout + s.stderr)
        self.assertIn("banned claim", s.stderr)

    def test_send_refuses_a_hand_written_draft_copy(self):
        self.ready()
        self.assertEqual(self.draft(BODY).returncode, 0)
        p = os.path.join(self.root, "state", "consent", "drafts", "r-7000001.json")
        with open(p) as f:
            rec = json.load(f)
        rec["body"] = "Hi Pat,\n\nAnything at all.\n\nOwner"
        os.chmod(p, 0o600)   # the copy is kept read-only; a forger must change the mode first, then the HMAC stops it
        with open(p, "w") as f:
            json.dump(rec, f)
        self.consent()
        s = run(self.root, "send.py", "--draft-id", "r-7000001")
        self.assertEqual(s.returncode, 2, s.stdout + s.stderr)
        self.assertIn("does not verify", s.stderr)

    # --- banned claims in client mail ------------------------------------

    def test_banned_claim_in_client_mail_is_refused(self):
        write(self.root, "learning/banned-claims.tsv", "regex\twhy\tsource\n"
              "own name|'s name\\b|white.?label\tno own-name support in the product\tfixture\n")
        self.ready()
        r = self.draft("Hi Pat,\n\nIt can run under your agency's own name.\n\nOwner", "--dry-run")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("banned claim", r.stderr)


# The inherited Draft tests run in test_draft.py already.
for _name in [n for n in vars(test_draft.Draft) if n.startswith("test_")]:
    setattr(ProdClaims, _name, None)


if __name__ == "__main__":
    unittest.main()
