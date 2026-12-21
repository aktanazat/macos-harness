import AgentScreenCore
import AppKit

/// A floating live view of the agents' screen: each window labelled with the agent using it,
/// each agent's arrow, the trail of what agents did beside it, and a click on a window brings
/// that window to the user's screen. Captures only while open and not covered.
final class PeekWindow: NSObject, NSWindowDelegate {
  private var panel: NSPanel?
  private let picture = PeekView()
  private let trailView = NSTextView()
  private let sendBack = NSButton(title: "Send Back", target: nil, action: nil)
  private let hint = NSTextField(labelWithString: "Click a window to bring it to your screen")
  private let promptRows = NSStackView()
  private let stream = LiveStream()
  private let browsers = BrowserColumn()
  private let browserScroll = NSScrollView()
  private var names = WindowNames()
  private var arrowNames: Set<String> = []
  private var motionTimer: Timer?
  private var trailDirty = false

  var isOpen: Bool { panel?.isVisible == true }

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

  /// A row under the picture for each system pop-up that is the agents' business, with a
  /// button that brings it to his screen; on the picture, one on the agents' screen is outlined.
  func popupsChanged() {
    guard isOpen else { return }
    promptRows.arrangedSubviews.forEach { $0.removeFromSuperview() }
    for popup in Popups.flagged {
      let label = NSTextField(labelWithString: Menu.promptTitle(popup))
      label.font = .systemFont(ofSize: 12, weight: .medium)
      label.textColor = .systemOrange
      label.lineBreakMode = .byTruncatingTail
      label.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
      let button = PromptButton(title: "Show on My Screen", target: self, action: #selector(showPrompt(_:)))
      button.bezelStyle = .rounded
      button.popup = popup
      let row = NSStackView(views: [label, NSView(), button])
      row.orientation = .horizontal
      promptRows.addArrangedSubview(row)
    }
    promptRows.isHidden = Popups.flagged.isEmpty
    picture.marksChanged()
  }

  @objc private func showPrompt(_ sender: PromptButton) {
    if let popup = sender.popup { Popups.show(popup) }
  }

  /// Browser agents beside the Mac screen; the column goes when none is active.
  func browsersChanged() {
    guard isOpen else { return }
    browsers.cards = Browsers.cards
    let hide = Browsers.cards.isEmpty
    browserScroll.isHidden = hide
  }

  func refreshGrabs() {
    let n = Grabs.book.grabs.count
    sendBack.isHidden = n == 0
    sendBack.title = n == 1 ? "Send Back" : "Send Back \(n) Windows"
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

    picture.onClick = { point in
      if let popup = Popups.flagged.first(where: { Popups.frames[$0.windowID]?.contains(point) == true }) {
        return Popups.show(popup)
      }
      Grabs.grab(at: point)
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
    sendBack.bezelStyle = .rounded
    sendBack.target = self
    sendBack.action = #selector(sendBackClicked)
    hint.textColor = .secondaryLabelColor
    hint.font = .systemFont(ofSize: 11)
    let bar = NSStackView(views: [hint, NSView(), sendBack])
    bar.orientation = .horizontal
    bar.edgeInsets = NSEdgeInsets(top: 4, left: 8, bottom: 6, right: 8)

    promptRows.orientation = .vertical
    promptRows.alignment = .leading
    promptRows.spacing = 4
    promptRows.edgeInsets = NSEdgeInsets(top: 6, left: 8, bottom: 0, right: 8)
    promptRows.isHidden = true
    let mac = NSStackView(views: [picture, promptRows, bar])
    mac.orientation = .vertical
    mac.spacing = 0
    picture.setContentHuggingPriority(.defaultLow, for: .vertical)

    trailView.isEditable = false
    trailView.isSelectable = true
    trailView.drawsBackground = false
    trailView.textContainerInset = NSSize(width: 6, height: 8)
    let scroll = NSScrollView()
    scroll.documentView = trailView
    scroll.hasVerticalScroller = true
    scroll.drawsBackground = false
    trailView.autoresizingMask = [.width]
    trailView.isVerticallyResizable = true
    trailView.textContainer?.widthTracksTextView = true

    browserScroll.documentView = browsers
    browserScroll.hasVerticalScroller = true
    browserScroll.drawsBackground = false
    browserScroll.isHidden = true
    browserScroll.widthAnchor.constraint(equalToConstant: 230).isActive = true
    browsers.autoresizingMask = [.width]
    browsers.onClick = { port in
      if let page = Browsers.page(port) { NSWorkspace.shared.open(page) }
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
    scroll.frame = NSRect(x: left.frame.maxX + split.dividerThickness, y: 0, width: 290, height: 440)
    split.addSubview(left)
    split.addSubview(scroll)
    split.setHoldingPriority(.defaultLow, forSubviewAt: 0)
    split.setHoldingPriority(.defaultHigh, forSubviewAt: 1)
    p.contentView = split
    if let screen = NSScreen.main?.visibleFrame {
      p.setFrameTopLeftPoint(NSPoint(x: screen.maxX - 1220, y: screen.maxY - 20))
    }
    return p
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

  private func refreshTrail() {
    guard isOpen else { return }
    let out = NSMutableAttributedString()
    let time = DateFormatter()
    time.dateFormat = "HH:mm:ss"
    let body: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: 12), .foregroundColor: NSColor.labelColor]
    let dim: [NSAttributedString.Key: Any] = [.font: NSFont.monospacedDigitSystemFont(ofSize: 10, weight: .regular),
                                              .foregroundColor: NSColor.secondaryLabelColor]
    if Activity.trail.entries.isEmpty {
      out.append(NSAttributedString(string: "Nothing yet. What agents click and type shows here, newest first.", attributes: dim))
    }
    for e in Activity.trail.entries {
      let color = agentColor(e.agent)
      out.append(NSAttributedString(string: "● \(Labels.displayName(e.agent))",
                                    attributes: [.font: NSFont.boldSystemFont(ofSize: 12), .foregroundColor: color]))
      out.append(NSAttributedString(string: "  \(time.string(from: e.time))\(e.count > 1 ? "  ×\(e.count)" : "")\n", attributes: dim))
      out.append(NSAttributedString(string: e.text + "\n\n", attributes: body))
    }
    trailView.textStorage?.setAttributedString(out)
    trailView.scrollToBeginningOfDocument(nil)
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
      return PeekView.Label(frame: w.frame, text: name.map(Labels.displayName) ?? w.owner, agent: name,
                            needsUser: Labels.needsUser(title: w.title), title: w.title)
    }
    // System pop-ups sit above every app window.
    let prompts = Popups.flagged.compactMap { p -> PeekView.Label? in
      guard let frame = Popups.frames[p.windowID], display.contains(CGPoint(x: frame.midX, y: frame.midY)) else { return nil }
      return PeekView.Label(frame: frame, text: SystemPrompts.kind(owner: p.owner), agent: nil, needsUser: true, title: p.title)
    }
    return labels + prompts
  }
}

private final class PromptButton: NSButton {
  var popup: Popup?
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
/// last call and, when not simply working, its state. A click opens the harness's agents page.
final class BrowserColumn: NSView {
  var cards: [Browsers.Card] = [] {
    didSet { resize() }
  }
  var onClick: (Int) -> Void = { _ in }
  private var tops: [CGFloat] = []

