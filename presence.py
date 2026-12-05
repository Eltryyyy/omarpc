#!/usr/bin/env python3
"""Discord Rich Presence for whatever is running on this Omarchy machine.

Run by the OmaRPC (ameona.omarpc) bar widget. Stdlib only; run with `python3 -I`.

It scans /proc for the user's own processes and matches them against:
  1. Steam games, by the SteamAppId/SteamGameId Steam puts in a game's
     environment (native and Proton alike), through the Steam ids in
     Discord's public list of detectable games;
  2. Wine/Proton/Heroic/Lutris .exe paths, against the same list;
  3. the rare native Linux entries in that list;
  4. the user's own entries in ~/.config/omarchy/discord-presence.json.
The best match is sent to the local Discord client over its IPC socket,
under that game's own Discord application id, so Discord shows the real
name and icon with an elapsed timer.

Protocol with the widget:
  stdout: one JSON status object per line, written whenever it changes.
  stdin:  "pause", "resume", "rescan", "reload", "refresh-list"; EOF quits.
"""

import argparse
import fcntl
import json
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import uuid

# -I drops the script's folder from sys.path; put back only our own folder.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import music  # noqa: E402

LIST_URL = "https://discord.com/api/v9/applications/detectable"
LIST_MAX_BYTES = 32 * 1024 * 1024
LIST_MAX_AGE = 7 * 24 * 3600
LIST_RETRY = 6 * 3600
INDEX_VERSION = 1

ID_RE = re.compile(r"^[0-9]{15,21}$")
STEAM_ID_RE = re.compile(r"^[0-9]{1,10}$")
CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")

# Wine and Proton plumbing that must never count as a game.
WINE_HELPERS = {
    "explorer.exe", "services.exe", "winedevice.exe", "plugplay.exe", "svchost.exe",
    "rpcss.exe", "conhost.exe", "rundll32.exe", "start.exe", "wineboot.exe",
    "winemenubuilder.exe", "steam.exe", "steamwebhelper.exe", "tabtip.exe",
    "crashpad_handler.exe", "unitycrashhandler64.exe", "unitycrashhandler32.exe",
    "crashreportclient.exe", "easyanticheat.exe", "easyanticheat_eos.exe",
    "eosoverlayrenderer-win64-shipping.exe", "uninstall.exe", "regedit.exe",
    "cmd.exe", "wmplayer.exe", "iexplore.exe", "mscorsvw.exe", "dxsetup.exe",
    "vc_redist.x64.exe", "vc_redist.x86.exe", "vcredist_x64.exe", "vcredist_x86.exe",
}
# Steam ids of Steam's own tools (runtimes, Proton builds) rather than games.
STEAM_TOOL_IDS = {"0", "228980", "1070560", "1391110", "1628350", "1493710",
                  "2180100", "2348590", "2805730", "3658110", "1887720", "1826330"}
ACTIVITY_TYPES = {0, 2, 3, 5}


def clip(value, limit):
    if not isinstance(value, str):
        return ""
    return CTRL_RE.sub(" ", value).strip()[:limit]


def xdg(var, fallback):
    base = os.environ.get(var) or os.path.join(os.path.expanduser("~"), fallback)
    return base.rstrip("/")


CONFIG_PATH = xdg("XDG_CONFIG_HOME", ".config") + "/omarchy/discord-presence.json"
CACHE_DIR = xdg("XDG_CACHE_HOME", ".cache") + "/omarchy-discord-presence"
STATE_DIR = xdg("XDG_STATE_HOME", ".local/state") + "/omarchy-discord-presence"
INDEX_PATH = CACHE_DIR + "/index.json"
PAUSED_PATH = STATE_DIR + "/paused"
MUSIC_PAUSED_PATH = STATE_DIR + "/paused-music"
NAVIDROME_ENV = xdg("XDG_CONFIG_HOME", ".config") + "/omarchy/navidrome.env"
ART_CACHE_PATH = CACHE_DIR + "/art.json"
LISTEN_CACHE_PATH = CACHE_DIR + "/listen.json"
# One bar per monitor means one daemon per monitor. Only the one holding the
# lock talks to Discord; the rest mirror its status and pass commands along.
RUN_DIR = (os.environ.get("XDG_RUNTIME_DIR") or "/run/user/%d" % os.getuid()).rstrip("/") + "/omarchy-discord-presence"
LOCK_PATH = RUN_DIR + "/leader.lock"
STATUS_PATH = RUN_DIR + "/status.json"
REQUEST_PATH = RUN_DIR + "/request"


