#!/usr/bin/env python3
"""occult-watch: a polite, stdlib-only watcher for public occult sources.

Polls the URLs listed in sources.txt, looks for the keywords in keywords.txt
using word-boundary matching, appends each new match to a JSONL log and prints
a one-line alert. Python 3.9+ (the version shipped by Alpine 3.14 in iSH).
"""

import argparse
import datetime
import gzip
import hashlib
import html
import json
import os
import random
import re
import signal
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from html.parser import HTMLParser

__version__ = "1.0.0"

DEFAULT_USER_AGENT = "occult-watch/1.0 (+https://github.com/NihlSide/occult-watch)"
DEFAULT_TIMEOUT = 25.0
DEFAULT_MAX_BYTES = 3 * 1024 * 1024
ROBOTS_MAX_BYTES = 512 * 1024
MIN_DELAY = 2.0
MAX_DELAY = 5.0
# A Crawl-delay longer than this makes the source skip passes instead of
# blocking the whole run.
MAX_INLINE_CRAWL_DELAY = 30.0
DEFAULT_INTERVAL = 3600
SNIPPET_RADIUS = 110
MAX_SEEN = 50000

HERE = os.path.dirname(os.path.abspath(__file__))


# --------------------------------------------------------------------------
# Logging helpers
# --------------------------------------------------------------------------

def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def log(msg, stream=None):
    stream = stream or sys.stderr
    print("[%s] %s" % (now_iso(), msg), file=stream, flush=True)


# --------------------------------------------------------------------------
# Config files
# --------------------------------------------------------------------------

def _strip_comment(line):
    """Drop a trailing ' #' comment (a '#' glued to text is kept)."""
    if line.lstrip().startswith("#"):
        return ""
    idx = line.find(" #")
    if idx != -1:
        line = line[:idx]
    idx = line.find("\t#")
    if idx != -1:
        line = line[:idx]
    return line.strip()


def read_lines(path):
    with open(path, "r", encoding="utf-8-sig") as fh:
        for raw in fh:
            line = _strip_comment(raw.rstrip("\r\n"))
            if line:
                yield line


def load_keywords(path):
    seen = set()
    out = []
    for line in read_lines(path):
        key = line.casefold()
        if key not in seen:
            seen.add(key)
            out.append(line)
    return out


class Source(object):
    def __init__(self, name, url):
        self.name = name
        self.url = url


def load_sources(path):
    sources = []
    for line in read_lines(path):
        if "|" in line:
            name, url = [p.strip() for p in line.split("|", 1)]
        else:
            name, url = "", line
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            log("skipping invalid source line: %s" % line)
            continue
        if not name:
            name = parts.netloc
        sources.append(Source(name, url))
    return sources


# --------------------------------------------------------------------------
# Keyword matching
# --------------------------------------------------------------------------

def _word_char(ch):
    return ch.isalnum() or ch == "_"


def compile_keywords(keywords):
    compiled = []
    for kw in keywords:
        pieces = [re.escape(p) for p in kw.split()]
        if not pieces:
            continue
        body = r"\s+".join(pieces)
        prefix = r"(?<!\w)" if _word_char(kw[0]) else ""
        suffix = r"(?!\w)" if _word_char(kw[-1]) else ""
        compiled.append((kw, re.compile(prefix + body + suffix, re.IGNORECASE | re.UNICODE)))
    return compiled


def make_snippet(text, start, end, radius=SNIPPET_RADIUS):
    a = max(0, start - radius)
    b = min(len(text), end + radius)
    snippet = text[a:b].strip()
    if a > 0:
        snippet = "..." + snippet
    if b < len(text):
        snippet = snippet + "..."
    return snippet


def find_matches(text, compiled):
    """Yield (keyword, snippet) once per keyword found in text.

    If every occurrence of a keyword sits inside a longer keyword's occurrence
    (e.g. "Key of Solomon" inside "Lesser Key of Solomon"), the shorter keyword
    is not reported separately.
    """
    found = []
    for kw, rx in compiled:
        spans = [(m.start(), m.end()) for m in rx.finditer(text)]
        if spans:
            found.append((kw, spans))
    all_spans = [(a, b) for _, spans in found for a, b in spans]
    for kw, spans in found:
        kept = []
        for a, b in spans:
            covered = any(x <= a and b <= y and (y - x) > (b - a) for x, y in all_spans)
            if not covered:
                kept.append((a, b))
        if kept:
            a, b = kept[0]
            yield kw, make_snippet(text, a, b)


