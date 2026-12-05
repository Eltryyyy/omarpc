<p align="center"><img src="assets/banner.png" alt="OmaRPC: Discord Rich Presence for Omarchy" width="760"></p>

# OmaRPC (`ameona.omarpc`)

Discord Rich Presence for games and apps on [Omarchy](https://omarchy.org),
plus a Spotify-style "Listening to Navidrome", with what you're sharing
shown in the bar.

## Install

```sh
omarchy plugin add https://github.com/Eltryyyy/omarpc --enable
```

This clones it into `~/.config/omarchy/plugins/ameona.omarpc/` and puts it
in the bar's left section. Update later with `omarchy plugin update
ameona.omarpc`. Needs the Discord desktop client (native, Flatpak or
Vesktop) and `python3`; nothing else to install.

For "Listening to Navidrome", see [Navidrome](#navidrome-listening-to-navidrome) below.

## How it works

The widget runs `presence.py` (Python stdlib only) and talks to it over
stdin/stdout. Every few seconds it scans your own processes in `/proc`:

1. **Steam games**, native or Proton: Steam puts `SteamAppId` in a game's
   environment, which is matched to the Steam ids in Discord's public list
   of detectable games.
2. **Wine / Proton / Heroic / Lutris** `.exe` paths, matched against the
   executables in that same list (launchers and Wine helpers are skipped).
3. The few **native Linux** entries in the list.
4. **Your own apps** from `~/.config/omarchy/discord-presence.json`.

The best match is sent to the Discord client over its IPC socket
(`$XDG_RUNTIME_DIR/discord-ipc-*`, Flatpak and Vesktop paths too) under the
game's own Discord application id, so Discord shows its real name and icon
with an elapsed timer. Games outrank custom apps; whatever is showing stays
until it quits, so two games don't flap.

## Network

Besides Navidrome and the iTunes art lookups above, the only download is `https://discord.com/api/v9/applications/detectable`
(about 13 MB, capped at 32 MB, 30 s timeout), refreshed at most weekly and
stored as a compact index in `~/.cache/omarchy-discord-presence/`. Turn
it off with the **fetchGameList** setting; then only custom apps work.

## Bar and popup

- Glyph in the accent colour while sharing, dim when paused or Discord is
  closed. The game's name sits beside it (**showLabel**).
- Left click: popup with the activity, elapsed time, a **Share what I'm
  playing** switch, **Custom apps** (opens the config in your editor,
  created from the example if missing) and **Rescan**.
- Middle click: pause / resume games (music has its own switch in the popup). Pausing survives restarts
  (`~/.local/state/omarchy-discord-presence/paused`).

## Navidrome: "Listening to Navidrome"

Like Spotify's presence: a second activity, beside any game, showing the
song, artist, album, album art and a progress bar, for whatever your
Navidrome account is playing on any device. It reads
`~/.config/omarchy/navidrome.env` (shared with `ameona.navidrome`) and polls
`getNowPlaying`. With the OpenSubsonic `playbackReport` extension and a
player that reports, position and pause are exact; otherwise the start is
estimated and the presence clears after the song should have ended.

Setup: make a Discord application named **Navidrome** (its icon is the
fallback art), and put its id in the config:

```json
"navidrome": { "clientId": "123456789012345678", "art": "itunes", "statusDisplay": "name" }
```

- `art`: where the album art comes from. Discord fetches it itself from a
  public URL, so Navidrome's normal cover links (which carry your login
  token) are never used.
  - `auto` (default): iTunes, then your Navidrome server.
  - `itunes`: Apple's public iTunes Search API, by artist + album (US
    store, then JP, then title only).
  - `navidrome`: your own server. Navidrome only makes public cover links
    for shares, so the plugin creates a share for the album that expires in
    two minutes, reads the cover link off its page and deletes the share at
    once. The link outlives the share: it is a signed token naming only that
    album's artwork. Needs `EnableSharing` and an `https` server URL.
  - `none`: always the app icon.

  Results are cached in `~/.cache/omarchy-discord-presence/art.json` (30
  days; misses 1 day; failed lookups retried after 10 minutes), so each
  album is looked up, and shared, at most once a month.
- `statusDisplay`: what the member list shows after "Listening to":
  `name` (Navidrome), `artist`, or `title`.
- `listenButton: true` adds a **Listen on Navidrome** button. It links a
  public share of that one song on your server (stream only, no download)
  that expires after a day; one share per song is reused while it has two
  hours left, and the plugin deletes its own expired shares (description
  "OmaRPC listen link (expires)"). Anyone who sees your presence can play
  the song and sees your server's address. Needs `EnableSharing` and an
  `https` server URL. Discord never shows buttons on your own profile, so
  check from another account. Off by default.
- `enabled: false` turns it off; the popup switch pauses it.

## Custom apps

Custom apps need a Discord application id: make one at
<https://discord.com/developers/applications>. One app (say, "OmaRPC") can
serve every custom app, set once as the top-level `clientId`: each entry's
`name` is what shows after "Playing", whatever the app is called. A
per-entry `clientId` overrides it. `largeImage` takes an `https` image URL
(Discord fetches it) or the key of an art asset uploaded to the app under
Rich Presence → Art Assets.

```json
{
  "clientId": "123456789012345678",
  "apps": [
    { "process": "nvim", "name": "Neovim", "details": "Editing code",
      "largeImage": "https://neovim.io/logos/neovim-mark-flat.png" },
    { "windowClass": "blender", "name": "Blender", "clientId": "234567890123456789",
      "largeImage": "logo", "type": 0 }
  ],
  "ignore": ["Counter-Strike 2"]
}
```

`process` matches the executable's file name; `windowClass` matches any
open Hyprland window (`hyprctl clients`). `type`: 0 Playing, 2 Listening,
3 Watching, 5 Competing. `ignore` takes game names or application ids
that should never be shared. The file reloads on save.

## Limits

- One game-or-app activity at a time (games first), plus Navidrome beside it.

- Games that set their own rich presence through a Windows Discord SDK
  inside Proton need a Wine IPC bridge for their *in-game* details; this
  plugin still shows that they're running.
- Native games that already talk to Discord may show twice; add them to
  `ignore` if so.

## Debugging

```bash
python3 -I presence.py --detect     # what would be shown right now
node tests/model.test.js
python3 -I tests/presence_test.py   # uses a fake Discord socket
python3 -I tests/music_test.py
python3 -I tests/leader_test.py
```