def write_atomic(path, text):
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        tmp = "%s.%d.tmp" % (path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except OSError:
        pass


# ---------------------------------------------------------------- game list

def build_index(apps):
    """Compact Discord's detectable list into the lookups the scanner needs."""
    steam, exe, linux = {}, {}, {}
    for app in apps if isinstance(apps, list) else []:
        if not isinstance(app, dict):
            continue
        app_id, name = app.get("id"), clip(app.get("name"), 128)
        if not isinstance(app_id, str) or not ID_RE.match(app_id) or not name:
            continue
        for sku in app.get("third_party_skus") or []:
            if isinstance(sku, dict) and sku.get("distributor") == "steam":
                sid = str(sku.get("id", ""))
                if STEAM_ID_RE.match(sid) and sid not in STEAM_TOOL_IDS:
                    steam.setdefault(sid, [app_id, name])
        for ex in app.get("executables") or []:
            if not isinstance(ex, dict) or ex.get("is_launcher"):
                continue
            raw = ex.get("name")
            if not isinstance(raw, str) or not raw or len(raw) > 200:
                continue
            raw = raw.lower().replace("\\", "/")
            exact = raw.startswith(">")
            path = raw.lstrip(">").strip("/")
            base = path.rsplit("/", 1)[-1]
            if not base or base in WINE_HELPERS:
                continue
            entry = [path, app_id, name, exact, clip(ex.get("arguments") or "", 200)]
            if ex.get("os") == "win32" and base.endswith(".exe"):
                # A bare one-word name like "game.exe" is too easy to hit by accident.
                if "/" in path or exact or len(base) > 8:
                    exe.setdefault(base, []).append(entry)
            elif ex.get("os") == "linux":
                linux.setdefault(base, []).append(entry)
    return {"version": INDEX_VERSION, "fetched": int(time.time()),
            "steam": steam, "exe": exe, "linux": linux}


def load_index():
    try:
        with open(INDEX_PATH, encoding="utf-8") as fh:
            index = json.load(fh)
        if index.get("version") == INDEX_VERSION:
            return index
    except (OSError, ValueError, AttributeError):
        pass
    return None


def fetch_index():
    req = urllib.request.Request(LIST_URL, headers={"User-Agent": "omarchy-discord-presence/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read(LIST_MAX_BYTES + 1)
    if len(body) > LIST_MAX_BYTES:
        raise ValueError("game list too large")
    index = build_index(json.loads(body))
    if len(index["steam"]) + len(index["exe"]) < 100:
        raise ValueError("game list looks empty")
    os.makedirs(CACHE_DIR, exist_ok=True)
    tmp = INDEX_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(index, fh, separators=(",", ":"))
    os.replace(tmp, INDEX_PATH)
    return index


# ---------------------------------------------------------------- user config

DEFAULT_MUSIC = {"enabled": True, "clientId": "", "art": "auto", "statusDisplay": 0, "listenButton": False}
STATUS_DISPLAY = {"name": 0, "artist": 1, "title": 2}


def music_config(raw):
    m = raw.get("navidrome") if isinstance(raw, dict) else None
    if not isinstance(m, dict):
        return dict(DEFAULT_MUSIC)
    cid = m.get("clientId") if isinstance(m.get("clientId"), str) else ""
    return {"enabled": m.get("enabled", True) is not False,
            "clientId": cid if ID_RE.match(cid) else "",
            "art": m.get("art") if m.get("art") in music.ART_MODES else "auto",
            "statusDisplay": STATUS_DISPLAY.get(m.get("statusDisplay"), 0),
            "listenButton": m.get("listenButton") is True}


def image_ref(value):
    """An art asset key from the Discord app, or an https image URL. Nothing else."""
    value = clip(value, 512)
    if re.match(r"^https://[^\s\"'<>]+$", value) or re.match(r"^[A-Za-z0-9_-]{1,64}$", value):
        return value
    return ""


def load_config():
    """Read the user's custom apps. Missing or broken config means none."""
    empty = lambda err: {"apps": [], "ignore": set(), "error": err, "music": dict(DEFAULT_MUSIC)}
    try:
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            raw = json.load(fh)
    except FileNotFoundError:
        return empty("")
    except (OSError, ValueError) as err:
        return empty(clip(str(err), 160))
    if not isinstance(raw, dict):
        return empty("config must be a JSON object")
    default_id = raw.get("clientId") if isinstance(raw.get("clientId"), str) else ""
    apps = []
    for item in raw.get("apps") or []:
        if not isinstance(item, dict):
            continue
        cid = item.get("clientId") if isinstance(item.get("clientId"), str) else default_id
        proc = clip(item.get("process"), 64).lower()
        wclass = clip(item.get("windowClass"), 128).lower()
        if not ID_RE.match(cid or "") or not (proc or wclass):
            continue
        atype = item.get("type", 0)
        apps.append({
            "clientId": cid, "process": proc, "windowClass": wclass,
            "name": clip(item.get("name"), 128) or proc or wclass,
            "details": clip(item.get("details"), 128),
            "state": clip(item.get("state"), 128),
            "largeImage": image_ref(item.get("largeImage")),
            "largeText": clip(item.get("largeText"), 128),
            "type": atype if atype in ACTIVITY_TYPES else 0,
        })
    ignore = {clip(x, 128).lower() for x in raw.get("ignore") or [] if isinstance(x, str)}
    return {"apps": apps, "ignore": ignore, "error": "", "music": music_config(raw)}


# ---------------------------------------------------------------- processes

def boot_time():
    try:
        with open("/proc/stat") as fh:
            for line in fh:
                if line.startswith("btime "):
                    return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return int(time.time())


BTIME = boot_time()
HZ = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
UID = os.getuid()


def read_proc(pid):
    """Return (start_key, info) for one of our processes, or None."""
    base = "/proc/" + pid
    try:
        if os.stat(base).st_uid != UID:
            return None
        with open(base + "/stat", "rb") as fh:
            stat = fh.read().decode("utf-8", "replace")
        fields = stat[stat.rindex(")") + 2:].split()
        start_ticks = int(fields[19])
        with open(base + "/cmdline", "rb") as fh:
            argv = [a.decode("utf-8", "replace") for a in fh.read(8192).split(b"\0") if a]
    except (OSError, ValueError, IndexError):
        return None
    try:
        exe = os.readlink(base + "/exe")
    except OSError:
        exe = ""
    steam = ""
    try:
        with open(base + "/environ", "rb") as fh:
            env = fh.read(262144)
        vars_ = dict(kv.split(b"=", 1) for kv in env.split(b"\0") if b"=" in kv)
        for key in (b"SteamGameId", b"SteamAppId"):
            val = vars_.get(key, b"").decode("ascii", "replace")
            if STEAM_ID_RE.match(val) and val not in STEAM_TOOL_IDS:
                steam = val
                break
    except OSError:
        pass
    info = {"pid": int(pid), "argv": argv, "exe": exe, "steam": steam,
            "start": BTIME + start_ticks // HZ}
    return start_ticks, info


class ProcessTable:
    """Process info cached by (pid, start time), since argv and env don't change."""

    def __init__(self):
        self.cache = {}

    def scan(self):
        seen = {}
        try:
            pids = [p for p in os.listdir("/proc") if p.isdigit()]
        except OSError:
            return []
        for pid in pids:
            cached = self.cache.get(pid)
            if cached:
                try:
                    with open("/proc/" + pid + "/stat", "rb") as fh:
                        stat = fh.read().decode("utf-8", "replace")
                    ticks = int(stat[stat.rindex(")") + 2:].split()[19])
                except (OSError, ValueError, IndexError):
                    continue
                if ticks == cached[0]:
                    seen[pid] = cached
                    continue
            got = read_proc(pid)
            if got:
                seen[pid] = got
        self.cache = seen
        return [v[1] for v in seen.values()]


def windows_path(argv):
    """The Windows program path of a Wine process, lowercased with forward slashes."""
    for arg in argv[:3]:
        p = arg.replace("\\", "/").lower()
        if p.endswith(".exe"):
            if len(p) > 2 and p[1] == ":":
                p = p[2:]
            return p
    return ""


def match_exe(path, argv, table):
    base = path.rsplit("/", 1)[-1]
    for name, app_id, title, exact, args in table.get(base, []):
        if exact:
            ok = True
        else:
            ok = path == name or path.endswith("/" + name)
        if ok and args and args.lower() not in " ".join(argv).lower():
            ok = False
        if ok:
            return app_id, title
    return None


def window_classes():
    try:
        out = subprocess.run(["hyprctl", "clients", "-j"], capture_output=True,
                             timeout=3, check=False).stdout
        clients = json.loads(out[:4 * 1024 * 1024] or b"[]")
    except (OSError, ValueError, subprocess.SubprocessError):
        return set()
    return {str(c.get("class", "")).lower() for c in clients if isinstance(c, dict)}


def detect(procs, index, config):
    """Every match, best first. A match is a dict ready to become an activity."""
    found = []
    ignore = config["ignore"]
    index = index or {}
    steam, exe, linux = index.get("steam", {}), index.get("exe", {}), index.get("linux", {})
    for p in procs:
        hit, source = None, ""
        if p["steam"] and p["steam"] in steam:
            hit, source = steam[p["steam"]], "steam"
        if not hit:
            wpath = windows_path(p["argv"])
            if wpath and wpath.rsplit("/", 1)[-1] not in WINE_HELPERS:
                hit, source = match_exe(wpath, p["argv"], exe), "wine"
        if not hit and p["exe"]:
            hit, source = match_exe(p["exe"].lower(), p["argv"], linux), "linux"
        if hit and hit[0] not in ignore and hit[1].lower() not in ignore:
            found.append({"appId": hit[0], "name": hit[1], "source": source,
                          "rank": {"steam": 0, "wine": 1, "linux": 2}[source],
                          "start": p["start"], "pid": p["pid"]})

    if config["apps"]:
        classes = window_classes() if any(a["windowClass"] for a in config["apps"]) else set()
        names = {}
        for p in procs:
            for cand in (os.path.basename(p["exe"]), os.path.basename(p["argv"][0]) if p["argv"] else ""):
                cand = cand.lower()
                if cand and (cand not in names or p["start"] < names[cand]):
                    names[cand] = p["start"]
        for app in config["apps"]:
            start = None
            if app["process"] and app["process"] in names:
                start = names[app["process"]]
            elif app["windowClass"] and app["windowClass"] in classes:
                start = int(time.time())
            if start is not None and app["name"].lower() not in ignore:
                found.append({"appId": app["clientId"], "name": app["name"], "source": "custom",
                              "rank": 3, "start": start, "pid": 0, "custom": app})
    # Same game from several processes: keep the earliest start.
    best = {}
    for m in found:
        key = (m["appId"], m["name"])
        if key not in best or m["start"] < best[key]["start"]:
            best[key] = m
    return sorted(best.values(), key=lambda m: (m["rank"], m["start"]))


def activity_for(match):
    act = {"timestamps": {"start": int(match["start"])}}
    app = match.get("custom")
    if app:
        # Discord shows this instead of the application's own name, so one
        # shared app id can stand in for any number of custom apps.
        act["name"] = app["name"]
        act["type"] = app["type"]
        if app["details"]:
            act["details"] = app["details"]
        if app["state"]:
            act["state"] = app["state"]
        assets = {}
        if app["largeImage"]:
            assets["large_image"] = app["largeImage"]
        if app["largeText"]:
            assets["large_text"] = app["largeText"]
        if assets:
            act["assets"] = assets
    return act


# ---------------------------------------------------------------- Discord IPC

def socket_candidates():
    run = os.environ.get("XDG_RUNTIME_DIR") or "/run/user/%d" % UID
    dirs = [run, run + "/app/com.discordapp.Discord", run + "/app/com.discordapp.DiscordCanary",
            run + "/.flatpak/dev.vencord.Vesktop/xdg-run", run + "/snap.discord"]
    for tmp in ("TMPDIR", "TMP", "TEMP"):
        if os.environ.get(tmp):
            dirs.append(os.environ[tmp].rstrip("/"))
    for d in dirs:
        for i in range(10):
            yield "%s/discord-ipc-%d" % (d, i)


class IpcError(Exception):
    pass


class DiscordIpc:
    OP_HANDSHAKE, OP_FRAME, OP_CLOSE, OP_PING, OP_PONG = 0, 1, 2, 3, 4

    def __init__(self, paths=None):
        self.paths = paths
        self.sock = None
        self.client_id = ""

    def connected(self):
        return self.sock is not None

    def alive(self):
        """Still connected? Discord drops every RPC socket when it reloads or quits."""
        if self.sock is None:
            return False
        try:
            self.sock.setblocking(False)
            try:
                data = self.sock.recv(8, socket.MSG_PEEK)
            except (BlockingIOError, InterruptedError):
                return True  # nothing to read: open
            finally:
                self.sock.settimeout(5)
            if not data:
                raise OSError("closed")
            self._recv()  # a ping or stray frame: answer or drop it
            return True
        except (OSError, ValueError, struct.error, IpcError):
            self.close()
            return False

    def _send(self, op, payload):
        data = json.dumps(payload, separators=(",", ":")).encode()
        self.sock.sendall(struct.pack("<II", op, len(data)) + data)

    def _recv_exact(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise IpcError("Discord closed the connection")
            buf += chunk
        return buf

    def _recv(self):
        while True:
            op, length = struct.unpack("<II", self._recv_exact(8))
            if length > 1024 * 1024:
                raise IpcError("oversized frame")
            body = json.loads(self._recv_exact(length) or b"{}")
            if op == self.OP_PING:
                self._send(self.OP_PONG, body)
                continue
            if op == self.OP_CLOSE:
                raise IpcError(clip(str(body.get("message", "closed")), 160))
            return op, body

    def connect(self, client_id):
        self.close()
        last = None
        for path in self.paths or socket_candidates():
            if not os.path.exists(path):
                continue
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(5)
            try:
                sock.connect(path)
            except OSError as err:
                sock.close()
                last = err
                continue
            self.sock = sock
            try:
                self._send(self.OP_HANDSHAKE, {"v": 1, "client_id": client_id})
                _, body = self._recv()
                if body.get("evt") != "READY":
                    raise IpcError(clip(str(body.get("data", {}).get("message", "handshake refused")), 160))
            except (OSError, ValueError, struct.error, IpcError) as err:
                self.close()
                raise IpcError(str(err))
            self.client_id = client_id
            return
        raise IpcError("Discord isn't running" if last is None else str(last))

    def set_activity(self, activity):
        self._send(self.OP_FRAME, {"cmd": "SET_ACTIVITY", "nonce": str(uuid.uuid4()),
                                   "args": {"pid": os.getpid(), "activity": activity}})
        _, body = self._recv()
        if body.get("evt") == "ERROR":
            raise IpcError(clip(str(body.get("data", {}).get("message", "SET_ACTIVITY failed")), 160))

    def close(self):
        if self.sock:
            try:
                self._send(self.OP_CLOSE, {})
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None
        self.client_id = ""


# ---------------------------------------------------------------- main loop

class Daemon:
    def __init__(self, interval, fetch, out=sys.stdout):
        self.interval = interval
        self.fetch = fetch
        self.out = out
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.quit = False
        self.paused = os.path.exists(PAUSED_PATH)
        self.index = load_index()
        self.list_state = "ok" if self.index else ("fetching" if fetch else "disabled")
        self.list_attempt = 0
        self.config = load_config()
        self.procs = ProcessTable()
        self.ipc = DiscordIpc()
        self.current = None      # match currently shown in Discord
        self.game = None         # game running now, shared or not (for Game Mode)
        self.discord = "missing"
        self.error = ""
        self.last_status = None
        self.next_connect = 0
        self.leader = False
        self.lock_fd = None
        self.force = False
        self.music_paused = os.path.exists(MUSIC_PAUSED_PATH)
        self.music_ipc = DiscordIpc()
        self.music_state = "idle"
        self.music_track = None
        self.music_art = ""     # cover URL sent with the track (for Album Accent)
        self.music_sent = None   # (client id, activity json) last sent
        self.listen_links = music.ListenLinks(LISTEN_CACHE_PATH)
        self.music_wake = threading.Event()
        self.music_thread = None

    def emit(self):
        act = None
        if self.current:
            act = {k: self.current[k] for k in ("appId", "name", "source", "start")}
            custom = self.current.get("custom") or {}
            act["details"] = custom.get("details", "")
            act["state"] = custom.get("state", "")
        status = {"type": "status", "discord": self.discord, "paused": self.paused,
                  "activity": act, "gameList": self.list_state,
                  "games": len((self.index or {}).get("steam", {})),
                  "configError": self.config["error"], "error": self.error,
                  "configPath": CONFIG_PATH, "musicPaused": self.music_paused,
                  "music": self.music_status(), "game": self.game}
        line = json.dumps(status, separators=(",", ":"))
        if line != self.last_status:
            write_atomic(STATUS_PATH, line)
        self.write_line(line)

    def write_line(self, line):
        if line != self.last_status:
            self.last_status = line
            try:
                self.out.write(line + "\n")
                self.out.flush()
            except (OSError, ValueError):
                self.quit = True

    def music_status(self):
        t = self.music_track
        track = None
        if t:
            track = {k: t[k] for k in ("title", "artist", "album", "player", "start", "end")}
            track["art"] = self.music_art
        return {"state": self.music_state, "track": track}

    def music_loop(self):
        """Leader only: poll Navidrome and keep the Listening activity in step."""
        tracker = music.Tracker()
        art = music.ArtCache(ART_CACHE_PATH)
        while not self.quit:
            cfg = self.config["music"]
            creds = music.read_env(NAVIDROME_ENV)
            track, state = None, "idle"
            if not cfg["enabled"]:
                state = "off"
            elif self.music_paused:
                state = "paused"
            elif not cfg["clientId"]:
                state = "noclient"
            elif not creds:
                state = "noconfig"
            else:
                entries, err = music.now_playing(creds)
                if err:
                    state = err
                else:
                    track = tracker.update(entries, self.interval)
                    state = "sharing" if track else "idle"
            if state not in ("sharing", "idle"):
                tracker.key = None
            if not self.music_push(track, cfg, art, creds):
                state, track = "error", None
            with self.lock:
                self.music_state, self.music_track = state, track
                if state != "error" and self.error.startswith("Navidrome presence:"):
                    self.error = ""
                self.emit()
            self.music_wake.wait(self.interval)
            self.music_wake.clear()
        self.music_ipc.close()

    def music_push(self, track, cfg, art, creds):
        """Show `track` (or nothing) on Discord. False if Discord refused it."""
        if not track:
            if self.music_ipc.connected():
                self.music_ipc.close()
            self.music_sent = None
            self.music_art = ""
            return True
        url = music.art_for(track, cfg["art"], art, creds)
        self.music_art = url if isinstance(url, str) and url.startswith("https://") else ""
        listen = self.listen_links.get(creds, track.get("id", "")) if cfg.get("listenButton") else ""
        act = music.activity(track, url, cfg["statusDisplay"], listen)
        sent = (cfg["clientId"], json.dumps(act, sort_keys=True))
        if sent == self.music_sent and self.music_ipc.alive():
            return True
        try:
            if self.music_ipc.client_id != cfg["clientId"] or not self.music_ipc.connected():
                self.music_ipc.connect(cfg["clientId"])
            self.music_ipc.set_activity(act)
            self.music_sent = sent
            return True
        except (IpcError, OSError, ValueError, struct.error) as err:
            self.music_ipc.close()
            self.music_sent = None
            with self.lock:
                self.error = "Navidrome presence: " + clip(str(err), 120)
            return False

    def set_music_paused(self, paused):
        self.music_paused = paused
        try:
            if paused:
                os.makedirs(STATE_DIR, exist_ok=True)
                open(MUSIC_PAUSED_PATH, "w").close()
            elif os.path.exists(MUSIC_PAUSED_PATH):
                os.remove(MUSIC_PAUSED_PATH)
        except OSError:
            pass
        self.music_wake.set()

    def set_paused(self, paused):
        self.paused = paused
        try:
            if paused:
                os.makedirs(STATE_DIR, exist_ok=True)
                open(PAUSED_PATH, "w").close()
            elif os.path.exists(PAUSED_PATH):
                os.remove(PAUSED_PATH)
        except OSError:
            pass

    def maybe_fetch(self):
        if not self.fetch:
            return
        age = time.time() - (self.index or {}).get("fetched", 0)
        if age < LIST_MAX_AGE or time.time() - self.list_attempt < LIST_RETRY:
            return
        self.list_attempt = time.time()
        if not self.index:
            self.list_state = "fetching"
        threading.Thread(target=self._fetch_worker, daemon=True).start()

    def _fetch_worker(self):
        try:
            index = fetch_index()
            with self.lock:
                self.index, self.list_state = index, "ok"
        except Exception as err:  # network, JSON, disk: keep the old list
            with self.lock:
                self.list_state = "ok" if self.index else "error"
                self.error = "Couldn't download Discord's game list: " + clip(str(err), 120)
        self.wake.set()

    def apply(self, want):
        """Make Discord show `want` (a match or None)."""
        if self.paused:
            want = None
        if want is None:
            if self.ipc.connected():
                self.ipc.close()
            self.current = None
            self.discord = "ready" if self._discord_present() else "missing"
            return
        same = (self.current and self.ipc.alive()
                and self.current["appId"] == want["appId"] and self.current["name"] == want["name"]
                and self.current["start"] == want["start"])
        if same:
            return
        if time.time() < self.next_connect:
            return
        try:
            if self.ipc.client_id != want["appId"] or not self.ipc.connected():
                self.ipc.connect(want["appId"])
            self.ipc.set_activity(activity_for(want))
            self.current, self.discord, self.error = want, "ready", ""
        except (IpcError, OSError, ValueError, struct.error) as err:
            self.ipc.close()
            self.current = None
            self.discord = "ready" if self._discord_present() else "missing"
            self.error = clip(str(err), 160) if self.discord == "ready" else ""
            self.next_connect = time.time() + 15

    @staticmethod
    def _discord_present():
        return any(os.path.exists(p) for p in socket_candidates())

    def tick(self):
        with self.lock:
            self.maybe_fetch()
            matches = detect(self.procs.scan(), self.index, self.config)
            want = matches[0] if matches else None
            game = next((m for m in matches if m["source"] != "custom"), None)
            self.game = ({k: game[k] for k in ("appId", "name", "source", "start", "pid")}
                         if game else None)
            # Stick with what is showing while it still runs, so two games don't flap.
            if self.current and not self.paused:
                for m in matches:
                    if m["appId"] == self.current["appId"] and m["name"] == self.current["name"]:
                        want = m
                        break
            self.apply(want)
            self.emit()

    def command(self, cmd):
        with self.lock:
            if cmd == "pause":
                self.set_paused(True)
            elif cmd == "resume":
                self.set_paused(False)
                self.next_connect = 0
            elif cmd == "music-pause":
                self.set_music_paused(True)
            elif cmd == "music-resume":
                self.set_music_paused(False)
            elif not self.leader:
                if cmd in ("rescan", "reload", "refresh-list"):
                    write_atomic(REQUEST_PATH, cmd)
            elif cmd == "reload":
                self.config = load_config()
                self.current = None
                self.ipc.close()
                self.music_wake.set()
            elif cmd == "refresh-list":
                self.list_attempt = 0
                if self.index:
                    self.index["fetched"] = 0
            elif cmd == "rescan":
                self.next_connect = 0
                self.music_wake.set()
            self.force = True
        self.wake.set()

    def stdin_reader(self):
        for line in sys.stdin:
            self.command(line.strip())
        self.quit = True
        self.wake.set()

    def try_lead(self):
        try:
            os.makedirs(RUN_DIR, mode=0o700, exist_ok=True)
            fd = os.open(LOCK_PATH, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self.lock_fd = fd
        # Reload shared state another leader may have changed.
        self.index = load_index() or self.index
        self.list_state = "ok" if self.index else self.list_state
        return True

    def mirror(self):
        """Follower: show the leader's status, with our own view of pause for instant feedback."""
        try:
            with open(STATUS_PATH, encoding="utf-8") as fh:
                status = json.loads(fh.read(65536))
            if not isinstance(status, dict):
                return
        except (OSError, ValueError):
            return
        status["paused"] = os.path.exists(PAUSED_PATH)
        if status["paused"]:
            status["activity"] = None
        status["musicPaused"] = os.path.exists(MUSIC_PAUSED_PATH)
        if status["musicPaused"]:
            status["music"] = {"state": "paused", "track": None}
        self.write_line(json.dumps(status, separators=(",", ":")))

    def run(self):
        threading.Thread(target=self.stdin_reader, daemon=True).start()
        config_mtime = self._config_mtime()
        next_tick = 0
        while not self.quit:
            if not self.leader:
                self.leader = self.try_lead()
                if self.leader:
                    next_tick = 0
            if self.leader:
                if self.music_thread is None:
                    self.music_thread = threading.Thread(target=self.music_loop, daemon=True)
                    self.music_thread.start()
                mpaused = os.path.exists(MUSIC_PAUSED_PATH)
                if mpaused != self.music_paused:
                    self.music_paused = mpaused
                    self.music_wake.set()
                paused = os.path.exists(PAUSED_PATH)
                if paused != self.paused:
                    self.paused, next_tick = paused, 0
                try:
                    with open(REQUEST_PATH, encoding="utf-8") as fh:
                        req = fh.read(64).strip()
                    os.remove(REQUEST_PATH)
                    self.command(req)
                except OSError:
                    pass
                mtime = self._config_mtime()
                if mtime != config_mtime:
                    config_mtime = mtime
                    self.command("reload")
                if self.force or time.time() >= next_tick:
                    self.force = False
                    self.tick()
                    next_tick = time.time() + self.interval
            else:
                self.mirror()
            self.wake.wait(1)
            self.wake.clear()
        self.music_wake.set()
        if self.music_thread:
            self.music_thread.join(3)
        self.ipc.close()

    @staticmethod
    def _config_mtime():
        try:
            return os.stat(CONFIG_PATH).st_mtime
        except OSError:
            return None


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--interval", type=int, default=10)
    ap.add_argument("--no-fetch", action="store_true", help="never download Discord's game list")
    ap.add_argument("--detect", action="store_true", help="print what would be shown, then exit")
    args = ap.parse_args()
    if args.detect:
        index = load_index()
        if index is None and not args.no_fetch:
            index = fetch_index()
        for m in detect(ProcessTable().scan(), index, load_config()):
            print("%-8s %-20s %s (pid %s)" % (m["source"], m["appId"], m["name"], m["pid"]))
        return
    Daemon(max(5, min(60, args.interval)), not args.no_fetch).run()


if __name__ == "__main__":
    main()
