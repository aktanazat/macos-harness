import AgentScreenCore
import AppKit
import ApplicationServices

/// Keeps the user's own windows off agent displays.
///
/// - Nothing moves a window to his screen because its app came forward or opened, focused or
///   moved a window: from those signals "he switched to the app" and "the app jumped forward by
///   itself" look the same. Windows come to his screen only when he asks (`bring-back`, the menu,
///   a grab from the peek) and after a display change (`DisplayChange`).
/// - When displays change (lid closed, monitor unplugged, wake, the agent display's host
///   restarting), macOS moves windows from a lost screen to a remaining one. As the change begins
///   the companion notes the windows on his screens; afterwards those macOS left on an agent
///   display go back to his screen. When the Agents display came back under a new id (its host
///   restarted), claimed windows macOS left on his screens go back to it.
/// - Agent displays sit diagonally off the bottom-right corner of his screens, touching them at
///   one point only, so his mouse cannot cross over.
/// - Agents own exactly the windows claimed by agent-display `launch`/`move`, and those of the
///   browsers the browser harness drives (`HarnessBrowsers`), whose placement is the harness's.
///   Its sweeps, which run only while agent windows are open, send its windows home and move
///   windows holding only his tabs to his screen; after a display change the companion touches
///   `~/.agent-display/displays-changed`, and a helper that watches it then runs that stray
///   check even with no agent windows open.
/// - When every agent session that started an app has ended, the app is quit.
enum WindowGuard {
  static func start() {
    CGDisplayRegisterReconfigurationCallback({ _, flags, _ in
      WindowGuard.displaysChanging(flags)
    }, nil)
    keepAgentDisplaysCornered()
    settledAgents = agentsDisplay()
    let sweep = Timer(timeInterval: 30, repeats: true) { _ in quitAppsOfEndedAgents() }
    sweep.tolerance = 5
    RunLoop.main.add(sweep, forMode: .common)
  }

  static func ownedByAgents(_ app: NSRunningApplication, window: CGWindowID?) -> Bool {
    HarnessBrowsers.places(bundleID: app.bundleIdentifier) || Claims.owns(app.processIdentifier, window: window)
  }

  /// Moves every window of the user's apps off agent displays. Returns how many moved.
  @discardableResult
  static func bringAllBack() -> Int {
    var moved = 0
    for w in windowsOnAgentDisplays() {
      guard let app = NSRunningApplication(processIdentifier: w.pid), !ownedByAgents(app, window: w.id),
            let ax = axWindow(pid: w.pid, id: w.id) else { continue }
      moveToUser(ax, app: app)
      moved += 1
    }
    Popups.triggerScan()
    return moved
  }

  /// An agent that joins a claim after this read changes it, so `Claims.end` refuses and the
  /// app stays; one that comes after the mark finds it quitting and starts a fresh copy.
  private static func quitAppsOfEndedAgents() {
    for step in ClaimsFile.sweep(Claims.all(), ownerAlive: { kill($0, 0) == 0 }) {
      switch step {
      case .release(let c):
        if Claims.end(c, quitting: false) {
          log("left \(NSRunningApplication(processIdentifier: c.pid)?.localizedName ?? "pid \(c.pid)") open: it did not quit")
        }
      case .quit(let c):
        quit(c)
      }
    }
  }

  private static func quit(_ c: Claim) {
    guard c.launched, let app = NSRunningApplication(processIdentifier: c.pid) else {
      Claims.end(c, quitting: false)
      return
    }
    Battery.resume(c.pid)
    if axWindows(c.pid).contains(where: { windowID($0).map(c.windows.contains) != true }) {
      if Claims.end(c, quitting: false) {
        log("left \(app.localizedName ?? "pid \(c.pid)") open: the user has his own windows in it")
      }
      return
    }
    guard Claims.end(c, quitting: true) else { return }
    app.terminate()
    log("quit \(app.localizedName ?? "pid \(c.pid)"): the agents that opened it have finished")
  }

  // MARK: display changes

  /// The Agents display's id as the last display change found it. A restarted agent-display
  /// host comes back under a new id, after macOS moved the agents' windows to his screens.
  private static var settledAgents: CGDirectDisplayID?
  /// The windows on his screens as the display change under way began; nil between changes.
  private static var changing: DisplayChange?

  private static func displaysChanging(_ flags: CGDisplayChangeSummaryFlags) {
    if flags.contains(.beginConfigurationFlag) {
      let agents = agentDisplays()
      var windows: [UInt32: CGRect] = [:]
      for w in serverWindows([.optionAll, .excludeDesktopElements]) where w.layer == 0 { windows[w.id] = w.frame }
      var change = changing ?? DisplayChange()
      change.began(windows: windows, his: activeDisplays().filter { !agents.contains($0) }.map(CGDisplayBounds),
                   agents: agents.map(CGDisplayBounds))
      changing = change
      return
    }
    // Every display reports the end of the change; the first report settles it.
    guard let change = changing else { return }
    changing = nil
    let agents = agentsDisplay()
    let hostRestarted = agents != nil && agents != settledAgents
    if agents != nil { settledAgents = agents }
    // macOS relocates windows shortly after the change completes.
    for delay in [1.0, 3.0] {
      DispatchQueue.main.asyncAfter(deadline: .now() + delay) {
        keepAgentDisplaysCornered()
        settleRelocated(change, returningClaimed: hostRestarted)
        // The Safari helper watches this file and then moves his Safari windows off the
        // Agents display, which the companion leaves to it.
        if delay == 3.0 {
          try? Data().write(to: AgentDisplay.stateDir.appendingPathComponent("displays-changed"))
        }
      }
    }
  }

