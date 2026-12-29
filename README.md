# occult-watch

A small, polite background watcher for **public** occult sources. It checks a list
of URLs, looks for keywords you choose (spirit names, grimoire titles, ritual
object terms, historical occult authors), and for every new match it:

- appends one JSON record to `matches.jsonl` (timestamp, source, URL, keyword, text snippet), and
- prints a one-line alert to the terminal.

- **Python 3.9+ standard library only.** No `pip install`, nothing to compile.
- **Single-threaded and lightweight**, written for Alpine Linux in **iSH on iOS**.
- **Polite by default:** honours `robots.txt`, waits a random 2-5 seconds between
  requests, identifies itself with an honest User-Agent, uses timeouts and
  download size limits, and never tries to get past logins, captchas or
  anti-bot pages.

## Install on iPhone (iSH / Alpine)

1. Install [iSH](https://ish.app) from the App Store.
2. Install Python 3 (and git, to download the code):

   ```sh
   apk update
   apk add python3 git
   ```

3. Get the code:

   ```sh
   git clone https://github.com/NihlSide/occult-watch.git
   cd occult-watch
   ```

   No git? Download the ZIP instead:

   ```sh
   apk add curl unzip
   curl -L -o occult-watch.zip https://github.com/NihlSide/occult-watch/archive/refs/heads/main.zip
   unzip occult-watch.zip
   cd occult-watch-main
   ```

Which Python you get depends on your iSH version. The App Store build of iSH
(1.3.x) uses Alpine 3.14, whose `python3` package is **Python 3.9**. Newer iSH
builds use Alpine 3.19, whose `python3` is Python 3.11. occult-watch runs on
both. Check yours with `python3 --version` and `cat /etc/alpine-release`.

## Run

```sh
# One pass over every enabled source, then exit (good for testing)
python3 occult_watch.py --once

# Keep watching: one pass, wait, repeat, until you press Ctrl+C
python3 occult_watch.py --watch

# Watch with a custom gap between passes (seconds, minimum 60)
python3 occult_watch.py --watch --interval 1800

# Use other config files or log location
python3 occult_watch.py --once --keywords my_keywords.txt --sources my_sources.txt --log hits.jsonl

# Forget earlier matches so they are reported again
python3 occult_watch.py --once --forget

python3 occult_watch.py --help
```

If you give neither flag, `--once` is used. The default `--watch` interval is
3600 seconds (1 hour).

Alerts look like this:

```
[ALERT 2026-12-29T09:25:00-05:00] Lesser Key of Solomon | Miskatonic Books feed (rare occult books and auctions) | https://www.miskatonicbooks.com/the-lesser-key-of-solomon/ | THE LESSER KEY OF SOLOMON ...
```

Each line in `matches.jsonl` is one JSON object:

```json
{"timestamp": "2026-12-29T09:25:00-05:00", "source": "Miskatonic Books feed (rare occult books and auctions)", "source_url": "https://www.miskatonicbooks.com/feed/", "url": "https://www.miskatonicbooks.com/the-lesser-key-of-solomon/", "keyword": "Lesser Key of Solomon", "snippet": "THE LESSER KEY OF SOLOMON ...", "kind": "feed", "published": "..."}
```

Status messages (which sources were read or skipped, and why) go to stderr.
Alerts go to stdout, so you can separate them, e.g.
`python3 occult_watch.py --watch 2> status.log`.

### No repeated alerts

A match is identified by the source, the item (feed entry, archive.org record,
Telegram post, or page) and the keyword. Reported matches are remembered in
`matches.jsonl.seen.json`, so later passes and restarts do not alert on the same
thing twice. Both files are listed in `.gitignore`.

## Configuration

### `keywords.txt`

One keyword or phrase per line. Matching ignores case and uses word boundaries,
so `Bael` matches `Bael,` or `(Bael)` but not `Baelor`. If a keyword only shows
up inside a longer keyword (for example `Key of Solomon` inside
`Lesser Key of Solomon`), only the longer one is reported.

```
# comment
Bael
Lesser Key of Solomon
athame
Aleister Crowley   # trailing comments are allowed
```

The default list includes the spirit names Bael, Sitri, Dantalion, Asmodeus,
Lilith, Hecate and Morrigan plus most of the other Goetic spirits, grimoire
titles, ritual object terms, and historical published occult authors (for
example Aleister Crowley and John Dee). Spirit names that are also common
English words (Aim, Amy, Vine) are left out because they mostly cause false
alerts.

### `sources.txt`

One source per line:

```
Name | https://example.org/feed/
https://example.org/page        # the name is optional
# lines starting with # are disabled
```

occult-watch detects the format automatically:

| Format | How items are read | URL stored in the log |
| --- | --- | --- |
| RSS / Atom feeds | one item per entry (title, description, content, categories) | the entry link |
| archive.org advanced search (`output=json`) | one item per record (title, creator, description, subject) | `https://archive.org/details/<identifier>` |
| Telegram public preview (`https://t.me/s/<channel>`) | one item per post | `https://t.me/<channel>/<post>` |
| Any other HTML page | the visible text of the page | the page URL |

### Default sources

Enabled (checked 2026-12-29: each returned HTTP 200 and is allowed by the site's robots.txt):

| Source | Category |
| --- | --- |
| archive.org advanced search: grimoire titles, newest first | archives / grimoires and esoteric texts |
| archive.org advanced search: occult subjects, newest first | archives / grimoires and esoteric texts |
| OccultForums.com forum index | occult forums |
| `https://t.me/s/occult_grimoire` ("Occult Grimoire", a Ukrainian-language magic channel) | public Telegram channel archive |
| Miskatonic Books RSS feed (rare occult books and auctions) | rare occult books / auctions |
| The Occult Library blog RSS feed | rare occult books |

Included but commented out (disabled):

| Source | Why it is disabled |
| --- | --- |
| eBay sold/completed search (`/sch/i.html?_nkw=...&LH_Sold=1`) | eBay's robots.txt disallows `/sch/` search pages for generic crawlers |
| AbeBooks search (`/servlet/SearchResults?kn=...`) | AbeBooks' robots.txt disallows `/servlet/` for generic crawlers |
| LiveAuctioneers search | its robots.txt disallows `/search?` for generic crawlers |
| Reddit r/occult RSS | Reddit's robots.txt disallows all crawling by generic clients |
| Open Library search API | its robots.txt disallows `/search` and `/api` |
| Wizard Forums | returned a Cloudflare anti-bot challenge (HTTP 403); not bypassed |

## Politeness and safety rules

- **robots.txt:** fetched once per site per run. If it disallows the URL for
  this program (or for `*`), the source is skipped. A missing robots.txt (HTTP
  4xx other than 401/403) means allowed. If robots.txt is forbidden (401/403),
  returns a server error, is unreachable, or sits behind an anti-bot challenge,
  the site is skipped.
- **Crawl-delay:** honoured. Short delays are waited out; a long delay (over 30
  seconds, e.g. Miskatonic Books asks for 600) makes that source skip passes
  until the delay has passed, instead of holding up the whole run.
- **Delays:** a random 2-5 seconds between every request, robots.txt included.
- **Redirects** are followed one hop at a time, and each new URL is checked
  against robots.txt again.
- **Blocks:** HTTP 401, 403, 429 and captcha/anti-bot pages are logged and
  skipped. Nothing is bypassed.
- **Limits:** 25 second timeout per request, at most 3 MB read per response.
- **Isolation:** a failing source is logged and the pass continues.
- Only public pages are fetched. No logins, cookies or accounts are used.

## Honest limits

- **iOS suspends background apps.** iSH keeps running only while it is in the
  foreground (or for a short time after you switch away). `--watch` therefore
  does not run continuously in the background on an iPhone. Keep iSH open, or
  run `--once` whenever you check. `nohup python3 occult_watch.py --watch &`
  works only while iOS lets iSH run.
- **Some sites block automated access** or disallow their search pages in
  robots.txt. eBay and AbeBooks search pages are examples, which is why they are
  disabled by default. Please do not re-enable a source that robots.txt
  disallows.
- **Keyword matching is plain text.** It cannot tell a spirit name from the same
  word used differently, and a page only matches keywords that appear in the
  text it serves.
- **OccultForums.com** rewrites its links to `/`, so alerts from that source
  point to the forum index, and only the latest thread title of each sub-forum
  is visible there.
- **Telegram** public previews show about the 20 most recent posts, and only for
  public channels.
- The **first pass reports everything currently listed** that matches, which can
  be many alerts. Later passes report only new items.
- Miskatonic Books feed entries are announcements; the linked pages may be
  restricted to buyers. occult-watch only reads the public feed.

## Tests

```sh
python3 -m unittest -v tests/test_occult_watch.py
```

The tests use a local HTTP server and fixtures, so they do not need internet
access.

## Files

- `occult_watch.py` - the watcher
- `keywords.txt` - keyword list
- `sources.txt` - source list
- `tests/test_occult_watch.py` - unit tests
- `.gitignore` - keeps logs and state out of git
