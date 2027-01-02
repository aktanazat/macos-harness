import AgentScreenCore
import AppKit

/// A floating live view of the agents' screen: each window labelled with the agent using it,
/// each agent's arrow, the filterable clickable trail of what agents did beside it, per-window
/// pin/return chips for grabbed windows, unified handoff inbox rows, and Option-click/scroll/type
/// passthrough directly into the Agents display without moving windows.
final class PeekWindow: NSObject, NSWindowDelegate {
  /// Event userData tag (`AGPT`) marking synthetic passthrough events so PointerReturn skips warp.
  static let passthroughUserData: Int64 = 0x4147_5054

  private var panel: NSPanel?
  private let picture = PeekView()
  private let trailFilterBar = NSStackView()
  private let trailList = TrailListView()
  private let trailScroll = NSScrollView()
  private let bottomBar = NSStackView()
  private let promptRows = NSStackView()
  private let stream = LiveStream()
  private let browsers = BrowserColumn()
  private let browserScroll = NSScrollView()
  private var names = WindowNames()
  private var arrowNames: Set<String> = []
  private var motionTimer: Timer?
  private var highlightTimer: Timer?
  private var trailDirty = false
  private var activeFilter: TrailFilter = .all
  private var passthroughPid: pid_t?

  var isOpen: Bool { panel?.isVisible == true }

  func toggle() {
    if isOpen {
      panel?.close()
    } else {
      show()
    }
  }

  func show() {
    let panel = self.panel ?? makePanel()
    self.panel = panel
    panel.orderFrontRegardless()
    if !CGPreflightScreenCaptureAccess() {
      CGRequestScreenCaptureAccess()
    }
    startCapture()
    Browsers.peek(open: true)
    refreshTrail()
    refreshGrabs()
    browsersChanged()
    popupsChanged()
  }

  func windowWillClose(_ notification: Notification) {
    stream.stop()
    Browsers.peek(open: false)
    motionTimer?.invalidate()
    motionTimer = nil
    highlightTimer?.invalidate()
    highlightTimer = nil
    passthroughPid = nil
  }

  /// Nothing is captured while the panel is fully covered or on another Space.
  func windowDidChangeOcclusionState(_ notification: Notification) {
    guard let panel else { return }
    if panel.occlusionState.contains(.visible) {
      if !stream.running { startCapture() }
    } else {
      stream.stop()
    }
  }

  func windowDidEndLiveResize(_ notification: Notification) {
    stream.resize(view: picture.pixelSize)
  }

  /// The capture pace follows the battery: slower while saving power.
  func paceChanged() {
    stream.pace(fps: Power.peekFramesPerSecond(saving: Battery.saving))
  }

  private func startCapture() {
    guard isOpen else { return }
    stream.start(view: picture.pixelSize, fps: Power.peekFramesPerSecond(saving: Battery.saving))
  }

  /// New activity: redraw arrows (smoothly while one moves) and, at most four times a
  /// second, the trail.
  func activityChanged() {
    guard isOpen else { return }
    names.stale = true
    picture.marksChanged()
    let arrows = Set(Activity.pointers.keys)
    if !arrows.isSubset(of: arrowNames) { stream.refreshExclusions() }
    arrowNames = arrows
    if motionTimer == nil, Activity.prunePointers(at: Date()) {
      let t = Timer(timeInterval: 1.0 / 30, repeats: true) { [weak self] timer in
        guard let self else { return timer.invalidate() }
        self.picture.marksChanged()
        if !Activity.prunePointers(at: Date()) {
          timer.invalidate()
          self.motionTimer = nil
        }
      }
      RunLoop.main.add(t, forMode: .common)
      motionTimer = t
    }
    guard !trailDirty else { return }
    trailDirty = true
    DispatchQueue.main.asyncAfter(deadline: .now() + 0.25) { [weak self] in
      self?.trailDirty = false
      self?.refreshTrail()
    }
  }

