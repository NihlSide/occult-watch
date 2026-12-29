#!/usr/bin/env python3
"""Tests for occult_watch.py. Run: python3 -m unittest -v tests/test_occult_watch.py"""

import contextlib
import gzip
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import occult_watch as ow  # noqa: E402

FEED = b"""<?xml version="1.0"?>
<rss version="2.0"><channel><title>Test feed</title>
<item><title>Rare Goetia edition</title><link>/books/goetia</link>
<guid>book-1</guid><description>&lt;p&gt;A copy once owned by Aleister Crowley&lt;/p&gt;</description>
<pubDate>Mon, 28 Dec 2026 10:00:00 +0000</pubDate></item>
<item><title>Gardening monthly</title><link>/books/garden</link><guid>book-2</guid>
<description>Nothing occult here.</description></item>
</channel></rss>"""

ARCHIVE = json.dumps({"response": {"docs": [
    {"identifier": "grim-1", "title": "The Grand Grimoire", "creator": ["Anon"],
     "description": "Summoning text mentioning <b>Bael</b>.", "publicdate": "2026-12-20T00:00:00Z"},
    {"identifier": "cook-1", "title": "Cookbook", "description": "Soups."},
]}}).encode()

TELEGRAM = b"""<html><body>
<div class="tgme_widget_message_wrap"><div class="tgme_widget_message" data-post="testchan/10">
<div class="tgme_widget_message_text js-message_text" dir="auto">Tonight we discuss <b>Hecate</b><br/>at the crossroads</div>
<time datetime="2026-12-01T10:00:00+00:00"></time></div></div>
<div class="tgme_widget_message_wrap"><div class="tgme_widget_message" data-post="testchan/11">
<div class="tgme_widget_message_text js-message_text" dir="auto">Weather is nice</div>
<time datetime="2026-12-02T10:00:00+00:00"></time></div></div>
</body></html>"""

HTML = b"""<html><head><title>Forum</title><style>.x{color:red}</style></head><body>
<script>var secret = "Sitri";</script>
<p>Latest thread: working with <a href="/">Dantalion</a> and Lilith</p>
<p>Baelor the prince is unrelated</p></body></html>"""

ROBOTS = b"""User-agent: *
Disallow: /private/
Disallow: /search?
"""

STATE = {"hits": {}, "robots": ROBOTS, "robots_status": 200, "challenge": False}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status, body, ctype="text/html; charset=utf-8", extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path
        STATE["hits"][path] = STATE["hits"].get(path, 0) + 1
        STATE.setdefault("agents", set()).add(self.headers.get("User-Agent"))
        if path == "/robots.txt":
            return self._send(STATE["robots_status"], STATE["robots"], "text/plain")
        if path == "/feed.xml":
            return self._send(200, FEED, "application/rss+xml")
        if path == "/advancedsearch.php?output=json":
            return self._send(200, gzip.compress(ARCHIVE), "application/json", {"Content-Encoding": "gzip"})
        if path == "/s/testchan":
            return self._send(200, TELEGRAM)
        if path == "/forum/":
            return self._send(200, HTML)
        if path == "/private/page":
            return self._send(200, b"<p>Bael hidden</p>")
        if path.startswith("/search?"):
            return self._send(200, b"<p>Asmodeus listing</p>")
        if path == "/broken":
            return self._send(500, b"boom")
        if path == "/blocked":
            return self._send(403, b"forbidden")
        if path == "/challenge":
            return self._send(200, b"<html><title>Just a moment...</title><div id='cf-chl'></div></html>")
        if path == "/redirect":
            return self._send(302, b"", extra={"Location": "/private/page"})
        if path == "/big":
            return self._send(200, b"<p>Morrigan</p>" + b"x" * 50000)
        return self._send(404, b"nope")


class ServerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        STATE["hits"] = {}
        STATE["robots"] = ROBOTS
        STATE["robots_status"] = 200
        STATE["agents"] = set()
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.sleeps = []

    def tearDown(self):
        self.tmp.cleanup()

    def fetcher(self, **kw):
        kw.setdefault("sleeper", self.sleeps.append)
        return ow.Fetcher(min_delay=2.0, max_delay=5.0, **kw)

    def run_cli(self, sources, keywords=("Bael", "Goetia", "Hecate", "Dantalion", "Lilith",
                                          "Aleister Crowley", "Grand Grimoire", "Sitri", "Asmodeus",
                                          "Morrigan"), extra=()):
        src = os.path.join(self.dir, "sources.txt")
        kw = os.path.join(self.dir, "keywords.txt")
        with open(src, "w") as fh:
            fh.write(sources)
        with open(kw, "w") as fh:
            fh.write("\n".join(keywords) + "\n")
        log = os.path.join(self.dir, "matches.jsonl")
        out, err = io.StringIO(), io.StringIO()
        argv = ["--once", "--sources", src, "--keywords", kw, "--log", log,
                "--min-delay", "0", "--max-delay", "0"] + list(extra)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = ow.main(argv)
        records = []
        if os.path.exists(log):
            with open(log) as fh:
                records = [json.loads(line) for line in fh if line.strip()]
        return rc, out.getvalue(), err.getvalue(), records


