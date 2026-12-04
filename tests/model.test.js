// node tests/model.test.js
const fs = require("fs"), path = require("path"), assert = require("assert")
const src = fs.readFileSync(path.join(__dirname, "..", "Model.js"), "utf8").replace(/^\.pragma library\s*/, "")
const m = { exports: {} }; new Function("module", src)(m); const M = m.exports

const tracker = '<img src="https://example.invalid/tracker">'
let s = M.parse(JSON.stringify({ type: "status", discord: "ready", paused: false, gameList: "ok", games: 20565,
  activity: { appId: "1237101681695522867", name: tracker, details: "x".repeat(999), source: "wine", start: 1700000000 } }))
assert.strictEqual(s.activity.name, tracker, "markup kept as literal text (sinks are PlainText)")
assert.strictEqual(s.activity.details.length, 128, "details capped")
assert.strictEqual(s.activity.source, "wine")

s = M.parse(JSON.stringify({ type: "status", discord: "<b>", gameList: "nope", games: "NaN",
  activity: { appId: "../../x", name: "a\u0000b", source: "evil", start: -5 } }))
assert.strictEqual(s.discord, "missing")
assert.strictEqual(s.gameList, "error")
assert.strictEqual(s.games, 0)
assert.strictEqual(s.activity.appId, "")
assert.strictEqual(s.activity.name, "a b", "control chars stripped")
assert.strictEqual(s.activity.source, "custom")
assert.strictEqual(s.activity.start, 0)

assert.strictEqual(M.parse("not json"), null)
assert.strictEqual(M.parse('{"type":"other"}'), null)
assert.strictEqual(M.parse('{"type":"status","activity":null}').activity, null)
assert.strictEqual(M.elapsed(65), "1:05")
assert.strictEqual(M.elapsed(3725), "1:02:05")
assert.strictEqual(M.elapsed(-3), "0:00")
s = M.parse(JSON.stringify({ type: "status", musicPaused: true, music: { state: "sharing",
  track: { title: tracker, artist: "A", album: "B", player: "Symfonium", start: 100, end: "x" } } }))
assert.strictEqual(s.musicPaused, true)
assert.strictEqual(s.music.track.title, tracker)
assert.strictEqual(s.music.track.end, 0, "bad end dropped")
assert.strictEqual(M.parse('{"type":"status","music":{"state":"evil","track":{"title":"x"}}}').music.track, null,
  "no track unless sharing")
assert.strictEqual(M.parse('{"type":"status"}').music.state, "idle")
console.log("model tests: ok")
