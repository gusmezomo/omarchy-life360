import QtQuick
import Quickshell
import Quickshell.Hyprland
import Quickshell.Io
import Quickshell.Widgets
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "Logic.js" as Logic

// Where the Life360 circle is. life360d polls the service and writes
// state.json; this widget only reads that file and the profile pictures saved
// beside it. It fetches a picture itself only when there is no saved copy, and
// only while the popup is open.
BarWidget {
  id: root
  moduleName: "gusmezomo.life360"
  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  readonly property string statePath:
    (Quickshell.env("XDG_STATE_HOME") || Quickshell.env("HOME") + "/.local/state") + "/life360/state.json"

  // Parsed state.json, or null when it is missing or unusable.
  property var snapshot: null
  // False until the first read settles, so startup doesn't flash an alert.
  property bool loaded: false
  property real now: Date.now() / 1000
  property bool popupOpen: false

  readonly property var circles: snapshot ? snapshot.circles : []
  readonly property var recent: Logic.recentEvents(snapshot, 5)
  // Assumed on until systemd answers, so startup doesn't flash "off".
  property bool serviceOn: true
  property bool switchFailed: false
  readonly property bool alerting: loaded && serviceOn && (!snapshot || snapshot.status === "auth_error")
  readonly property bool faded: !serviceOn || !!snapshot && (snapshot.status === "rate_limited" || Logic.isStale(snapshot, now))
  readonly property string statusText: !loaded ? ""
    : switchFailed ? strings.t("status.switchFailed")
    : Logic.statusText(snapshot, serviceOn, now, strings.t)
  readonly property string updatedText: Logic.updatedText(snapshot, now, strings.t)

  readonly property bool canRefresh: serviceOn && now >= Logic.refreshAt(snapshot)

  readonly property color fg: Commons.Color.popups.text
  readonly property color fgDim: Util.alpha(fg, 0.65)

  function close() { popupOpen = false }
  function toggle() { popupOpen = !popupOpen }
  function touch() { now = Date.now() / 1000 }
  function refresh() {
    touch()
    if (canRefresh) Util.execArgv(["systemctl", "--user", "reload", "life360d"])
  }
  function checkService() { serviceCheck.running = true }

  // Enabled or disabled as well as started or stopped, so the choice outlives
  // the session.
  function switchService() {
    if (serviceSwitch.running) return
    switchFailed = false
    serviceSwitch.turningOn = !serviceOn
    serviceSwitch.command = ["systemctl", "--user", serviceOn ? "disable" : "enable", "--now", "life360d.service"]
    serviceSwitch.running = true
  }

  Component.onCompleted: checkService()

  onPopupOpenChanged: {
    if (!popupOpen) return
    touch()
    switchFailed = false
    checkService()
    // With no file there may have been no directory to watch either.
    if (!snapshot) stateFile.reload()
  }

  function readState(text) {
    touch()
    snapshot = Logic.parseState(text)
    loaded = true
    staleTimer.schedule()
    refreshTimer.schedule()
    var events = Logic.eventsToNotify(snapshot, {
      notifyArrive: setting("notifyArrive", true),
      notifyLeave: setting("notifyLeave", true),
      notifyDriveEnd: setting("notifyDriveEnd", true)
    })
    for (var i = 0; i < events.length; i++) {
      var photo = Logic.photoOf(snapshot, events[i].memberId)
      Util.execArgv(Logic.eventNotification(events[i], photo, strings.t))
    }
    var low = Logic.lowBatteriesToNotify(snapshot, setting("notifyLowBattery", true))
    for (var j = 0; j < low.length; j++) Util.execArgv(Logic.batteryNotification(low[j], strings.t))
  }

  Translations { id: strings; directory: Qt.resolvedUrl("i18n") }

  FileView {
    id: stateFile
    path: root.statePath
    watchChanges: true
    printErrors: false
    onFileChanged: reload()
    onLoaded: root.readState(text())
    onLoadFailed: root.readState("")
  }

  Process {
    id: serviceCheck
    command: ["systemctl", "--user", "is-active", "life360d.service"]
    stdout: StdioCollector {
      onStreamFinished: root.serviceOn = Logic.isServiceOn(text)
    }
  }

  Process {
    id: serviceSwitch
    property bool turningOn: false
    onExited: function(exitCode) {
      root.switchFailed = exitCode !== 0
      if (exitCode === 0) root.serviceOn = turningOn
      root.broadcast("checkService")
    }
  }

  // Fires once, when the data goes stale: a stopped daemon changes no file, so
  // nothing else would fade the icon.
  Timer {
    id: staleTimer
    function schedule() {
      var wait = Logic.staleAt(root.snapshot) - root.now
      if (wait < 0) { stop(); return }
      interval = Math.min(wait + 1, 86400) * 1000
      restart()
    }
    onTriggered: {
      root.touch()
      root.checkService()
      schedule()
    }
  }

  // Fires once, to give the refresh button back.
  Timer {
    id: refreshTimer
    function schedule() {
      var wait = Logic.refreshAt(root.snapshot) - root.now
      if (wait <= 0) { stop(); return }
      interval = Math.ceil(wait * 1000) + 50
      restart()
    }
    onTriggered: root.touch()
  }

  // Keeps "5 min ago" honest while someone is reading it.
  Timer {
    interval: 30000
    repeat: true
    running: root.popupOpen
    onTriggered: root.touch()
  }

  // --- IPC ---
  // The target routes to one instance, so relay to every monitor's widget and
  // only the one on the focused monitor opens.
  function onFocusedMonitor() {
    var monitor = Hyprland.focusedMonitor
    var window = root.QsWindow.window
    return !monitor || !window || !window.screen || monitor.name === window.screen.name
  }
  function ipcToggle() { if (onFocusedMonitor()) toggle(); else close() }

  IpcHandler {
    target: "gusmezomo.life360"
    function toggle(): void { root.broadcast("ipcToggle") }
  }

  // --- Bar ---
  WidgetButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: "󰍎"
    active: root.alerting
    activeColor: Commons.Color.urgent
    dimmed: root.faded && !root.alerting
    tooltipText: (root.statusText || Logic.fill(strings.t("tooltip.ok"), [root.updatedText]))
      + (root.statusText && root.snapshot ? "\n" + root.updatedText : "")
    // Runs before the button hands its tooltip to the bar.
    onTooltipHoveredChanged: if (tooltipHovered) root.touch()
    onPressed: function(mouseButton) {
      if (mouseButton === Qt.LeftButton) root.toggle()
      else if (mouseButton === Qt.MiddleButton) root.refresh()
    }
  }

  // --- Popup ---
  component Label: Text {
    textFormat: Text.PlainText
    color: root.fg
    font.family: Style.font.family
    font.pixelSize: Style.font.body
    elide: Text.ElideRight
  }

  component MemberRow: Item {
    id: row
    required property var modelData

    width: parent ? parent.width : 0
    height: Math.max(Style.space(44), details.implicitHeight + Style.space(8))

    ClippingRectangle {
      id: avatar
      anchors.left: parent.left
      anchors.leftMargin: Style.space(4)
      anchors.verticalCenter: parent.verticalCenter
      width: Style.space(34)
      height: width
      radius: width / 2
      color: Util.alpha(Commons.Color.accent, 0.25)

      Label {
        anchors.centerIn: parent
        visible: photo.status !== Image.Ready
        text: Logic.initials(row.modelData.name)
        font.bold: true
      }

      // A saved picture is loaded ahead, so it is there when the popup opens.
      // The popup exists on every monitor from startup, so wait for it to be
      // shown before fetching anything.
      SizedImage {
        id: photo
        anchors.fill: parent
        crop: true
        url: row.modelData.photo ? Util.fileUrl(row.modelData.photo)
          : popup.visible ? row.modelData.avatar : ""
      }
    }

    Column {
      id: details
      anchors.left: avatar.right
      anchors.leftMargin: Style.space(10)
      anchors.right: battery.left
      anchors.rightMargin: Style.space(10)
      anchors.verticalCenter: parent.verticalCenter
      spacing: Style.space(2)

      Label {
        width: parent.width
        text: row.modelData.name
        font.bold: true
      }
      Label {
        width: parent.width
        text: Logic.memberStatus(row.modelData, root.now, strings.t)
        // An address with its time rarely fits one line.
        wrapMode: Text.Wrap
        maximumLineCount: 2
        color: root.fgDim
        font.pixelSize: Style.font.bodySmall
      }
      Label {
        width: parent.width
        visible: text !== ""
        text: Logic.noteText(row.modelData, root.now, strings.t)
        wrapMode: Text.Wrap
        maximumLineCount: 2
        color: Commons.Color.warning
        font.pixelSize: Style.font.caption
      }
    }

    Label {
      id: battery
      anchors.right: parent.right
      anchors.rightMargin: Style.space(6)
      anchors.verticalCenter: parent.verticalCenter
      visible: row.modelData.battery !== null
      text: visible
        ? Logic.batteryGlyph(row.modelData.battery, row.modelData.charging) + " " + Commons.I18n.formatNumber(row.modelData.battery) + "%"
        : ""
      color: Logic.isLowBattery(row.modelData) ? Commons.Color.urgent : root.fgDim
      font.pixelSize: Style.font.bodySmall
    }
  }

  PopupCard {
    id: popup
    anchorItem: root
    bar: root.bar
    owner: root
    open: root.popupOpen
    contentWidth: popup.fittedContentWidth(Style.space(340))
    contentHeight: popup.fittedContentHeight(column.implicitHeight)

    // Scrolls only when the circle outgrows the screen.
    Flickable {
      anchors.fill: parent
      contentHeight: column.implicitHeight
      interactive: contentHeight > height
      boundsBehavior: Flickable.StopAtBounds
      clip: true

      Column {
        id: column
        width: parent.width
        spacing: Style.space(10)

        Item {
          width: parent.width
          height: title.implicitHeight

          Label {
            id: title
            anchors.left: parent.left
            anchors.right: updated.left
            anchors.rightMargin: Style.space(10)
            text: root.circles.length === 1 && root.circles[0].name ? root.circles[0].name : strings.t("title")
            font.pixelSize: Style.font.subtitle
            font.bold: true
          }
          Label {
            id: updated
            anchors.right: parent.right
            anchors.baseline: title.baseline
            visible: root.snapshot !== null
            text: root.updatedText
            color: root.fgDim
            font.pixelSize: Style.font.caption
          }
        }

        Rectangle {
          width: parent.width
          height: notice.implicitHeight + Style.space(16)
          visible: root.statusText !== ""
          radius: Style.cornerRadius
          color: Util.alpha(root.alerting ? Commons.Color.urgent : root.fg, 0.12)

          Label {
            id: notice
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.margins: Style.space(8)
            anchors.verticalCenter: parent.verticalCenter
            text: root.statusText
            wrapMode: Text.Wrap
            elide: Text.ElideNone
            font.pixelSize: Style.font.bodySmall
          }
        }

        Repeater {
          model: root.circles

          Column {
            id: section
            required property var modelData
            width: column.width
            spacing: Style.space(2)

            PanelSectionHeader {
              visible: root.circles.length > 1
              width: parent.width
              elide: Text.ElideRight
              foreground: root.fg
              text: section.modelData.name
            }
            Label {
              visible: section.modelData.members.length === 0
              text: strings.t("noMembers")
              color: root.fgDim
              font.pixelSize: Style.font.bodySmall
            }
            Repeater {
              model: section.modelData.members
              MemberRow {}
            }
          }
        }

        PanelSeparator {
          visible: root.recent.length > 0
          foreground: root.fg
        }

        Column {
          width: parent.width
          visible: root.recent.length > 0
          spacing: Style.space(4)

          PanelSectionHeader {
            foreground: root.fg
            text: strings.t("recent")
          }

          Repeater {
            model: root.recent

            Item {
              id: eventRow
              required property var modelData
              width: column.width
              height: what.implicitHeight

              Label {
                id: what
                anchors.left: parent.left
                anchors.right: when.left
                anchors.rightMargin: Style.space(10)
                text: Logic.eventText(eventRow.modelData, strings.t)
                font.pixelSize: Style.font.bodySmall
              }
              Label {
                id: when
                anchors.right: parent.right
                text: Logic.relativeTime(eventRow.modelData.ts, root.now, strings.t)
                color: root.fgDim
                font.pixelSize: Style.font.bodySmall
              }
            }
          }
        }

        Item {
          width: parent.width
          height: Math.max(serviceToggle.implicitHeight, refreshButton.implicitHeight)

          ToggleSwitch {
            id: serviceToggle
            anchors.left: parent.left
            anchors.verticalCenter: parent.verticalCenter
            trackHeight: Style.space(18)
            foreground: root.fg
            checked: serviceSwitch.running ? serviceSwitch.turningOn : root.serviceOn
            busy: serviceSwitch.running
            onToggled: root.switchService()
          }
          Label {
            anchors.left: serviceToggle.right
            anchors.leftMargin: Style.space(4)
            anchors.right: refreshButton.left
            anchors.rightMargin: Style.space(10)
            anchors.verticalCenter: parent.verticalCenter
            text: strings.t("service")
            font.pixelSize: Style.font.bodySmall
          }
          Button {
            id: refreshButton
            anchors.right: parent.right
            anchors.verticalCenter: parent.verticalCenter
            enabled: root.canRefresh
            opacity: enabled ? 1 : 0.4
            iconText: "󰑐"
            text: strings.t("refresh")
            foreground: root.fg
            bordered: true
            fontSize: Style.font.bodySmall
            iconSize: Style.font.bodySmall
            onClicked: root.refresh()
          }
        }
      }
    }
  }
}
