.pragma library

// Pure helpers for the Discord presence widget, kept free of QML so tests
// can run them under node. The daemon's output is treated as untrusted.

function clip(value, max) {
  if (value === undefined || value === null) return ""
  var s = String(value).replace(/[\u0000-\u001f\u007f]/g, " ").trim()
  return s.length > max ? s.slice(0, max) : s
}

function oneOf(value, allowed, fallback) {
  return allowed.indexOf(value) >= 0 ? value : fallback
}

function empty() {
  return { discord: "starting", paused: false, activity: null, gameList: "ok",
           games: 0, configError: "", error: "", configPath: "",
           musicPaused: false, music: { state: "idle", track: null } }
}

// Parse one status line from presence.py. Returns null for anything else.
function parse(line) {
  var d
  try { d = JSON.parse(line) } catch (e) { return null }
  if (!d || typeof d !== "object" || d.type !== "status") return null
  var a = d.activity && typeof d.activity === "object" ? d.activity : null
  var start = a ? Number(a.start) : 0
  return {
    discord: oneOf(d.discord, ["ready", "missing"], "missing"),
    paused: d.paused === true,
    activity: a ? {
      appId: /^[0-9]{15,21}$/.test(String(a.appId)) ? String(a.appId) : "",
      name: clip(a.name, 128),
      details: clip(a.details, 128),
      state: clip(a.state, 128),
      source: oneOf(a.source, ["steam", "wine", "linux", "custom"], "custom"),
      start: isFinite(start) && start > 0 ? Math.floor(start) : 0
    } : null,
    gameList: oneOf(d.gameList, ["ok", "fetching", "disabled", "error"], "error"),
    games: Math.max(0, Math.min(1e6, Math.floor(Number(d.games) || 0))),
    configError: clip(d.configError, 160),
    error: clip(d.error, 160),
    configPath: clip(d.configPath, 512),
    musicPaused: d.musicPaused === true,
    music: parseMusic(d.music)
  }
}

function parseMusic(m) {
  var states = ["sharing", "idle", "paused", "off", "noclient", "noconfig", "unreachable", "server", "badresponse", "error"]
  if (!m || typeof m !== "object") return { state: "idle", track: null }
  var t = m.track && typeof m.track === "object" ? m.track : null
  var state = oneOf(m.state, states, "error")
  var num = function(v) { v = Number(v); return isFinite(v) && v > 0 ? Math.floor(v) : 0 }
  return {
    state: state,
    track: t && state === "sharing" ? {
      title: clip(t.title, 128), artist: clip(t.artist, 128), album: clip(t.album, 128),
      player: clip(t.player, 64), start: num(t.start), end: num(t.end)
    } : null
  }
}

// "1:02:03" / "4:05" for an elapsed number of seconds.
function elapsed(seconds) {
  var s = Math.max(0, Math.floor(seconds))
  var h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60
  var pad = function(n) { return n < 10 ? "0" + n : String(n) }
  return h > 0 ? h + ":" + pad(m) + ":" + pad(r) : m + ":" + pad(r)
}

if (typeof module !== "undefined") module.exports = { clip: clip, parse: parse, parseMusic: parseMusic, elapsed: elapsed, empty: empty }
