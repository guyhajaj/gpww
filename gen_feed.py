#!/usr/bin/env python3
"""
Build a podcast-style RSS feed for https://gpww.differentdrum.ca/

How it works
  1. Fetch the home page and collect every weekly episode link (/YYYY/MM/DD/slug/).
  2. For episodes not seen before, fetch the episode page and pull out the mp3 URL
     from the <audio> player (the date comes from the URL).
  3. Remember what it found in episodes.json, so later runs only fetch NEW pages.
  4. Write docs/feed.xml (newest episode first).
  5. If tracklists/YYYY-MM-DD.txt exists for an episode, its text becomes part of
     that episode's description.
  6. Each episode is looked up on the BBC 6 Music schedule for its date. The BBC's
     subtitle (e.g. "Thakzin in conversation and a tribute to Juan Atkins") becomes
     part of the title, its blurb goes in the description, and weeks where someone
     else "sits in" for Gilles are left out of the feed.

Standard library only. Set FEED_URL to the public address of feed.xml (optional,
used for the feed's self-link).
"""
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import urljoin
import xml.etree.ElementTree as ET

SITE = "https://gpww.differentdrum.ca"
CACHE_FILE = Path("episodes.json")
STATUS_FILE = Path("site_status.json")  # exists only while the site is refusing or failing requests
COOLDOWN = timedelta(hours=20)  # while blocked: one try and one failure email per this long
BLOCK_CODES = (401, 403, 429)
FEED_FILE = Path("docs/feed.xml")
TRACKLIST_DIR = Path("tracklists")  # put one file per show here, named YYYY-MM-DD.txt
FEED_URL = os.environ.get("FEED_URL", "")
USER_AGENT = "gpww-personal-rss/1.1 (personal podcast feed; +https://github.com/guyhajaj/gpww)"
DELAY_SECONDS = 1.0  # pause between requests to be gentle on the site
BBC_SCHEDULE = "https://www.bbc.co.uk/schedules/p00fzl65/{y}/{m}/{d}"  # BBC Radio 6 Music, one page per day
BBC_BACKFILL = int(os.environ.get("BBC_BACKFILL", "10"))  # older episodes to look up per run
# BBC wording when someone else presents, e.g. "Zakia Sewell sits in: ..."
SIT_IN = re.compile(r"\b(sits? in|sitting in|sat in|stands? in|standing in|covers? for|guest[- ]host\w*)\b", re.I)

CHANNEL_TITLE = "Gilles Peterson Worldwide (archive)"
CHANNEL_DESC = "Archived Gilles Peterson Worldwide radio shows (BBC 6 Music) for listening back."
CHANNEL_IMAGE = SITE + "/assets/images/gilles-peterson-bbc6music-sqr-bw-dithered-pixel2.jpg"

ITUNES = "http://www.itunes.com/dtds/podcast-1.0.dtd"
ATOM = "http://www.w3.org/2005/Atom"
ET.register_namespace("itunes", ITUNES)
ET.register_namespace("atom", ATOM)


