import unittest
from html.parser import HTMLParser
from pathlib import Path

from tests import client_for, temp_config

STATIC = Path(__file__).resolve().parents[1] / "photo_ingest" / "static"


class Markup(HTMLParser):
    def __init__(self):
        super().__init__()
        self.problems, self.assets, self.in_script = [], [], False

    def handle_starttag(self, tag, attrs):
        names = dict(attrs)
        self.problems += [f"{tag} {n}" for n in names if n == "style" or n.startswith("on")]
        if tag == "style":
            self.problems.append("style element")
        if tag == "script":
            self.in_script = True
            if not names.get("src"):
                self.problems.append("inline script")
        url = names.get("src") if tag == "script" else names.get("href") if tag == "link" else None
        if url:
            self.assets.append(url)

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_script = False

    def handle_data(self, data):
        if self.in_script and data.strip():
            self.problems.append("inline script")


class PagesTest(unittest.TestCase):
    def check(self, client, response):
        self.assertIn("default-src 'self'", response.headers["Content-Security-Policy"])
        markup = Markup()
        markup.feed(response.get_data(as_text=True))
        self.assertEqual(markup.problems, [])
        self.assertTrue(markup.assets)
        for url in markup.assets:
            if url.startswith("data:"):
                continue
            self.assertTrue(url.startswith("/static/"), url)
            with client.get(url) as asset:
                self.assertEqual(asset.status_code, 200, url)

    def test_pages_need_login(self):
        client = client_for(temp_config(self), login=False)
        for path in ("/", "/people"):
            response = client.get(path)
            self.assertEqual((response.status_code, response.location), (302, "/login"), path)

    def test_pages_are_csp_clean(self):
        client = client_for(temp_config(self))
        for path in ("/", "/people", "/login"):
            with self.subTest(path=path):
                response = client.get(path)
                self.assertEqual(response.status_code, 200)
                self.check(client, response)

    def test_login_works_without_a_session(self):
        client = client_for(temp_config(self), login=False)
        self.check(client, client.get("/login"))
        response = client.post("/login", data={"password": "nope"})
        self.assertIn("Wrong password", response.get_data(as_text=True))
        self.check(client, response)

    def test_scripts_never_parse_markup(self):
        for path in STATIC.glob("*.js"):
            source = path.read_text()
            for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
                self.assertNotIn(banned, source, path.name)


if __name__ == "__main__":
    unittest.main()
