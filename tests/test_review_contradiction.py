"""Synthetic passages for the read-only contradiction hint."""
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import review_contradiction as review


def passage(text):
    return {"page": "wiki/example.md", "text": text, "readRef": {}, "metadata": {}, "links": set()}


class ContradictionTests(unittest.TestCase):
    def assert_pair(self, left, right, expected):
        self.assertEqual(review.suggest(passage(left), passage(right)), expected)
        self.assertEqual(review.suggest(passage(right), passage(left)), expected)

    def test_polarity(self):
        reason = "Same subject and state with opposing polarity"
        self.assert_pair("The service is enabled.", "The service is not enabled.", reason)
        self.assert_pair("SERVICE IS ACTIVE", "service is not active", reason)

    def test_matching_heading_and_multiword_subject(self):
        reason = "Same subject and state with opposing polarity"
        self.assert_pair("# Operations\n\nThe web service is enabled.",
                         "# operations\n\nThe web service is not enabled.", reason)
        self.assert_pair("## Configuration\n\nThe retry timeout is 10 seconds.",
                         "## Configuration\n\nThe retry timeout is 20 seconds.",
                         "Same subject and unit with differing numbers")
        self.assert_pair("The web service is enabled.", "The web service is not enabled.", reason)

    def test_numbers(self):
        reason = "Same subject and unit with differing numbers"
        self.assert_pair("The timeout is 10 seconds.", "The timeout is 20 seconds.", reason)
        self.assert_pair("Version is 1.5.", "Version is 2.0.", reason)
        self.assert_pair("Version is 1.0.", "Version is 1.", None)
        self.assert_pair("Timeout is 10 seconds.", "Timeout is 20 minutes.", None)
        self.assert_pair("Timeout is not 10 seconds.", "Timeout is 20 seconds.", None)

    def test_abstains_when_scope_or_meaning_is_unclear(self):
        for left, right in [
            ("# Production\n\nService is enabled.", "# Staging\n\nService is not enabled."),
            ("# Production\n\nService is enabled.", "## Production\n\nService is not enabled."),
            ("All web services are enabled.", "All web services are not enabled."),
            ("Some web service is enabled.", "Some web service is not enabled."),
            ("Every web service is enabled.", "Every web service is not enabled."),
            ("Service in production is enabled.", "Service in production is not enabled."),
            ("Web service is enabled.", "Database service is not enabled."),
            ("# Operations\n\nService is enabled.\nOnly in production.", "# Operations\n\nService is not enabled."),
            ("Service is enabled in production.", "Service is not enabled in staging."),
            ("Service is enabled.", "Service is not enabled when offline."),
            ("The service is enabled. In production only.", "The service is not enabled."),
            ("Service is enabled and monitored.", "Service is not enabled and monitored."),
            ("Service is enabled.", "Database is not enabled."),
            ("Service is enabled.", "Service is not active."),
            ("It is enabled.", "It is not enabled."),
            ("A service is enabled.", "The service is not enabled."),
            ("Service is only.", "Service is not only."),
            ("# Service\n\nService is enabled.", "Service is not enabled."),
            ("Service may be enabled.", "Service is not enabled."),
            ("Service is enabled.", "Service is enabled."),
        ]:
            with self.subTest(left=left, right=right):
                self.assert_pair(left, right, None)


if __name__ == "__main__":
    unittest.main()