def fetch(url, method="GET"):
    req = urllib.request.Request(url, method=method, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read() if method == "GET" else b""
        return body, resp.headers


# ---------- parsing ----------

EPISODE_LINK = re.compile(r'href="(/(\d{4})/(\d{2})/(\d{2})/[^"/]+/)"')


def parse_index(page_html):
    """Return [(path, 'YYYY-MM-DD'), ...] for every episode link, deduplicated."""
    seen, out = set(), []
    for path, y, m, d in EPISODE_LINK.findall(page_html):
        if path not in seen:
            seen.add(path)
            out.append((path, f"{y}-{m}-{d}"))
    return out


def parse_episode(page_html, page_url):
    """Return (title, mp3_url) from an episode page, or (title, None) if no mp3."""
    # The page contains an old player inside an HTML comment; ignore commented-out markup.
    live = re.sub(r"<!--.*?-->", "", page_html, flags=re.S)
    m = re.search(r'<audio\b[^>]*?\bsrc="([^"]+?\.mp3[^"]*)"', live, flags=re.S | re.I)
    mp3 = urljoin(page_url, html.unescape(m.group(1))) if m else None
    t = re.search(r"<title>(.*?)</title>", live, flags=re.S | re.I)
    title = html.unescape(t.group(1)).strip() if t else ""
    title = re.sub(r"\s*-\s*gpww\s*$", "", title)
    return title, mp3


# ---------- BBC schedule ----------

LD_JSON = re.compile(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.S | re.I)


def parse_bbc_schedule(page_html, date_iso):
    """Find the Gilles Peterson show broadcast on date_iso in a BBC schedule page's JSON-LD.
    Returns {"subtitle", "synopsis"} or None if the page has no such show."""
    for m in LD_JSON.finditer(page_html):
        try:
            data = json.loads(m.group(1))
        except ValueError:
            continue
        graph = data.get("@graph", []) if isinstance(data, dict) else data
        for o in graph if isinstance(graph, list) else []:
            if not isinstance(o, dict) or o.get("@type") != "RadioEpisode":
                continue
            if not str((o.get("partOfSeries") or {}).get("name", "")).startswith("Gilles Peterson"):
                continue
            if not str((o.get("publication") or {}).get("startDate", "")).startswith(date_iso):
                continue
            return {"subtitle": html.unescape(str(o.get("name") or "")).strip(),
                    "synopsis": html.unescape(str(o.get("description") or "")).strip()}
    return None


def lookup_bbc(date_iso):
    """Fetch that day's BBC schedule. Returns (ok, info): ok=False means the page could not be
    read (try again later); ok=True with info=None means the page has no Gilles show."""
    y, m, d = date_iso.split("-")
    try:
        time.sleep(DELAY_SECONDS)
        page, _ = fetch(BBC_SCHEDULE.format(y=y, m=m, d=d))
    except Exception as exc:
        print(f"  BBC schedule lookup failed for {date_iso}: {exc}")
        return False, None
    return True, parse_bbc_schedule(page.decode("utf-8", "replace"), date_iso)


def apply_bbc(entry, info):
    """Store the BBC details on a cached episode and decide whether it's a guest-host week."""
    entry["bbc_checked"] = True
    entry["subtitle"] = (info or {}).get("subtitle", "")
    entry["synopsis"] = (info or {}).get("synopsis", "")
    entry["guest"] = (not is_gilles(entry["mp3"])) or bool(SIT_IN.search(entry["subtitle"]))


def is_guest(entry):
    """Guest-host week? Falls back to the mp3 filename when the BBC wasn't consulted."""
    return entry["guest"] if "guest" in entry else not is_gilles(entry["mp3"])


# ---------- feed building ----------

def is_gilles(mp3_url):
    """Guest-host shows are named after the host (e.g. 261205-Zakia_Sewell-BBC6music.mp3).
    Only shows whose mp3 filename contains 'gilles' go into the feed."""
    return "gilles" in mp3_url.rsplit("/", 1)[-1].lower()


def read_tracklist(date_iso):
    """Return the text of tracklists/<date>.txt (or .md) if it exists, else ''."""
    for ext in (".txt", ".md"):
        f = TRACKLIST_DIR / f"{date_iso}{ext}"
        if f.exists():
            return f.read_text(encoding="utf-8", errors="replace").strip()
    return ""


def episode_title(e):
    if e.get("subtitle"):
        return f'{e["date"]} - Gilles Peterson: {e["subtitle"]}'
    return f'{e["date"]} - {e["title"]}'


def episode_description(e):
    """HTML description: intro line, the BBC blurb if known, plus the tracklist (line breaks kept)."""
    out = f'<p>Gilles Peterson Worldwide, BBC 6 Music - broadcast {e["date"]}.</p>'
    if e.get("synopsis"):
        out += f'<p>{html.escape(e["synopsis"])}</p>'
    tracklist = read_tracklist(e["date"])
    if tracklist:
        lines = [html.escape(line.rstrip()) for line in tracklist.splitlines()]
        out += "<p>" + "<br>\n".join(lines) + "</p>"
    return out


def build_feed(episodes):
    rss = ET.Element("rss", {"version": "2.0"})
    ch = ET.SubElement(rss, "channel")
    ET.SubElement(ch, "title").text = CHANNEL_TITLE
    ET.SubElement(ch, "link").text = SITE + "/"
    ET.SubElement(ch, "description").text = CHANNEL_DESC
    ET.SubElement(ch, "language").text = "en"
    if FEED_URL:
        ET.SubElement(ch, f"{{{ATOM}}}link", {"href": FEED_URL, "rel": "self", "type": "application/rss+xml"})
    ET.SubElement(ch, f"{{{ITUNES}}}author").text = "Gilles Peterson"
    ET.SubElement(ch, f"{{{ITUNES}}}image", {"href": CHANNEL_IMAGE})
    ET.SubElement(ch, f"{{{ITUNES}}}category", {"text": "Music"})
    ET.SubElement(ch, f"{{{ITUNES}}}explicit").text = "false"

    items = sorted((e for e in episodes.values() if not is_guest(e)),
                   key=lambda e: e["date"], reverse=True)

    def pubdate(iso):
        # noon UTC so the date doesn't shift in any timezone
        return format_datetime(datetime.fromisoformat(iso).replace(hour=12, tzinfo=timezone.utc))

    # lastBuildDate follows the newest episode, so the file only changes when there is a new one
    if items:
        ET.SubElement(ch, "lastBuildDate").text = pubdate(items[0]["date"])

    for e in items:
        it = ET.SubElement(ch, "item")
        ET.SubElement(it, "title").text = episode_title(e)
        ET.SubElement(it, "link").text = e["page_url"]
        ET.SubElement(it, "guid", {"isPermaLink": "true"}).text = e["page_url"]
        ET.SubElement(it, "pubDate").text = pubdate(e["date"])
        ET.SubElement(it, "description").text = episode_description(e)
        ET.SubElement(it, "enclosure", {
            "url": e["mp3"],
            "length": str(e.get("length", 0)),
            "type": e.get("type", "audio/mpeg"),
        })
        ET.SubElement(it, f"{{{ITUNES}}}image", {"href": CHANNEL_IMAGE})

    ET.indent(rss)
    return ET.ElementTree(rss)


# ---------- main ----------

def load_excluded():
    """Dates (YYYY-MM-DD) from excluded.txt that must stay out of the feed. '#' starts a comment."""
    f = Path("excluded.txt")
    if not f.exists():
        return set()
    out = set()
    for line in f.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.add(line)
    return out


def note_site_failure(exc, status, now):
    """Record a failed home page fetch. Returns True if this run should fail (and so send an email)."""
    code = getattr(exc, "code", None)
    print(f"::warning::Could not read {SITE}: {exc}")
    last = status.get("alerted")
    alert = not last or now - datetime.fromisoformat(last) >= COOLDOWN
    STATUS_FILE.write_text(json.dumps({
        "code": code,
        "error": str(exc),
        "alerted": now.isoformat(timespec="seconds") if alert else last,
    }, indent=2) + "\n")
    return alert


def main():
    cache = json.loads(CACHE_FILE.read_text()) if CACHE_FILE.exists() else {}

    # Dates listed in excluded.txt (e.g. a guest host's show) never go into the feed.
    excluded = load_excluded()
    for path in [p for p, e in cache.items() if e["date"] in excluded]:
        print(f"Removing excluded episode {cache[path]['date']} from the feed")
        del cache[path]

    # Scheduled runs set STOP_IF_TODAY_PRESENT=true: once the most recent Saturday's show
    # has been seen (added to the feed, skipped as a guest host, or excluded) there is
    # nothing left to wait for, so exit without touching the site. Using "most recent
    # Saturday" (not "today") lets Sunday catch-up runs stop too.
    timer_run = os.environ.get("STOP_IF_TODAY_PRESENT", "").lower() == "true"
    now = datetime.now(timezone.utc)
    status = json.loads(STATUS_FILE.read_text()) if STATUS_FILE.exists() else {}
    if timer_run:
        today = datetime.now(timezone.utc).date()
        show = (today - timedelta(days=(today.weekday() - 5) % 7)).isoformat()
        if show in excluded or any(e["date"] == show for e in cache.values()):
            print(f"Latest show ({show}) is already handled - nothing to do")
            return

        # The site refused us recently: don't keep knocking every 15 minutes.
        if status.get("code") in BLOCK_CODES and now - datetime.fromisoformat(status["alerted"]) < COOLDOWN:
            print(f"Site refused us (HTTP {status['code']}) at {status['alerted']} - not retrying yet")
            return

    # If the site can't be read, still rebuild the feed from the cache so new tracklists
    # get published, then fail the run at the end (at most one failure email per COOLDOWN).
    found, alert = [], False
    try:
        body, _ = fetch(SITE + "/")
    except OSError as exc:  # HTTP errors, DNS failures and timeouts
        if timer_run:
            alert = note_site_failure(exc, status, now)
        else:  # a tracklist push or a run by hand: publishing from saved data is enough
            print(f"::warning::Could not read {SITE}: {exc} - feed rebuilt from saved data only")
    else:
        STATUS_FILE.unlink(missing_ok=True)
        found = parse_index(body.decode("utf-8", "replace"))
        if not found:
            sys.exit("No episode links found on the home page - has the site layout changed?")

    # Episodes added by hand ("manual": true in episodes.json) are kept as they are, not added twice.
    manual = {e["date"] for e in cache.values() if e.get("manual")}
    new = [(p, d) for p, d in found if p not in cache and d not in excluded and d not in manual]
    print(f"{len(found)} episodes on site, {len(new)} new")

    for path, date in new:
        url = SITE + path
        time.sleep(DELAY_SECONDS)
        try:
            page, _ = fetch(url)
            title, mp3 = parse_episode(page.decode("utf-8", "replace"), url)
        except Exception as exc:
            print(f"  skip {path}: {exc}")
            continue
        if not mp3:
            print(f"  skip {path}: no mp3 found yet (will retry next run)")
            continue
        length, ctype = 0, "audio/mpeg"
        try:
            time.sleep(DELAY_SECONDS)
            _, hdrs = fetch(mp3, method="HEAD")
            length = int(hdrs.get("Content-Length") or 0)
            ctype = hdrs.get("Content-Type") or ctype
        except Exception as exc:
            print(f"  could not read mp3 size for {path}: {exc}")
        entry = {"date": date, "title": title, "page_url": url,
                 "mp3": mp3, "length": length, "type": ctype}
        ok, info = lookup_bbc(date)
        if ok:
            apply_bbc(entry, info)
        cache[path] = entry
        print(f"  added {date}: {mp3}" + ("  [guest host - left out of feed]" if is_guest(entry) else ""))

    # Look up the BBC schedule for older episodes that haven't been checked yet, a few per run.
    todo = sorted((p for p, e in cache.items() if not e.get("bbc_checked")),
                  key=lambda p: cache[p]["date"], reverse=True)[:BBC_BACKFILL]
    for path in todo:
        ok, info = lookup_bbc(cache[path]["date"])
        if not ok:
            print("  stopping BBC lookups for this run")
            break
        apply_bbc(cache[path], info)
        print(f"  BBC details for {cache[path]['date']}: {cache[path]['subtitle'] or '(none found)'}")

    CACHE_FILE.write_text(json.dumps(cache, indent=2, sort_keys=True) + "\n")
    FEED_FILE.parent.mkdir(parents=True, exist_ok=True)
    build_feed(cache).write(FEED_FILE, encoding="utf-8", xml_declaration=True)
    print(f"Wrote {FEED_FILE} with {len(cache)} episodes")
    if alert:
        sys.exit(f"The feed was rebuilt from saved data, but {SITE} could not be read (see warning above)")


if __name__ == "__main__":
    main()
