"""python3 -I tests/leader_test.py — two daemons (one per monitor), one fake Discord.

Only the leader may connect; the follower mirrors it, pauses through it,
and takes over when the leader exits.
"""
import json, os, socket, struct, subprocess, sys, tempfile, threading, time

here = os.path.dirname(os.path.abspath(__file__))
daemon = os.path.join(here, "..", "presence.py")
tmp = tempfile.mkdtemp()
env = dict(os.environ, XDG_RUNTIME_DIR=tmp + "/run", XDG_CONFIG_HOME=tmp + "/conf",
           XDG_CACHE_HOME=tmp + "/cache", XDG_STATE_HOME=tmp + "/state")
for d in ("run", "conf/omarchy"):
    os.makedirs(tmp + "/" + d)
with open(tmp + "/conf/omarchy/discord-presence.json", "w") as fh:
    json.dump({"clientId": "555555555555555555", "apps": [{"process": "sleep", "name": "Sleeping"}]}, fh)
game = subprocess.Popen(["sleep", "1000"])

connections, activities = [], []
srv = socket.socket(socket.AF_UNIX); srv.bind(tmp + "/run/discord-ipc-0"); srv.listen(8)
def handle(c):
    def frame():
        h = c.recv(8)
        if len(h) < 8: return None, None
        op, n = struct.unpack("<II", h); b = b""
        while len(b) < n: b += c.recv(n - len(b))
        return op, json.loads(b)
    def send(op, o):
        d = json.dumps(o).encode(); c.sendall(struct.pack("<II", op, len(d)) + d)
    frame(); connections.append(c); send(1, {"evt": "READY"})
    while True:
        op, m = frame()
        if op is None or op == 2: break
        activities.append(m["args"]["activity"]); send(1, {"evt": None, "nonce": m["nonce"]})
    connections.remove(c)
def serve():
    while True:
        try: c, _ = srv.accept()
        except OSError: return
        threading.Thread(target=handle, args=(c,), daemon=True).start()
threading.Thread(target=serve, daemon=True).start()

def start():
    p = subprocess.Popen([sys.executable, "-I", daemon, "--no-fetch", "--interval", "5"], env=env,
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
    p.lines = []
    threading.Thread(target=lambda: [p.lines.append(json.loads(l)) for l in p.stdout], daemon=True).start()
    return p

def wait(cond, what, secs=8):
    end = time.time() + secs
    while time.time() < end:
        if cond(): return
        time.sleep(0.1)
    raise SystemExit("FAIL: " + what)

def last(p):
    return p.lines[-1] if p.lines else {}

try:
    a = start(); time.sleep(0.5); b = start()
    wait(lambda: (last(a).get("activity") or {}).get("name") == "Sleeping", "leader shares")
    wait(lambda: (last(b).get("activity") or {}).get("name") == "Sleeping", "follower mirrors")
    time.sleep(1.5)
    assert len(connections) == 1, "only one daemon talks to Discord, got %d" % len(connections)

    b.stdin.write("pause\n"); b.stdin.flush()
    wait(lambda: last(b).get("paused") is True and last(b).get("activity") is None, "follower pause instant", 3)
    wait(lambda: not connections, "leader drops presence after a follower pause", 4)
    b.stdin.write("resume\n"); b.stdin.flush()
    wait(lambda: len(connections) == 1, "presence back after resume", 4)

    a.stdin.close(); a.wait(5)
    wait(lambda: len(connections) == 1 and len(activities) >= 3, "follower takes over", 6)
    assert last(b).get("activity", {}).get("name") == "Sleeping"
    b.stdin.close(); b.wait(5)
    wait(lambda: not connections, "presence cleared on exit", 3)
    print("leader tests: ok")
finally:
    for p in (locals().get("a"), locals().get("b")):
        if p and p.poll() is None: p.kill()
    game.kill(); srv.close()
