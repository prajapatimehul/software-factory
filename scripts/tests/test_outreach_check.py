"""scripts/outreach-check.py. The fixture passes (tracker row, one address, To equal to it, clean body); each refusal
test changes one thing. The banned sentences are neutral samples of the kind of wording a banned row should catch.

    python3 -m unittest discover scripts/tests
"""
import os
import unittest

from _fixture import make_root, read, run, write

BANNED = ("regex\twhy\tsource\n"
          "# a comment line\n"
          "own name|'s name\\b|white.?label\tthe product has no own-name support\tescape: site and cold mails\n"
          "\\bforecasts?\\b\tthe product shows reports only\tescape: cold mail\n")
TRACKER = "company,email,stage\nExample Agency,a.b@example.com,new\nTwo Mail Co,x@example.com; y@example.com,new\nNo Mail Co,,new\n"
CLEAN = "Hi Sam,\n\nWe check every report against the due date and send you the summary.\n\nOwner"


class OutreachCheck(unittest.TestCase):
    def setUp(self):
        self.tmp, self.root = make_root()
        self.addCleanup(self.tmp.cleanup)
        os.makedirs(os.path.join(self.root, "sales"))
        write(self.root, "sales/tracker.csv", TRACKER)
        write(self.root, "learning/banned-claims.tsv", BANNED)
        write(self.root, "factory.conf", read(self.root, "factory.conf") + "OUTREACH_TRACKER=sales/tracker.csv\n")

    def check(self, body=CLEAN, to="a.b@example.com", row="Example Agency"):
        write(self.root, "mail.txt", body)
        return run(self.root, "outreach-check.py", "--row", row, "--to", to, "--body-file", os.path.join(self.root, "mail.txt"))

    def refused(self, r, want):
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(want, r.stderr)

    def test_clean_mail_to_the_tracker_address_passes(self):
        r = self.check(to="Sam <A.B@example.com>")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout, r"^OK [0-9a-f]{64} A\.B@example\.com")

    def test_to_that_differs_from_the_tracker_is_refused(self):
        self.refused(self.check(to="ab@example.com"), "not the tracker address")

    def test_row_missing_from_the_tracker_is_refused(self):
        self.refused(self.check(row="Unknown Ltd"), "not a row of the tracker")

    def test_empty_or_double_email_cell_is_refused(self):
        self.refused(self.check(row="No Mail Co"), "holds 0 addresses")
        self.refused(self.check(row="Two Mail Co", to="x@example.com"), "holds 2 addresses")

    def test_banned_claims_in_the_wording_that_went_out_are_refused(self):
        for sentence in ("It runs under your agency's own name.",
                         "It can run under its own name for 100 a month.",
                         "The dashboard is available white-label to agencies.",
                         "It also tracks your forecasts."):
            self.refused(self.check(body=f"Hi Sam,\n\n{sentence}\n\nOwner"), "banned claim")

    def test_files_with_a_banned_claim_are_refused(self):
        write(self.root, "page.md", "# Pricing\n\nAgencies resell it under your agency's own name.\n")
        r = run(self.root, "outreach-check.py", "--files", os.path.join(self.root, "page.md"))
        self.refused(r, "page.md")
        write(self.root, "page.md", "# Pricing\n\nOne plan, billed monthly.\n")
        self.assertEqual(run(self.root, "outreach-check.py", "--files", os.path.join(self.root, "page.md")).returncode, 0)

    def test_unconfigured_tracker_is_refused(self):
        write(self.root, "factory.conf", read(self.root, "factory.conf").replace("OUTREACH_TRACKER=sales/tracker.csv\n", ""))
        self.refused(self.check(), "outreach not configured")

    def test_a_broken_banned_row_refuses_instead_of_passing(self):
        write(self.root, "learning/banned-claims.tsv", BANNED + "(unclosed\twhy\tsource\n")
        self.refused(self.check(), "not a valid regex")


if __name__ == "__main__":
    unittest.main()
