import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cloud.subscription_crypto import public_record, seal
from cloud.subscriptions import decode_profile, is_approved, load_subscriptions

FIXTURE = dict(email="reader@example.invalid", keywords=["particle"], journals=["Nature"],
               exclude_keywords=[], match="any", max_papers=3, email_enabled=True)


class SecureIntake(unittest.TestCase):
    def setUp(self):
        scope = patch.dict(os.environ, {
            "DIGEST_SUBSCRIPTION_KEY": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
            "DIGEST_SEAL_KEY_FILE": "",
        })
        scope.start()
        self.addCleanup(scope.stop)

    def make(self, member="sample", **changes):
        return seal(member, json.dumps(dict(FIXTURE, **changes)).encode(), public_record())

    def test_roundtrip_and_consent_no_allowlist(self):
        data = self.make()
        self.assertNotIn(FIXTURE["email"], json.dumps(data))
        self.assertNotEqual(data, self.make())
        profile = decode_profile("sample", data)
        self.assertEqual(profile.email, FIXTURE["email"])
        self.assertTrue(is_approved(profile, "{}"))
        self.assertFalse(is_approved(decode_profile("sample", self.make(email_enabled=False)), "{}"))
        self.assertNotEqual(profile.fingerprint, decode_profile("sample", self.make()).fingerprint)
        self.assertFalse(is_approved(decode_profile("sample", FIXTURE), "{}"))

    def test_copy_to_another_member_or_ciphertext_change_fails(self):
        data = self.make()
        with self.assertRaises(ValueError):
            decode_profile("someone-else", data)
        payload = data["ciphertext"]
        bad = dict(data, ciphertext=("B" if payload[0]=="A" else "A") + payload[1:])
        with self.assertRaises(ValueError):
            decode_profile("sample", bad)

    def test_keyless_ci_validate_and_duplicate_runtime(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)
            for name in ("sample", "someone-else"):
                (path / (name + ".json")).write_text(json.dumps(self.make(name)), encoding="utf-8")
            with patch.dict(os.environ, {"DIGEST_SUBSCRIPTION_KEY": "", "DIGEST_SEAL_SMTP": "", "DIGEST_SEAL_OPENALEX": ""}):
                self.assertEqual(load_subscriptions(path, structural=True), {})
                with self.assertRaises(ValueError):
                    load_subscriptions(path)
            with self.assertRaises(ValueError):
                load_subscriptions(path)

    def test_parse_rejects_invalid_option_and_enabled_is_not_inferred(self):
        with self.assertRaises(ValueError):
            decode_profile("sample", self.make(max_papers=10))
        with self.assertRaises(ValueError):
            decode_profile("sample", self.make(email_enabled="true"))
