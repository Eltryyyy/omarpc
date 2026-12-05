"""Navidrome "Listening to" presence for presence.py.

Reads what the user's own account is playing on their Navidrome server
(any device: phone, web, desktop) through the Subsonic getNowPlaying call,
with the OpenSubsonic playbackReport fields (state, positionMs) when the
player sends them, and turns it into a Spotify-style Discord activity:
type Listening, song / artist / album, album art and a progress bar.

Album art: Discord fetches images itself from a public URL, so a Navidrome
cover link (which carries the login token) must never be used. Art comes
from Apple's public iTunes Search API instead (artist + album), or none.
"""

import datetime
import hashlib
import json
import os
import re
import secrets
import time
import unicodedata
import urllib.parse
import urllib.request

UA = "omarchy-discord-presence/1.1"  # the server's WAF refuses Python's default UA
ITUNES_URL = "https://itunes.apple.com/search"
ART_RE = re.compile(r"^https://is[0-9]{1,2}(-ssl)?\.mzstatic\.com/image/thumb/[A-Za-z0-9/._,%+-]{1,400}$")
CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
ART_HIT_TTL = 30 * 24 * 3600
ART_MISS_TTL = 24 * 3600
ART_CACHE_MAX = 600
GRACE = 45  # seconds a track may run past its end before it counts as stopped


def clip(value, limit):
    if not isinstance(value, str):
        return ""
    return CTRL_RE.sub(" ", value).strip()[:limit]


def read_env(path):
    """Parse navidrome.env (KEY=value lines). Never sourced."""
    conf = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh.read(16384).splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                    val = val[1:-1]
                conf[key.strip()] = val
    except OSError:
        return None
    url = conf.get("NAVIDROME_URL", "").rstrip("/")
    if not re.match(r"^https?://[^\s\"\\]+$", url) or not conf.get("NAVIDROME_USER") or not conf.get("NAVIDROME_PASS"):
        return None
    return {"url": url, "user": conf["NAVIDROME_USER"], "pass": conf["NAVIDROME_PASS"]}