  override var isFlipped: Bool { true }

  override func setFrameSize(_ size: NSSize) {
    let widened = size.width != frame.width
    super.setFrameSize(size)
    if widened { resize() }
  }

  private var inner: CGFloat { max(bounds.width - 20, 40) }

  private func height(_ card: Browsers.Card) -> CGFloat {
    var h: CGFloat = 10 + 16
    if card.picture != nil { h += inner * 10 / 16 + 6 }
    if let last = card.last { h += text(last, .secondaryLabelColor).boundingRect(with: CGSize(width: inner, height: 60),
                                                                                  options: .usesLineFragmentOrigin).height + 2 }
    if card.status != "working" { h += 16 }
    return h + 10
  }

  private func resize() {
    tops = []
    var y: CGFloat = 0
    for card in cards {
      tops.append(y)
      y += height(card)
    }
    setFrameSize(NSSize(width: superview?.bounds.width ?? bounds.width, height: max(y, superview?.bounds.height ?? 0)))
    needsDisplay = true
  }

  private func text(_ s: String, _ color: NSColor, bold: Bool = false) -> NSAttributedString {
    NSAttributedString(string: s, attributes: [.font: bold ? NSFont.boldSystemFont(ofSize: 12) : NSFont.systemFont(ofSize: 11),
                                               .foregroundColor: color])
  }

