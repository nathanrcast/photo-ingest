import unittest

from tests import HEADERS, client_for, temp_config


class AuthTest(unittest.TestCase):
    def test_api_needs_login(self):
        c = client_for(temp_config(self), login=False)
        self.assertEqual(c.get("/api/profiles").status_code, 401)
        self.assertEqual(c.get("/").status_code, 302)
        self.assertEqual(c.get("/healthz").status_code, 200)

    def test_wrong_password(self):
        c = client_for(temp_config(self), login=False)
        self.assertEqual(c.post("/login", data={"password": "nope"}).status_code, 401)
        self.assertEqual(c.get("/").status_code, 302)

    def test_login_header_and_host(self):
        c = client_for(temp_config(self))
        self.assertEqual(c.get("/").status_code, 200)
        self.assertEqual(c.post("/api/x").status_code, 403)
        self.assertEqual(c.post("/api/x", headers=HEADERS).status_code, 404)
        self.assertEqual(c.get("/", headers={"Host": "evil.example"}).status_code, 400)

    def test_secret_key_is_stable_and_private(self):
        cfg = temp_config(self)
        client_for(cfg)
        key = (cfg.state / "secret.key").read_bytes()
        client_for(cfg)
        self.assertEqual(key, (cfg.state / "secret.key").read_bytes())
        self.assertEqual((cfg.state / "secret.key").stat().st_mode & 0o777, 0o600)