  /// Moves the windows `change` found on his screens that macOS left on an agent display back to
  /// his screen. After a host restart, also returns claimed windows macOS left on his screens; at
  /// other times a claimed window there is one he moved.
  private static func settleRelocated(_ change: DisplayChange, returningClaimed: Bool) {
    var agentsWindows: [CGWindowID: pid_t] = [:]
    if returningClaimed {
      for c in Claims.all() { for id in c.windows where !Grabs.book.contains(id) { agentsWindows[id] = c.pid } }
    }
    let onAgents = windowsOnAgentDisplays()
    let strays = Set(change.strays(onAgentDisplays: onAgents.map(\.id)))
    for w in onAgents where strays.contains(w.id) && agentsWindows[w.id] != w.pid {
      guard let app = NSRunningApplication(processIdentifier: w.pid) else { continue }
      Battery.resume(w.pid)
      guard let ax = axWindow(pid: w.pid, id: w.id) else { continue }
      moveToUser(ax, app: app)
    }
    parkAgain(change)
    Popups.triggerScan()
    guard returningClaimed, let display = agentsDisplay() else { return }
    let bounds = CGDisplayBounds(display)
    for w in serverWindows([.optionAll, .excludeDesktopElements])
    where w.layer == 0 && agentsWindows[w.id] == w.pid && agentDisplay(containing: w.frame) == nil {
      Battery.resume(w.pid)
      guard let ax = axWindow(pid: w.pid, id: w.id) else { continue }
      setFrame(ax, CGRect(x: bounds.minX + 20, y: bounds.minY + 40,
                          width: min(w.frame.width, bounds.width - 40), height: min(w.frame.height, bounds.height - 60)))
      log("returned a \(w.owner) window to the agents' screen")
    }
  }

  /// Puts Harness Browser's windows, which macOS pulls onto his screen when any display goes
  /// away, back where the browser keeps them: off every screen.
  private static func parkAgain(_ change: DisplayChange) {
    let now = serverWindows([.optionAll, .excludeDesktopElements]).filter { $0.layer == 0 }
    let pulled = change.pulledIn(windows: Dictionary(now.map { ($0.id, $0.frame) }, uniquingKeysWith: { a, _ in a }),
                                 displays: activeDisplays().map(CGDisplayBounds))
    for w in now {
      guard let frame = pulled[w.id],
            HarnessBrowsers.parks(bundleID: NSRunningApplication(processIdentifier: w.pid)?.bundleIdentifier),
            let ax = axWindow(pid: w.pid, id: w.id) else { continue }
      setFrame(ax, frame)
      log("put a \(w.owner) window back off your screens")
    }
  }

  /// Puts agent displays past the bottom-right corner of the user's screens, side by side, when
  /// one shares a border with his screens. macOS may snap the display to a different corner of
  /// his arrangement; any corner-only spot is accepted, and a spot macOS keeps refusing is tried
  /// once per arrangement, so display changes never feed back into each other.
  private static var lastCornerAttempt: [CGRect] = []

  private static func keepAgentDisplaysCornered() {
    let agents = agentDisplays()
    let real = activeDisplays().filter { !agents.contains($0) }.map(CGDisplayBounds)
    let agentBounds = agents.map(CGDisplayBounds)
    guard agentBounds.contains(where: { a in real.contains { Geometry.sharesEdge(a, $0) } }) else { return }
    guard real != lastCornerAttempt else {
      log("the agent display touches your screens and macOS will not move it to a corner")
      return
    }
    lastCornerAttempt = real
    guard !agents.isEmpty,
          let origins = Geometry.cornerOrigins(real: real, agentWidths: agentBounds.map(\.width)) else { return }
    var config: CGDisplayConfigRef?
    var changed = false
    guard CGBeginDisplayConfiguration(&config) == .success else { return }
    for (id, origin) in zip(agents, origins) where CGDisplayBounds(id).origin != origin {
      CGConfigureDisplayOrigin(config, id, Int32(origin.x), Int32(origin.y))
      changed = true
    }
    if changed {
      CGCompleteDisplayConfiguration(config, .forSession)
      log("moved the agent display to the corner of your screens")
    } else {
      CGCancelDisplayConfiguration(config)
    }
  }

  // MARK: moving

  /// Moves a window from an agent display to the user's screen, keeping its place there.
  /// Answers its frame before the move, or nil when it was not on an agent display.
  @discardableResult
  static func moveToUser(_ window: AXUIElement, app: NSRunningApplication) -> CGRect? {
    guard let frame = axFrame(window), let agent = agentDisplay(containing: frame),
          let target = userDisplay() else { return nil }
    setFrame(window, Geometry.userFrame(window: frame, agentBounds: CGDisplayBounds(agent), area: usableArea(target)))
    log("moved a \(app.localizedName ?? "pid \(app.processIdentifier)") window off the agent display to display \(target)")
    return frame
  }
}