def get_json(url, limit, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read(limit + 1)
    if len(body) > limit:
        raise ValueError("response too large")
    return json.loads(body)


def now_playing(creds):
    """Return (entries, error). Entries are this user's, most recent first."""
    salt = secrets.token_hex(8)
    token = hashlib.md5((creds["pass"] + salt).encode()).hexdigest()
    query = urllib.parse.urlencode({"u": creds["user"], "t": token, "s": salt, "v": "1.16.1",
                                    "c": "omarchy-discord", "f": "json"})
    try:
        data = get_json(creds["url"] + "/rest/getNowPlaying.view?" + query, 1024 * 1024)
    except Exception:
        return [], "unreachable"
    r = data.get("subsonic-response") if isinstance(data, dict) else None
    if not isinstance(r, dict):
        return [], "badresponse"
    if r.get("status") != "ok":
        return [], "server"
    raw = (r.get("nowPlaying") or {}).get("entry") or []
    if isinstance(raw, dict):
        raw = [raw]
    out = []
    for e in raw if isinstance(raw, list) else []:
        if not isinstance(e, dict) or e.get("username") != creds["user"]:
            continue
        num = lambda v, d=0: v if isinstance(v, (int, float)) and v == v and abs(v) < 1e12 else d
        state = e.get("state") if e.get("state") in ("starting", "playing", "paused", "stopped") else ""
        out.append({
            "id": clip(str(e.get("id", "")), 80),
            "title": clip(e.get("title"), 128),
            "artist": clip(e.get("displayArtist") or e.get("artist"), 128),
            "album": clip(e.get("album"), 128),
            "albumId": e.get("albumId") if isinstance(e.get("albumId"), str)
            and re.match(r"^[A-Za-z0-9_-]{1,64}$", e.get("albumId")) else "",
            "duration": max(0, int(num(e.get("duration")))),
            "minutesAgo": max(0, int(num(e.get("minutesAgo")))),
            "player": clip(e.get("playerName"), 64),
            "state": state,
            "positionMs": max(0, int(num(e.get("positionMs"), -1))) if "positionMs" in e else None,
            "rate": num(e.get("playbackRate"), 1.0) or 1.0,
        })
    out.sort(key=lambda x: x["minutesAgo"])
    return [x for x in out if x["title"]], ""


def norm(text):
    """Compare titles loosely, in any script: NFKC, casefolded, letters and digits only,
    without bracketed extras or iTunes' " - Single" / " - EP" suffixes."""
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(r"\s+-\s+(single|ep)$", "", text.strip())
    text = re.sub(r"\(.*?\)|\[.*?\]|（.*?）|【.*?】", "", text)
    return "".join(ch for ch in text if ch.isalnum())


def _score(result, want_album, want_artist):
    name, who = norm(str(result.get("collectionName", ""))), norm(str(result.get("artistName", "")))
    album_hit = 0
    if want_album and name == want_album:
        album_hit = 4
    elif want_album and name and (want_album in name or name in want_album):
        album_hit = 2
    artist_hit = bool(want_artist and who and (who == want_artist or want_artist in who or who in want_artist))
    return album_hit, artist_hit


def itunes_art(artist, album, pause=0.3):
    """Best-effort iTunes album art URL for artist + album, or "".

    Tries artist + album (US, then the JP store, where most Japanese releases
    live), then the album title alone. A result counts when its title matches
    the album; on the title-only search the store's top hit by the same artist
    also counts, since JP releases are often listed under a romanized title.
    """
    want_album, want_artist = norm(album), norm(artist)
    if not want_album:
        return ""
    # Only a non-Latin title can be listed under a romanized name.
    romanized_ok = any(ord(ch) > 0x24F for ch in album)
    tries = [("US", artist + " " + album, False), ("JP", artist + " " + album, False),
             ("JP", album, True), ("US", album, True)]
    for i, (country, term, title_only) in enumerate(tries):
        if i:
            time.sleep(pause)  # be gentle with Apple's rate limit
        query = urllib.parse.urlencode({"term": term.strip()[:200], "entity": "album", "limit": 10,
                                        "media": "music", "country": country})
        data = get_json(ITUNES_URL + "?" + query, 1024 * 1024, timeout=8)
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            continue
        best, best_score = "", 0
        for rank, r in enumerate(results):
            if not isinstance(r, dict) or not isinstance(r.get("artworkUrl100"), str):
                continue
            album_hit, artist_hit = _score(r, want_album, want_artist)
            score = album_hit + (2 if artist_hit else 0)
            if title_only and romanized_ok and artist_hit and not album_hit and rank == 0:
                score = 4  # top hit for the exact non-Latin title, by the same artist
            if score > best_score:
                best, best_score = r["artworkUrl100"], score
        if best_score >= 4:
            best = re.sub(r"/[0-9]+x[0-9]+bb\.(jpg|png|webp)$", r"/512x512bb.\1", best)
            if ART_RE.match(best):
                return best
    return ""


# A Navidrome public cover: /share/img/<JWT holding only the artwork id>.
ND_IMG_RE = re.compile(r"^https://[^\s/?#@]+(/[^\s?#@]*)?/share/img/[A-Za-z0-9_.-]{20,800}(\?size=[0-9]{2,4})?$")
SHARE_TTL_MS = 120 * 1000


def valid_art(url):
    return url == "" or bool(ART_RE.match(url)) or bool(ND_IMG_RE.match(url))


def subsonic(creds, endpoint, **params):
    salt = secrets.token_hex(8)
    token = hashlib.md5((creds["pass"] + salt).encode()).hexdigest()
    query = urllib.parse.urlencode(dict(u=creds["user"], t=token, s=salt, v="1.16.1",
                                        c="omarchy-discord", f="json", **params))
    r = get_json(creds["url"] + "/rest/" + endpoint + "?" + query, 1024 * 1024).get("subsonic-response")
    if not isinstance(r, dict) or r.get("status") != "ok":
        raise ValueError("Navidrome refused " + endpoint)
    return r


def navidrome_art(creds, album_id):
    """A public cover URL for an album from the user's own Navidrome server, or "".

    Navidrome only mints public cover links on share pages. So: create a share
    for the album that expires in two minutes, read the cover link off its
    page, and delete the share at once. The link outlives the share; it is a
    signed token naming only that album's artwork, with no login in it.
    """
    if not creds["url"].startswith("https://") or not album_id:
        return ""
    share = subsonic(creds, "createShare.view", id=album_id, description="Discord presence art (temporary)",
                     expires=int(time.time() * 1000) + SHARE_TTL_MS)
    items = (share.get("shares") or {}).get("share") or []
    item = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {}
    share_id, share_url = str(item.get("id", "")), str(item.get("url", ""))
    try:
        if not share_url.startswith(creds["url"] + "/share/"):
            return ""
        req = urllib.request.Request(share_url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=10) as resp:
            html = resp.read(2 * 1024 * 1024).decode("utf-8", "replace")
        prefix = re.escape(creds["url"] + "/share/img/")
        for found in re.findall(prefix + r"[A-Za-z0-9_.-]+(?:\?size=[0-9]{2,4})?", html):
            url = re.sub(r"\?size=[0-9]+$", "", found) + "?size=600"
            if ND_IMG_RE.match(url):
                return url
        return ""
    finally:
        if share_id:
            try:
                subsonic(creds, "deleteShare.view", id=share_id)
            except Exception:
                pass  # it expires on its own in two minutes anyway


# ------------------------------------------------------------ listen links

LISTEN_DESC = "OmaRPC listen link (expires)"
LISTEN_TTL = 24 * 3600          # a listen share lives a day
LISTEN_MIN_LEFT = 2 * 3600      # reuse a share only while it has this long left
LISTEN_CACHE_MAX = 300
SHARE_URL_RE = re.compile(r"^https://[^\s/?#@]+(/[^\s?#@]*)?/share/[A-Za-z0-9_-]{4,64}$")
SONG_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def create_listen_share(creds, song_id):
    """A public share page for one song on the user's own Navidrome, or "".

    Anyone with the link can stream that song (not download it) until the share
    expires a day later. Only for an https server: Discord shows the link.
    """
    if not creds["url"].startswith("https://") or not SONG_ID_RE.match(song_id or ""):
        return "", 0
    expires = int(time.time()) + LISTEN_TTL
    share = subsonic(creds, "createShare.view", id=song_id, description=LISTEN_DESC, expires=expires * 1000)
    items = (share.get("shares") or {}).get("share") or []
    item = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {}
    url = str(item.get("url", ""))
    if not url.startswith(creds["url"] + "/share/") or not SHARE_URL_RE.match(url):
        return "", 0
    return url, expires


def purge_listen_shares(creds, now=None):
    """Delete this plugin's own listen shares that have expired. Returns how many."""
    now = time.time() if now is None else now
    r = subsonic(creds, "getShares.view")
    items = (r.get("shares") or {}).get("share") or []
    gone = 0
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or item.get("description") != LISTEN_DESC:
            continue
        exp = item.get("expires")
        try:  # ISO 8601 with a zone, e.g. 2026-12-05T01:02:03.456Z or ...-06:00
            when = datetime.datetime.fromisoformat(str(exp))
            if when.tzinfo is None:
                continue
            ts = when.timestamp()
        except (ValueError, OverflowError):
            continue
        if ts < now and item.get("id"):
            try:
                subsonic(creds, "deleteShare.view", id=str(item["id"]))
                gone += 1
            except Exception:
                pass
    return gone


class ListenLinks:
    """Share links by song id, on disk, reused until close to expiry."""

    RETRY_AFTER = 600
    PURGE_EVERY = 6 * 3600

    def __init__(self, path, create=create_listen_share, purge=purge_listen_shares):
        self.path, self.create, self.purge = path, create, purge
        self.data, self.failed, self.last_purge = {}, {}, float("-inf")
        try:
            with open(path, encoding="utf-8") as fh:
                d = json.load(fh)
            if isinstance(d, dict):
                self.data = {k: v for k, v in d.items()
                             if isinstance(v, list) and len(v) == 3 and isinstance(v[0], str)
                             and SHARE_URL_RE.match(v[0]) and isinstance(v[1], (int, float))
                             and isinstance(v[2], str)}
        except (OSError, ValueError):
            pass

    def get(self, creds, song_id, now=None):
        now = time.time() if now is None else now
        if not creds or not SONG_ID_RE.match(song_id or ""):
            return ""
        key = creds["url"] + "\x1f" + song_id
        hit = self.data.get(key)
        if hit and hit[1] - now > LISTEN_MIN_LEFT and hit[0].startswith(creds["url"] + "/share/"):
            return hit[0]
        if now - self.failed.get(key, 0) < self.RETRY_AFTER:
            return ""
        try:
            url, expires = self.create(creds, song_id)
        except Exception:
            self.failed[key] = now
            return ""
        if not url:
            self.failed[key] = now
            return ""
        self.data = {k: v for k, v in self.data.items() if v[1] > now}
        self.data[key] = [url, expires, song_id]
        if len(self.data) > LISTEN_CACHE_MAX:
            for k in sorted(self.data, key=lambda k: self.data[k][1])[:len(self.data) - LISTEN_CACHE_MAX]:
                del self.data[k]
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh)
            os.replace(tmp, self.path)
        except OSError:
            pass
        if now - self.last_purge > self.PURGE_EVERY:
            self.last_purge = now
            try:
                self.purge(creds, now)
            except Exception:
                pass
        return url