class TestMatching(unittest.TestCase):
    def test_word_boundaries(self):
        c = ow.compile_keywords(["Bael", "Key of Solomon"])
        self.assertEqual([k for k, _ in ow.find_matches("Baelor and Israel", c)], [])
        self.assertEqual([k for k, _ in ow.find_matches("the spirit BAEL, king", c)], ["Bael"])
        self.assertEqual([k for k, _ in ow.find_matches("(Bael)", c)], ["Bael"])
        self.assertEqual([k for k, _ in ow.find_matches("The  Key of\nSolomon text", c)], ["Key of Solomon"])
        self.assertEqual([k for k, _ in ow.find_matches("xBael", c)], [])

    def test_snippet(self):
        c = ow.compile_keywords(["Lilith"])
        (_, snip), = list(ow.find_matches("a" * 300 + " Lilith " + "b" * 300, c))
        self.assertTrue(snip.startswith("...") and snip.endswith("..."))
        self.assertIn("Lilith", snip)

    def test_config_comments(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "k.txt")
            with open(p, "w") as fh:
                fh.write("# comment\n\nBael\nSitri # inline\nbael\nKey of Solomon\n")
            self.assertEqual(ow.load_keywords(p), ["Bael", "Sitri", "Key of Solomon"])
            s = os.path.join(d, "s.txt")
            with open(s, "w") as fh:
                fh.write("# c\nForum | https://example.org/a\nhttps://example.org/b\nftp://x/y\n")
            srcs = ow.load_sources(s)
            self.assertEqual([(x.name, x.url) for x in srcs],
                             [("Forum", "https://example.org/a"), ("example.org", "https://example.org/b")])


class TestRobots(unittest.TestCase):
    def test_rules(self):
        r = ow.RobotsRules("User-agent: *\nDisallow: /search/\nAllow: /search/public\nCrawl-delay: 7\n", "occult-watch")
        self.assertFalse(r.allowed("/search/x"))
        self.assertTrue(r.allowed("/search/public/y"))
        self.assertTrue(r.allowed("/other"))
        self.assertEqual(r.crawl_delay, 7)

    def test_wildcards_and_specific_agent(self):
        text = ("User-agent: *\nDisallow:\n\nUser-agent: BadBot\nDisallow: /\n\n"
                "User-agent: occult-watch\nDisallow: /*.pdf$\nDisallow: /sch/i.html?_nkw=\n")
        r = ow.RobotsRules(text, "occult-watch")
        self.assertFalse(r.allowed("/a/b.pdf"))
        self.assertTrue(r.allowed("/a/b.pdf.html"))
        self.assertFalse(r.allowed("/sch/i.html?_nkw=grimoire&LH_Sold=1"))
        self.assertTrue(r.allowed("/sch/ebayadvsearch"))

    def test_ebay_and_abebooks_style(self):
        ebay = ow.RobotsRules("User-agent: *\nDisallow: /sch/\n", "occult-watch")
        self.assertFalse(ebay.allowed("/sch/i.html?_nkw=grimoire"))
        abe = ow.RobotsRules("User-agent: *\nDisallow: /servlet/\n", "occult-watch")
        self.assertFalse(abe.allowed("/servlet/SearchResults?kn=grimoire"))


class TestExtractors(unittest.TestCase):
    def test_feed(self):
        kind, items = ow.extract_items("u", "https://example.org/feed.xml", "application/rss+xml", FEED, "utf-8")
        self.assertEqual(kind, "feed")
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].url, "https://example.org/books/goetia")
        self.assertIn("Aleister Crowley", items[0].text)
        self.assertNotIn("<p>", items[0].text)

    def test_archive_json_gzip(self):
        kind, items = ow.extract_items("u", "https://archive.org/advancedsearch.php", "application/json", ARCHIVE, "utf-8")
        self.assertEqual(kind, "archive.org search")
        self.assertEqual(items[0].url, "https://archive.org/details/grim-1")
        self.assertIn("Bael", items[0].text)

    def test_telegram(self):
        kind, items = ow.extract_items("u", "https://t.me/s/testchan", "text/html", TELEGRAM, "utf-8")
        self.assertEqual(kind, "telegram")
        self.assertEqual([i.url for i in items], ["https://t.me/testchan/10", "https://t.me/testchan/11"])
        self.assertIn("Hecate", items[0].text)

    def test_html_ignores_scripts(self):
        kind, items = ow.extract_items("u", "https://example.org/", "text/html", HTML, "utf-8")
        self.assertEqual(kind, "html")
        self.assertIn("Dantalion", items[0].text)
        self.assertNotIn("Sitri", items[0].text)


