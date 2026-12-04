import QtQuick
import Quickshell
import Quickshell.Io
import qs.Ui
import qs.Commons
import qs.Commons as Commons
import "Model.js" as Model

// Discord Rich Presence for games and apps. Runs presence.py, which spots
// Steam, Proton, Wine and custom apps and tells the local Discord client
// over its IPC socket. Left click opens the popup, middle click pauses.
BarWidget {
  id: root
  moduleName: "ameona.omarpc"

  Commons.Translations { id: strings; directory: Qt.resolvedUrl("i18n") }

  readonly property string pluginDir: decodeURIComponent(String(Qt.resolvedUrl(".")).replace(/^file:\/\//, "")).replace(/\/$/, "")
  readonly property string configPath: (Quickshell.env("XDG_CONFIG_HOME") || ((Quickshell.env("HOME") || "") + "/.config")).replace(/\/$/, "") + "/omarchy/discord-presence.json"

  readonly property bool fetchList: setting("fetchGameList", true) === true
  readonly property int intervalSec: Math.max(5, Math.min(60, Number(setting("interval", 10)) || 10))
  readonly property bool showLabel: setting("showLabel", true) === true
  readonly property bool hideWhenIdle: setting("hideWhenIdle", false) === true
  readonly property real maxLabelWidth: Math.max(60, Math.min(400, Number(setting("maxLabelWidth", 180)) || 180))

  property var status: Model.empty()
  readonly property var activity: status.activity
  readonly property bool sharing: activity !== null && !status.paused
  readonly property var track: status.music.track
  readonly property bool sharingMusic: track !== null && !status.musicPaused
  property bool popupOpen: false
  property real now: Date.now() / 1000
  function close() { popupOpen = false }

  function send(cmd) {
    if (daemon.running) daemon.write(cmd + "\n")
  }

  function setPaused(paused) {
    // Flip locally so the switch throws at once; the daemon confirms.
    var s = Object.assign({}, status)
    s.paused = paused
    status = s
    send(paused ? "pause" : "resume")
  }

  function setMusicPaused(paused) {
    var s = Object.assign({}, status)
    s.musicPaused = paused
    status = s
    send(paused ? "music-pause" : "music-resume")
  }

  function musicText() {
    var st = status.musicPaused ? "paused" : status.music.state
    return strings.t("music." + st)
  }

  function musicProgress() {
    if (!track) return ""
    var pos = Math.max(0, now - track.start)
    var text = track.end > track.start
      ? strings.t("music.progress").arg(Model.elapsed(Math.min(pos, track.end - track.start))).arg(Model.elapsed(track.end - track.start))
      : Model.elapsed(pos)
    return track.player ? strings.t("music.onPlayer").arg(text).arg(track.player) : text
  }

  function statusText() {
    if (status.discord === "starting") return strings.t("status.starting")
    if (status.paused) return strings.t("status.paused")
    if (status.discord === "missing") return strings.t("status.noDiscord")
    if (activity) return strings.t("status.sharing")
    return strings.t("status.idle")
  }

  function sourceText(a) {
    if (!a) return ""
    return strings.t("source." + a.source)
  }

  function listText() {
    switch (status.gameList) {
      case "fetching": return strings.t("list.fetching")
      case "disabled": return strings.t("list.disabled")
      case "error": return strings.t("list.error")
      default: return strings.tn("list.ok", status.games).arg(Commons.I18n.formatNumber(status.games))
    }
  }

  visible: sharing || sharingMusic || !hideWhenIdle
  implicitWidth: visible ? row.implicitWidth + Style.space(14) : 0
  implicitHeight: barSize

  Process {
    id: daemon
    command: ["python3", "-I", root.pluginDir + "/presence.py", "--interval", String(root.intervalSec)]
      .concat(root.fetchList ? [] : ["--no-fetch"])
    running: true
    stdinEnabled: true
    stdout: SplitParser {
      onRead: data => {
        var s = Model.parse(data)
        if (s) root.status = s
      }
    }
    onCommandChanged: if (running) running = false
    onExited: {
      root.status = Model.empty()
      restart.restart()
    }
  }

  // Bring the daemon back after a crash or a settings change, without a hot loop.
  Timer {
    id: restart
    interval: 3000
    onTriggered: daemon.running = true
  }

  Timer {
    interval: 1000
    repeat: true
    running: root.popupOpen && (root.sharing || root.sharingMusic)
    triggeredOnStart: true
    onTriggered: root.now = Date.now() / 1000
  }

  Process {
    id: editProc
    // Paths go in as arguments, never into the script text.
    command: ["sh", "-c",
      "[ -e \"$1\" ] || { mkdir -p \"$(dirname \"$1\")\" && cp \"$2\" \"$1\"; }; exec omarchy-launch-editor \"$1\"",
      "sh", root.configPath, root.pluginDir + "/discord-presence.example.json"]
  }

  Row {
    id: row
    anchors.centerIn: parent
    spacing: Style.space(6)

    Text {
      id: glyph
      textFormat: Text.PlainText
      anchors.verticalCenter: parent.verticalCenter
      text: "󰙯"
      color: root.sharing || root.sharingMusic ? Commons.Color.accent
        : (root.status.discord === "ready" && !root.status.paused ? root.bar.barForeground : Qt.darker(root.bar.barForeground, 1.6))
      font.family: root.bar.fontFamily
      font.pixelSize: Style.font.body
    }

    Text {
      anchors.verticalCenter: parent.verticalCenter
      textFormat: Text.PlainText
      visible: !root.vertical && root.showLabel && (root.sharing || root.sharingMusic)
      width: Math.min(root.maxLabelWidth, implicitWidth)
      elide: Text.ElideRight
      // A game wins the label; otherwise the song.
      text: root.sharing ? root.activity.name : (root.sharingMusic ? "󰝚 " + root.track.title : "")
      color: root.bar.barForeground
      font.family: root.bar.fontFamily
      font.pixelSize: Style.font.body
    }
  }

  MouseArea {
    anchors.fill: parent
    hoverEnabled: true
    cursorShape: Qt.PointingHandCursor
    acceptedButtons: Qt.LeftButton | Qt.MiddleButton
    onClicked: function(mouse) {
      if (mouse.button === Qt.MiddleButton) root.setPaused(!root.status.paused)
      else root.popupOpen = !root.popupOpen
    }
    onEntered: if (root.bar && !root.popupOpen)
      root.bar.showTooltip(root, [
        root.sharing ? strings.t("tooltip.playing").arg(root.activity.name) : root.statusText(),
        root.sharingMusic ? strings.t("tooltip.listening").arg(root.track.title).arg(root.track.artist) : ""
      ].filter(function(x) { return x }).join("\n"))
    onExited: if (root.bar) root.bar.hideTooltip(root)
  }

  PopupCard {
    id: popup
    anchorItem: root
    bar: root.bar
    owner: root
    open: root.popupOpen
    onOpenChanged: if (open) root.send("rescan")
    contentWidth: popup.fittedContentWidth(Style.space(320))
    contentHeight: popup.fittedContentHeight(column.implicitHeight)

    Column {
      id: column
      anchors.fill: parent
      spacing: Style.space(10)

      Row {
        spacing: Style.space(10)
        width: parent.width

        BorderSurface {
          width: Style.space(56)
          height: Style.space(56)
          radius: Style.spacing.labelGap
          color: Style.normalFillFor(root.bar.foreground, Commons.Color.accent)
          borderSpec: Border.controlSpec("normal", root.bar.foreground, Commons.Color.accent)

          Text {
            textFormat: Text.PlainText
            anchors.centerIn: parent
            text: "󰙯"
            color: root.sharing ? Commons.Color.accent : root.bar.foreground
            font.family: root.bar.fontFamily
            font.pixelSize: Style.font.displayLarge
          }
        }

        Column {
          spacing: Style.space(4)
          width: parent.width - Style.space(66)
          anchors.verticalCenter: parent.verticalCenter

          Text {
            textFormat: Text.PlainText
            text: root.sharing ? root.activity.name : root.statusText()
            color: root.bar.foreground
            font.family: root.bar.fontFamily
            font.pixelSize: root.sharing ? Style.font.subtitle : Style.font.bodySmall
            font.bold: root.sharing
            wrapMode: root.sharing ? Text.NoWrap : Text.Wrap
            elide: Text.ElideRight
            width: parent.width
          }

          Text {
            textFormat: Text.PlainText
            visible: text !== ""
            text: root.sharing ? [root.activity.details, root.activity.state].filter(function(x) { return x }).join("  ·  ") : ""
            color: Qt.darker(root.bar.foreground, 1.3)
            font.family: root.bar.fontFamily
            font.pixelSize: Style.font.bodySmall
            elide: Text.ElideRight
            width: parent.width
          }

          Text {
            textFormat: Text.PlainText
            visible: root.sharing
            text: root.sharing
              ? strings.t("panel.elapsed").arg(Model.elapsed(root.now - root.activity.start)).arg(root.sourceText(root.activity))
              : ""
            color: Qt.darker(root.bar.foreground, 1.6)
            font.family: root.bar.fontFamily
            font.pixelSize: Style.font.caption
            elide: Text.ElideRight
            width: parent.width
          }
        }
      }

      PanelSeparator { foreground: root.bar.foreground }

      Item {
        width: parent.width
        height: Math.max(shareLabel.implicitHeight, shareSwitch.implicitHeight)

        Text {
          id: shareLabel
          textFormat: Text.PlainText
          anchors.left: parent.left
          anchors.right: shareSwitch.left
          anchors.rightMargin: Style.space(8)
          anchors.verticalCenter: parent.verticalCenter
          text: strings.t("panel.share")
          color: root.bar.foreground
          font.family: root.bar.fontFamily
          font.pixelSize: Style.font.body
          elide: Text.ElideRight
        }

        ToggleSwitch {
          id: shareSwitch
          anchors.right: parent.right
          anchors.verticalCenter: parent.verticalCenter
          checked: !root.status.paused
          busy: root.status.discord === "starting"
          foreground: root.bar.foreground
          onToggled: root.setPaused(!root.status.paused)
        }
      }

      PanelSeparator { foreground: root.bar.foreground }

      Row {
        width: parent.width
        spacing: Style.space(10)

        Text {
          textFormat: Text.PlainText
          anchors.verticalCenter: parent.verticalCenter
          text: "󰝚"
          color: root.sharingMusic ? Commons.Color.accent : Qt.darker(root.bar.foreground, 1.4)
          font.family: root.bar.fontFamily
          font.pixelSize: Style.font.iconLarge
        }

        Column {
          width: parent.width - Style.space(40)
          spacing: Style.space(2)

          Text {
            textFormat: Text.PlainText
            width: parent.width
            elide: Text.ElideRight
            wrapMode: root.sharingMusic ? Text.NoWrap : Text.Wrap
            text: root.sharingMusic ? root.track.title : root.musicText()
            color: root.bar.foreground
            font.family: root.bar.fontFamily
            font.pixelSize: root.sharingMusic ? Style.font.body : Style.font.bodySmall
            font.bold: root.sharingMusic
          }

          Text {
            textFormat: Text.PlainText
            width: parent.width
            elide: Text.ElideRight
            visible: root.sharingMusic
            text: root.sharingMusic ? [root.track.artist, root.track.album].filter(function(x) { return x }).join("  ·  ") : ""
            color: Qt.darker(root.bar.foreground, 1.3)
            font.family: root.bar.fontFamily
            font.pixelSize: Style.font.bodySmall
          }

          Text {
            textFormat: Text.PlainText
            width: parent.width
            elide: Text.ElideRight
            visible: root.sharingMusic
            text: root.musicProgress()
            color: Qt.darker(root.bar.foreground, 1.6)
            font.family: root.bar.fontFamily
            font.pixelSize: Style.font.caption
          }
        }
      }

      Item {
        width: parent.width
        height: Math.max(musicLabel.implicitHeight, musicSwitch.implicitHeight)

        Text {
          id: musicLabel
          textFormat: Text.PlainText
          anchors.left: parent.left
          anchors.right: musicSwitch.left
          anchors.rightMargin: Style.space(8)
          anchors.verticalCenter: parent.verticalCenter
          text: strings.t("panel.shareMusic")
          color: root.bar.foreground
          font.family: root.bar.fontFamily
          font.pixelSize: Style.font.body
          elide: Text.ElideRight
        }

        ToggleSwitch {
          id: musicSwitch
          anchors.right: parent.right
          anchors.verticalCenter: parent.verticalCenter
          checked: !root.status.musicPaused
          busy: root.status.discord === "starting"
          foreground: root.bar.foreground
          onToggled: root.setMusicPaused(!root.status.musicPaused)
        }
      }

      PanelSeparator { foreground: root.bar.foreground }

      Text {
        textFormat: Text.PlainText
        width: parent.width
        wrapMode: Text.Wrap
        text: root.listText()
        color: Qt.darker(root.bar.foreground, 1.6)
        font.family: root.bar.fontFamily
        font.pixelSize: Style.font.caption
      }

      Text {
        textFormat: Text.PlainText
        width: parent.width
        wrapMode: Text.Wrap
        visible: text !== ""
        text: root.status.configError ? strings.t("panel.configError").arg(root.status.configError) : root.status.error
        color: Commons.Color.urgent
        font.family: root.bar.fontFamily
        font.pixelSize: Style.font.caption
      }

      Row {
        anchors.horizontalCenter: parent.horizontalCenter
        spacing: Style.space(8)

        Button {
          text: strings.t("panel.customApps")
          foreground: root.bar.foreground
          horizontalPadding: Style.spacing.controlPaddingX
          verticalPadding: Style.spacing.controlPaddingY
          onClicked: { root.popupOpen = false; editProc.startDetached() }
        }

        Button {
          text: strings.t("panel.rescan")
          foreground: root.bar.foreground
          horizontalPadding: Style.spacing.controlPaddingX
          verticalPadding: Style.spacing.controlPaddingY
          onClicked: root.send("rescan")
        }
      }
    }
  }
}
