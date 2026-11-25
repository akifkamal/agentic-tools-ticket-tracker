"""Dashboard session helpers (docs/prd/dashboard-login.md, S1-S3 and L4); no database needed."""
import unittest
from types import SimpleNamespace

from app import auth
from app.config import Settings

NOW = 1_800_000_000.0
DAY = 86400


def settings(**kw) -> Settings:
    base = {"dashboard_user": "admin", "dashboard_password": "pw", "secret_key": None}
    return Settings(**{**base, **kw})


class SessionTest(unittest.TestCase):
    def setUp(self):
        self.key = auth.session_key(settings())

    def test_key_is_slow_to_guess(self):
        # A stolen cookie must not allow fast offline password guessing: the key comes from scrypt, not one HMAC.
        import hashlib, hmac, json
        material = json.dumps(["admin", "pw", ""]).encode()
        self.assertNotEqual(self.key, hmac.new(auth._KEY_LABEL, material, hashlib.sha256).digest())
        self.assertEqual(self.key, hashlib.scrypt(material, salt=auth._KEY_LABEL, **auth.SCRYPT_PARAMS))

    def test_round_trip(self):
        value = auth.make_session(self.key, NOW)
        self.assertTrue(value.startswith(f"{int(NOW)}."))
        self.assertTrue(auth.valid_session(self.key, value, NOW))

    def test_tampered_signature(self):
        value = auth.make_session(self.key, NOW)
        flipped = value[:-1] + ("0" if value[-1] != "0" else "1")
        self.assertFalse(auth.valid_session(self.key, flipped, NOW))
        # Re-dating the cookie without re-signing it fails too.
        stamp, sig = value.split(".")
        self.assertFalse(auth.valid_session(self.key, f"{int(stamp) + 1}.{sig}", NOW))

    def test_other_password_rejected(self):
        other = auth.session_key(settings(dashboard_password="pw2"))
        self.assertNotEqual(other, self.key)
        self.assertFalse(auth.valid_session(self.key, auth.make_session(other, NOW), NOW))

    def test_other_user_changes_key(self):
        self.assertNotEqual(auth.session_key(settings(dashboard_user="root")), self.key)

    def test_secret_key_changes_key(self):
        a = auth.session_key(settings(secret_key="s1"))
        b = auth.session_key(settings(secret_key="s2"))
        self.assertNotIn(self.key, (a, b))
        self.assertNotEqual(a, b)

    def test_field_boundaries_dont_collide(self):
        a = auth.session_key(settings(dashboard_user="ab", dashboard_password="c"))
        b = auth.session_key(settings(dashboard_user="a", dashboard_password="bc"))
        self.assertNotEqual(a, b)

    def test_no_password_no_key(self):
        self.assertIsNone(auth.session_key(settings(dashboard_password=None)))
        self.assertIsNone(auth.session_key(settings(dashboard_password="")))
        self.assertFalse(auth.valid_session(None, auth.make_session(self.key, NOW), NOW))

    def test_age_cap(self):
        self.assertEqual(auth.SESSION_MAX_SECONDS, 7 * DAY)
        self.assertFalse(auth.valid_session(self.key, auth.make_session(self.key, NOW - 8 * DAY), NOW))
        self.assertTrue(auth.valid_session(self.key, auth.make_session(self.key, NOW - 6 * DAY), NOW))

    def test_future_beyond_skew(self):
        ahead = auth.make_session(self.key, NOW + auth.SESSION_SKEW_SECONDS + 10)
        self.assertFalse(auth.valid_session(self.key, ahead, NOW))
        self.assertTrue(auth.valid_session(self.key, auth.make_session(self.key, NOW + 5), NOW))

    def test_garbage(self):
        for value in (None, "", "abc", "1.2.3", "x.y", ".", f"{int(NOW)}.", f".{'0' * 64}",
                      f"-{int(NOW)}.{'0' * 64}", f"{int(NOW)}.zz"):
            with self.subTest(value=value):
                self.assertFalse(auth.valid_session(self.key, value, NOW))

    def test_cookie_name(self):
        self.assertEqual(auth.SESSION_COOKIE, "tt_session")


class SafeNextTest(unittest.TestCase):
    def test_rejected(self):
        for raw in ("https://evil.example", "//evil.example", "/\\evil.example", "javascript:alert(1)", "", None,
                    "evil.example", "/ok\\..\\x", "/a\nb", "/a\x00b", "///evil.example"):
            with self.subTest(raw=raw):
                self.assertEqual(auth.safe_next(raw), "/")

    def test_kept(self):
        for raw in ("/", "/trends?project=1", "/tickets/3", "/projects/2/settings?msg=saved#models"):
            with self.subTest(raw=raw):
                self.assertEqual(auth.safe_next(raw), raw)


class LoginThrottleTest(unittest.TestCase):
    """docs/prd/dashboard-login.md R2 and R6."""

    def test_delay_table(self):
        expected = [0, 0, 0, 1, 2, 4, 8, 16, 32, 64, 128, 256, 300, 300, 300, 300]
        self.assertEqual([auth.login_delay(f) for f in range(16)], expected)
        self.assertEqual(auth.login_delay(10**6), 300)
        self.assertEqual(auth.login_delay(-1), 0)

    def test_constants(self):
        self.assertEqual((auth.LOGIN_FREE_FAILURES, auth.LOGIN_MAX_DELAY_SECONDS, auth.LOGIN_FORGET_SECONDS),
                         (3, 300, 900))

    def test_wait_text(self):
        for seconds, text in ((1, "1 second"), (2, "2 seconds"), (119, "119 seconds"), (120, "2 minutes"),
                              (121, "3 minutes"), (300, "5 minutes")):
            with self.subTest(seconds=seconds):
                self.assertEqual(auth.wait_text(seconds), text)

    def test_client_ip(self):
        self.assertEqual(auth.client_ip(None), "unknown")
        self.assertEqual(auth.client_ip(SimpleNamespace(host="203.0.113.7", port=5000)), "203.0.113.7")
        self.assertEqual(auth.client_ip(SimpleNamespace(host="", port=5000)), "unknown")

    def test_client_ip_is_normalized(self):
        # IPv6 keys on the /64 (one host controls all of it), IPv4-mapped addresses on the IPv4 one, and anything
        # that isn't an address (a spoofed X-Forwarded-For) shares one key.
        key = lambda host: auth.client_ip(SimpleNamespace(host=host, port=5000))
        self.assertEqual(key("2001:db8::1"), "2001:db8::/64")
        self.assertEqual(key("2001:DB8:0:0:ffff::9"), "2001:db8::/64")
        self.assertEqual(key("2001:db8:0:1::1"), "2001:db8:0:1::/64")
        self.assertEqual(key("::ffff:203.0.113.7"), "203.0.113.7")
        for junk in ("testclient", "1.2.3.4, 5.6.7.8", "x" * 5000, "999.1.1.1"):
            self.assertEqual(key(junk), "invalid", junk)


if __name__ == "__main__":
    unittest.main()
