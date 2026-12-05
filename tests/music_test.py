"""python3 -I tests/music_test.py — Navidrome tracking, art cache and activity shape (offline)."""
import importlib.util, json, os, sys, tempfile

here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(here, ".."))
import music as m

tmp = tempfile.mkdtemp()

# navidrome.env: parsed, never sourced; bad URLs refused.
env = tmp + "/navidrome.env"
open(env, "w").write('# c\nNAVIDROME_URL="https://navi.example/"\nNAVIDROME_USER=me\nNAVIDROME_PASS=p$(touch %s/pwned)\n' % tmp)
c = m.read_env(env)
assert c == {"url": "https://navi.example", "user": "me", "pass": "p$(touch %s/pwned)" % tmp}
assert not os.path.exists(tmp + "/pwned")
open(env, "w").write("NAVIDROME_URL=file:///etc\nNAVIDROME_USER=a\nNAVIDROME_PASS=b\n")
assert m.read_env(env) is None
assert m.read_env(tmp + "/missing") is None

def entry(**kw):
    e = {"id": "s1", "title": "Song", "artist": "Artist", "album": "Album", "duration": 200,
         "minutesAgo": 0, "player": "Symfonium", "state": "", "positionMs": None, "rate": 1.0}
    e.update(kw); return e

t = m.Tracker()
# No playbackReport: start estimated, stays fixed across polls, expires after the end.
r = t.update([entry()], 10, now=1000); assert r["start"] == 995 and r["end"] == 1195
assert t.update([entry()], 10, now=1100)["start"] == 995, "start stable"
assert t.update([entry()], 10, now=995 + 200 + m.GRACE + 1) is None, "ran past its end"
# minutesAgo when first seen late.
t = m.Tracker(); assert t.update([entry(minutesAgo=2)], 10, now=1000)["start"] == 880
# playbackReport: exact position, seeks followed, small jitter ignored, pause clears.
t = m.Tracker()
assert t.update([entry(state="playing", positionMs=50000)], 10, now=1000)["start"] == 950
assert t.update([entry(state="playing", positionMs=61000)], 10, now=1010)["start"] == 950, "1s jitter ignored"
assert t.update([entry(state="playing", positionMs=150000)], 10, now=1020)["start"] == 870, "seek followed"
assert t.update([entry(state="paused", positionMs=150000)], 10, now=1030) is None
assert t.update([], 10, now=1040) is None
# Double speed halves the remaining span.
t = m.Tracker(); r = t.update([entry(state="playing", positionMs=0, rate=2.0)], 10, now=1000)
assert r["end"] - r["start"] == 100

tr0 = dict(entry(), start=1, end=201)
# Activity: Listening, art only from the allowed host, short strings padded, sizes capped.
tr = dict(entry(title="A", artist="<b>x</b>" * 40), start=1, end=201)
act = m.activity(tr, "https://is1-ssl.mzstatic.com/image/thumb/Music/x/512x512bb.jpg", 1)
assert act["type"] == 2 and act["details"] == "A​" and len(act["state"]) == 128
assert act["timestamps"] == {"start": 1, "end": 201} and act["status_display_type"] == 1
assert act["assets"]["large_text"] == "Album"
assert "status_display_type" not in m.activity(tr, "", 0)

# Art cache: hits and misses cached, failures backed off, junk URLs from disk dropped.
calls = []
def look(url):
    def f():
        calls.append(url)
        if url == "boom": raise OSError("offline")
        return url
    return f
IT = "https://is2-ssl.mzstatic.com/image/thumb/a/512x512bb.jpg"
cache_path = tmp + "/art.json"
a = m.ArtCache(cache_path)
assert a.get("k1", look(IT)) == IT and a.get("k1", look(IT)) == IT
assert a.get("k2", look("")) == "" and a.get("k2", look("")) == ""
assert a.get("k3", look("https://evil.example/x.png?t=1&s=2")) == "", "non-art URL refused"
assert a.get("k4", look("boom")) == "" and a.get("k4", look("boom")) == "", "failure backed off"
assert calls == [IT, "", "https://evil.example/x.png?t=1&s=2", "boom"], calls
d = json.load(open(cache_path)); d["evil"] = ["https://navi.example/rest/getCoverArt?t=1&s=2", 9e9]
json.dump(d, open(cache_path, "w"))
assert "evil" not in m.ArtCache(cache_path).data and "k1" in m.ArtCache(cache_path).data

# art_for: iTunes first, Navidrome only when iTunes has nothing, per mode.
ND = "https://navi.example/share/img/" + "e" * 40 + "?size=600"
creds = {"url": "https://navi.example", "user": "me", "pass": "p"}
tr = {"artist": "A", "album": "B", "albumId": "al1"}
seen = []
it_yes = lambda ar, al: seen.append("it") or IT
it_no = lambda ar, al: seen.append("it") or ""
nd = lambda c, i: seen.append("nd:" + i) or ND
assert m.art_for(tr, "auto", m.ArtCache(tmp + "/a1"), creds, it_yes, nd) == IT and seen == ["it"]
seen.clear()
assert m.art_for(tr, "auto", m.ArtCache(tmp + "/a2"), creds, it_no, nd) == ND and seen == ["it", "nd:al1"]
seen.clear()
assert m.art_for(tr, "navidrome", m.ArtCache(tmp + "/a3"), creds, it_yes, nd) == ND and seen == ["nd:al1"]
assert m.art_for(tr, "none", m.ArtCache(tmp + "/a4"), creds, it_yes, nd) == ""
other = dict(creds, url="https://other.example")
c5 = m.ArtCache(tmp + "/a5"); m.art_for(tr, "navidrome", c5, creds, it_no, nd)
assert m.art_for(tr, "navidrome", c5, other, it_no, nd) == "", "cached cover from another server refused"
assert m.navidrome_art(dict(creds, url="http://lan.example"), "al1") == "", "plain http never offered to Discord"