# --------------------------------------------------------------------------
# Content extraction
# --------------------------------------------------------------------------

_BLOCK_TAGS = {
    "p", "div", "br", "li", "ul", "ol", "tr", "td", "th", "table", "h1", "h2",
    "h3", "h4", "h5", "h6", "section", "article", "header", "footer", "nav",
    "blockquote", "pre", "hr", "dl", "dt", "dd", "title", "figure",
}
_SKIP_TAGS = {"script", "style", "noscript", "template", "svg", "head"}


class _TextExtractor(HTMLParser):
    def __init__(self):
        HTMLParser.__init__(self, convert_charrefs=True)
        self.parts = []
        self._skip = 0
        self._in_head = 0

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            # <head> holds <title>, which is useful, so only skip its scripts/styles.
            if tag == "head":
                return
            self._skip += 1
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")
        if tag == "br":
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS and tag != "head" and self._skip:
            self._skip -= 1
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(markup):
    parser = _TextExtractor()
    try:
        parser.feed(markup)
        parser.close()
    except Exception:
        pass
    return "".join(parser.parts)


def normalize_ws(text):
    text = text.replace("\xa0", " ")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\s*\n\s*", "\n", text)
    return text.strip()


class Item(object):
    __slots__ = ("key", "url", "text", "published")

    def __init__(self, key, url, text, published=""):
        self.key = key
        self.url = url
        self.text = text
        self.published = published


def _local(tag):
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _child_text(el, names):
    for child in el:
        if _local(child.tag) in names:
            if _local(child.tag) == "link" and child.get("href") and not (child.text or "").strip():
                return child.get("href").strip()
            return "".join(child.itertext()).strip()
    return ""


def parse_feed(body, base_url):
    root = ET.fromstring(body)
    items = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        title = _child_text(el, ("title",))
        link = _child_text(el, ("link",))
        if not link:
            for child in el:
                if _local(child.tag) == "link" and child.get("href"):
                    if child.get("rel", "alternate") == "alternate":
                        link = child.get("href")
                        break
        guid = _child_text(el, ("guid", "id"))
        desc = _child_text(el, ("description", "summary"))
        content = _child_text(el, ("encoded", "content"))
        cats = ["".join(c.itertext()).strip() for c in el if _local(c.tag) == "category"]
        cats += [c.get("term", "") for c in el if _local(c.tag) == "category"]
        published = _child_text(el, ("pubdate", "published", "updated", "date"))
        link = urllib.parse.urljoin(base_url, html.unescape(link)) if link else base_url
        text = normalize_ws(html_to_text(" \n ".join([title, desc, content, " ".join(c for c in cats if c)])))
        items.append(Item(guid or link or title, link, text, published))
    return items


def _flatten(value):
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "; ".join(_flatten(v) for v in value)
    return str(value)


def parse_archive_search(body):
    data = json.loads(body)
    docs = data.get("response", {}).get("docs", [])
    items = []
    for doc in docs:
        ident = _flatten(doc.get("identifier"))
        if not ident:
            continue
        url = "https://archive.org/details/" + urllib.parse.quote(ident, safe="")
        fields = [_flatten(doc.get(k)) for k in ("title", "creator", "description", "subject")]
        text = normalize_ws(html_to_text("\n".join(f for f in fields if f)))
        items.append(Item(ident, url, text, _flatten(doc.get("publicdate"))))
    return items


