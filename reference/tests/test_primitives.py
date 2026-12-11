"""Conformance tests for canonical JSON, cryptography, identifiers, money and timing (L1)."""

import unittest
from datetime import datetime, timezone

from apex_protocol.canonical import CanonicalizationError, canonicalize
from apex_protocol.clock import format_ts, parse_ts
from apex_protocol.config import TimingProfile
from apex_protocol.crypto import (
    KeyRegistry,
    SigningKey,
    b64url_decode,
    key_id_for,
    make_attestation,
    verify_attestation,
)
from apex_protocol.errors import ConfigurationError
from apex_protocol.ids import is_idempotency_key, is_uuid7, new_idempotency_key, uuid7
from apex_protocol.money import Amount, AmountError


class CanonicalJsonTests(unittest.TestCase):
    def test_rfc8785_key_ordering_uses_utf16_code_units(self):
        value = {
            "€": "Euro Sign", "\r": "Carriage Return", "דּ": "Hebrew Letter Dalet With Dagesh",
            "1": "One", "\U0001F600": "Emoji: Grinning Face", "\u0080": "Control",
            "ö": "Latin Small Letter O With Diaeresis",
        }
        keys = [k for k in canonicalize(value).decode("utf-8").split('"')[1::4]]
        self.assertEqual(keys, ["\\r", "1", "\u0080", "ö", "€", "\U0001F600", "דּ"])

    def test_escaping_and_compact_form(self):
        self.assertEqual(canonicalize({"b": [1, True, None], "a": "x\"\\\n\u0001 "}),
                         '{"a":"x\\"\\\\\\n\\u0001 ","b":[1,true,null]}'.encode("utf-8"))

    def test_floats_and_unsafe_integers_rejected(self):
        with self.assertRaises(CanonicalizationError):
            canonicalize({"fraud_score": 0.02})
        with self.assertRaises(CanonicalizationError):
            canonicalize(2**53)
        with self.assertRaises(CanonicalizationError):
            canonicalize({1: "non-string key"})


class CryptoTests(unittest.TestCase):
    def test_rfc8032_test_vector_1(self):
        key = SigningKey.from_seed(bytes.fromhex(
            "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60"))
        self.assertEqual(key.public_raw.hex(),
                         "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
        self.assertEqual(b64url_decode(key.sign(b"")).hex(),
                         "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")

    def test_key_id_is_first_16_bytes_of_sha3(self):
        key = SigningKey.generate()
        self.assertEqual(len(key.key_id), 32)
        self.assertEqual(key.key_id, key_id_for(key.public_raw))

    def test_attestation_binds_issuer_and_claims(self):
        registry = KeyRegistry()
        issuer, other = SigningKey.generate(), SigningKey.generate()
        registry.register("BANKA", issuer)
        registry.register("BANKB", other)
        att = make_attestation(issuer, {"type": "LOCK", "custodian_institution_id": "BANKA", "n": 1})
        self.assertIsNotNone(verify_attestation(registry, att, expected_type="LOCK",
                                                institution_field="custodian_institution_id"))
        forged = {**att, "claims": {**att["claims"], "n": 2}}
        self.assertIsNone(verify_attestation(registry, forged, expected_type="LOCK",
                                             institution_field="custodian_institution_id"))
        impostor = make_attestation(other, {"type": "LOCK", "custodian_institution_id": "BANKA", "n": 1})
        self.assertIsNone(verify_attestation(registry, impostor, expected_type="LOCK",
                                             institution_field="custodian_institution_id"))

    def test_revoked_key_rejected_for_messages(self):
        registry = KeyRegistry()
        key = SigningKey.generate()
        registry.register("BANKA", key)
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        sig = key.sign(b"m")
        self.assertTrue(registry.verify(institution_id="BANKA", key_id=key.key_id, data=b"m", signature=sig, at=now))
        registry.revoke(key.key_id, now)
        self.assertFalse(registry.verify(institution_id="BANKA", key_id=key.key_id, data=b"m", signature=sig, at=now))


class IdentifierTests(unittest.TestCase):
    def test_uuid7_format_and_ordering(self):
        moment = datetime(2026, 3, 15, tzinfo=timezone.utc)
        ids = [uuid7(moment) for _ in range(500)]
        self.assertTrue(all(is_uuid7(i) for i in ids))
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(len(set(ids)), 500)

    def test_idempotency_key(self):
        key = new_idempotency_key()
        self.assertTrue(is_idempotency_key(key))
        self.assertNotEqual(key, new_idempotency_key())

    def test_timestamps_are_strict(self):
        moment = datetime(2026, 3, 15, 14, 23, 45, 123456, tzinfo=timezone.utc)
        self.assertEqual(format_ts(moment), "2026-03-15T14:23:45.123456Z")
        self.assertEqual(parse_ts("2026-03-15T14:23:45.123456Z"), moment)
        for bad in ("2026-03-15T14:23:45Z", "2026-03-15T14:23:45.123456+00:00", "2026-03-15 14:23:45.123456Z"):
            with self.assertRaises(ValueError):
                parse_ts(bad)


class MoneyTests(unittest.TestCase):
    def test_exact_minor_units(self):
        self.assertEqual(Amount.parse("1500.00", "USD").minor, 150000)
        self.assertEqual(Amount.parse("1500", "JPY").minor, 1500)
        self.assertEqual(Amount.parse("0.00150000", "BTC").minor, 150000)
        self.assertEqual(Amount.parse("1.005", "KWD").value_str(), "1.005")
        self.assertEqual(Amount("USD", 5).value_str(), "0.05")

    def test_ambiguous_forms_rejected(self):
        for value, currency in (("1500.0", "USD"), ("1500", "USD"), ("01.00", "USD"), ("-1.00", "USD"),
                                ("1e3", "USD"), ("15.00", "JPY"), ("1.00", "XXX")):
            with self.assertRaises(AmountError, msg=value):
                Amount.parse(value, currency)


class TimingTests(unittest.TestCase):
    def test_defaults_satisfy_inequalities(self):
        timing = TimingProfile().validate()
        self.assertAlmostEqual(timing.cdp_budget(), 24.55)

    def test_v1_0_example_values_are_rejected(self):
        # v1.0.0: 5 attempts x 30s ACK timeout, 120s phase timeout, 120s lock.
        v1 = TimingProfile(cdp_ack_timeout_s=30, max_attempts=5, max_delay_s=30, phase_timeout_s=120,
                           transaction_completion_timeout_s=300, lock_duration_s=120, envelope_lifetime_s=30)
        problems = v1.violations()
        self.assertTrue(any(p.startswith("(1)") for p in problems))
        self.assertTrue(any(p.startswith("(3)") for p in problems))
        with self.assertRaises(ConfigurationError):
            v1.validate()


if __name__ == "__main__":
    unittest.main()
