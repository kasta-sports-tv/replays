#!/usr/bin/env python3
import html
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse, urldefrag, parse_qs

import requests
from bs4 import BeautifulSoup

BASE = "https://soccerfull.net/"
DATA = Path("data")
MATCHES = DATA / "matches.json"
PROCESSED = DATA / "processed.json"
RETENTION_DAYS = 60
DELAY = 1.5
MAX_CATEGORY_PAGES = 3
SESSION = requests.Session()
SESSION.headers["User-Agent"] = "KastaSportsReplays/1.0 (public match metadata collector)"
log = logging.getLogger("replays")


def now():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_date(value):
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        return None


def load(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def local_url(value, base=BASE):
    if not value:
        return None
    url = urldefrag(urljoin(base, value))[0]
    p = urlparse(url)
    if p.scheme != "https" or p.hostname not in ("soccerfull.net", "www.soccerfull.net"):
        return None
    return url


def match_id(url):
    m = re.search(r"-(\d+)\.html$", urlparse(url).path, re.I)
    return m.group(1) if m else None


def get(url):
    time.sleep(DELAY)
    response = SESSION.get(url, timeout=35)
    response.raise_for_status()
    return response


def soup_for(url):
    return BeautifulSoup(get(url).text, "html.parser")


def discover():
    home = soup_for(BASE)
    pages = [home]
    categories = []
    for a in home.select("a[href]"):
        url = local_url(a.get("href"))
        if url and "/cate/" in urlparse(url).path and url not in categories:
            categories.append(url)
    for category in categories:
        url = category
        seen = set()
        for _ in range(MAX_CATEGORY_PAGES):
            if not url or url in seen:
                break
            seen.add(url)
            try:
                page = soup_for(url)
            except requests.RequestException as exc:
                log.warning("Category failed %s: %s", url, exc)
                break
            pages.append(page)
            nxt = page.select_one('a[rel~="next"][href], link[rel~="next"][href], .pagination a.next[href]')
            url = local_url(nxt.get("href"), url) if nxt else None
    found = {}
    for page in pages:
        for a in page.select("a[href]"):
            url = local_url(a.get("href"))
            mid = match_id(url) if url else None
            if mid:
                found.setdefault(mid, url.split("?")[0])
    return found


def objects(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from objects(child)


def normalize_league(league):
    # Keep cup rounds separate from the competition name.
    m = re.fullmatch(r"(Coupe de France)\s*[-–—]\s*(\d+/\d+|\d+(?:st|nd|rd|th)\s+Finals?|Finals?)", league.strip(), re.I)
    return (m.group(1), m.group(2)) if m else (league, "")


def metadata(page, url):
    video = {}
    for tag in page.select('script[type="application/ld+json"]'):
        try:
            obj = json.loads(tag.string or tag.get_text())
        except (ValueError, TypeError):
            continue
        for item in objects(obj):
            if item.get("@type") == "VideoObject":
                video = item
                break
        if video:
            break
    h1 = page.select_one("h1")
    title = (video.get("name") or (h1.get_text(" ", strip=True) if h1 else "")).strip()
    if not title:
        raise ValueError("No match title")
    teams = re.split(r"\s+(?:vs\.?|v\.?)\s+", title, maxsplit=1, flags=re.I)
    league = ""
    for a in page.select("a[href]"):
        href = a.get("href", "")
        if "/cate/" in href and a.parent and re.search(r"league\s*:", a.parent.get_text(" ", strip=True), re.I):
            league = a.get_text(" ", strip=True)
            break
    if not league:
        m = re.search(r"League:\s*(.+?)(?:\s+Team:|\s+TOP VIDEO|\s+You May Also Like|$)", page.get_text(" ", strip=True), re.I)
        if m:
            league = m.group(1).strip()
    league, round_name = normalize_league(league)
    poster = video.get("thumbnailUrl", "")
    if isinstance(poster, list):
        poster = poster[0] if poster else ""
    if isinstance(poster, dict):
        poster = poster.get("url", "")
    dt = parse_date(video.get("uploadDate"))
    return {"id": match_id(url), "title": title,
            "homeTeam": teams[0] if len(teams) == 2 else "",
            "awayTeam": teams[1] if len(teams) == 2 else "",
            "league": league, "round": round_name, "poster": poster if isinstance(poster, str) else "",
            "matchDate": iso(dt) if dt else None, "sourceUrl": url}


def collect(url):
    page = soup_for(url)
    match = metadata(page, url)
    players, seen_ids, seen_streams = [], set(), set()
    for a in page.select("a[href]"):
        if " ".join(a.get_text(" ", strip=True).split()).casefold() != "full match in ru":
            continue
        href = local_url(a.get("href"), url)
        if not href:
            continue
        sid = parse_qs(urlparse(href).query).get("sid", [None])[0]
        if not sid or not sid.isdigit() or sid in seen_ids:
            continue
        seen_ids.add(sid)
        selected = soup_for(href)
        frame = selected.select_one('iframe[src*="/play/"]')
        if not frame:
            continue
        play_url = local_url(frame.get("src"), href)
        if not play_url or not re.fullmatch(r"/play/\d+/?", urlparse(play_url).path):
            continue
        raw = get(play_url).text
        if not re.search(r"jwplayer(?:\.js|\s*\()", raw, re.I):
            continue
        source = re.search(r'\b(?:const|let|var)\s+mediaSource\s*=\s*("(?:\\.|[^"\\])*")', raw)
        if not source:
            continue
        try:
            stream = html.unescape(json.loads(source.group(1)))
        except (ValueError, TypeError):
            continue
        if not isinstance(stream, str) or not stream.startswith(("https://", "http://")):
            continue
        if not urlparse(stream).path.lower().endswith(".m3u8") or stream in seen_streams:
            continue
        # Exclude the known non-working MP4 index stream format.
        if urlparse(stream).path.lower().endswith(".mp4/index.m3u8"):
            continue
        seen_streams.add(stream)
        players.append({"id": sid, "type": "Full Match in ru", "m3u8": stream})
    if not players:
        return None
    match["players"] = players
    return match


def main():
    current = now()
    db = load(MATCHES, {"matches": []})
    history = load(PROCESSED, {})
    if not isinstance(db, dict) or not isinstance(db.get("matches"), list) or not isinstance(history, dict):
        raise ValueError("Unexpected database format")
    cutoff = current - timedelta(days=RETENTION_DAYS)
    matches = []
    for item in db["matches"]:
        found = parse_date(item.get("foundAt"))
        if found is None or found >= cutoff:
            matches.append(item)
        if item.get("id"):
            history.setdefault(str(item["id"]), item.get("foundAt") or iso(current))
    candidates = discover()
    if not candidates:
        raise RuntimeError("No match links discovered; leaving database unchanged")
    for mid, url in candidates.items():
        if mid in history:
            continue
        try:
            item = collect(url)
            if item:
                item["foundAt"] = iso(now())
                matches.append(item)
                history[mid] = item["foundAt"]
                log.info("Added %s (%d players)", mid, len(item["players"]))
        except (requests.RequestException, ValueError, TypeError) as exc:
            log.warning("Match %s failed: %s", mid, exc)
    matches.sort(key=lambda x: parse_date(x.get("matchDate")) or parse_date(x.get("foundAt")) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    if matches != db["matches"] or not MATCHES.exists():
        save(MATCHES, {"updatedAt": iso(current), "count": len(matches), "matches": matches})
    if not PROCESSED.exists() or history != load(PROCESSED, {}):
        save(PROCESSED, history)
    log.info("Active: %d; processed IDs: %d", len(matches), len(history))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    main()