class ArtCache:
    """Art URLs by key, on disk, hits and misses alike."""

    RETRY_AFTER = 600  # a lookup that failed (offline, sharing off) waits this long

    def __init__(self, path):
        self.path = path
        self.data = {}
        self.failed = {}
        try:
            with open(path, encoding="utf-8") as fh:
                d = json.load(fh)
            if isinstance(d, dict):
                self.data = {k: v for k, v in d.items()
                             if isinstance(v, list) and len(v) == 2 and isinstance(v[0], str)
                             and isinstance(v[1], (int, float)) and valid_art(v[0])}
        except (OSError, ValueError):
            pass

    def get(self, key, lookup):
        hit = self.data.get(key)
        if hit and time.time() - hit[1] < (ART_HIT_TTL if hit[0] else ART_MISS_TTL):
            return hit[0]
        if time.time() - self.failed.get(key, 0) < self.RETRY_AFTER:
            return hit[0] if hit else ""
        try:
            url = lookup()
        except Exception:
            self.failed[key] = time.time()
            return hit[0] if hit else ""  # keep what we had, try again later
        url = url if valid_art(url) else ""
        self.data[key] = [url, int(time.time())]
        if len(self.data) > ART_CACHE_MAX:
            for k in sorted(self.data, key=lambda k: self.data[k][1])[:len(self.data) - ART_CACHE_MAX]:
                del self.data[k]
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh)
            os.replace(tmp, self.path)
        except OSError:
            pass
        return url