_TG_POST_RE = re.compile(r'data-post="([^"]+)"')
_TG_TEXT_RE = re.compile(
    r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', re.S)
_TG_TIME_RE = re.compile(r'<time[^>]*datetime="([^"]+)"')


def parse_telegram(markup, base_url):
    items = []
    starts = [(m.start(), m.group(1)) for m in _TG_POST_RE.finditer(markup)]
    for i, (pos, post) in enumerate(starts):
        end = starts[i + 1][0] if i + 1 < len(starts) else len(markup)
        chunk = markup[pos:end]
        texts = _TG_TEXT_RE.findall(chunk)
        if not texts:
            continue
        text = normalize_ws(html_to_text("\n".join(t.replace("<br/>", "\n").replace("<br>", "\n") for t in texts)))
        tm = _TG_TIME_RE.search(chunk)
        url = "https://t.me/" + post
        items.append(Item(post, url, text, tm.group(1) if tm else ""))
    return items


def extract_items(url, final_url, content_type, body_bytes, charset):
    body = body_bytes.decode(charset or "utf-8", errors="replace")
    host = urllib.parse.urlsplit(final_url).netloc.lower()
    ctype = (content_type or "").lower()
    stripped = body.lstrip()
    if "json" in ctype or stripped.startswith("{"):
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if isinstance(data, dict) and "response" in data and "docs" in data.get("response", {}):
            return "archive.org search", parse_archive_search(body)
    if "tgme_widget_message" in body and "data-post=" in body:
        return "telegram", parse_telegram(body, final_url)
    if ("xml" in ctype or stripped.startswith("<?xml") or stripped.startswith("<rss")
            or stripped.startswith("<feed")):
        try:
            return "feed", parse_feed(body_bytes, final_url)
        except ET.ParseError:
            pass
    return "html", [Item(final_url, final_url, normalize_ws(html_to_text(body)))]


def looks_like_challenge(body_bytes):
    head = body_bytes[:20000].lower()
    markers = (b"cf-chl", b"challenge-platform", b"<title>just a moment...</title>",
               b"captcha", b"g-recaptcha", b"hcaptcha")
    return any(m in head for m in markers)


# --------------------------------------------------------------------------
# robots.txt
# --------------------------------------------------------------------------

class RobotsRules(object):
    """Minimal robots.txt parser: groups, Allow/Disallow, * and $ wildcards,
    Crawl-delay. Picks the group matching our product token, else '*'."""

    def __init__(self, text, product_token):
        groups = []  # list of (agents, rules, crawl_delay)
        agents, rules, delay = [], [], None
        last_was_agent = False
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            field, value = [p.strip() for p in line.split(":", 1)]
            field = field.lower()
            if field == "user-agent":
                if not last_was_agent:
                    if agents:
                        groups.append((agents, rules, delay))
                    agents, rules, delay = [], [], None
                agents.append(value.lower())
                last_was_agent = True
                continue
            last_was_agent = False
            if not agents:
                continue
            if field in ("allow", "disallow"):
                if value == "" and field == "disallow":
                    continue  # empty disallow means allow all
                rules.append((field == "allow", value))
            elif field == "crawl-delay":
                try:
                    delay = float(value)
                except ValueError:
                    pass
        if agents:
            groups.append((agents, rules, delay))

        token = product_token.lower()
        chosen = None
        best_len = -1
        star = None
        for g in groups:
            for agent in g[0]:
                if agent == "*":
                    if star is None:
                        star = g
                elif agent and agent in token and len(agent) > best_len:
                    chosen, best_len = g, len(agent)
        g = chosen or star
        self.rules = []
        self.crawl_delay = None
        if g:
            self.crawl_delay = g[2]
            for allow, pattern in g[1]:
                self.rules.append((allow, pattern, self._compile(pattern)))

    @staticmethod
    def _compile(pattern):
        anchored = pattern.endswith("$")
        if anchored:
            pattern = pattern[:-1]
        rx = ".*".join(re.escape(p) for p in pattern.split("*"))
        return re.compile("^" + rx + ("$" if anchored else ""))

    def allowed(self, path):
        best = None
        best_allow = True
        for allow, pattern, rx in self.rules:
            if rx.match(path):
                plen = len(pattern)
                if best is None or plen > best or (plen == best and allow):
                    best, best_allow = plen, allow
        return best_allow if best is not None else True


# --------------------------------------------------------------------------
# HTTP fetching
# --------------------------------------------------------------------------

class FetchError(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Response(object):
    def __init__(self, status, headers, body, url):
        self.status = status
        self.headers = headers
        self.body = body
        self.url = url

    def header(self, name, default=""):
        try:
            return self.headers.get(name, default) or default
        except Exception:
            return default


class Fetcher(object):
    def __init__(self, user_agent=DEFAULT_USER_AGENT, timeout=DEFAULT_TIMEOUT,
                 max_bytes=DEFAULT_MAX_BYTES, min_delay=MIN_DELAY, max_delay=MAX_DELAY,
                 sleeper=time.sleep, clock=time.monotonic):
        self.user_agent = user_agent
        self.product_token = user_agent.split("/", 1)[0].strip() or "occult-watch"
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.min_delay = min_delay
        self.max_delay = max_delay
        self.sleep = sleeper
        self.clock = clock
        self.requests_made = 0
        self._last_request_end = None
        self._robots = {}
        self._host_last_fetch = {}
        self._opener = urllib.request.build_opener(_NoRedirect)

    # -- politeness -------------------------------------------------------
    def _pace(self):
        if self._last_request_end is not None and self.max_delay > 0:
            gap = random.uniform(self.min_delay, self.max_delay)
            wait = self._last_request_end + gap - self.clock()
            if wait > 0:
                self.sleep(wait)

    def _request(self, url, max_bytes):
        self._pace()
        self.requests_made += 1
        req = urllib.request.Request(url, headers={
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml,application/rss+xml,"
                      "application/atom+xml,application/json;q=0.9,text/plain;q=0.8,*/*;q=0.5",
            "Accept-Encoding": "gzip, deflate, identity",
            "Accept-Language": "en;q=0.9,*;q=0.5",
        })
        try:
            try:
                resp = self._opener.open(req, timeout=self.timeout)
                status = resp.getcode()
            except urllib.error.HTTPError as e:
                resp = e
                status = e.code
            try:
                headers = resp.headers
                body = resp.read(max_bytes + 1)
            finally:
                try:
                    resp.close()
                except Exception:
                    pass
        except (urllib.error.URLError, socket.timeout, OSError, ValueError) as e:
            raise FetchError("%s: %s" % (type(e).__name__, getattr(e, "reason", e)))
        finally:
            self._last_request_end = self.clock()
        truncated = len(body) > max_bytes
        body = body[:max_bytes]
        enc = (headers.get("Content-Encoding") or "").lower().strip()
        try:
            if enc == "gzip":
                body = gzip.decompress(body) if not truncated else _inflate_partial(body, 16 + zlib.MAX_WBITS)
            elif enc == "deflate":
                try:
                    body = zlib.decompress(body)
                except zlib.error:
                    body = zlib.decompress(body, -zlib.MAX_WBITS)
        except (OSError, EOFError, zlib.error) as e:
            raise FetchError("could not decode %s body: %s" % (enc, e))
        if len(body) > max_bytes:
            body = body[:max_bytes]
            truncated = True
        return Response(status, headers, body, url), truncated

    # -- robots -----------------------------------------------------------
    def robots_for(self, url):
        parts = urllib.parse.urlsplit(url)
        origin = "%s://%s" % (parts.scheme, parts.netloc)
        if origin in self._robots:
            return self._robots[origin]
        robots_url = origin + "/robots.txt"
        rules = None
        note = ""
        current = robots_url
        for _ in range(5):
            try:
                resp, _trunc = self._request(current, ROBOTS_MAX_BYTES)
            except FetchError as e:
                rules, note = "deny", "robots.txt unreachable (%s)" % e
                break
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.header("Location")
                if not loc:
                    rules, note = None, "robots.txt redirect without Location; treated as absent"
                    break
                nxt = urllib.parse.urljoin(current, loc)
                if urllib.parse.urlsplit(nxt).scheme not in ("http", "https"):
                    rules, note = None, "robots.txt redirected off http(s); treated as absent"
                    break
                current = nxt
                continue
            if resp.status in (401, 403):
                rules, note = "deny", "robots.txt returned HTTP %d (access restricted)" % resp.status
            elif 400 <= resp.status < 500:
                rules, note = None, "no robots.txt (HTTP %d)" % resp.status
            elif resp.status >= 500:
                rules, note = "deny", "robots.txt returned HTTP %d" % resp.status
            elif looks_like_challenge(resp.body):
                rules, note = "deny", "robots.txt behind an anti-bot challenge"
            else:
                text = resp.body.decode("utf-8", errors="replace")
                if "<html" in text[:2000].lower():
                    rules, note = None, "robots.txt is an HTML page; treated as absent"
                else:
                    rules = RobotsRules(text, self.product_token)
            break
        else:
            rules, note = "deny", "too many robots.txt redirects"
        self._robots[origin] = (rules, note)
        return self._robots[origin]

    def check_allowed(self, url):
        rules, note = self.robots_for(url)
        if rules == "deny":
            return False, note, None
        if rules is None:
            return True, note, None
        parts = urllib.parse.urlsplit(url)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        if not rules.allowed(path):
            return False, "disallowed by robots.txt", rules.crawl_delay
        return True, "", rules.crawl_delay

    def host_wait_remaining(self, url, crawl_delay):
        if not crawl_delay or crawl_delay <= MAX_INLINE_CRAWL_DELAY:
            return 0.0
        host = urllib.parse.urlsplit(url).netloc.lower()
        last = self._host_last_fetch.get(host)
        if last is None:
            return 0.0
        return max(0.0, last + crawl_delay - self.clock())

    def get(self, url):
        """Fetch url, following redirects manually so each hop is checked
        against robots.txt. Returns (Response or None, status_note)."""
        current = url
        for _ in range(6):
            ok, note, crawl_delay = self.check_allowed(current)
            if not ok:
                return None, "skipped: " + note
            remaining = self.host_wait_remaining(current, crawl_delay)
            if remaining > 0:
                return None, "skipped: Crawl-delay %.0fs, %.0fs remaining" % (crawl_delay, remaining)
            if crawl_delay and crawl_delay > self.max_delay and crawl_delay <= MAX_INLINE_CRAWL_DELAY:
                host = urllib.parse.urlsplit(current).netloc.lower()
                last = self._host_last_fetch.get(host)
                if last is not None:
                    wait = last + crawl_delay - self.clock()
                    if wait > 0:
                        self.sleep(wait)
            try:
                resp, truncated = self._request(current, self.max_bytes)
            except FetchError as e:
                return None, "error: " + e
            self._host_last_fetch[urllib.parse.urlsplit(current).netloc.lower()] = self.clock()
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.header("Location")
                if not loc:
                    return None, "error: redirect without Location"
                current = urllib.parse.urljoin(current, loc)
                if urllib.parse.urlsplit(current).scheme not in ("http", "https"):
                    return None, "error: redirect to non-http(s) URL"
                continue
            if resp.status in (401, 403, 429):
                return None, "skipped: HTTP %d (blocked or rate limited; not bypassed)" % resp.status
            if resp.status >= 400:
                return None, "error: HTTP %d" % resp.status
            if looks_like_challenge(resp.body):
                return None, "skipped: anti-bot challenge page (not bypassed)"
            resp.url = current
            if truncated:
                log("note: %s was larger than the size limit and was truncated" % current)
            return resp, "ok"
        return None, "error: too many redirects"


def _inflate_partial(data, wbits):
    d = zlib.decompressobj(wbits)
    return d.decompress(data)


def charset_of(content_type):
    m = re.search(r"charset=\"?([\w.\-]+)", content_type or "", re.I)
    if m:
        try:
            "".encode(m.group(1))
            return m.group(1)
        except LookupError:
            return "utf-8"
    return "utf-8"


# --------------------------------------------------------------------------
# Seen-state (deduplication across passes and restarts)
# --------------------------------------------------------------------------

class SeenStore(object):
    def __init__(self, path):
        self.path = path
        self.keys = {}

    def load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                self.keys = data
        except FileNotFoundError:
            self.keys = {}
        except (ValueError, OSError) as e:
            log("warning: could not read state file %s (%s); starting fresh" % (self.path, e))
            self.keys = {}

    def __contains__(self, key):
        return key in self.keys

    def add(self, key):
        self.keys[key] = int(time.time())
        if len(self.keys) > MAX_SEEN:
            for k, _ in sorted(self.keys.items(), key=lambda kv: kv[1])[: len(self.keys) - MAX_SEEN]:
                del self.keys[k]

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.keys, fh)
        os.replace(tmp, self.path)


def match_key(source_url, item_key, keyword):
    raw = "\x1f".join([source_url, item_key, keyword.casefold()])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# Pass logic
# --------------------------------------------------------------------------

class Watcher(object):
    def __init__(self, sources, keywords, log_path, state_path, fetcher, verbose=True):
        self.sources = sources
        self.compiled = compile_keywords(keywords)
        self.log_path = log_path
        self.seen = SeenStore(state_path)
        self.seen.load()
        self.fetcher = fetcher
        self.verbose = verbose

    def record(self, source, item, keyword, snippet, kind):
        rec = {
            "timestamp": now_iso(),
            "source": source.name,
            "source_url": source.url,
            "url": item.url,
            "keyword": keyword,
            "snippet": snippet,
            "kind": kind,
        }
        if item.published:
            rec["published"] = item.published
        with open(self.log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        flat = re.sub(r"\s+", " ", snippet)
        print("[ALERT %s] %s | %s | %s | %s" % (rec["timestamp"], keyword, source.name, item.url, flat),
              flush=True)

    def run_pass(self):
        total_new = 0
        ok_sources = 0
        for source in self.sources:
            try:
                new, ok = self.check_source(source)
                total_new += new
                ok_sources += 1 if ok else 0
            except Exception as e:  # one bad source must never stop the run
                log("error: %s failed unexpectedly: %s: %s" % (source.name, type(e).__name__, e))
        try:
            self.seen.save()
        except OSError as e:
            log("warning: could not save state file: %s" % e)
        log("pass complete: %d/%d sources read, %d new match(es)" % (ok_sources, len(self.sources), total_new))
        return total_new

    def check_source(self, source):
        resp, note = self.fetcher.get(source.url)
        if resp is None:
            log("%s: %s (%s)" % (source.name, note, source.url))
            return 0, False
        kind, items = extract_items(source.url, resp.url, resp.header("Content-Type"), resp.body,
                                    charset_of(resp.header("Content-Type")))
        new = 0
        hits = 0
        for item in items:
            if not item.text:
                continue
            for kw, snippet in find_matches(item.text, self.compiled):
                hits += 1
                key = match_key(source.url, item.key, kw)
                if key in self.seen:
                    continue
                self.record(source, item, kw, snippet, kind)
                self.seen.add(key)
                new += 1
        if self.verbose:
            log("%s: %s, %d item(s), %d keyword hit(s), %d new" % (source.name, kind, len(items), hits, new))
        return new, True


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

_stop = False


def _handle_signal(signum, frame):
    global _stop
    _stop = True


def interruptible_sleep(seconds, sleeper=time.sleep):
    end = time.monotonic() + seconds
    while not _stop:
        left = end - time.monotonic()
        if left <= 0:
            return
        sleeper(min(left, 1.0))


def build_parser():
    p = argparse.ArgumentParser(
        prog="occult_watch.py",
        description="Politely watch public occult sources for keywords (stdlib only).")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="run a single pass and exit (default)")
    mode.add_argument("--watch", action="store_true", help="keep running passes until stopped (Ctrl+C)")
    p.add_argument("--interval", type=float, default=DEFAULT_INTERVAL,
                   help="seconds between passes in --watch mode (default %d)" % DEFAULT_INTERVAL)
    p.add_argument("--keywords", default=os.path.join(HERE, "keywords.txt"), help="keywords file")
    p.add_argument("--sources", default=os.path.join(HERE, "sources.txt"), help="sources file")
    p.add_argument("--log", default=os.path.join(HERE, "matches.jsonl"), help="JSONL match log")
    p.add_argument("--state", default=None,
                   help="dedupe state file (default: <log>.seen.json)")
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="HTTP timeout in seconds")
    p.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES, help="max bytes read per response")
    p.add_argument("--min-delay", type=float, default=MIN_DELAY, help="minimum delay between requests")
    p.add_argument("--max-delay", type=float, default=MAX_DELAY, help="maximum delay between requests")
    p.add_argument("--user-agent", default=DEFAULT_USER_AGENT, help="User-Agent header to send")
    p.add_argument("--forget", action="store_true", help="clear the dedupe state before running")
    p.add_argument("--version", action="version", version="occult-watch " + __version__)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    if sys.version_info < (3, 9):
        print("occult-watch needs Python 3.9 or newer", file=sys.stderr)
        return 2
    if args.min_delay < 0 or args.max_delay < args.min_delay:
        print("--max-delay must be >= --min-delay >= 0", file=sys.stderr)
        return 2
    try:
        keywords = load_keywords(args.keywords)
        sources = load_sources(args.sources)
    except OSError as e:
        print("config error: %s" % e, file=sys.stderr)
        return 2
    if not keywords:
        print("config error: no keywords in %s" % args.keywords, file=sys.stderr)
        return 2
    if not sources:
        print("config error: no enabled sources in %s" % args.sources, file=sys.stderr)
        return 2
    state_path = args.state or (args.log + ".seen.json")
    if args.forget:
        for pth in (state_path,):
            try:
                os.remove(pth)
            except FileNotFoundError:
                pass

    fetcher = Fetcher(user_agent=args.user_agent, timeout=args.timeout, max_bytes=args.max_bytes,
                      min_delay=args.min_delay, max_delay=args.max_delay)
    watcher = Watcher(sources, keywords, args.log, state_path, fetcher)
    log("occult-watch %s: %d keyword(s), %d source(s), mode=%s" % (
        __version__, len(keywords), len(sources), "watch" if args.watch else "once"))

    if not args.watch:
        watcher.run_pass()
        return 0

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)
    interval = max(60.0, args.interval)
    if interval != args.interval:
        log("interval raised to 60s minimum to stay polite")
    while not _stop:
        watcher.run_pass()
        if _stop:
            break
        log("sleeping %.0fs until next pass" % interval)
        interruptible_sleep(interval)
    log("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
