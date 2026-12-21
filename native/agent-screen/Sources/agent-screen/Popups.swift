import AgentScreenCore
import AppKit

/// macOS's own prompts on any display, checked once a second: those on an agent display, or
/// raised by an app an agent launched, show in the menu and the peek with a way to bring each
/// to his screen. The list goes to `~/.agent-display/popups.json` (owner-only) so the shared
/// service can tell an agent why its action changed nothing. Nothing here presses, answers or
/// closes a prompt. A file of its own: no other part of the companion watches system windows.
enum Popups {
  private(set) static var book = PopupBook()
  /// Each prompt window's frame at the last scan, for the peek's picture.
  private(set) static var frames: [UInt32: CGRect] = [:]
  /// Called on the main queue when the list changes.
  static var onChange: () -> Void = {}
  private static var timer: Timer?

  static var file: URL { AgentDisplay.stateDir.appendingPathComponent("popups.json") }

  static var flagged: [Popup] { book.popups.filter(\.flagged) }

  static func start() {
    let t = Timer(timeInterval: 1, repeats: true) { _ in scan() }
    t.tolerance = 0.25
    RunLoop.main.add(t, forMode: .common)
    timer = t
    scan()
    save()
  }

  /// Leaves an empty list: with the companion gone, nobody keeps it current.
  static func stop() {
    timer?.invalidate()
    book = PopupBook()
    save()
  }

  /// Brings `popup` where he can answer it: off an agent display onto his screen, or in front
  /// on his screen. Only ever on his click.
  static func show(_ popup: Popup) {
    if popup.display != nil, Grabs.grab(popup.windowID, pid: popup.pid) { return }
    NSRunningApplication(processIdentifier: popup.pid)?.activate()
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
