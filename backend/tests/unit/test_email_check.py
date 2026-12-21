"""email_check: syntax rules, normalization, the DNS switch. No network."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import email_check  # noqa: E402
from email_validator import EmailUndeliverableError  # noqa: E402


class SyntaxTests(unittest.TestCase):
    def test_valid_addresses_pass(self):
        for good in ("you@example.com", "a.b+tag@sub.example.org", "x_y@example.co.il"):
            with self.subTest(email=good):
                self.assertEqual(email_check.check_email(good, check_dns=False), (good, None))

    def test_invalid_addresses_fail(self):
        for bad in ("a@b", "a@b.", "@x.com", "a b@x.com", "a..b@x.com", "a@x..com", "", "a@-x.com"):
            with self.subTest(email=bad):
                self.assertEqual(email_check.check_email(bad, check_dns=False)[1], email_check.INVALID_FORMAT)

    def test_domain_is_lowercased(self):
        self.assertEqual(email_check.check_email("Ada@EXAMPLE.com", check_dns=False)[0], "Ada@example.com")


class DnsTests(unittest.TestCase):
    def test_undeliverable_domain_gets_the_domain_message(self):
        with patch.object(email_check, "validate_email", side_effect=EmailUndeliverableError("x")):
            self.assertEqual(email_check.check_email("a@nope.invalid", check_dns=True),
                             ("a@nope.invalid", email_check.INVALID_DOMAIN))

    def test_unexpected_resolver_error_fails_open_on_syntax(self):
        calls = []

        def fake(address, check_deliverability):
            calls.append(check_deliverability)
            if check_deliverability:
                raise OSError("resolver down")
            return type("R", (), {"normalized": address})()

        with patch.object(email_check, "validate_email", fake):
            self.assertEqual(email_check.check_email("a@example.com", check_dns=True), ("a@example.com", None))
        self.assertEqual(calls, [True, False])

    def test_switch_reads_the_environment(self):
        self.assertTrue(email_check.dns_check_enabled({}))
        self.assertTrue(email_check.dns_check_enabled({"EMAIL_CHECK_DNS": "1"}))
        for off in ("0", "false", "No", "OFF"):
            self.assertFalse(email_check.dns_check_enabled({"EMAIL_CHECK_DNS": off}))


if __name__ == "__main__":
    unittest.main()