class TestEndToEnd(ServerCase):
    def test_full_pass_and_dedupe(self):
        b = self.base
        sources = "\n".join([
            "# sources",
            "Feed | %s/feed.xml" % b,
            "Archive | %s/advancedsearch.php?output=json" % b,
            "Telegram | %s/s/testchan" % b,
            "Forum | %s/forum/" % b,
            "Private | %s/private/page" % b,
            "Search | %s/search?q=x" % b,
            "Broken | %s/broken" % b,
            "Blocked | %s/blocked" % b,
            "Challenge | %s/challenge" % b,
            "Redirect to private | %s/redirect" % b,
            "Missing | %s/does-not-exist" % b,
        ]) + "\n"
        rc, out, err, recs = self.run_cli(sources)
        self.assertEqual(rc, 0)
        found = sorted((r["source"], r["keyword"]) for r in recs)
        self.assertEqual(found, sorted([
            ("Feed", "Goetia"), ("Feed", "Aleister Crowley"),
            ("Archive", "Grand Grimoire"), ("Archive", "Bael"),
            ("Telegram", "Hecate"),
            ("Forum", "Dantalion"), ("Forum", "Lilith"),
        ]))
        for r in recs:
            for field in ("timestamp", "source", "url", "snippet"):
                self.assertTrue(r[field], field)
        alerts = [l for l in out.splitlines() if l.startswith("[ALERT")]
        self.assertEqual(len(alerts), len(recs))
        # Disallowed, failing and blocked sources were skipped, not fetched or matched.
        self.assertNotIn("/private/page", STATE["hits"])
        self.assertNotIn("/search?q=x", STATE["hits"])
        self.assertIn("disallowed by robots.txt", err)
        self.assertIn("HTTP 500", err)
        self.assertIn("HTTP 403", err)
        self.assertIn("anti-bot challenge", err)
        self.assertIn("4/11 sources read", err)
        self.assertEqual(STATE["agents"], {ow.DEFAULT_USER_AGENT})

        # Second pass: nothing new, no repeated alerts.
        rc, out2, err2, recs2 = self.run_cli(sources)
        self.assertEqual(len(recs2), len(recs))
        self.assertNotIn("[ALERT", out2)
        self.assertIn("0 new match(es)", err2)

        # --forget re-reports.
        rc, out3, err3, recs3 = self.run_cli(sources, extra=["--forget"])
        self.assertEqual(len(recs3), 2 * len(recs))

    def test_robots_missing_allows(self):
        STATE["robots_status"] = 404
        rc, out, err, recs = self.run_cli("Private | %s/private/page\n" % self.base)
        self.assertEqual([r["keyword"] for r in recs], ["Bael"])

    def test_robots_forbidden_denies(self):
        STATE["robots_status"] = 403
        rc, out, err, recs = self.run_cli("Forum | %s/forum/\n" % self.base)
        self.assertEqual(recs, [])
        self.assertIn("access restricted", err)

    def test_size_limit(self):
        f = self.fetcher(max_bytes=1000)
        resp, note = f.get(self.base + "/big")
        self.assertEqual(note, "ok")
        self.assertEqual(len(resp.body), 1000)

    def test_polite_delay_between_requests(self):
        f = self.fetcher()
        f.get(self.base + "/forum/")
        f.get(self.base + "/feed.xml")
        self.assertTrue(self.sleeps, "expected delays between requests")
        for s in self.sleeps:
            self.assertGreater(s, 0)
            self.assertLessEqual(s, 5.0)

    def test_long_crawl_delay_skips_instead_of_blocking(self):
        STATE["robots"] = b"User-agent: *\nCrawl-delay: 600\n"
        f = self.fetcher()
        resp, note = f.get(self.base + "/forum/")
        self.assertEqual(note, "ok")
        resp, note = f.get(self.base + "/feed.xml")
        self.assertIsNone(resp)
        self.assertIn("Crawl-delay 600s", note)


class TestShippedConfig(unittest.TestCase):
    def test_repo_configs_parse(self):
        root = os.path.dirname(HERE)
        kws = ow.load_keywords(os.path.join(root, "keywords.txt"))
        for k in ("Bael", "Sitri", "Dantalion", "Asmodeus", "Lilith", "Hecate", "Morrigan"):
            self.assertIn(k, kws)
        srcs = ow.load_sources(os.path.join(root, "sources.txt"))
        self.assertGreaterEqual(len(srcs), 4)
        for s in srcs:
            self.assertNotIn("ebay.com", s.url)
            self.assertNotIn("abebooks.com", s.url)


if __name__ == "__main__":
    unittest.main()