ART_MODES = ("auto", "itunes", "navidrome", "none")


def art_for(track, mode, cache, creds, itunes=itunes_art, navidrome=navidrome_art):
    """Album art URL for a track: iTunes first, then the user's Navidrome ("auto")."""
    artist, album, album_id = track["artist"], track["album"], track.get("albumId", "")
    url = ""
    if mode in ("auto", "itunes") and album and album.lower() not in ("[unknown album]", "unknown album"):
        url = cache.get("it:" + (artist + "\x1f" + album).lower(), lambda: itunes(artist, album))
    if not url and mode in ("auto", "navidrome") and album_id and creds:
        url = cache.get("nd:" + album_id, lambda: navidrome(creds, album_id))
        if url and not url.startswith(creds["url"] + "/share/img/"):
            url = ""  # cached for a different server
    return url


class Tracker:
    """Turns now-playing polls into a stable track with start/end times."""

    def __init__(self):
        self.key = None
        self.start = 0.0

    def update(self, entries, interval, now=None):
        now = time.time() if now is None else now
        e = entries[0] if entries else None
        if not e or e["state"] in ("paused", "stopped"):
            self.key = None
            return None
        key = (e["id"], e["player"], e["title"])
        rate = e["rate"] if 0.25 <= e["rate"] <= 4 else 1.0
        if e["positionMs"] is not None and e["state"] in ("playing", "starting"):
            start = now - e["positionMs"] / 1000.0 / rate
            # Keep the old start unless it drifted (a seek), so Discord isn't spammed.
            if key != self.key or abs(start - self.start) > 3:
                self.start = start
        elif key != self.key:
            self.start = now - (e["minutesAgo"] * 60 if e["minutesAgo"] else interval / 2.0)
        self.key = key
        duration = e["duration"] / rate if e["duration"] else 0
        if duration and now > self.start + duration + GRACE and e["positionMs"] is None:
            return None  # ran past its end with no new report: stopped or paused
        return dict(e, start=int(self.start), end=int(self.start + duration) if duration else 0)


def fit(text):
    """Discord wants 2 to 128 characters; pad a 1-character string invisibly."""
    text = text[:128]
    return text + "\u200b" if len(text) == 1 else text


LISTEN_LABEL = "Listen on Navidrome"


def activity(track, art_url, status_display=0, listen_url=""):
    act = {"type": 2, "details": fit(track["title"]) or "Unknown title",
           "timestamps": {"start": track["start"]}}
    if track["end"] > track["start"]:
        act["timestamps"]["end"] = track["end"]
    if track["artist"]:
        act["state"] = fit(track["artist"])
    assets = {}
    if art_url:
        assets["large_image"] = art_url
    if track["album"]:
        assets["large_text"] = fit(track["album"])
    if assets:
        act["assets"] = assets
    if status_display in (1, 2):
        act["status_display_type"] = status_display
    if listen_url and SHARE_URL_RE.match(listen_url) and len(listen_url) <= 512:
        act["buttons"] = [{"label": LISTEN_LABEL, "url": listen_url}]
    return act