  override func draw(_ dirtyRect: NSRect) {
    for (card, top) in zip(cards, tops) {
      var y = top + 10
      if let picture = card.picture {
        let rect = CGRect(x: 10, y: y, width: inner, height: inner * 10 / 16)
        NSGraphicsContext.saveGraphicsState()
        NSBezierPath(roundedRect: rect, xRadius: 4, yRadius: 4).addClip()
        picture.draw(in: Geometry.aspectFill(picture.size, in: rect), from: .zero, operation: .sourceOver, fraction: 1,
                     respectFlipped: true, hints: nil)
        NSGraphicsContext.restoreGraphicsState()
        NSColor.separatorColor.setStroke()
        NSBezierPath(roundedRect: rect.insetBy(dx: 0.5, dy: 0.5), xRadius: 4, yRadius: 4).stroke()
        y += rect.height + 6
      }
      text(card.label, agentColor(card.agent), bold: true)
        .draw(with: CGRect(x: 10, y: y, width: inner, height: 16), options: [.usesLineFragmentOrigin, .truncatesLastVisibleLine])
      y += 16
      if let last = card.last {
        let s = text(last, .secondaryLabelColor)
        let r = s.boundingRect(with: CGSize(width: inner, height: 60), options: .usesLineFragmentOrigin)
        s.draw(with: CGRect(x: 10, y: y, width: inner, height: r.height), options: [.usesLineFragmentOrigin, .truncatesLastVisibleLine])
        y += r.height + 2
      }
      if card.status != "working" {
        text(card.status.prefix(1).uppercased() + card.status.dropFirst(), .systemOrange)
          .draw(with: CGRect(x: 10, y: y, width: inner, height: 16), options: [.usesLineFragmentOrigin, .truncatesLastVisibleLine])
      }
      NSColor.separatorColor.setFill()
      CGRect(x: 10, y: top + height(card) - 1, width: inner, height: 1).fill()
    }
  }

  override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

  override func mouseDown(with event: NSEvent) {
    let y = convert(event.locationInWindow, from: nil).y
    guard let i = tops.lastIndex(where: { $0 <= y }), i < cards.count else { return }
    onClick(cards[i].port)
  }
}

/// The live picture of the agents' screen, with labels and arrows drawn over it.
final class PeekView: NSView {
  struct Label {
    let frame: CGRect
    let text: String
    /// The agent using the window, nil for a window no agent is known to use.
    let agent: String?
    let needsUser: Bool
    let title: String
  }

  var onClick: (CGPoint) -> Void = { _ in }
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

  /// A new frame, and the windows as it arrived.
  func show(_ frame: LiveStream.Frame, windows: [Label]) {
    show(picture: frame.surface, display: frame.display, windows: windows)
  }

  /// `picture` is an IOSurface (live) or a CGImage, either of which a layer shows as is.
  func show(picture: Any, display: CGRect, windows: [Label]) {
    let moved = display != self.display
    self.display = display
    self.windows = windows
    hasPicture = true
    frameView.layer?.contents = picture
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

  override func mouseDown(with event: NSEvent) {
    guard let peek else { return }
    let p = convert(event.locationInWindow, from: nil)
    guard let point = Geometry.displayPoint(viewPoint: p, shown: peek.shown, display: peek.display) else { return }
    peek.onClick(point)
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
    // Front windows first; a label that would cover one already placed is left out, so a stack
    // of one agent's windows reads as one label, not a pile.
    var placed: [CGRect] = []
    for w in windows.reversed() {
      let rect = viewRect(w.frame, shown, display)
      let label = pillText(w.needsUser ? "\(w.text) · needs you" : w.text)
      let size = label.size()
      let pillRect = CGRect(x: rect.minX + 4, y: rect.maxY - 8 - size.height, width: size.width + 10, height: size.height + 4)
      guard !placed.contains(where: { $0.intersects(pillRect) }) else { continue }
      placed.append(pillRect)
      let color = w.agent.map(agentColor) ?? NSColor(white: 0.35, alpha: 1)
      pill(label, in: pillRect, fill: w.needsUser ? .systemOrange : color)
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