  /// Unified handoff inbox under the picture: macOS system pop-ups, browser handoffs, and
  /// Rex waiting agents, each with one direct action button.
  func popupsChanged() {
    guard isOpen else { return }
    promptRows.arrangedSubviews.forEach { $0.removeFromSuperview() }
    for popup in Popups.flagged {
      let label = NSTextField(labelWithString: Menu.promptTitle(popup))
      label.font = .systemFont(ofSize: 12, weight: .medium)
      label.textColor = .systemOrange
      label.lineBreakMode = .byTruncatingTail
      label.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
      let button = PromptButton(title: "Bring Here", target: self, action: #selector(showPrompt(_:)))
      button.bezelStyle = .rounded
      button.controlSize = .small
      button.popup = popup
      let row = NSStackView(views: [label, NSView(), button])
      row.orientation = .horizontal
      promptRows.addArrangedSubview(row)
    }
    for handoff in Browsers.handoffs {
      let label = NSTextField(labelWithString: handoff.displayTitle)
      label.font = .systemFont(ofSize: 12, weight: .medium)
      label.textColor = .systemOrange
      label.lineBreakMode = .byTruncatingTail
      label.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
      let button = HandoffButton(title: "Open", target: self, action: #selector(openBrowserHandoff(_:)))
      button.bezelStyle = .rounded
      button.controlSize = .small
      button.browserHandoff = handoff
      let row = NSStackView(views: [label, NSView(), button])
      row.orientation = .horizontal
      promptRows.addArrangedSubview(row)
    }
    for rex in Browsers.rexHandoffs {
      let label = NSTextField(labelWithString: rex.displayTitle)
      label.font = .systemFont(ofSize: 12, weight: .medium)
      label.textColor = .controlAccentColor
      label.lineBreakMode = .byTruncatingTail
      label.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
      let button = HandoffButton(title: "Open in Rex", target: self, action: #selector(openRexHandoff(_:)))
      button.bezelStyle = .rounded
      button.controlSize = .small
      button.rexHandoff = rex
      let row = NSStackView(views: [label, NSView(), button])
      row.orientation = .horizontal
      promptRows.addArrangedSubview(row)
    }
    promptRows.isHidden = promptRows.arrangedSubviews.isEmpty
    picture.marksChanged()
  }

  @objc private func showPrompt(_ sender: PromptButton) {
    if let popup = sender.popup { Popups.show(popup) }
  }

  @objc private func openBrowserHandoff(_ sender: HandoffButton) {
    guard let h = sender.browserHandoff else { return }
    if let pid = h.pid, pid > 0, kill(pid, 0) == 0 {
      Menu.bringForward(pid)
    } else if let page = Browsers.page(h.port) {
      NSWorkspace.shared.open(page)
    }
  }

  @objc private func openRexHandoff(_ sender: HandoffButton) {
    guard let r = sender.rexHandoff else { return }
    Browsers.openRexTarget(sessionId: r.sessionId, blockId: r.blockId, label: r.label)
  }

  /// Browser agents beside the Mac screen; the column goes when none is active.
  func browsersChanged() {
    guard isOpen else { return }
    browsers.cards = Browsers.cards
    let hide = Browsers.cards.isEmpty
    browserScroll.isHidden = hide
  }

  /// Per-window Pin/Return chips for grabbed windows; pinned windows skip auto-return.
  func refreshGrabs() {
    bottomBar.arrangedSubviews.forEach { $0.removeFromSuperview() }
    let grabs = Grabs.book.grabs
    bottomBar.isHidden = grabs.isEmpty
    guard !grabs.isEmpty else { return }
    for g in grabs {
      let appName = NSRunningApplication(processIdentifier: g.pid)?.localizedName ?? "Window \(g.windowID)"
      let pinned = Grabs.isPinned(g.windowID)
      let nameLabel = NSTextField(labelWithString: appName)
      nameLabel.font = .systemFont(ofSize: 11, weight: .medium)
      nameLabel.lineBreakMode = .byTruncatingTail
      let pinBtn = GrabChipButton(title: pinned ? "Pinned" : "Pin", target: self, action: #selector(togglePinClicked(_:)))
      pinBtn.bezelStyle = .rounded
      pinBtn.controlSize = .small
      pinBtn.windowID = g.windowID
      pinBtn.contentTintColor = pinned ? .controlAccentColor : nil
      let retBtn = GrabChipButton(title: "Return", target: self, action: #selector(returnOneClicked(_:)))
      retBtn.bezelStyle = .rounded
      retBtn.controlSize = .small
      retBtn.windowID = g.windowID
      let chip = NSStackView(views: [nameLabel, pinBtn, retBtn])
      chip.orientation = .horizontal
      chip.spacing = 4
      bottomBar.addArrangedSubview(chip)
    }
    bottomBar.addArrangedSubview(NSView())
    if grabs.count > 1 {
      let allBtn = NSButton(title: "Return All", target: self, action: #selector(sendBackClicked))
      allBtn.bezelStyle = .rounded
      allBtn.controlSize = .small
      bottomBar.addArrangedSubview(allBtn)
    }
  }

  @objc private func togglePinClicked(_ sender: GrabChipButton) {
    Grabs.togglePin(sender.windowID)
    refreshGrabs()
  }

  @objc private func returnOneClicked(_ sender: GrabChipButton) {
    Grabs.sendBack(sender.windowID)
  }

  private func makePanel() -> NSPanel {
    let p = NSPanel(contentRect: NSRect(x: 0, y: 0, width: 1200, height: 440),
                    styleMask: [.titled, .closable, .resizable, .utilityWindow, .nonactivatingPanel],
                    backing: .buffered, defer: false)
    p.title = "Agents' Screen"
    p.level = .floating
    p.isReleasedWhenClosed = false
    p.hidesOnDeactivate = false
    p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
    p.minSize = NSSize(width: 560, height: 260)
    p.delegate = self

    picture.onClick = { [weak self] point in
      self?.passthroughPid = nil
      if let popup = Popups.flagged.first(where: { Popups.frames[$0.windowID]?.contains(point) == true }) {
        return Popups.show(popup)
      }
      Grabs.grab(at: point)
    }
    picture.onPassthroughClick = { [weak self] point, rightButton in
      self?.sendPassthroughClick(at: point, rightButton: rightButton)
    }
    picture.onPassthroughScroll = { [weak self] point, dx, dy in
      self?.sendPassthroughScroll(at: point, deltaX: dx, deltaY: dy)
    }
    picture.onPassthroughKey = { [weak self] event in
      self?.sendPassthroughKey(event) ?? false
    }
    picture.onResize = { [weak self] pixels in
      guard let self, self.panel?.inLiveResize != true else { return }
      self.stream.resize(view: pixels)
    }
    stream.onFrame = { [weak self] frame in
      guard let self else { return }
      self.picture.show(frame, windows: self.labels(on: frame.display))
    }
    stream.onStatus = { [weak self] status in
      self?.picture.status = Self.words(status)
      if status == .noDisplay { self?.picture.clear() }
    }
    picture.toolTip = "Click to bring window here; Option-click, scroll, or type to interact in place"
    bottomBar.orientation = .horizontal
    bottomBar.spacing = 10
    bottomBar.edgeInsets = NSEdgeInsets(top: 4, left: 8, bottom: 6, right: 8)
    bottomBar.isHidden = true

    promptRows.orientation = .vertical
    promptRows.alignment = .leading
    promptRows.spacing = 4
    promptRows.edgeInsets = NSEdgeInsets(top: 6, left: 8, bottom: 0, right: 8)
    promptRows.isHidden = true
    let mac = NSStackView(views: [picture, promptRows, bottomBar])
    mac.orientation = .vertical
    mac.spacing = 0
    picture.setContentHuggingPriority(.defaultLow, for: .vertical)

    trailFilterBar.orientation = .horizontal
    trailFilterBar.spacing = 4
    trailFilterBar.edgeInsets = NSEdgeInsets(top: 6, left: 6, bottom: 4, right: 6)

    trailList.autoresizingMask = [.width]
    trailList.onSelect = { [weak self] entry in
      self?.handleTrailClick(entry)
    }
    trailScroll.documentView = trailList
    trailScroll.hasVerticalScroller = true
    trailScroll.drawsBackground = false

    let trailPane = NSStackView(views: [trailFilterBar, trailScroll])
    trailPane.orientation = .vertical
    trailPane.spacing = 0
    trailScroll.setContentHuggingPriority(.defaultLow, for: .vertical)

    browserScroll.documentView = browsers
    browserScroll.hasVerticalScroller = true
    browserScroll.drawsBackground = false
    browserScroll.isHidden = true
    browserScroll.widthAnchor.constraint(equalToConstant: 230).isActive = true
    browsers.autoresizingMask = [.width]
    browsers.onClick = { port in
      if let page = Browsers.page(port) { NSWorkspace.shared.open(page) }
    }
    browsers.onOpenRex = { card in
      Browsers.openInRex(owner: card.owner, label: card.rex)
    }
    // A stack drops a hidden view from its layout, so the column takes its room from the
    // picture only while browser agents are active.
    let left = NSStackView(views: [mac, browserScroll])
    left.orientation = .horizontal
    left.spacing = 0
    left.alignment = .height

    // Panes sized by frame: the trail starts 290 wide and the picture takes the rest and
    // any later growth. Arranged subviews split the width evenly and ignored setPosition.
    let split = NSSplitView(frame: NSRect(x: 0, y: 0, width: 1200, height: 440))
    split.isVertical = true
    split.dividerStyle = .thin
    left.frame = NSRect(x: 0, y: 0, width: 1200 - 290 - split.dividerThickness, height: 440)
    trailPane.frame = NSRect(x: left.frame.maxX + split.dividerThickness, y: 0, width: 290, height: 440)
    split.addSubview(left)
    split.addSubview(trailPane)
    split.setHoldingPriority(.defaultLow, forSubviewAt: 0)
    split.setHoldingPriority(.defaultHigh, forSubviewAt: 1)
    p.contentView = split
    if let screen = NSScreen.main?.visibleFrame {
      p.setFrameTopLeftPoint(NSPoint(x: screen.maxX - 1220, y: screen.maxY - 20))
    }
    return p
  }

  // MARK: Option-click / Option-scroll / Option-type passthrough

  private func sendPassthroughClick(at point: CGPoint, rightButton: Bool) {
    if let hit = windowsOnAgentDisplays(onScreenOnly: true).first(where: { $0.frame.contains(point) }) {
      passthroughPid = hit.pid
      Battery.resume(hit.pid)
      highlightWindow(windowID: hit.id, appPid: hit.pid)
    }
    guard let src = CGEventSource(stateID: .hidSystemState) else { return }
    src.userData = Self.passthroughUserData
    let downType: CGEventType = rightButton ? .rightMouseDown : .leftMouseDown
    let upType: CGEventType = rightButton ? .rightMouseUp : .leftMouseUp
    let btn: CGMouseButton = rightButton ? .right : .left
    let saved = CGEvent(source: nil)?.location
    if let down = CGEvent(mouseEventSource: src, mouseType: downType, mouseCursorPosition: point, mouseButton: btn),
       let up = CGEvent(mouseEventSource: src, mouseType: upType, mouseCursorPosition: point, mouseButton: btn) {
      down.setIntegerValueField(.eventSourceUserData, value: Self.passthroughUserData)
      up.setIntegerValueField(.eventSourceUserData, value: Self.passthroughUserData)
      down.post(tap: .cghidEventTap)
      up.post(tap: .cghidEventTap)
    }
    if let saved {
      CGWarpMouseCursorPosition(saved)
      CGAssociateMouseAndMouseCursorPosition(1)
    }
  }

  private func sendPassthroughScroll(at point: CGPoint, deltaX: Int32, deltaY: Int32) {
    guard let src = CGEventSource(stateID: .hidSystemState) else { return }
    src.userData = Self.passthroughUserData
    let saved = CGEvent(source: nil)?.location
    CGWarpMouseCursorPosition(point)
    if let scroll = CGEvent(scrollWheelEvent2Source: src, units: .pixel, wheelCount: 2, wheel1: deltaY, wheel2: deltaX, wheel3: 0) {
      scroll.location = point
      scroll.setIntegerValueField(.eventSourceUserData, value: Self.passthroughUserData)
      scroll.post(tap: .cghidEventTap)
    }
    if let saved {
      CGWarpMouseCursorPosition(saved)
      CGAssociateMouseAndMouseCursorPosition(1)
    }
  }

  private func sendPassthroughKey(_ event: NSEvent) -> Bool {
    guard let pid = passthroughPid, kill(pid, 0) == 0 else { return false }
    if event.keyCode == 53 { // Escape ends passthrough typing
      passthroughPid = nil
      return true
    }
    guard let src = CGEventSource(stateID: .privateState) else { return false }
    src.userData = Self.passthroughUserData
    guard let down = CGEvent(keyboardEventSource: src, virtualKey: event.keyCode, keyDown: true),
          let up = CGEvent(keyboardEventSource: src, virtualKey: event.keyCode, keyDown: false) else { return false }
    let flags = CGEventFlags(rawValue: UInt64(event.modifierFlags.intersection([.shift, .control, .command]).rawValue))
    down.flags = flags
    up.flags = flags
    down.setIntegerValueField(.eventSourceUserData, value: Self.passthroughUserData)
    up.setIntegerValueField(.eventSourceUserData, value: Self.passthroughUserData)
    down.postToPid(pid)
    up.postToPid(pid)
    return true
  }

  private func highlightWindow(windowID: UInt32?, appPid: pid_t?) {
    picture.highlightedWindowID = windowID
    picture.highlightedAppPid = appPid
    picture.marksChanged()
    highlightTimer?.invalidate()
    highlightTimer = Timer.scheduledTimer(withTimeInterval: 2.5, repeats: false) { [weak self] _ in
      self?.picture.highlightedWindowID = nil
      self?.picture.highlightedAppPid = nil
      self?.picture.marksChanged()
    }
  }

  private func handleTrailClick(_ entry: TrailEntry) {
    if entry.windowID != nil || entry.appPid != nil {
      highlightWindow(windowID: entry.windowID, appPid: entry.appPid)
      return
    }
    Browsers.openInRex(owner: entry.senderPid > 0 ? entry.senderPid : nil, label: entry.agent)
  }

  /// What the picture says when it is not live; nil while it is.
  private static func words(_ status: LiveStream.Status) -> String? {
    switch status {
    case .live: return nil
    case .starting: return "Starting the live view"
    case .noDisplay: return "The Agents display is off"
    case .noPermission: return "Allow Screen Recording for agent-screen, then reopen"
    case .restarting(let why): return "The live view stopped (\(why)). Restarting."
    }
  }

  @objc private func sendBackClicked() {
    Grabs.sendAllBack()
  }

  @objc private func selectFilter(_ sender: FilterButton) {
    activeFilter = sender.filter
    refreshTrail()
  }

  private func rebuildFilterBar() {
    trailFilterBar.arrangedSubviews.forEach { $0.removeFromSuperview() }
    var filters: [(String, TrailFilter)] = [("All", .all)]
    for agent in Activity.trail.activeAgents.prefix(4) {
      filters.append((Labels.displayName(agent), .agent(agent)))
    }
    filters.append(("Errors", .errors))
    for (title, filter) in filters {
      let btn = FilterButton(title: title, target: self, action: #selector(selectFilter(_:)))
      btn.filter = filter
      btn.bezelStyle = .recessed
      btn.controlSize = .small
      btn.setButtonType(.pushOnPushOff)
      btn.state = (filter == activeFilter) ? .on : .off
      trailFilterBar.addArrangedSubview(btn)
    }
  }

  private func refreshTrail() {
    guard isOpen else { return }
    rebuildFilterBar()
    trailList.entries = Activity.trail.entries(matching: activeFilter)
  }

  /// A label for each window on the display as the frame showing it arrived. Window frames are
  /// read for every frame, so labels sit on the windows the frame shows; who uses each window
  /// is re-read once a second or after new activity.
  private func labels(on display: CGRect) -> [PeekView.Label] {
    let now = Date()
    if names.stale || now.timeIntervalSince(names.readAt) >= 1 { names.read(at: now) }
    let windows = serverWindows([.optionOnScreenOnly, .excludeDesktopElements]).filter { w in
      w.layer == 0 && display.contains(CGPoint(x: w.frame.midX, y: w.frame.midY))
    }
    let labels = windows.reversed().compactMap { w -> PeekView.Label? in
      guard w.frame.width >= 160, w.frame.height >= 100 else { return nil }
      let name = names.name(of: w)
      return PeekView.Label(windowID: w.id, appPid: w.pid, frame: w.frame, text: name.map(Labels.displayName) ?? w.owner,
                            agent: name, needsUser: Labels.needsUser(title: w.title), title: w.title)
    }
    // System pop-ups sit above every app window.
    let prompts = Popups.flagged.compactMap { p -> PeekView.Label? in
      guard let frame = Popups.frames[p.windowID], display.contains(CGPoint(x: frame.midX, y: frame.midY)) else { return nil }
      return PeekView.Label(windowID: p.windowID, appPid: p.pid, frame: frame, text: SystemPrompts.kind(owner: p.owner),
                            agent: nil, needsUser: true, title: p.title)
    }
    return labels + prompts
  }
}

private final class PromptButton: NSButton {
  var popup: Popup?
}

private final class HandoffButton: NSButton {
  var browserHandoff: BrowserHandoff?
  var rexHandoff: RexHandoff?
}

private final class GrabChipButton: NSButton {
  var windowID: CGWindowID = 0
}

private final class FilterButton: NSButton {
  var filter: TrailFilter = .all
}

/// Clickable activity trail rows with hover highlight and disclosure cue.
private final class TrailListView: NSView {
  var entries: [TrailEntry] = [] {
    didSet { relayout() }
  }
  var onSelect: (TrailEntry) -> Void = { _ in }

  private var rowRects: [CGRect] = []
  private var hoveredIndex: Int?
  private static let timeFormatter: DateFormatter = {
    let f = DateFormatter()
    f.dateFormat = "HH:mm:ss"
    return f
  }()

  override var isFlipped: Bool { true }

  override func setFrameSize(_ size: NSSize) {
    let widened = size.width != frame.width
    super.setFrameSize(size)
    if widened { relayout() }
  }

  override func updateTrackingAreas() {
    super.updateTrackingAreas()
    trackingAreas.forEach(removeTrackingArea)
    addTrackingArea(NSTrackingArea(rect: bounds, options: [.mouseMoved, .mouseEnteredAndExited, .activeAlways, .inVisibleRect],
                                   owner: self))
  }

  override func resetCursorRects() {
    super.resetCursorRects()
    for r in rowRects { addCursorRect(r, cursor: .pointingHand) }
  }

  private func relayout() {
    let width = max((superview?.bounds.width ?? bounds.width) - 12, 80)
    var rects: [CGRect] = []
    var y: CGFloat = 6
    let bodyAttrs: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: 12)]
    for e in entries {
      let bodyH = ceil(NSAttributedString(string: e.text, attributes: bodyAttrs)
        .boundingRect(with: CGSize(width: width - 22, height: 80), options: .usesLineFragmentOrigin).height)
      let rowH = 16 + bodyH + 12
      rects.append(CGRect(x: 6, y: y, width: width, height: rowH))
      y += rowH + 4
    }
    rowRects = rects
    if let h = hoveredIndex, h >= entries.count { hoveredIndex = nil }
    setFrameSize(NSSize(width: superview?.bounds.width ?? bounds.width, height: max(y + 8, superview?.bounds.height ?? 0)))
    window?.invalidateCursorRects(for: self)
    needsDisplay = true
  }

  override func draw(_ dirtyRect: NSRect) {
    if entries.isEmpty {
      let empty = NSAttributedString(string: "No activity.", attributes: [
        .font: NSFont.systemFont(ofSize: 11),
        .foregroundColor: NSColor.secondaryLabelColor,
      ])
      empty.draw(at: CGPoint(x: 10, y: 10))
      return
    }
    for (i, (e, rect)) in zip(entries, rowRects).enumerated() {
      guard rect.intersects(dirtyRect) else { continue }
      if hoveredIndex == i {
        NSColor.labelColor.withAlphaComponent(0.06).setFill()
        NSBezierPath(roundedRect: rect, xRadius: 6, yRadius: 6).fill()
      }
      let agentAttrs: [NSAttributedString.Key: Any] = [
        .font: NSFont.systemFont(ofSize: 11, weight: .semibold),
        .foregroundColor: agentColor(e.agent),
      ]
      let timeText = Self.timeFormatter.string(from: e.time) + (e.count > 1 ? " ×\(e.count)" : "")
      let timeAttrs: [NSAttributedString.Key: Any] = [
        .font: NSFont.monospacedDigitSystemFont(ofSize: 10, weight: .regular),
        .foregroundColor: NSColor.secondaryLabelColor,
      ]
      let nameStr = NSAttributedString(string: Labels.displayName(e.agent), attributes: agentAttrs)
      nameStr.draw(at: CGPoint(x: rect.minX + 6, y: rect.minY + 4))
      let timeStr = NSAttributedString(string: timeText, attributes: timeAttrs)
      timeStr.draw(at: CGPoint(x: rect.maxX - timeStr.size().width - 18, y: rect.minY + 5))
      let chevron = NSAttributedString(string: "›", attributes: [
        .font: NSFont.systemFont(ofSize: 13, weight: .medium),
        .foregroundColor: hoveredIndex == i ? NSColor.secondaryLabelColor : NSColor.tertiaryLabelColor,
      ])
      chevron.draw(at: CGPoint(x: rect.maxX - 12, y: rect.minY + 3))
      let bodyColor: NSColor = (e.failed || e.text.hasPrefix("tried: ")) ? .systemRed : .labelColor
      NSAttributedString(string: e.text, attributes: [
        .font: NSFont.systemFont(ofSize: 12),
        .foregroundColor: bodyColor,
      ]).draw(with: CGRect(x: rect.minX + 6, y: rect.minY + 20, width: rect.width - 20, height: rect.height - 24),
              options: [.usesLineFragmentOrigin, .truncatesLastVisibleLine])
    }
  }

  override func mouseMoved(with event: NSEvent) {
    let p = convert(event.locationInWindow, from: nil)
    let next = rowRects.firstIndex { $0.contains(p) }
    if next != hoveredIndex {
      hoveredIndex = next
      needsDisplay = true
    }
  }

  override func mouseExited(with event: NSEvent) {
    if hoveredIndex != nil {
      hoveredIndex = nil
      needsDisplay = true
    }
  }

  override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

  override func mouseDown(with event: NSEvent) {
    let p = convert(event.locationInWindow, from: nil)
    guard let i = rowRects.firstIndex(where: { $0.contains(p) }), entries.indices.contains(i) else { return }
    onSelect(entries[i])
  }
}

/// Who uses each window on the agents' screen: the agent that last acted on its app, else the
/// agents that claimed it, else for a Safari helper window the agent its title names.
struct WindowNames {
  private var claims: [Claim] = []
  private var actors: [pid_t: String] = [:]
  private(set) var readAt = Date.distantPast
  var stale = true

  mutating func read(at now: Date) {
    claims = Claims.all()
    actors = [:]
    let recent = now.addingTimeInterval(-600)
    for e in Activity.trail.entries.reversed() where e.time > recent {
      if let app = e.appPid { actors[app] = e.agent }
    }
    readAt = now
    stale = false
  }

  func name(of w: ServerWindow) -> String? {
    if let actor = actors[w.pid] { return actor }
    if w.owner == "Safari" {
      let owner = Labels.safariOwner(title: w.title)
      return owner.agentPid.map { kill($0, 0) == 0 ? Activity.sessionName($0) : "agent \($0)" } ?? owner.group
    }
    guard let claim = claims.first(where: { $0.pid == w.pid && ($0.wholeApp || $0.windows.contains(w.id)) }) else {
      return nil
    }
    let owners = claim.owners.filter { kill($0, 0) == 0 }.sorted().map(Activity.sessionName)
    return owners.isEmpty ? "agent" : owners.joined(separator: ", ")
  }
}

func agentColor(_ name: String) -> NSColor {
  let c = Labels.color(of: name)
  return NSColor(srgbRed: c.red, green: c.green, blue: c.blue, alpha: 1)
}

/// Each active browser agent: its page when the harness has a picture of it, its name, its
/// last call and, when not simply working, its state. A click opens the harness's agents page;
/// agents running in Rex also offer a one-click jump to their Rex tab.
final class BrowserColumn: NSView {
  private struct Layout {
    let cardRect: CGRect
    let thumbRect: CGRect?
    let titleRect: CGRect
    let chevronRect: CGRect
    let lastRect: CGRect?
    let statusRect: CGRect?
    let rexRect: CGRect?
  }

  private static let chevronNormal = symbol("chevron.right", weight: .semibold, color: .tertiaryLabelColor)
  private static let chevronHovered = symbol("chevron.right", weight: .semibold, color: .secondaryLabelColor)
  private static let rexNormal = symbol("terminal", weight: .medium, color: .secondaryLabelColor)
  private static let rexHovered = symbol("terminal", weight: .medium, color: .controlAccentColor)

  private static func symbol(_ name: String, weight: NSFont.Weight, color: NSColor) -> NSImage? {
    let cfg = NSImage.SymbolConfiguration(pointSize: 10, weight: weight)
      .applying(.init(paletteColors: [color]))
    return NSImage(systemSymbolName: name, accessibilityDescription: nil)?.withSymbolConfiguration(cfg)
  }

  var cards: [Browsers.Card] = [] {
    didSet { resize() }
  }
  var onClick: (Int) -> Void = { _ in }
  var onOpenRex: (Browsers.Card) -> Void = { _ in }
  private var layouts: [Layout] = []
  private var hoveredIndex: Int?
  private var hoveredRexIndex: Int?

  override var isFlipped: Bool { true }

  override func setFrameSize(_ size: NSSize) {
    let widened = size.width != frame.width
    super.setFrameSize(size)
    if widened { resize() }
  }

  override func updateTrackingAreas() {
    super.updateTrackingAreas()
    trackingAreas.forEach(removeTrackingArea)
    addTrackingArea(NSTrackingArea(rect: bounds, options: [.mouseMoved, .mouseEnteredAndExited, .activeAlways, .inVisibleRect],
                                   owner: self))
  }

  override func resetCursorRects() {
    super.resetCursorRects()
    for layout in layouts {
      addCursorRect(layout.cardRect, cursor: .pointingHand)
    }
  }

  private var cardX: CGFloat { 6 }
  private var cardWidth: CGFloat { max(bounds.width - 12, 56) }
  private var innerX: CGFloat { cardX + 8 }
  private var inner: CGFloat { max(cardWidth - 16, 40) }

  private func computeLayouts() -> ([Layout], CGFloat) {
    var result: [Layout] = []
    var y: CGFloat = 8
    let chevronWidth: CGFloat = 14
    for card in cards {
      let cardTop = y
      var cursor = cardTop + 8
      var thumbRect: CGRect?
      if card.picture != nil {
        let r = CGRect(x: innerX, y: cursor, width: inner, height: inner * 10 / 16)
        thumbRect = r
        cursor += r.height + 7
      }
      let titleRect = CGRect(x: innerX, y: cursor, width: max(inner - chevronWidth - 4, 20), height: 16)
      let chevronRect = CGRect(x: innerX + inner - chevronWidth, y: cursor + 2, width: chevronWidth, height: 12)
      cursor += 17
      var lastRect: CGRect?
      if let last = card.last {
        let h = text(last, .secondaryLabelColor).boundingRect(with: CGSize(width: inner, height: 60),
                                                              options: .usesLineFragmentOrigin).height
        lastRect = CGRect(x: innerX, y: cursor, width: inner, height: ceil(h))
        cursor += ceil(h) + 3
      }
      var statusRect: CGRect?
      if card.status != "working" {
        statusRect = CGRect(x: innerX, y: cursor, width: inner, height: 16)
        cursor += 17
      }
      var rexRect: CGRect?
      if card.rex != nil {
        rexRect = CGRect(x: innerX - 4, y: cursor + 1, width: min(inner + 4, 108), height: 20)
        cursor += 22
      }
      let cardRect = CGRect(x: cardX, y: cardTop, width: cardWidth, height: (cursor + 7) - cardTop)
      result.append(Layout(cardRect: cardRect, thumbRect: thumbRect, titleRect: titleRect, chevronRect: chevronRect,
                           lastRect: lastRect, statusRect: statusRect, rexRect: rexRect))
      y = cardRect.maxY + 8
    }
    return (result, y)
  }

  private func resize() {
    let (computed, totalHeight) = computeLayouts()
    layouts = computed
    if let hovered = hoveredIndex, hovered >= cards.count {
      hoveredIndex = nil
      hoveredRexIndex = nil
    }
    setFrameSize(NSSize(width: superview?.bounds.width ?? bounds.width, height: max(totalHeight, superview?.bounds.height ?? 0)))
    window?.invalidateCursorRects(for: self)
    needsDisplay = true
  }

  private func text(_ s: String, _ color: NSColor, weight: NSFont.Weight = .regular, size: CGFloat = 11) -> NSAttributedString {
    NSAttributedString(string: s, attributes: [.font: NSFont.systemFont(ofSize: size, weight: weight),
                                               .foregroundColor: color])
  }

  override func draw(_ dirtyRect: NSRect) {
    for (index, (card, layout)) in zip(cards, layouts).enumerated() {
      let isHovered = hoveredIndex == index
      let isRexHovered = hoveredRexIndex == index
      if isHovered {
        NSColor.labelColor.withAlphaComponent(0.06).setFill()
        NSBezierPath(roundedRect: layout.cardRect, xRadius: 8, yRadius: 8).fill()
      }
      if let picture = card.picture, let rect = layout.thumbRect {
        NSGraphicsContext.saveGraphicsState()
        NSBezierPath(roundedRect: rect, xRadius: 6, yRadius: 6).addClip()
        picture.draw(in: Geometry.aspectFill(picture.size, in: rect), from: .zero, operation: .sourceOver, fraction: 1,
                     respectFlipped: true, hints: nil)
        NSGraphicsContext.restoreGraphicsState()
      }
      text(card.label, agentColor(card.agent), weight: .semibold, size: 12)
        .draw(with: layout.titleRect, options: [.usesLineFragmentOrigin, .truncatesLastVisibleLine])
      if let chevron = isHovered ? Self.chevronHovered : Self.chevronNormal {
        let sz = chevron.size
        let dest = CGRect(x: layout.chevronRect.maxX - sz.width,
                          y: layout.chevronRect.midY - sz.height / 2,
                          width: sz.width, height: sz.height)
        chevron.draw(in: dest, from: .zero, operation: .sourceOver, fraction: 1, respectFlipped: true, hints: nil)
      }
      if let last = card.last, let rect = layout.lastRect {
        text(last, .secondaryLabelColor)
          .draw(with: rect, options: [.usesLineFragmentOrigin, .truncatesLastVisibleLine])
      }
      if card.status != "working", let rect = layout.statusRect {
        text(card.status.prefix(1).uppercased() + card.status.dropFirst(), .systemOrange, weight: .medium)
          .draw(with: rect, options: [.usesLineFragmentOrigin, .truncatesLastVisibleLine])
      }
      if let rexRect = layout.rexRect {
        if isRexHovered {
          NSColor.controlAccentColor.withAlphaComponent(0.14).setFill()
          NSBezierPath(roundedRect: rexRect, xRadius: 5, yRadius: 5).fill()
        }
        let tint: NSColor = isRexHovered ? .controlAccentColor : .secondaryLabelColor
        var x = rexRect.minX + 4
        if let icon = isRexHovered ? Self.rexHovered : Self.rexNormal {
          let sz = icon.size
          let iconRect = CGRect(x: x, y: rexRect.midY - sz.height / 2, width: sz.width, height: sz.height)
          icon.draw(in: iconRect, from: .zero, operation: .sourceOver, fraction: 1, respectFlipped: true, hints: nil)
          x += sz.width + 4
        }
        text("Open in Rex", tint, weight: .medium, size: 11)
          .draw(with: CGRect(x: x, y: rexRect.minY + 3, width: max(rexRect.maxX - x - 4, 20), height: 14),
                options: [.usesLineFragmentOrigin, .truncatesLastVisibleLine])
      }
    }
  }

  private func hitIndex(at point: NSPoint) -> Int? {
    layouts.firstIndex { $0.cardRect.contains(point) }
  }

  override func mouseMoved(with event: NSEvent) {
    let p = convert(event.locationInWindow, from: nil)
    let nextCard = hitIndex(at: p)
    let nextRex = nextCard.flatMap { i in layouts[i].rexRect?.contains(p) == true ? i : nil }
    if nextCard != hoveredIndex || nextRex != hoveredRexIndex {
      hoveredIndex = nextCard
      hoveredRexIndex = nextRex
      needsDisplay = true
    }
  }

  override func mouseExited(with event: NSEvent) {
    if hoveredIndex != nil || hoveredRexIndex != nil {
      hoveredIndex = nil
      hoveredRexIndex = nil
      needsDisplay = true
    }
  }

  override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

  override func mouseDown(with event: NSEvent) {
    let p = convert(event.locationInWindow, from: nil)
    guard let i = hitIndex(at: p), i < cards.count else { return }
    if layouts[i].rexRect?.contains(p) == true {
      onOpenRex(cards[i])
    } else {
      onClick(cards[i].port)
    }
  }

  override func menu(for event: NSEvent) -> NSMenu? {
    let p = convert(event.locationInWindow, from: nil)
    guard let i = hitIndex(at: p), i < cards.count else { return nil }
    let menu = NSMenu()
    let openPage = NSMenuItem(title: "Open Agents Page", action: #selector(contextOpenPage(_:)), keyEquivalent: "")
    openPage.target = self
    openPage.tag = i
    menu.addItem(openPage)
    if cards[i].rex != nil {
      let openRex = NSMenuItem(title: "Open in Rex", action: #selector(contextOpenRex(_:)), keyEquivalent: "")
      openRex.target = self
      openRex.tag = i
      menu.addItem(openRex)
    }
    return menu
  }

  @objc private func contextOpenPage(_ sender: NSMenuItem) {
    guard cards.indices.contains(sender.tag) else { return }
    onClick(cards[sender.tag].port)
  }

  @objc private func contextOpenRex(_ sender: NSMenuItem) {
    guard cards.indices.contains(sender.tag) else { return }
    onOpenRex(cards[sender.tag])
  }
}

/// The live picture of the agents' screen, with labels and arrows drawn over it.
final class PeekView: NSView {
  struct Label {
    let windowID: UInt32
    let appPid: pid_t
    let frame: CGRect
    let text: String
    /// The agent using the window, nil for a window no agent is known to use.
    let agent: String?
    let needsUser: Bool
    let title: String
  }

  var onClick: (CGPoint) -> Void = { _ in }
  var onPassthroughClick: (CGPoint, Bool) -> Void = { _, _ in }
  var onPassthroughScroll: (CGPoint, Int32, Int32) -> Void = { _, _, _ in }
  var onPassthroughKey: (NSEvent) -> Bool = { _ in false }
  /// Highlighted window (from clicking an Activity Trail row or passthrough target).
  var highlightedWindowID: UInt32?
  var highlightedAppPid: pid_t?
  /// The picture's size in pixels changed.
  var onResize: (CGSize) -> Void = { _ in }
  /// Said over the picture while it is not live.
  var status: String? {
    didSet { if status != oldValue { marks.needsDisplay = true } }
  }

  private let frameView = FrameView()
  private let marks = MarksView()

  override init(frame: NSRect) {
    super.init(frame: frame)
    wantsLayer = true
    layer?.backgroundColor = NSColor.black.cgColor
    addSubview(frameView)
    addSubview(marks)
    marks.peek = self
  }

  required init?(coder: NSCoder) { fatalError("not from a nib") }

  private(set) var display: CGRect = .zero
  private(set) var windows: [Label] = []
  private(set) var hasPicture = false

  var pixelSize: CGSize {
    let scale = window?.backingScaleFactor ?? NSScreen.main?.backingScaleFactor ?? 2
    return CGSize(width: bounds.width * scale, height: bounds.height * scale)
  }

  /// A new frame, and the windows as it arrived. The layer shows the frame's surface as is.
  func show(_ frame: LiveStream.Frame, windows: [Label]) {
    let moved = frame.display != display
    display = frame.display
    self.windows = windows
    hasPicture = true
    frameView.layer?.contents = frame.surface
    if moved { needsLayout = true }
    marks.needsDisplay = true
  }

  func clear() {
    frameView.layer?.contents = nil
    windows = []
    hasPicture = false
    marks.needsDisplay = true
  }

  func marksChanged() { marks.needsDisplay = true }

  var shown: CGRect {
    Geometry.aspectFit(display.size == .zero ? CGSize(width: 16, height: 9) : display.size, in: bounds.insetBy(dx: 4, dy: 4))
  }

  override func layout() {
    super.layout()
    frameView.frame = shown
    marks.frame = bounds
  }

  override func setFrameSize(_ size: NSSize) {
    let changed = size != frame.size
    super.setFrameSize(size)
    if changed { onResize(pixelSize) }
  }
}

/// Shows the frame as the layer's contents: no copy, no drawing per frame.
private final class FrameView: NSView {
  override init(frame: NSRect) {
    super.init(frame: frame)
    wantsLayer = true
    layerContentsRedrawPolicy = .never
    layer?.contentsGravity = .resize
  }

  required init?(coder: NSCoder) { fatalError("not from a nib") }

  override var wantsUpdateLayer: Bool { true }
  override func updateLayer() {}
  override func hitTest(_ point: NSPoint) -> NSView? { nil }
}

/// Labels, outlines and arrows over the frame, and the clicks on it.
private final class MarksView: NSView {
  weak var peek: PeekView?
  private var hover: CGPoint?

  override var isFlipped: Bool { false }

  override func updateTrackingAreas() {
    super.updateTrackingAreas()
    trackingAreas.forEach(removeTrackingArea)
    addTrackingArea(NSTrackingArea(rect: bounds, options: [.mouseMoved, .mouseEnteredAndExited, .activeAlways, .inVisibleRect],
                                   owner: self))
  }

  override func mouseMoved(with event: NSEvent) {
    hover = convert(event.locationInWindow, from: nil)
    needsDisplay = true
  }

  override func mouseExited(with event: NSEvent) {
    hover = nil
    needsDisplay = true
  }

  override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
  override var acceptsFirstResponder: Bool { true }

  override func mouseDown(with event: NSEvent) {
    guard let peek else { return }
    let p = convert(event.locationInWindow, from: nil)
    guard let point = Geometry.displayPoint(viewPoint: p, shown: peek.shown, display: peek.display) else { return }
    if event.modifierFlags.contains(.option) {
      window?.makeFirstResponder(self)
      peek.onPassthroughClick(point, false)
    } else {
      peek.onClick(point)
    }
  }

  override func rightMouseDown(with event: NSEvent) {
    guard let peek, event.modifierFlags.contains(.option) else { return super.rightMouseDown(with: event) }
    let p = convert(event.locationInWindow, from: nil)
    guard let point = Geometry.displayPoint(viewPoint: p, shown: peek.shown, display: peek.display) else { return }
    window?.makeFirstResponder(self)
    peek.onPassthroughClick(point, true)
  }

  override func scrollWheel(with event: NSEvent) {
    guard let peek, event.modifierFlags.contains(.option) else { return super.scrollWheel(with: event) }
    let p = convert(event.locationInWindow, from: nil)
    guard let point = Geometry.displayPoint(viewPoint: p, shown: peek.shown, display: peek.display) else { return }
    peek.onPassthroughScroll(point, Int32(event.scrollingDeltaX.rounded()), Int32(event.scrollingDeltaY.rounded()))
  }

  override func keyDown(with event: NSEvent) {
    if peek?.onPassthroughKey(event) != true {
      super.keyDown(with: event)
    }
  }

  override func draw(_ dirtyRect: NSRect) {
    guard let peek else { return }
    let shown = peek.shown, display = peek.display
    if display.width > 0, peek.hasPicture { mark(peek.windows, shown: shown, display: display) }
    if let status = peek.status { say(status, over: shown, alone: !peek.hasPicture) }
  }

  private func mark(_ windows: [PeekView.Label], shown: CGRect, display: CGRect) {
    let hovered = hover.flatMap { Geometry.displayPoint(viewPoint: $0, shown: shown, display: display) }
    let top = hovered.flatMap { p in windows.last { $0.frame.contains(p) } }
    for w in windows where w.needsUser {
      NSColor.systemOrange.setStroke()
      let path = NSBezierPath(rect: viewRect(w.frame, shown, display).insetBy(dx: 1, dy: 1))
      path.lineWidth = 2
      path.stroke()
    }
    if let peek {
      for w in windows where (peek.highlightedWindowID != nil && w.windowID == peek.highlightedWindowID)
        || (peek.highlightedWindowID == nil && peek.highlightedAppPid != nil && w.appPid == peek.highlightedAppPid) {
        NSColor.controlAccentColor.setStroke()
        let path = NSBezierPath(rect: viewRect(w.frame, shown, display).insetBy(dx: 1, dy: 1))
        path.lineWidth = 3
        path.stroke()
      }
    }
    // Front windows first; a label that would cover one already placed is left out, so a stack
    // of one agent's windows reads as one label, not a pile.
    var placed: [CGRect] = []
    for w in windows.reversed() {
      let rect = viewRect(w.frame, shown, display)
      let label = pillText(w.text)
      let size = label.size()
      let pillRect = CGRect(x: rect.minX + 4, y: rect.maxY - 8 - size.height, width: size.width + 10, height: size.height + 4)
      let needsLabel = w.needsUser ? pillText("Needs you") : nil
      let needsRect: CGRect? = needsLabel.map {
        let ns = $0.size()
        return CGRect(x: pillRect.maxX + 4, y: pillRect.minY, width: ns.width + 10, height: pillRect.height)
      }
      let occupied = needsRect.map { pillRect.union($0) } ?? pillRect
      guard !placed.contains(where: { $0.intersects(occupied) }) else { continue }
      placed.append(occupied)
      let color = w.agent.map(agentColor) ?? NSColor(white: 0.35, alpha: 1)
      pill(label, in: pillRect, fill: color)
      if let needsLabel, let needsRect {
        pill(needsLabel, in: needsRect, fill: .systemOrange)
      }
    }
    if let top {
      NSColor.white.withAlphaComponent(0.8).setStroke()
      let path = NSBezierPath(rect: viewRect(top.frame, shown, display).insetBy(dx: 1, dy: 1))
      path.lineWidth = 2
      path.stroke()
    }
    let now = Date()
    for (name, p) in Activity.pointers.sorted(by: { $0.key < $1.key }) {
      let at = p.position(at: now)
      guard display.contains(at) else { continue }
      let tip = Geometry.viewPoint(displayPoint: at, shown: shown, display: display)
      arrow(at: tip, color: agentColor(name), pressed: p.clickedAt.map { now.timeIntervalSince($0) < 0.15 } ?? false)
      let label = pillText(Labels.displayName(name))
      let size = label.size()
      pill(label, in: CGRect(x: tip.x + 10, y: tip.y - 22 - size.height, width: size.width + 10, height: size.height + 4),
           fill: NSColor(white: 0.1, alpha: 0.94))
    }
  }

  /// The status in the middle of an empty picture, or along its bottom over the last frame.
  private func say(_ text: String, over shown: CGRect, alone: Bool) {
    let attrs: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: alone ? 13 : 11, weight: .medium),
                                                .foregroundColor: NSColor.white]
    let s = NSAttributedString(string: text, attributes: attrs)
    let size = s.size()
    if alone {
      s.draw(at: CGPoint(x: shown.midX - size.width / 2, y: shown.midY - size.height / 2))
    } else {
      pill(s, in: CGRect(x: shown.minX + 8, y: shown.minY + 8, width: size.width + 10, height: size.height + 4),
           fill: NSColor(white: 0.1, alpha: 0.94))
    }
  }

  private func viewRect(_ r: CGRect, _ shown: CGRect, _ display: CGRect) -> CGRect {
    let a = Geometry.viewPoint(displayPoint: CGPoint(x: r.minX, y: r.maxY), shown: shown, display: display)
    let b = Geometry.viewPoint(displayPoint: CGPoint(x: r.maxX, y: r.minY), shown: shown, display: display)
    return CGRect(x: a.x, y: a.y, width: b.x - a.x, height: b.y - a.y)
  }

  /// The harness arrow from pointer.py, tip at `tip`.
  private func arrow(at tip: CGPoint, color: NSColor, pressed: Bool) {
    let points: [CGPoint] = [(5, 5), (5, 16.5), (8, 14.5), (10, 19.25), (11.5, 18.75), (10, 13.75), (13, 13)].map {
      CGPoint(x: $0.0, y: $0.1)
    }
    let scale: CGFloat = pressed ? 1.2 : 1.4
    let path = NSBezierPath()
    for (i, p) in points.enumerated() {
      let q = CGPoint(x: tip.x + (p.x - 5) * scale, y: tip.y - (p.y - 5) * scale)
      i == 0 ? path.move(to: q) : path.line(to: q)
    }
    path.close()
    path.lineJoinStyle = .round
    path.lineWidth = 1.5
    color.setFill()
    path.fill()
    NSColor.white.setStroke()
    path.stroke()
  }

  private func pillText(_ text: String) -> NSAttributedString {
    let attrs: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: 10, weight: .medium), .foregroundColor: NSColor.white]
    return NSAttributedString(string: text.count > 40 ? String(text.prefix(39)) + "…" : text, attributes: attrs)
  }

  private func pill(_ text: NSAttributedString, in rect: CGRect, fill: NSColor) {
    fill.setFill()
    NSBezierPath(roundedRect: rect, xRadius: 4, yRadius: 4).fill()
    text.draw(at: CGPoint(x: rect.minX + 5, y: rect.minY + 2))
  }
}
