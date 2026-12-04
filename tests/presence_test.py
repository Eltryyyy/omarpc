"""python3 -I tests/presence_test.py — matching, config and IPC against a fake Discord."""
import importlib.util, json, os, socket, struct, sys, tempfile, threading

here = os.path.dirname(os.path.abspath(__file__))
tmp = tempfile.mkdtemp()
os.environ.update(XDG_CONFIG_HOME=tmp + "/conf", XDG_CACHE_HOME=tmp + "/cache", XDG_STATE_HOME=tmp + "/state")
spec = importlib.util.spec_from_file_location("presence", os.path.join(here, "..", "presence.py"))
p = importlib.util.module_from_spec(spec); spec.loader.exec_module(p)

apps = [
    {"id": "1237101681695522867", "name": "Hades II", "third_party_skus": [{"distributor": "steam", "id": "1145350"}],
     "executables": [{"is_launcher": False, "name": "ship/hades2.exe", "os": "win32"}]},
    {"id": "1158877933042143272", "name": "<b>CS2</b>", "third_party_skus": [{"distributor": "steam", "id": "730"}],
     "executables": [{"is_launcher": True, "name": "launcher.exe", "os": "win32"}]},
    {"id": "111111111111111111", "name": "Generic", "executables": [{"is_launcher": False, "name": "game.exe", "os": "win32"}]},
    {"id": "222222222222222222", "name": "Wine Explorer", "executables": [{"is_launcher": False, "name": "explorer.exe", "os": "win32"}]},
    {"id": "333333333333333333", "name": "Proton", "third_party_skus": [{"distributor": "steam", "id": "1493710"}]},
    {"id": "../../bad", "name": "Bad id"}, "junk", None,
]
idx = p.build_index(apps)
assert "1145350" in idx["steam"] and "730" in idx["steam"]
assert "1493710" not in idx["steam"], "Steam tools are not games"
assert "launcher.exe" not in idx["exe"], "launchers skipped"
assert "game.exe" not in idx["exe"], "bare generic names skipped"
assert "explorer.exe" not in idx["exe"], "wine helpers skipped"

def proc(pid, argv, exe="", steam="", start=100):
    return {"pid": pid, "argv": argv, "exe": exe, "steam": steam, "start": start}

none = {"apps": [], "ignore": set(), "error": ""}
m = p.detect([proc(1, ["Z:\\games\\Hades II\\Ship\\Hades2.exe"], "/usr/bin/wine64-preloader")], idx, none)
assert [x["name"] for x in m] == ["Hades II"] and m[0]["source"] == "wine"
m = p.detect([proc(1, ["C:\\Other\\hades2.exe"])], idx, none)
assert m == [], "path suffix must match, not just the file name"
m = p.detect([proc(1, ["/x/cs2"], "/x/cs2", "730", 50), proc(2, ["/x/cs2"], "/x/cs2", "730", 40)], idx, none)
assert len(m) == 1 and m[0]["start"] == 40 and m[0]["source"] == "steam", "one entry, earliest start"
m = p.detect([proc(1, ["/x/cs2"], "/x/cs2", "730")], idx, {"apps": [], "ignore": {"<b>cs2</b>"}, "error": ""})
assert m == [], "ignore list by name"

# Config: bad ids and shapes are dropped, default clientId applies.
os.makedirs(tmp + "/conf/omarchy")
with open(p.CONFIG_PATH, "w") as fh:
    json.dump({"clientId": "444444444444444444", "apps": [
        {"process": "nvim", "name": "Neovim", "details": "Editing", "type": 99},
        {"process": "x", "clientId": "$(touch pwned)"},
        {"name": "no matcher"}, "junk"], "ignore": ["Hades II", 5]}, fh)
cfg = p.load_config()
assert len(cfg["apps"]) == 1 and cfg["apps"][0]["clientId"] == "444444444444444444" and cfg["apps"][0]["type"] == 0
assert cfg["ignore"] == {"hades ii"}
m = p.detect([proc(1, ["nvim", "f"], "/usr/bin/nvim", start=5), proc(2, ["/x/cs2"], "/x/cs2", "730")], idx, cfg)
assert [x["name"] for x in m] == ["<b>CS2</b>", "Neovim"], "games outrank custom apps"
assert p.activity_for(m[1]) == {"timestamps": {"start": 5}, "name": "Neovim", "type": 0, "details": "Editing"}
assert p.image_ref("https://neovim.io/logos/neovim-mark-flat.png").startswith("https://")
assert p.image_ref("logo") == "logo"
assert p.image_ref("http://plain.example/x.png") == "" and p.image_ref("javascript:alert(1)") == ""
with open(p.CONFIG_PATH, "w") as fh:
    fh.write("{broken")
assert p.load_config()["error"], "broken config reported, not fatal"

# Fake Discord IPC server.
sock_path = tmp + "/discord-ipc-0"
srv = socket.socket(socket.AF_UNIX); srv.bind(sock_path); srv.listen(4)
seen = []
conns = []
def serve():
    while True:
        try:
            c, _ = srv.accept()
        except OSError:
            return
        def frame():
            h = c.recv(8)
            if len(h) < 8: return None, None
            op, n = struct.unpack("<II", h); b = b""
            while len(b) < n: b += c.recv(n - len(b))
            return op, json.loads(b)
        def send(op, obj):
            d = json.dumps(obj).encode(); c.sendall(struct.pack("<II", op, len(d)) + d)
        op, hs = frame()
        conns.append(c)
        if hs["client_id"] == "1":
            send(2, {"code": 4000, "message": "Invalid Client ID"}); c.close(); continue
        send(3, {"ping": 1})  # client must answer pings
        send(1, {"cmd": "DISPATCH", "evt": "READY", "data": {}})
        while True:
            try:
                op, msg = frame()
            except OSError:
                break
            if op is None or op == 2: break
            seen.append((op, msg))
            if op == 1: send(1, {"cmd": "SET_ACTIVITY", "evt": None, "nonce": msg["nonce"], "data": {}})
        c.close()
threading.Thread(target=serve, daemon=True).start()

ipc = p.DiscordIpc([sock_path])
try:
    ipc.connect("1"); raise SystemExit("FAIL: invalid id accepted")
except p.IpcError as e:
    assert "Invalid Client ID" in str(e)
ipc.connect("1237101681695522867")
ipc.set_activity({"timestamps": {"start": 1}})
assert seen[0][0] == 4, "pong sent"
assert seen[1][1]["cmd"] == "SET_ACTIVITY" and seen[1][1]["args"]["activity"]["timestamps"]["start"] == 1
assert ipc.alive(), "open socket is alive"
ipc.close()
assert not ipc.alive()

# A Discord reload drops the socket: alive() must notice, so the daemon resends.
ipc.connect("1237101681695522867")
for c in list(conns):
    try:
        c.shutdown(socket.SHUT_RDWR); c.close()
    except OSError:
        pass  # already closed
import time as _t; _t.sleep(0.2)
assert not ipc.alive(), "dropped socket detected"
assert not ipc.connected(), "and closed"
srv.close()
print("presence tests: ok")
