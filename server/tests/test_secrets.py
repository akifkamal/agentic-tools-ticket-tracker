"""Token encryption tests (no database needed)."""
import unittest

from cryptography.fernet import InvalidToken

from app.secrets import decrypt, encrypt, hint

CLASSIC = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6wxyz"
FINE = "github_pat_" + "11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJKLMNOPQRSqrst"


class SecretsTest(unittest.TestCase):
    def test_round_trip(self):
        blob = encrypt("s3cret", CLASSIC)
        self.assertIsInstance(blob, bytes)
        self.assertNotIn(CLASSIC.encode(), blob)
        self.assertEqual(decrypt("s3cret", blob), CLASSIC)

    def test_encryption_is_randomized(self):
        self.assertNotEqual(encrypt("s3cret", CLASSIC), encrypt("s3cret", CLASSIC))

    def test_wrong_key_fails(self):
        blob = encrypt("s3cret", CLASSIC)
        with self.assertRaises(InvalidToken):
            decrypt("other", blob)

    def test_tampered_blob_fails(self):
        blob = bytearray(encrypt("s3cret", CLASSIC))
        blob[-5] = ord("A") if blob[-5] != ord("A") else ord("B")
        with self.assertRaises(InvalidToken):
            decrypt("s3cret", bytes(blob))

    def test_empty_key_rejected(self):
        with self.assertRaises(ValueError):
            encrypt("", CLASSIC)

    def test_hint_classic(self):
        self.assertEqual(hint(CLASSIC), "ghp_...wxyz")

    def test_hint_fine_grained(self):
        self.assertEqual(hint(FINE), "github_pat_...qrst")

    def test_hint_unknown_prefix_shows_last_four_only(self):
        self.assertEqual(hint("x" * 30 + "9876"), "...9876")

    def test_hint_short_token_reveals_nothing(self):
        for token in ("", "abcd", "ghp_abcd", "ghp_abcdefgh1234", "shortish-token1"):
            self.assertEqual(hint(token), "...", token)


if __name__ == "__main__":
    unittest.main()
