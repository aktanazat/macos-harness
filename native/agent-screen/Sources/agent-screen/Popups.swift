import AgentScreenCore
import AppKit

/// macOS's own prompts on any display, watched via workspace/activity/window-guard events
/// (plus a 10s fallback timer only while an agent session or prompt is active; 0 polling when idle):
/// those on an agent display, or raised by an app an agent launched, show in the menu and the peek
/// with a way to bring each to his screen. The list goes to `~/.agent-display/popups.json`
/// (owner-only) so the shared service can tell an agent why its action changed nothing. Nothing
/// here presses, answers or closes a prompt. A file of its own: no other part of the companion
/// watches system windows.
enum Popups {
  private(set) static var book = PopupBook()
  /// Each prompt window's frame at the last scan, for the peek's picture.
  private(set) static var frames: [UInt32: CGRect] = [:]
  /// Called on the main queue when the list changes.
  static var onChange: () -> Void = {}
  private static var timer: Timer?
  private static var pendingScan: DispatchWorkItem?
  private static var workspaceObservers: [NSObjectProtocol] = []
  private static var lastActivity: Date?

  static var file: URL { AgentDisplay.stateDir.appendingPathComponent("popups.json") }

  static var flagged: [Popup] { book.popups.filter(\.flagged) }

  static func start() {
    let nc = NSWorkspace.shared.notificationCenter
    let events: [NSNotification.Name] = [
      NSWorkspace.didActivateApplicationNotification,
      NSWorkspace.didLaunchApplicationNotification,
      NSWorkspace.didTerminateApplicationNotification,
    ]
    workspaceObservers = events.map { name in
      nc.addObserver(forName: name, object: nil, queue: .main) { _ in
        triggerScan()
      }
    }
    scan()
    save()
    syncFallbackTimer()
  }

  /// Leaves an empty list: with the companion gone, nobody keeps it current.
  static func stop() {
    let nc = NSWorkspace.shared.notificationCenter
    for observer in workspaceObservers { nc.removeObserver(observer) }
    workspaceObservers.removeAll()
    pendingScan?.cancel()
    pendingScan = nil
    timer?.invalidate()
    timer = nil
    lastActivity = nil
    book = PopupBook()
    save()
  }

  /// Called when an agent acts: marks the session active, schedules a prompt check shortly after
  /// the action so newly raised prompts appear promptly, and keeps the slow fallback alive while active.
  static func noteActivity() {
    lastActivity = Date()
    scheduleCoalescedScan(delay: 0.5)
    syncFallbackTimer()
  }

  /// Event-driven scan trigger (workspace app change, window guard relocation, or prompt interaction).
  static func triggerScan() {
    scheduleCoalescedScan(delay: 0.1)
  }

  /// Brings `popup` where he can answer it: off an agent display onto his screen, or in front
  /// on his screen. Only ever on his click.
  static func show(_ popup: Popup) {
    if popup.display != nil, Grabs.grab(popup.windowID, pid: popup.pid) {
      triggerScan()
      return
    }
    Menu.bringForward(popup.pid)
    triggerScan()
  }

  private static func scheduleCoalescedScan(delay: TimeInterval) {
    guard pendingScan == nil else { return }
    let work = DispatchWorkItem {
      pendingScan = nil
      scan()
      syncFallbackTimer()
    }
    pendingScan = work
    DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: work)
  }

  private static func syncFallbackTimer() {
    let active = PopupPolling.shouldPoll(
      hasOpenPopups: !book.popups.isEmpty,
      hasActiveClaims: !Claims.all().isEmpty,
      hasActivePointers: !Activity.pointers.isEmpty,
      lastActivity: lastActivity,
      now: Date()
    )
    if active {
      guard timer == nil else { return }
      let t = Timer(timeInterval: PopupPolling.fallbackInterval, repeats: true) { _ in
        scan()
        syncFallbackTimer()
      }
      t.tolerance = 2.0
      RunLoop.main.add(t, forMode: .common)
      timer = t
    } else if let t = timer {
      t.invalidate()
      timer = nil
    }
  }

  private static func scan() {
    let windows = serverWindows([.optionOnScreenOnly]).filter { w in
      SystemPrompts.owners.contains(w.owner) && w.frame.width > 40 && w.frame.height > 40
    }
    let agents = windows.isEmpty ? [] : AgentDisplay.all().filter { CGDisplayIsActive($0.displayID) != 0 }
    frames = Dictionary(windows.map { ($0.id, $0.frame) }, uniquingKeysWith: { a, _ in a })
    let seen = windows.map { w in
      let center = CGPoint(x: w.frame.midX, y: w.frame.midY)
      return PopupSighting(windowID: w.id, pid: w.pid, owner: w.owner, title: w.title,
                           display: agents.first { CGDisplayBounds($0.displayID).contains(center) }?.name)
    }
    let before = Set(book.popups.map(\.windowID))
    let changed = book.update(seen, now: Date()) { firstSeen in
      let actions = Activity.trail.entries.compactMap { e in e.appPid.map { (pid: $0, at: e.time) } }
      return SystemPrompts.raisedBy(firstSeen: firstSeen, actions: actions,
                                    launched: Set(Claims.all().filter(\.launched).map(\.pid)))
    }
    guard changed else { return }
    for p in book.popups where p.flagged && !before.contains(p.windowID) {
      log("\(SystemPrompts.kind(owner: p.owner)) from \(p.owner) opened\(p.display.map { " on \($0)" } ?? "")")
    }
    save()
    onChange()
  }

  private static func save() {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys]
    do {
      let data = try encoder.encode(PopupsFile(companionPid: getpid(), updated: Date().timeIntervalSince1970,
                                               popups: book.popups))
      try PrivateFile.write(data, to: file)
    } catch {
      log("could not write \(file.path): \(error)")
    }
  }
}