# navidrome_art against fakes: share deleted even when the page fails; only own-server img links.
log = []
def fake_subsonic(c, ep, **kw):
    log.append(ep)
    if ep == "createShare.view": return {"shares": {"share": [{"id": "sh1", "url": "https://navi.example/share/sh1"}]}}
    return {}
class Resp:
    def __init__(self, body): self.body = body
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def read(self, n): return self.body
real_sub, real_open = m.subsonic, m.urllib.request.urlopen
m.subsonic = fake_subsonic
m.urllib.request.urlopen = lambda *a, **k: Resp(('<meta content="https://evil.example/share/img/' + "x" * 40 +
    '"><meta content="https://navi.example/share/img/' + "y" * 40 + '?size=300">').encode())
assert m.navidrome_art(creds, "al1") == "https://navi.example/share/img/" + "y" * 40 + "?size=600"
assert log == ["createShare.view", "deleteShare.view"]
log.clear()
def fail(*a, **k): raise OSError("page down")
m.urllib.request.urlopen = fail
try:
    m.navidrome_art(creds, "al1"); raise SystemExit("FAIL: expected error")
except OSError:
    pass
assert log == ["createShare.view", "deleteShare.view"], "share deleted even on failure"
m.subsonic, m.urllib.request.urlopen = real_sub, real_open

# Listen button: only a share page URL on the activity, reused until near expiry, failures backed off.
SH = "https://navi.example/share/AbC123xyz"
assert m.activity(tr0, "", 0, SH)["buttons"] == [{"label": "Listen on Navidrome", "url": SH}]
assert "buttons" not in m.activity(tr0, "", 0, "https://navi.example/rest/stream?id=1&t=x")
assert "buttons" not in m.activity(tr0, "", 0, "")
made = []
def mk(c, sid):
    made.append(sid)
    if sid == "bad": raise OSError("sharing off")
    return SH, 100000
purged = []
L = m.ListenLinks(tmp + "/listen.json", mk, lambda c, now: purged.append(now))
assert L.get(creds, "s1", now=1000) == SH and L.get(creds, "s1", now=2000) == SH and made == ["s1"]
assert L.get(creds, "s1", now=100000 - m.LISTEN_MIN_LEFT + 1) == SH and made == ["s1", "s1"], "renewed near expiry"
assert purged == [1000, 100000 - m.LISTEN_MIN_LEFT + 1], purged  # once per few hours, not per share
assert L.get(creds, "bad", now=1000) == "" and L.get(creds, "bad", now=1100) == "" and made.count("bad") == 1
assert L.get(creds, "../x", now=1000) == "" and L.get(None, "s1") == ""
assert m.ListenLinks(tmp + "/listen.json", mk).get(creds, "s1", now=3000) == SH, "kept on disk"
assert m.ListenLinks(tmp + "/listen.json", mk).get(other, "s1", now=3000) == SH and made[-1] == "s1", "per server"
assert m.create_listen_share(dict(creds, url="http://lan.example"), "s1") == ("", 0)

# purge_listen_shares: only this plugin's expired shares.
log = []
def fake_shares(c, ep, **kw):
    log.append((ep, kw.get("id")))
    if ep == "getShares.view": return {"shares": {"share": [
        {"id": "old", "description": m.LISTEN_DESC, "expires": "2020-01-01T00:00:00Z"},
        {"id": "live", "description": m.LISTEN_DESC, "expires": "2099-01-01T00:00:00-06:00"},
        {"id": "mine", "description": "my album share", "expires": "2020-01-01T00:00:00Z"}]}}
    return {}
m.subsonic = fake_shares
assert m.purge_listen_shares(creds) == 1 and ("deleteShare.view", "old") in log and len(log) == 2
m.subsonic = real_sub

# iTunes matching on canned results: needs the album, never a stray hit.
import urllib.request
real = m.get_json
m.get_json = lambda *a, **k: {"results": [
    {"collectionName": "Other Record", "artistName": "Flyleaf", "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/o/100x100bb.jpg"},
    {"collectionName": "Memento Mori (Deluxe)", "artistName": "Flyleaf", "artworkUrl100": "https://is3-ssl.mzstatic.com/image/thumb/m/100x100bb.jpg"},
    {"collectionName": "Memento Mori", "artistName": "Bad", "artworkUrl100": "javascript:alert(1)"}]}
assert m.itunes_art("Flyleaf", "Memento Mori", 0) == "https://is3-ssl.mzstatic.com/image/thumb/m/512x512bb.jpg"
assert m.itunes_art("Flyleaf", "Nope", 0) == ""
m.get_json = lambda *a, **k: {"results": [
    {"collectionName": "Nanawari Enemy - Single", "artistName": "AZKi", "artworkUrl100": "https://is4-ssl.mzstatic.com/image/thumb/z/100x100bb.jpg"}]}
assert m.itunes_art("AZKi", "ナナワリエネミー", 0).endswith("/512x512bb.jpg"), "romanized JP single by the same artist"
assert m.itunes_art("Someone Else", "ナナワリエネミー", 0) == "", "other artist's top hit refused"
assert m.norm("サクラミラージュ (Snapshot ver.)") == "サクラミラージュ" and m.norm("Hikosen - Single") == "hikosen"
m.get_json = real
print("music tests: ok")
