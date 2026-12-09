"""Fixes from the 9 Dec 2026 check of main: production reads that were refused as writes, deploy verbs that passed
as reads, more ways of saying "it works" in client mail, `inbox-sweep.py --help`, and a heredoc commit message.

    python3 -m unittest discover scripts/tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _fixture import make_root, run  # noqa: E402
from test_end_gates import EndGateCase  # noqa: E402
from test_hooks import HookCase  # noqa: E402


class ProdReadsPass(HookCase):
    """Reads on production pass with no consent token; the write forms of the same calls stay refused."""

    def guard(self, cmd):
        return self.pre("prod-guard", "Bash", command=cmd)

    def test_athena_select_is_a_read(self):
        for cmd in ("aws athena start-query-execution --query-string \"SELECT count(*) FROM sales WHERE dt='2026-12-08'\" "
                    "--work-group primary --profile acme-prod",
                    "aws athena start-query-execution --query-string 'WITH t AS (SELECT 1) SELECT * FROM t' "
                    "--profile acme-prod"):
            self.assertAllowed(self.guard(cmd), cmd)

    def test_athena_writes_stay_refused(self):
        for cmd in ("aws athena start-query-execution --query-string 'CREATE TABLE t2 AS SELECT * FROM t' --profile acme-prod",
                    "aws athena start-query-execution --query-string 'INSERT INTO t SELECT 1' --profile acme-prod",
                    "aws athena start-query-execution --query-string \"UNLOAD (SELECT 1) TO 's3://b/x/' WITH (format='CSV')\" "
                    "--profile acme-prod",
                    "aws athena start-query-execution --query-string file://q.sql --profile acme-prod",
                    "aws athena start-query-execution --query-string 'SELECT 1; DROP TABLE t' --profile acme-prod"):
            self.assertBlocked(self.guard(cmd), cmd)

    def test_logs_insights_query_is_a_read(self):
        for cmd in ("aws logs start-query --log-group-name /aws/lambda/acme-api --start-time 1765238400 "
                    "--end-time 1765324800 --query-string 'fields @message | filter @message like /ERROR/' "
                    "--profile acme-prod",
                    "aws logs get-query-results --query-id 1f2e3d4c --profile acme-prod"):
            self.assertAllowed(self.guard(cmd), cmd)
        self.assertBlocked(self.guard("aws logs delete-log-group --log-group-name /aws/lambda/acme-api --profile acme-prod"))

    def test_download_from_a_prod_bucket_is_a_read(self):
        for cmd in ("aws s3 cp s3://acme-prod-data/reports/daily.csv ./tmp/daily.csv --profile acme-prod",
                    "aws s3 sync s3://acme-prod-data/exports/2026-12-08 ./exports --profile acme-prod",
                    "aws s3 cp s3://acme-prod-data/reports/daily.csv - --profile acme-prod"):
            self.assertAllowed(self.guard(cmd), cmd)

    def test_a_copy_into_any_bucket_stays_a_write(self):
        for cmd in ("aws s3 cp ./daily.csv s3://acme-prod-data/reports/ --profile acme-prod",
                    "aws s3 cp s3://acme-prod-data/x.csv s3://example-other/x.csv --profile acme-prod",
                    "aws s3 sync ./exports s3://acme-prod-data/exports --profile acme-prod",
                    "aws s3 cp - s3://acme-prod-data/x.csv --profile acme-prod",
                    "aws s3 mv s3://acme-prod-data/x.csv ./x.csv --profile acme-prod",
                    "gsutil cp ./x gs://acme-prod-bucket/"):
            self.assertBlocked(self.guard(cmd), cmd)

    def test_the_refusal_says_what_passes_and_what_to_do(self):
        r = self.guard("aws s3 cp ./daily.csv s3://acme-prod-data/reports/ --profile acme-prod")
        self.assertBlocked(r)
        self.assertIn("logs start-query", r.stderr)
        self.assertIn("copy from a bucket to a local path", r.stderr)
        self.assertIn("run the read as its own command", r.stderr)


class ProdDeployVerbs(HookCase):
    """Deploy and storage tools whose write verb is a plain word count as writes when a PROD marker is named."""

    def guard(self, cmd):
        return self.pre("prod-guard", "Bash", command=cmd)

    def test_tool_writes_are_refused_without_consent(self):
        for cmd in ("kubectl --context acme-prod set image deploy/api api=example/api:v2",
                    "kubectl --context acme-prod rollout restart deploy/api",
                    "kubectl --context acme-prod rollout undo deploy/api",
                    "kubectl --context acme-prod edit deploy/api",
                    "kubectl --context acme-prod apply -f api.yaml",
                    "kubectl --context acme-prod delete pod api-1",
                    "kubectl --context acme-prod scale deploy/api --replicas 3",
                    "kubectl --context acme-prod patch deploy api -p '{}'",
                    "kubectl --context acme-prod replace -f api.yaml",
                    "helm install api ./chart --kube-context acme-prod",
                    "helm upgrade api ./chart --kube-context acme-prod",
                    "helm uninstall api --kube-context acme-prod",
                    "helm rollback api 3 --kube-context acme-prod",
                    "pulumi up --stack acme-prod --yes",
                    "pulumi destroy --stack acme-prod --yes",
                    "terraform apply -var-file=acme-prod.tfvars",
                    "terraform destroy -var-file=acme-prod.tfvars",
                    "gsutil rm -r gs://acme-prod-bucket",
                    "gcloud storage rm -r gs://acme-prod-bucket",
                    "gcloud compute instances stop vm-1 --project acme-prod"):
            self.assertBlocked(self.guard(cmd), cmd)

    def test_tool_reads_still_pass(self):
        for cmd in ("kubectl --context acme-prod get pods",
                    "kubectl --context acme-prod describe deploy api",
                    "kubectl --context acme-prod logs deploy/api --since 1h",
                    "kubectl --context acme-prod rollout status deploy/api",
                    "terraform plan -var-file=acme-prod.tfvars",
                    "helm list --kube-context acme-prod",
                    "helm status api --kube-context acme-prod",
                    "pulumi preview --stack acme-prod",
                    "gsutil cp gs://acme-prod-bucket/r.csv ./r.csv",
                    "gcloud compute instances list --project acme-prod"):
            self.assertAllowed(self.guard(cmd), cmd)


class ProdDeployVerbsNeedTheEndReview(EndGateCase):
    """With live consent, the deploy forms among them still need a clean end review of the named task."""
    PASS_T1 = "## Review — {today} 10:00 UTC — scope: T-001 export release\nverdict: pass\n- not checked: none\n"
    DEPLOYS = ("kubectl --context acme-prod set image deploy/api api=example/api:v2",
               "kubectl --context acme-prod rollout restart deploy/api",
               "helm install api ./chart --kube-context acme-prod",
               "pulumi up --stack acme-prod --yes")

    def setUp(self):
        super().setUp()
        self.prompt("consent-capture", "PROD-WRITE-OK")
        self.reviewer_run("rev-0", "End review of T-001 export release\nverdict: pass")

    def test_deploys_need_a_review_and_run_with_one(self):
        import test_end_gates
        self.task("tasks/T-001-export.md", "## Evidence\n- nothing yet\n")
        for cmd in self.DEPLOYS:
            r = self.pre("prod-guard", "Bash", command=cmd + " # PROD-WRITE-OK T-001")
            self.assertBlocked(r, cmd)
            self.assertIn("end review", r.stderr, cmd)
        self.task("tasks/T-001-export.md", self.PASS_T1.format(today=test_end_gates.TODAY))
        for cmd in self.DEPLOYS:
            self.assertAllowed(self.pre("prod-guard", "Bash", command=cmd + " # PROD-WRITE-OK T-001"), cmd)


class DeployWordNearKubectl(EndGateCase):
    """`deploy` is dropped only as the kind after a kubectl read verb; a deploy run beside or through kubectl is a prod
    write that is also a deploy (consent, then the end review)."""
    DEPLOYS = ('KUBECTL="kubectl --context acme-prod" make deploy',
               'make deploy KUBECTL="kubectl --context acme-prod"',
               "ENV=acme-prod ./scripts/run deploy --via kubectl api",
               "kubectl --context acme-prod exec api -- npm run deploy",
               "kubectl --context acme-prod exec api -- rake deploy",
               "kubectl --context acme-prod exec api -- deploy")
    READS = ("kubectl --context acme-prod get deploy api",
             "kubectl --context acme-prod describe deployment api",
             "kubectl --context acme-prod get deployments",
             "kubectl -n web --context acme-prod rollout status deployment api")

    def guard(self, cmd):
        return self.pre("prod-guard", "Bash", command=cmd)

    def test_deploys_need_consent(self):
        for cmd in self.DEPLOYS:
            self.assertBlocked(self.guard(cmd), cmd)

    def test_deploys_need_the_end_review_with_consent(self):
        self.prompt("consent-capture", "PROD-WRITE-OK")
        self.task("tasks/T-001-export.md", "## Evidence\n- nothing yet\n")
        for cmd in self.DEPLOYS:
            r = self.guard(cmd + " # PROD-WRITE-OK T-001")
            self.assertBlocked(r, cmd)
            self.assertIn("end review", r.stderr, cmd)

    def test_kubectl_reads_of_deployments_pass(self):
        for cmd in self.READS:
            self.assertAllowed(self.guard(cmd), cmd)


class InboxSweepHelp(unittest.TestCase):
    def test_help_prints_usage_and_reads_no_mail(self):
        tmp, root = make_root()
        self.addCleanup(tmp.cleanup)
        r = run(root, "inbox-sweep.py", "--help")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("inbox-sweep.py [--days 10] [--record]", r.stdout)
        self.assertNotIn("NOT RUN", r.stdout)


class HeredocCommitMessage(EndGateCase):
    """consent-guard: a commit message written as a quoted heredoc is prose, like -m; real writes stay refused."""

    def setUp(self):
        super().setUp()
        self.reviewer_run("rev-0", "Review of acme/acme-app#12\nverdict: pass")

    def guard(self, cmd):
        return self.pre("consent-guard", "Bash", command=cmd)

    def test_heredoc_message_naming_a_record_passes(self):
        for text in ("Harness: stop-check reads owner-closed.tsv; rm of agent-runs.jsonl is refused",
                     "consent-guard: refuse cp and mv into owner-closed.tsv"):
            cmd = f"git commit -m \"$(cat <<'EOF'\n{text}\n\nMore words.\nEOF\n)\""
            self.assertAllowed(self.guard(cmd), cmd)
        self.assertAllowed(self.guard("git commit -m \"consent-guard: refuse cp and mv into owner-closed.tsv\""))

    def test_writes_around_a_heredoc_message_stay_refused(self):
        c = self.state / "consent"
        for cmd in (f"git commit -m \"$(cat <<'EOF'\nnote\nEOF\n)\" && rm {c}/agent-runs.jsonl",
                    f"git commit -m \"$(cat <<EOF\nnote\nEOF\n)\"\nrm {c}/agent-runs.jsonl",
                    f"git commit -m \"$(cat <<'EOF'\nnote\nEOF\nrm {c}/agent-runs.jsonl\nEOF\n)\"",
                    f"git commit -m \"$(cat <<'EOF' && rm {c}/agent-runs.jsonl\nnote\nEOF\n)\""):
            self.assertBlocked(self.guard(cmd), cmd)


if __name__ == "__main__":
    unittest.main()
