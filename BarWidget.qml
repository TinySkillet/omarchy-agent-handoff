import QtQuick
import QtQuick.Controls as Controls
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui as Ui

Ui.Panel {
  id: root
  moduleName: "tinyskillet.agent-handoff"
  ipcTarget: moduleName
  implicitWidth: barButton.implicitWidth
  implicitHeight: barButton.implicitHeight

  readonly property color foreground: bar ? bar.foreground : Commons.Color.popups.text
  readonly property color dim: Qt.darker(foreground, 1.55)
  readonly property color surface: Commons.Color.popups.background
  readonly property string family: bar ? bar.fontFamily : Style.font.family
  readonly property string helper: decodeURIComponent(Qt.resolvedUrl("handoff.py").toString().replace(/^file:\/\//, ""))
  readonly property string stateDirectory: (Quickshell.env("XDG_STATE_HOME") || Quickshell.env("HOME") + "/.local/state") + "/omarchy/agent-handoff"
  property var sessions: []
  property var accounts: []
  property var selected: null
  property var preview: null
  property string search: ""
  property bool interruptedOnly: false
  property bool contextExpanded: false
  property string targetAccount: ""
  property string mode: "compact"
  property string message: ""
  property string notice: ""
  property string action: ""
  property bool alerting: false
  property double newestEvent: 0
  property double now: Date.now()
  property double cachedAt: 0
  readonly property bool busy: worker.running
  readonly property bool refreshing: listWorker.running
  readonly property var activeVariant: preview && preview.variants ? preview.variants[mode] || null : null
  readonly property string destination: selected && selected.provider === "claude" ? "codex" : "claude"
  readonly property var destinations: accounts.filter(function(a) { return a.provider === root.destination })
  readonly property var destinationChoice: destinations.find(function(a) { return a.id === root.targetAccount }) || null
  readonly property var filtered: {
    var query = root.search.toLowerCase().trim()
    return root.sessions.filter(function(s) {
      if (root.interruptedOnly && !["rate_limit", "failed", "stopped", "blocked"].includes(s.status)) return false
      return query === "" || [s.title, s.project, s.cwd, s.provider, s.branch].join(" ").toLowerCase().includes(query)
    })
  }

  Translations { id: strings; directory: Qt.resolvedUrl("i18n") }

  function providerName(provider) { return strings.t(provider === "claude" ? "claude" : "codex") }
  function statusName(status) {
    return strings.t(["rate_limit", "working", "blocked", "done", "failed", "stopped"].includes(status) ? status : "unknown")
  }
  function statusColor(status) {
    if (status === "rate_limit" || status === "failed") return Commons.Color.urgent
    if (status === "working") return Commons.Color.accent
    return root.dim
  }
  function age(stamp) {
    var minutes = Math.max(0, Math.floor((root.now - Number(stamp)) / 60000))
    if (!stamp || minutes < 1) return strings.t("now")
    if (minutes < 60) return strings.t("minutes").arg(Commons.I18n.formatNumber(minutes))
    if (minutes < 1440) return strings.t("hours").arg(Commons.I18n.formatNumber(Math.floor(minutes / 60)))
    return strings.t("days").arg(Commons.I18n.formatNumber(Math.floor(minutes / 1440)))
  }
  function statusFor(session) { return root.preview ? root.preview.status : (session ? session.status : "unknown") }
  function execute(operation, args) {
    if (busy) return
    message = ""
    notice = ""
    action = operation
    worker.command = ["/usr/bin/python3", helper, operation].concat(args || [])
    worker.running = true
  }
  function applyList(raw) {
    try {
      var result = JSON.parse(raw)
      if (result.error) { if (root.opened) message = String(result.error); return }
      if (!Array.isArray(result.sessions) || !Array.isArray(result.accounts)) return
      var stamp = Number(result.generatedAt || 0)
      // The process result and watched cache contain the same snapshot.
      if (stamp && stamp <= cachedAt) return
      cachedAt = stamp
      sessions = result.sessions
      accounts = result.accounts
      if (root.opened && !root.selected && result.warnings && result.warnings.length)
        message = result.warnings.join("\n")
    } catch (e) {
      if (root.opened && sessions.length === 0) message = strings.t("readError")
    }
  }
  function refresh(force) {
    now = Date.now()
    if (refreshing || (!force && sessions.length > 0 && now - cachedAt < 30000)) return
    if (!selected) message = ""
    listWorker.running = true
  }
  function selectSession(session) {
    if (busy || !session) return
    selected = session
    preview = null
    contextExpanded = false
    var choice = destinations.find(function(a) { return a.active }) || destinations[0]
    targetAccount = choice ? choice.id : ""
    mode = "compact"
    execute("preview", [session.provider, session.id, session.account])
  }
  function changeMode(value) {
    if (busy || !preview) return
    mode = value
    if (!preview.variants[value]) execute("variant", [preview.key, value])
  }
  function modeLabel(value) {
    var label = value === "full" ? strings.t(root.preview && root.preview.native ? "fullConversation" : "fullContext") : strings.t(value)
    var view = root.preview && root.preview.variants ? root.preview.variants[value] : null
    if (view && !(value === "full" && root.preview.native))
      return strings.t("modeTokens").arg(label).arg(Commons.I18n.formatNumber(view.tokens))
    return label
  }
  function back() {
    if (busy) return
    selected = null
    preview = null
    contextExpanded = false
    message = ""
    notice = ""
    if (panel.loadedContent) panel.loadedContent.forceActiveFocus()
  }
  function onResult(raw) {
    try {
      var result = JSON.parse(raw)
      if (result.error) { message = String(result.error); return }
      if (action === "preview") {
        if (opened && selected) {
          preview = result
          mode = "compact"
        }
      } else if (action === "variant") {
        if (opened && preview) {
          var variants = Object.assign({}, preview.variants)
          variants[result.mode] = result.view
          preview = Object.assign({}, preview, {variants: variants})
        }
      } else if (action === "copy") {
        notice = strings.t("copied")
      } else {
        notice = result.warning || strings.t("launchSuccess")
        if (action === "continue") preview = null
        if (!result.warning) root.close()
      }
    } catch (e) { message = strings.t("readError") }
  }

  Process {
    id: listWorker
    command: ["/usr/bin/python3", root.helper, "list"]
    stdout: StdioCollector { id: listOutput; waitForEnd: true }
    stderr: StdioCollector { waitForEnd: true }
    onExited: root.applyList(listOutput.text)
  }
  Process {
    id: worker
    stdout: StdioCollector { id: output; waitForEnd: true }
    stderr: StdioCollector { waitForEnd: true }
    onExited: root.onResult(output.text)
  }

  // Small private metadata snapshots paint immediately on open. Session and
  // transcript discovery only starts on open/refresh; no idle polling.
  FileView {
    path: root.stateDirectory + "/list-cache.json"
    watchChanges: true
    printErrors: false
    onFileChanged: reload()
    onLoaded: root.applyList(text())
  }
  FileView {
    path: root.stateDirectory + "/events.json"
    watchChanges: true
    printErrors: false
    onFileChanged: reload()
    onLoaded: {
      try {
        var data = JSON.parse(text())
        var newest = Object.keys(data).reduce(function(maximum, key) {
          return Math.max(maximum, Number(data[key].at || 0))
        }, 0)
        if (newest > root.newestEvent && Date.now() - newest < 86400000) root.alerting = true
        if (newest === 0) root.alerting = false
        root.newestEvent = newest
        if (root.opened && !root.selected) root.refresh(true)
      } catch (e) { root.alerting = false }
    }
  }
  onOpenedChanged: {
    if (opened) {
      releaseContent.stop()
      alerting = false
      now = Date.now()
      if (!busy) { selected = null; preview = null; contextExpanded = false; message = ""; notice = "" }
      refresh(false)
    } else {
      releaseContent.restart()
    }
  }
  // Let the shell's exit animation finish, then release the delegates and
  // detail view. Only the compact session cache remains while closed.
  Timer {
    id: releaseContent
    interval: Math.max(1, Style.duration(220))
    onTriggered: if (!root.opened) {
      panel.contentRequested = false
      root.preview = null
      root.selected = null
      root.contextExpanded = false
    }
  }
  Timer { interval: 60000; running: root.opened; repeat: true; onTriggered: root.now = Date.now() }

  Ui.BarIconButton {
    id: barButton
    anchors.fill: parent
    bar: root.bar
    text: "󰓡"
    active: root.alerting
    tooltipText: root.alerting ? strings.t("events") : strings.t("title")
    onPressed: root.toggle()
  }

  component Label: Text {
    textFormat: Text.PlainText
    color: root.foreground
    font.family: root.family
    font.pixelSize: Style.font.body
    wrapMode: Text.Wrap
  }
  component AgentMark: Image {
    property string provider: "claude"
    property real markSize: Style.space(17)
    width: markSize
    height: markSize
    source: Qt.resolvedUrl("assets/" + (provider === "claude" ? "claude.png" : (Util.luminance(root.surface) >= 0.5 ? "codex-light.png" : "codex.png")))
    sourceSize.width: 48
    sourceSize.height: 48
    fillMode: Image.PreserveAspectFit
    cache: true
  }
  component SessionRow: Ui.BorderSurface {
    id: row
    required property var session
    property bool keyboardSelected: false
    height: Style.space(75)
    radius: Style.cornerRadius
    color: hover.containsMouse || keyboardSelected ? Style.hoverFillFor(root.foreground, Commons.Color.accent) : "transparent"
    borderSpec: keyboardSelected ? Border.controlSpec("focus", root.foreground, Commons.Color.accent) : Border.none()
    AgentMark { id: mark; provider: row.session.provider; anchors.left: parent.left; anchors.top: parent.top; anchors.topMargin: Style.space(8) }
    Label {
      id: name
      anchors.left: mark.right
      anchors.leftMargin: Style.space(9)
      anchors.verticalCenter: mark.verticalCenter
      text: root.providerName(row.session.provider)
      font.bold: true
      wrapMode: Text.NoWrap
    }
    Label {
      id: timeLabel
      anchors.right: arrow.left
      anchors.rightMargin: Style.space(8)
      anchors.verticalCenter: mark.verticalCenter
      text: root.age(row.session.updated)
      font.pixelSize: Style.font.caption
      color: root.dim
      wrapMode: Text.NoWrap
    }
    Label {
      id: arrow
      anchors.right: parent.right
      anchors.rightMargin: Style.space(4)
      anchors.verticalCenter: mark.verticalCenter
      text: Commons.I18n.rightToLeft ? "󰅁" : "󰅂"
      font.pixelSize: Style.font.icon
      color: Commons.Color.accent
    }
    Label {
      anchors.left: name.right
      anchors.leftMargin: Style.space(9)
      anchors.right: timeLabel.left
      anchors.rightMargin: Style.space(10)
      anchors.verticalCenter: mark.verticalCenter
      text: row.session.project || ""
      font.pixelSize: Style.font.caption
      color: root.dim
      elide: Text.ElideRight
      wrapMode: Text.NoWrap
    }
    Label {
      id: task
      anchors.left: parent.left
      anchors.right: parent.right
      anchors.top: mark.bottom
      anchors.topMargin: Style.space(5)
      text: row.session.title || ""
      maximumLineCount: 1
      wrapMode: Text.NoWrap
      elide: Text.ElideRight
    }
    Label {
      id: statusLine
      anchors.left: parent.left
      anchors.bottom: divider.top
      anchors.bottomMargin: Style.space(8)
      text: root.statusName(row.session.status)
      font.pixelSize: Style.font.caption
      color: root.statusColor(row.session.status)
      wrapMode: Text.NoWrap
    }
    Label {
      anchors.left: statusLine.right
      anchors.leftMargin: Style.space(12)
      anchors.right: parent.right
      anchors.rightMargin: Style.space(4)
      anchors.verticalCenter: statusLine.verticalCenter
      text: row.session.branch || ""
      font.pixelSize: Style.font.caption
      color: root.dim
      horizontalAlignment: Text.AlignRight
      elide: Text.ElideRight
      wrapMode: Text.NoWrap
    }
    Ui.PanelSeparator { id: divider; anchors.bottom: parent.bottom; width: parent.width; foreground: root.foreground }
    MouseArea {
      id: hover
      anchors.fill: parent
      hoverEnabled: true
      cursorShape: Qt.PointingHandCursor
      enabled: !root.busy
      onClicked: root.selectSession(row.session)
    }
  }

  Component {
    id: indexPage
    Column {
      width: parent.width
      spacing: Style.space(10)
      Ui.TextField {
        width: parent.width
        text: root.search
        placeholderText: strings.t("search")
        font.family: root.family
        onTextEdited: root.search = text
      }
      Row {
        width: parent.width
        spacing: Style.space(8)
        Ui.Button {
          width: (parent.width - parent.spacing) / 2
          text: strings.t("recent")
          active: !root.interruptedOnly
          focusable: true
          onClicked: root.interruptedOnly = false
        }
        Ui.Button {
          width: (parent.width - parent.spacing) / 2
          text: strings.t("interrupted")
          active: root.interruptedOnly
          focusable: true
          onClicked: root.interruptedOnly = true
        }
      }
      Label {
        width: parent.width
        visible: root.filtered.length === 0
        text: root.refreshing ? strings.t("loading") : strings.t("empty")
        color: root.dim
        topPadding: Style.space(8)
        bottomPadding: Style.space(10)
      }
      ListView {
        id: list
        width: parent.width
        height: Math.min(root.filtered.length * Style.space(81), Style.space(405))
        visible: root.filtered.length > 0
        model: root.filtered
        clip: true
        boundsBehavior: Flickable.StopAtBounds
        spacing: Style.space(6)
        cacheBuffer: Style.space(90)
        reuseItems: true
        activeFocusOnTab: true
        keyNavigationEnabled: true
        Keys.onReturnPressed: if (currentIndex >= 0) root.selectSession(root.filtered[currentIndex])
        Keys.onEnterPressed: if (currentIndex >= 0) root.selectSession(root.filtered[currentIndex])
        Controls.ScrollBar.vertical: Controls.ScrollBar { policy: Controls.ScrollBar.AsNeeded }
        delegate: SessionRow {
          required property var modelData
          required property int index
          session: modelData
          width: list.width - Style.space(8)
          keyboardSelected: list.activeFocus && index === list.currentIndex
        }
      }
    }
  }

  Component {
    id: detailPage
    Column {
      width: parent.width
      spacing: Style.space(12)
      Row {
        width: parent.width
        height: Style.space(22)
        spacing: Style.space(8)
        AgentMark { provider: root.selected ? root.selected.provider : "claude" }
        Label { text: root.selected ? root.providerName(root.selected.provider) : ""; font.bold: true; wrapMode: Text.NoWrap }
        Label { text: root.statusName(root.statusFor(root.selected)); color: root.statusColor(root.statusFor(root.selected)); font.pixelSize: Style.font.caption; wrapMode: Text.NoWrap; anchors.verticalCenter: parent.verticalCenter }
      }
      Label { width: parent.width; text: root.selected ? root.selected.title : ""; font.bold: true; maximumLineCount: 2; elide: Text.ElideRight }
      Label { width: parent.width; visible: root.busy && !root.preview; text: strings.t("previewing"); color: root.dim }
      Loader {
        width: parent.width
        active: root.preview !== null
        visible: active
        sourceComponent: Component {
          Column {
            width: parent.width
            spacing: Style.space(10)
            Ui.PanelSectionHeader { text: strings.t("workspace").toUpperCase(); fontFamily: root.family }
            Label { width: parent.width; text: root.preview ? root.preview.cwd : ""; color: root.dim; font.pixelSize: Style.font.caption; maximumLineCount: 2; elide: Text.ElideMiddle }
            Label { width: parent.width; text: root.preview ? root.preview.branch : ""; visible: text !== ""; color: Commons.Color.accent; maximumLineCount: 1; elide: Text.ElideRight }
            Label {
              width: parent.width
              visible: root.preview !== null && root.preview.sourceBranch !== "" && root.preview.sourceBranch !== root.preview.branch
              text: root.preview ? strings.t("sourceBranch").arg(root.preview.sourceBranch) : ""
              font.pixelSize: Style.font.caption
              color: root.dim
              maximumLineCount: 1
              elide: Text.ElideRight
            }
            Label { width: parent.width; text: root.preview ? root.preview.changes || strings.t("clean") : ""; font.pixelSize: Style.font.caption; maximumLineCount: 4; elide: Text.ElideRight }
            Ui.PanelSeparator { foreground: root.foreground }
            Ui.PanelSectionHeader { text: strings.t("latest").toUpperCase(); fontFamily: root.family }
            Label { width: parent.width; text: root.preview ? root.preview.latest || strings.t("noRequest") : ""; maximumLineCount: 5; elide: Text.ElideRight }
            Ui.Button {
              width: parent.width
              text: root.contextExpanded ? strings.t("hideContext") : strings.t("showContext")
              iconText: "󰈙"
              active: true
              focusable: true
              onClicked: root.contextExpanded = !root.contextExpanded
            }
            Loader {
              width: parent.width
              active: root.contextExpanded
              visible: active
              height: active ? Style.space(165) : 0
              sourceComponent: Component {
                Flickable {
                  contentWidth: width
                  contentHeight: document.implicitHeight
                  clip: true
                  boundsBehavior: Flickable.StopAtBounds
                  Controls.ScrollBar.vertical: Controls.ScrollBar { policy: Controls.ScrollBar.AsNeeded }
                  Label { id: document; width: parent.width - Style.space(12); text: root.activeVariant ? root.activeVariant.excerpt : strings.t("previewing"); font.pixelSize: Style.font.caption }
                }
              }
            }
            Ui.PanelSeparator { foreground: root.foreground }
            Ui.PanelSectionHeader { text: strings.t("destination").toUpperCase(); fontFamily: root.family }
            Row {
              width: parent.width
              height: accountDropdown.implicitHeight
              spacing: Style.space(8)
              AgentMark { id: destinationIcon; provider: root.destination; anchors.verticalCenter: parent.verticalCenter }
              Label { id: destinationName; text: root.providerName(root.destination); font.bold: true; wrapMode: Text.NoWrap; anchors.verticalCenter: parent.verticalCenter }
              Ui.Dropdown {
                id: accountDropdown
                width: Math.max(Style.space(90), parent.width - destinationIcon.width - destinationName.width - parent.spacing * 2)
                showLabel: false
                value: root.targetAccount
                options: root.destinations.map(function(a) { return {value: a.id, label: a.label} })
                onChanged: function(value) { root.targetAccount = value }
              }
            }
            Label { visible: root.destinationChoice !== null && root.destinationChoice.signedIn !== true; text: strings.t("notSignedIn"); color: root.dim; font.pixelSize: Style.font.caption }
            Ui.Dropdown {
              width: parent.width
              showLabel: false
              enabled: !root.busy
              options: ["compact", "detailed", "full"].map(function(value) { return {value: value, label: root.modeLabel(value)} })
              value: root.mode
              onChanged: function(value) { root.changeMode(value) }
            }
            Label {
              width: parent.width
              visible: root.busy && root.action === "variant"
              text: strings.t("previewing")
              color: root.dim
              font.pixelSize: Style.font.caption
            }
            Label {
              width: parent.width
              visible: root.activeVariant !== null && root.activeVariant.overBudget
              text: strings.t("budgetExceeded")
              color: root.dim
              font.pixelSize: Style.font.caption
            }
            Label {
              width: parent.width
              visible: root.mode === "full" && root.preview !== null && root.preview.native && root.activeVariant !== null
              text: root.activeVariant ? strings.t("nativeEstimate").arg(Commons.I18n.formatNumber(root.activeVariant.tokens)) : ""
              color: root.dim
              font.pixelSize: Style.font.caption
            }
            Label {
              width: parent.width
              visible: root.preview !== null && ["working", "unknown", "notLoaded"].includes(root.preview.status)
              text: root.preview && root.preview.status === "working" ? strings.t("pause") : strings.t("unknownStatus")
              color: root.preview && root.preview.status === "working" ? Commons.Color.urgent : root.dim
              font.pixelSize: Style.font.caption
            }
            Ui.Button {
              width: parent.width
              text: root.busy && root.action === "continue" ? strings.t("transferring") : strings.t("continue").arg(root.providerName(root.destination))
              iconText: "󰆍"
              active: true
              focusable: true
              enabled: !root.busy && root.destinationChoice !== null && root.preview !== null && root.activeVariant !== null && root.preview.status !== "working"
              onClicked: root.execute("continue", [root.preview.key, root.destination, root.targetAccount, root.mode])
            }
            Row {
              width: parent.width
              spacing: Style.space(8)
              Ui.Button { width: (parent.width - parent.spacing) / 2; text: strings.t("copy"); iconText: "󰆏"; focusable: true; enabled: !root.busy && root.activeVariant !== null; onClicked: root.execute("copy", [root.preview.key, root.mode]) }
              Ui.Button { width: (parent.width - parent.spacing) / 2; text: strings.t("retry"); iconText: "󰑐"; focusable: true; enabled: !root.busy; onClicked: root.selectSession(root.selected) }
            }
          }
        }
      }
      Ui.Button { width: parent.width; text: strings.t("openOriginal"); iconText: "󰆍"; focusable: true; enabled: !root.busy && root.selected !== null; onClicked: root.execute("open", [root.selected.provider, root.selected.id, root.selected.account]) }
    }
  }

  Ui.KeyboardPanel {
    id: panel
    anchorItem: barButton
    owner: root
    bar: root.bar
    open: root.opened
    focusTarget: panel.loadedContent
    contentWidth: panel.fittedContentWidth(Style.space(380))
    contentHeight: panel.fittedContentHeight(panel.loadedContentHeight, Style.space(760))
    content: FocusScope {
      implicitHeight: allContent.implicitHeight
      focus: true
      Keys.onEscapePressed: root.selected ? root.back() : root.close()
      Keys.onPressed: function(event) {
        if (event.key === Qt.Key_F5) { root.refresh(true); event.accepted = true }
      }
      Flickable {
        id: pageScroll
        anchors.fill: parent
        contentWidth: width
        contentHeight: allContent.implicitHeight
        clip: true
        boundsBehavior: Flickable.StopAtBounds
        interactive: contentHeight > height
        Controls.ScrollBar.vertical: Controls.ScrollBar { policy: Controls.ScrollBar.AsNeeded }
        Column {
          id: allContent
          width: pageScroll.width
          spacing: Style.space(12)
          Ui.PanelHero {
            width: parent.width
            title: strings.t("title")
            meta: root.selected ? root.providerName(root.selected.provider) + " → " + root.providerName(root.destination)
              : strings.tn("sessions", root.sessions.length).arg(Commons.I18n.formatNumber(root.sessions.length))
            foreground: root.foreground
            fontFamily: root.family
            iconComponent: Component { Label { text: "󰓡"; font.pixelSize: Style.font.display; color: Commons.Color.accent } }
            trailingControl: Component {
              Ui.HeroButton {
                glyph: root.selected ? "󰁍" : "󰑐"
                tooltip: root.selected ? strings.t("back") : strings.t("refresh")
                fontFamily: root.family
                onClicked: root.selected ? root.back() : root.refresh(true)
              }
            }
          }
          Ui.PanelSeparator { foreground: root.foreground }
          Label { width: parent.width; visible: root.message !== ""; text: root.message; color: Commons.Color.urgent; maximumLineCount: 4; elide: Text.ElideRight }
          Label { width: parent.width; visible: root.notice !== ""; text: root.notice; color: Commons.Color.accent }
          Loader {
            width: parent.width
            sourceComponent: root.selected ? detailPage : indexPage
            onLoaded: pageScroll.contentY = 0
          }
        }
      }
    }
  }
}
