import AgentScreenCore
import AppKit
import os
import Darwin

/// Gives the front back to the user when an agent takes it, whichever way it went about it.
///
/// `agent-screen guard`, a process of its own so nothing the companion draws can hold it up. macOS
/// offers no safe way to keep an app from coming forward, so the guard undoes it, a few
/// milliseconds later: LaunchServices tells of each app that comes forward, and WindowServer's
/// log of who asked for it. It is an agent's doing when
///
/// - the app is one an agent started, which LaunchServices tells of with the process that asked;
/// - a program of an agent's asked macOS for it;
/// - a command of an agent's that names it is running or just did (`AgentCommands`).
///
/// It is his when he pressed the app's window, or when the Dock, the app switcher, Mission
/// Control, a launcher, a notice or another app of his asked for it right after an act of his. An
/// agent's app he chose is his from then on. Each time the front goes back is a line in
/// `focus.jsonl` with the session and the command.
enum FrontGuard {
  static var offFile: URL { AgentDisplay.stateDir.appendingPathComponent("front-guard-off") }
  /// His switch in the menu.
  static var isOff: Bool {
    get { FileManager.default.fileExists(atPath: offFile.path) }
    set {
      if newValue { try? Data().write(to: offFile) } else { try? FileManager.default.removeItem(at: offFile) }
    }
  }
  static var ledger: URL { AgentDisplay.stateDir.appendingPathComponent("focus.jsonl") }

  /// Everything below runs here.
  private static let queue = DispatchQueue(label: "front-guard", qos: .userInteractive)
  private static var server: FrontServer!
  private static var rules = FrontRules()
  /// His last press or key, whatever it was for.
  private static var acted = FrontIntent()
  /// His last act that can bring another app forward: a press, Return, a shortcut, but not what
  /// he types.
  private static var choice = FrontIntent()
  /// His last act that chose another app: a press outside the front app, the app switcher, Return
  /// in a launcher, or one that brought an app forward.
  private static var chose = FrontIntent()
  private static var pressed = FrontIntent()
  /// The app whose window it was in.
  private static var pressedApp: FrontServer.App?
  /// His last pick in the Dock, the app switcher or Mission Control.
  private static var picked = FrontIntent()
  private static var answered = Answered()
  private static var restarts = Restarts()
  /// The app the guard itself just gave the front to, and when.
  private static var giving: (app: FrontServer.App, at: TimeInterval)?
  /// Apps that may come forward once whoever seems to ask: he chose them in the companion, or
  /// they were in front of him, quit and started again.
  private static var back: Set<FrontServer.App> = []

  /// Read once, as an app starts.
  private struct Known {
    let name: String
    let bundleID: String?
    let path: String?
  }
  private static var known: [FrontServer.App: Known] = [:]
  /// When the agents' apps started.
  private static var born: [FrontServer.App: TimeInterval] = [:]
  private static var frontNow: FrontServer.App?
  /// The app he was in last, which gets the front back.
  private static var home: FrontServer.App? {
    didSet {
      guard home != oldValue else { return }
      if let oldValue { homeBefore = (oldValue, ProcessInfo.processInfo.systemUptime) }
      Whereabouts.follow(home.flatMap(server.pid))
    }
  }
  /// The one before it, and until when: another app comes forward before macOS says that the
  /// one he was in quit.
  private static var homeBefore: (app: FrontServer.App, until: TimeInterval)?
  /// When each of the agents' apps last had to give the front back.
  private static var returns: [FrontServer.App: [TimeInterval]] = [:]
  private static var frontChanged: TimeInterval = 0
  /// Who asked for each app that came forward, as WindowServer's log says, and when.
  private static var askers: [FrontServer.App: (pid: pid_t?, at: TimeInterval)] = [:]
  /// The app that just came forward, until it is known whose doing that was.
  private static var undecided: (app: FrontServer.App, other: FrontServer.App, at: TimeInterval)?
  private static let commands = AgentCommands()
  /// Who started each of the agents' apps.
  private static var openers: [FrontServer.App: Opener] = [:]

  static func run() -> Never {
    guard let found = FrontServer.load else {
      log("front guard: this macOS lacks a call it needs")
      exit(0)
    }
    server = found
    // Who asked it something may be gone before the answer.
    signal(SIGPIPE, SIG_IGN)
    // Without the tap it could not tell his choices from an agent's.
    requireAccessibility(waiting: true)
    guard PersonTap.start(on: queue, press: press, key: keyed) else {
      log("front guard: macOS refused to tell of his presses")
      exit(1)
    }
    queue.sync {
      guard server.listen(on: queue, heard) else {
        log("front guard: LaunchServices refused to tell of launches")
        exit(1)
      }
      let running = server.running()
      let kept = KnownApps.load()
      rules.keep(kept.his.intersection(running))
      frontNow = server.front
      // At the first start of a login nothing is known, and what he is in is his. Later the kept
      // apps say so, and an agent's app that came forward while no guard ran is not.
      if !kept.valid, let frontNow { rules.keep([frontNow]) }
      let claimed = Set(Claims.all().filter(\.launched).map(\.pid))
      for app in running {
        let pid = server.pid(app)
        learn(app)
        rules.started(app, byAgent: kept.agents.contains(app) || pid.map { claimed.contains($0) || runByOther($0, app) != nil } == true)
      }
      if let frontNow, rules.agents.contains(frontNow), !isOff { homeNow().map { _ = give($0) } } else { home = frontNow }
      KnownApps.save(rules)
      commands.start()
      FrontLog.start(on: queue, asked)
      FrontSocket.start(on: queue, answer: answer)
    }
    log("front guard on")
    CFRunLoopRun()
    log("front guard: nothing left to listen to")
    exit(1)
  }

  // MARK: launches

  private static func heard(_ e: FrontServer.Event) {
    switch e.notice {
    case .launched:
      started(e.app, for: e.parent.flatMap(opener) ?? launchedByCommand(e.app, e.parent))
    case .born:
      if !rules.running.contains(e.app) { started(e.app, for: server.pid(e.app).flatMap { runByOther($0, e.app) }) }
    case .died:
      if let path = known.removeValue(forKey: e.app)?.path, !rules.agents.contains(e.app) {
        let now = ProcessInfo.processInfo.systemUptime
        let justLeft = homeBefore.map { $0.app == e.app && now - $0.until < 1 } == true
        restarts.ended(path, inFront: e.app == home || justLeft, at: now)
      }
      back.remove(e.app)
      askers[e.app] = nil
      born[e.app] = nil
      openers[e.app] = nil
      returns[e.app] = nil
      if home == e.app { home = nil }
      let wasAgents = rules.agents.contains(e.app)
      rules.ended(e.app)
      if wasAgents { KnownApps.save(rules) }
    case .cameToFront:
      cameToFront(e.app, from: e.other)
    }
  }

  private static func opener(_ pid: pid_t) -> Opener? {
    // A command may be over before it is looked at.
    guard processFacts(pid) != nil else { return commands.whose(pid) }
    return openerOf(behind: pid) { pid in
      guard let app = server.app(pid: pid), server.isVisibleApp(app) else { return nil }
      return rules.agents.contains(app)
    }
  }

  /// The agent's command that names an app whose launcher is over.
  private static func launchedByCommand(_ app: FrontServer.App, _ parent: pid_t?) -> Opener? {
    guard let parent, processFacts(parent) == nil else { return nil }
    learn(app)
    return commands.recent(but: server.pid(app)).last { names($0, app) }
  }

  /// Who ran an app's own binary, for an app LaunchServices did not launch. When the command that
  /// did has ended, what tells it from an app launchd started is that it runs among the processes
  /// of another app, the terminal's; what he runs himself follows his Return.
  private static func runByOther(_ pid: pid_t, _ app: FrontServer.App) -> Opener? {
    guard server.value(app, "LSLaunchedByLaunchServices") == nil, let facts = processFacts(pid) else { return nil }
    if facts.parent > 1 { return opener(facts.parent).map { Opener(host: $0.host, session: $0.session, command: processCommand(pid)) } }
    guard server.value(app, "ApplicationType") as? String == "Foreground",
          server.value(app, "LSApplicationCoalitionIDKey") == nil,
          !acted.covers(ProcessInfo.processInfo.systemUptime) else { return nil }
    return Opener(host: nil, session: "a command", command: processCommand(pid))
  }

  @discardableResult
  private static func learn(_ app: FrontServer.App) -> Known {
    let found = Known(name: server.name(app), bundleID: server.value(app, "CFBundleIdentifier") as? String,
                      path: server.value(app, "LSBundlePath") as? String)
    known[app] = found
    return found
  }

  private static func started(_ app: FrontServer.App, for opener: Opener?) {
    var byAgent = opener != nil
    let now = ProcessInfo.processInfo.systemUptime
    if let path = learn(app).path {
      let again = restarts.isHis(path, byAgentSession: opener?.host != nil, choseAt: chose.last, at: now)
      if again.his { byAgent = false }
      if again.back { back.insert(app) }
    }
    rules.started(app, byAgent: byAgent)
    guard byAgent else { return }
    born[app] = now
    openers[app] = opener
    KnownApps.save(rules)
    // It may have come forward before it was known whose it is.
    if undecided?.app == app { decide() }
  }

  // MARK: the front

  private static func cameToFront(_ app: FrontServer.App, from other: FrontServer.App?) {
    let now = ProcessInfo.processInfo.systemUptime
    if frontNow != app { frontChanged = now }
    frontNow = app
    undecided = nil
    let mine = giving.map { $0.app == app && now - $0.at < 1 } == true
    giving = nil
    guard !isLockScreen(app) else { return }
    guard !mine, back.remove(app) == nil, !isOff else { return home = app }
    // Another agent's app may just have taken his place, his app may have quit, and an agent's app
    // may be the first to show as he unlocks the screen.
    if let other, other != app, isHis(other) { home = other }
    guard let to = homeNow(), to != app else { return home = app }
    undecided = (app, to, now)
    decide()
    for wait in [settles, logIsLate] { queue.asyncAfter(deadline: .now() + wait) { decide() } }
  }

  private static func isHis(_ app: FrontServer.App) -> Bool {
    rules.running.contains(app) && !rules.agents.contains(app) && !isLockScreen(app)
  }

  /// The app he was in, or when that is gone the one behind it.
  private static func homeNow() -> FrontServer.App? {
    if let home, rules.running.contains(home), !isLockScreen(home) { return home }
    return server.frontToBack().first { isHis($0) && server.hasDockIcon($0) }
  }

  /// The tap tells of his act within this long after the app he chose with it came forward.
  private static let settles: TimeInterval = 0.03
  /// The log tells who asked within a few milliseconds, before or after LaunchServices tells of
  /// the app, but a busy Mac takes longer.
  private static let logIsLate: TimeInterval = 0.5

  /// The log says who asked for an app to come forward.
  private static func asked(_ request: FrontRequest) {
    let midnight = Calendar.current.startOfDay(for: Date())
    let at = ProcessInfo.processInfo.systemUptime - request.age(at: Date().timeIntervalSince(midnight))
    switch request.asker {
    case .connection(let connection):
      let asker = server.pid(connection: connection)
      // The program that had the app ask for itself is the one that counts.
      if asker == server.pid(request.app), let known = askers[request.app], abs(known.at - at) < 0.5 { break }
      askers[request.app] = (asker, at)
    case .program(let pid): askers[request.app] = (pid, at)
    }
    decide()
  }

  /// Whose doing the last change was, once enough is known.
  private static func decide() {
    guard let (app, other, at) = undecided, server.front == app else { return }
    let pid = server.pid(app)
    if pressedWindow(of: app) { return chosen(app, at: at) }
    let asker = askers[app].flatMap { $0.at > at - 0.3 && $0.at < at + 1 ? $0.pid : nil }
    // To undo a choice of his is worse than to be late with an agent's.
    guard asker != nil || ProcessInfo.processInfo.systemUptime - at >= logIsLate else { return }
    if let asker, isHisHand(asker) { return chosen(app, at: at) }
    if let asker, asker != pid, let who = opener(asker) { return giveBack(app, to: other, who, since: at) }
    let command = commands.recent(but: pid).last { names($0, app) }
    if asker != pid {
      let starts = commands.starts(but: pid) {
        // A script has the app ask for itself.
        names($0, app) && ($0.program as NSString?)?.lastPathComponent != "osascript"
      }
      if HisChoice.decide(at: at, choice: max(choice.last, lastPress()), commands: starts, born: born[app])
        || asker == nil && picked.covers(at) {
        // When the log never said so he keeps it, but the app stays the agent's.
        if asker == nil { return settled(app) }
        return chosen(app, at: at)
      }
      // The tap may not have told of his act yet.
      guard ProcessInfo.processInfo.systemUptime - at >= settles else { return }
    }
    if let command { return giveBack(app, to: other, command, since: at) }
    if rules.agents.contains(app) {
      return giveBack(app, to: other, openers[app] ?? Opener(host: nil, session: "an agent", command: nil), since: at)
    }
    settled(app)
    if !acted.covers(at) { record(.unexplained, app, nil, front: other) }
  }

  /// `app` stays in front.
  private static func settled(_ app: FrontServer.App) {
    undecided = nil
    askers[app] = nil
    home = app
  }

  private static func chosen(_ app: FrontServer.App, at t: TimeInterval) {
    settled(app)
    chose.acted(at: t)
    handOver(app)
  }

  /// The Dock, which has the app switcher too, and Mission Control ask only for what he picks.
  private static func isHisHand(_ pid: pid_t) -> Bool {
    ["com.apple.dock", "com.apple.WindowManager"].contains(NSRunningApplication(processIdentifier: pid)?.bundleIdentifier)
  }

  /// When the mouse button last went down, which macOS knows before the tap tells of it.
  private static func lastPress() -> TimeInterval {
    ProcessInfo.processInfo.systemUptime - CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: .leftMouseDown)
  }

  private static func pressedWindow(of app: FrontServer.App) -> Bool {
    let now = ProcessInfo.processInfo.systemUptime
    if now - pressed.last < 0.5, pressedApp == app { return true }
    // The tap may not have told of it yet. An app that started after it was not what he pressed.
    let last = lastPress()
    guard now - last < 0.1, last - pressed.last > 0.02, born[app].map({ $0 < last }) != false,
          let point = CGEvent(source: nil)?.location, let hit = server.window(at: point) else { return false }
    return hit.pid == server.pid(app)
  }

  private static func isLockScreen(_ app: FrontServer.App) -> Bool { known[app]?.bundleID == "com.apple.loginwindow" }

  private static func giveBack(_ app: FrontServer.App, to other: FrontServer.App, _ who: Opener, since: TimeInterval) {
    undecided = nil
    // It says nothing of who asks next.
    askers[app] = nil
    give(other)
    let now = ProcessInfo.processInfo.systemUptime
    let recent = returns[app, default: []].filter { now - $0 < 2 } + [now]
    returns[app] = recent
    // One that asks again and again would trade places with his app all along.
    if recent.count > 3, rules.agents.contains(app) { server.pid(app).flatMap(NSRunningApplication.init(processIdentifier:))?.hide() }
    record(.gaveBack, app, who, front: other, ms: Int((now - since) * 1000))
  }

  @discardableResult
  private static func give(_ app: FrontServer.App) -> Bool {
    giving = (app, ProcessInfo.processInfo.systemUptime)
    return server.bringForward(app, window: app == home ? Whereabouts.window : 0)
  }

  private static func names(_ who: Opener, _ app: FrontServer.App) -> Bool {
    guard let it = known[app] else { return false }
    return it.path.map(who.opens.map(\.path).contains) == true || BringsForward.names(
      program: who.program ?? "", command: who.command ?? "", app: it.name, bundleID: it.bundleID, bundlePath: it.path)
  }

  private static func handOver(_ app: FrontServer.App) {
    guard rules.agents.contains(app) else { return }
    rules.handOver(app)
    openers[app] = nil
    KnownApps.save(rules)
    record(.his, app, nil, front: nil)
  }

  // MARK: the user

  private static func press(at point: CGPoint) {
    let now = ProcessInfo.processInfo.systemUptime
    acted.acted(at: now)
    pressed.acted(at: now)
    choice.acted(at: now)
    pressedApp = nil
    guard let hit = server.window(at: point), let app = server.app(pid: hit.pid) else { return chose.acted(at: now) }
    pressedApp = app
    if isHisHand(hit.pid) { picked.acted(at: now) }
    // His press may have brought the app forward before the guard is told of the press.
    if app != server.front || now - frontChanged < 0.5 { chose.acted(at: now) }
    handOver(app)
  }

  private static func keyed(_ key: PersonTap.Key) {
    let now = ProcessInfo.processInfo.systemUptime
    acted.acted(at: now)
    switch key {
    case .typed: break
    case .shortcut: choice.acted(at: now)
    case .switched:
      choice.acted(at: now)
      picked.acted(at: now)
      chose.acted(at: now)
    case .confirm:
      choice.acted(at: now)
      let pressedAt = Date().timeIntervalSince1970
      DispatchQueue.global(qos: .userInitiated).asyncAfter(deadline: .now() + Answered.readsWithin) {
        // The terminals' clock is the wall's, his acts' the Mac's uptime.
        let read = sessionTerminals().mapValues { $0 + now - pressedAt }
        queue.async { answered.returned(at: now, read: read) }
      }
      if let holder = server.keyboard, holder != server.front || !server.hasDockIcon(holder) { chose.acted(at: now) }
    }
  }

  // MARK: what agents and the companion ask

  private static func answer(_ ask: FrontSocket.Ask) -> [String: Any] {
    guard let app = server.app(pid: ask.pid) else { return ["error": "no app runs as pid \(ask.pid)"] }
    switch ask.op {
    case .show(let why, let session, let pressed):
      let who = opener(ask.asker)
      return show(app, why, for: who, session: who?.host ?? session, pressed: pressed && who?.host == nil)
    case .choose:
      handOver(app)
      back.insert(app)
      return ["shown": give(app)]
    }
  }

  /// How long a page takes to ask for the window he clicked for.
  private static let clickAsksWithin: TimeInterval = 3

  /// An agent has a window for him. It comes forward while he waits for it, having just answered
  /// that very session, or having just clicked for it in a page of the asker's (`pressed`); else
  /// it waits in the menu.
  private static func show(_ app: FrontServer.App, _ why: String, for who: Opener?, session: pid_t?,
                           pressed click: Bool) -> [String: Any] {
    let asked = Opener(host: who?.host, session: who?.session ?? "an agent", command: nil)
    let front = server.front
    let now = ProcessInfo.processInfo.systemUptime
    let waits = click ? pressed.last == acted.last && now - pressed.last <= clickAsksWithin
      : session.map { answered.waits(for: $0, choseAt: max(chose.last, frontChanged), now: now) } == true
    let locked = frontNow.map(isLockScreen) == true
    guard !locked, waits else {
      record(.waiting, app, asked, front: front, said: why)
      let why = locked ? "the screen is locked" : click ? "he did not just click"
        : session == nil ? "no agent session given" : "he did not just answer this session"
      return ["shown": false, "reason": why]
    }
    rules.handOver(app)
    KnownApps.save(rules)
    let shown = give(app)
    record(.shown, app, asked, front: front, said: why)
    return shown ? ["shown": true] : ["shown": false, "reason": "macOS refused"]
  }

  // MARK: the ledger

  static func latest(_ count: Int) -> [FocusEvent] { FocusEvent.latest(tail(), count) }

  static func waiting() -> [FocusEvent] { FocusEvent.waiting(tail()).filter { kill($0.pid, 0) == 0 } }

  private static func tail() -> Substring {
    guard let file = try? FileHandle(forReadingFrom: ledger), let size = try? file.seekToEnd() else { return "" }
    // The end of the file holds the newest lines, each far shorter than this.
    try? file.seek(toOffset: size > 65536 ? size - 65536 : 0)
    guard let data = try? file.readToEnd() else { return "" }
    return Substring(decoding: data, as: UTF8.self)
  }

  /// `agent-screen show` with no guard to ask: the window waits in the menu.
  static func waits(_ pid: pid_t, _ why: String) {
    let app = NSRunningApplication(processIdentifier: pid)?.localizedName ?? "pid \(pid)"
    write(FocusEvent(time: Date().timeIntervalSince1970, kind: .waiting, app: app, pid: pid, session: "an agent", command: why))
  }

  /// `said` is what an agent says its window is for.
  private static func record(_ kind: FocusEvent.Kind, _ app: FrontServer.App, _ who: Opener?, front: FrontServer.App?,
                             ms: Int? = nil, said: String? = nil) {
    write(FocusEvent(time: Date().timeIntervalSince1970, kind: kind, app: server.name(app), pid: server.pid(app) ?? 0,
                     session: who?.session, sessionPid: who?.host,
                     command: said ?? who?.command.map { FocusEvent.brief($0, program: who?.program) },
                     front: front.map(server.name), ms: ms))
  }

  private static func write(_ event: FocusEvent) {
    guard var line = try? JSONEncoder().encode(event) else { return }
    line.append(0x0A)
    if let size = (try? FileManager.default.attributesOfItem(atPath: ledger.path))?[.size] as? Int, size > 1 << 20 {
      rename(ledger.path, ledger.path + ".old")
    }
    let fd = open(ledger.path, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0o600)
    guard fd >= 0 else { return }
    line.withUnsafeBytes { _ = Darwin.write(fd, $0.baseAddress, $0.count) }
    close(fd)
  }
}

/// The window he is in: it may be the second of two, or fill a desktop of its own, which macOS
/// leaves as another app comes forward. So it is kept from before that.
enum Whereabouts {
  private static let lock = OSAllocatedUnfairLock(initialState: CGWindowID(0))
  private static var observer: AXObserver?

  /// 0 when it is not known.
  static var window: CGWindowID { lock.withLock { $0 } }

  static func follow(_ pid: pid_t?) {
    lock.withLock { $0 = 0 }
    DispatchQueue.main.async {
      if let observer { CFRunLoopRemoveSource(CFRunLoopGetMain(), AXObserverGetRunLoopSource(observer), .commonModes) }
      observer = nil
      guard let pid else { return }
      let app = AXUIElementCreateApplication(pid)
      AXUIElementSetMessagingTimeout(app, 0.2)
      AXObserverCreate(pid, { _, app, _, _ in Whereabouts.look(app) }, &observer)
      if let observer {
        AXObserverAddNotification(observer, app, kAXFocusedWindowChangedNotification as CFString, nil)
        CFRunLoopAddSource(CFRunLoopGetMain(), AXObserverGetRunLoopSource(observer), .commonModes)
      }
      look(app)
    }
  }

  private static func look(_ element: AXUIElement) {
    var pid: pid_t = 0
    AXUIElementGetPid(element, &pid)
    let app = AXUIElementCreateApplication(pid)
    // The tap that tells of his acts waits meanwhile, and the app may hang.
    AXUIElementSetMessagingTimeout(app, 0.2)
    let id = axElement(app, kAXFocusedWindowAttribute).flatMap(windowID) ?? 0
    // Not the one it falls back to as another app takes the front.
    guard NSWorkspace.shared.frontmostApplication?.processIdentifier == pid else { return }
    lock.withLock { $0 = id }
  }
}

/// The commands agents ran in the last few seconds that can bring an app forward, which are over
/// in less time than it takes to be told what they did. The kernel tells of each process an agent's
/// harness starts, and of each those start.
final class AgentCommands {
  private struct Ran {
    let pid: pid_t
    let who: Opener
    let at: TimeInterval
    /// When it ended.
    var over: TimeInterval?
  }

  /// How long a command that is over is remembered.
  private static let remembers: TimeInterval = 1.5

  /// Of its own: a command may be over before the guard is done with what it is at.
  private let own = DispatchQueue(label: "agent-commands", qos: .userInteractive)
  private let kernel = kqueue()
  /// The harness each followed process belongs to.
  private var hosts: [pid_t: pid_t] = [:]
  /// Those that ended lately, and the harness they belonged to.
  private var gone: [pid_t: (host: pid_t, at: TimeInterval)] = [:]
  private var ran: [Ran] = []
  private var source: DispatchSourceRead?
  private var rescan: DispatchSourceTimer?
  /// The processes there were at the last look.
  private var seen: Set<pid_t> = []
  private var looks = 0

  func start() {
    guard kernel >= 0 else { return log("front guard: no kqueue: \(String(cString: strerror(errno)))") }
    let source = DispatchSource.makeReadSource(fileDescriptor: kernel, queue: own)
    source.setEventHandler { [unowned self] in drain() }
    source.resume()
    self.source = source
    let timer = DispatchSource.makeTimerSource(queue: own)
    timer.schedule(deadline: .now(), repeating: 0.5, leeway: .milliseconds(100))
    timer.setEventHandler { [unowned self] in lookForHosts() }
    timer.resume()
    rescan = timer
  }

  /// A harness runs its first command a second or more after its own start. Most looks take in
  /// only what is new since the one before; a shell may turn into a harness later, by `exec`.
  private func lookForHosts() {
    let now = Set(allPids())
    let look = looks % 4 == 0 ? now : now.subtracting(seen)
    // One that just forked may not run its program yet, so it is looked at once more.
    seen = now.subtracting(look.subtracting(seen))
    looks += 1
    for pid in look where hosts[pid] == nil && agentHosts.contains(processFacts(pid)?.name ?? "") { follow(pid, host: pid) }
  }

  /// When the commands that `match` started. An app an agent runs by its own binary is one too,
  /// so `but` leaves out the app in question.
  func starts(but app: pid_t?, _ match: (Opener) -> Bool) -> [TimeInterval] {
    own.sync { ran }.filter { $0.pid != app && match($0.who) }.map(\.at)
  }

  /// Those that run now or just did, oldest first.
  func recent(but app: pid_t?) -> [Opener] {
    own.sync {
      drain()
      forget()
      return ran.filter { $0.pid != app }.map(\.who)
    }
  }

  /// The agent a process of these belongs to, also when it just ended.
  func whose(_ pid: pid_t) -> Opener? {
    own.sync {
      drain()
      forget()
      guard let host = hosts[pid] ?? gone[pid]?.host, let name = processFacts(host)?.name else { return nil }
      let it = ran.last { $0.pid == pid }?.who
      return Opener(host: host, session: Labels.session(host: name, pid: host, cwd: processCwd(host)),
                    command: it?.command, program: it?.program)
    }
  }

  private func forget() {
    let now = ProcessInfo.processInfo.systemUptime
    gone = gone.filter { now - $0.value.at < 5 }
    ran.removeAll { $0.over.map { now - $0 > Self.remembers } == true }
  }

  private func follow(_ pid: pid_t, host: pid_t) {
    guard hosts[pid] == nil else { return }
    var change = Darwin.kevent(ident: UInt(pid), filter: Int16(EVFILT_PROC), flags: UInt16(EV_ADD | EV_CLEAR),
                        fflags: UInt32(NOTE_FORK) | UInt32(NOTE_EXEC) | UInt32(NOTE_EXIT), data: 0, udata: nil)
    guard kevent(kernel, &change, 1, nil, 0, nil) == 0 else { return }
    hosts[pid] = host
    // It may have run its program or started others before it was followed.
    note(pid)
    children(of: pid, host: host)
  }

  private func children(of pid: pid_t, host: pid_t) {
    var found = [pid_t](repeating: 0, count: 128), n: Int32 = 0
    repeat {
      found += found
      n = proc_listchildpids(pid, &found, Int32(found.count * MemoryLayout<pid_t>.size))
    } while n >= found.count
    for child in found.prefix(Int(max(0, n))) where child > 0 { follow(child, host: host) }
  }

  private func note(_ pid: pid_t) {
    guard let program = processPath(pid), let command = processCommand(pid),
          BringsForward.could(program: program, command: command), let host = hosts[pid],
          let name = processFacts(host)?.name else { return }
    let who = Opener(host: host, session: Labels.session(host: name, pid: host, cwd: processCwd(host)),
                     command: command, program: program, opens: Opens.apps(program: program, command: command, pid: pid))
    // It may be told of late.
    let age = processFacts(pid).map { Date().timeIntervalSince($0.started) } ?? 0
    // Followed and then told of its start, the same process is noted twice.
    forget()
    ran.removeAll { $0.pid == pid }
    ran.append(Ran(pid: pid, who: who, at: ProcessInfo.processInfo.systemUptime - age))
  }

  private func drain() {
    var events = [Darwin.kevent](repeating: .init(), count: 128)
    var none = timespec()
    while true {
      let n = kevent(kernel, nil, 0, &events, Int32(events.count), &none)
      guard n > 0 else { return }
      for e in events.prefix(Int(n)) {
        let pid = pid_t(e.ident)
        guard let host = hosts[pid] else { continue }
        if e.fflags & UInt32(NOTE_EXEC) != 0 { note(pid) }
        if e.fflags & UInt32(NOTE_FORK) != 0 { children(of: pid, host: host) }
        if e.fflags & UInt32(NOTE_EXIT) != 0 {
          hosts[pid] = nil
          gone[pid] = (host, ProcessInfo.processInfo.systemUptime)
          if let i = ran.firstIndex(where: { $0.pid == pid && $0.over == nil }) { ran[i].over = ProcessInfo.processInfo.systemUptime }
        }
      }
    }
  }
}

/// Tells who asked for each app that comes forward, a few milliseconds later. The system's log is
/// the only place that says so.
enum FrontLog {
  private static let knock = Logger(subsystem: "dev.aktan.front-guard", category: "log")
  private static let knockEvery: TimeInterval = 5
  /// A busy Mac may take seconds.
  private static let patience: TimeInterval = 15
  private static var stream: Process?
  private static var rest = Data()
  private static var heardAt: TimeInterval = 0
  private static var timer: DispatchSourceTimer?

  static func start(on queue: DispatchQueue, _ heard: @escaping (FrontRequest) -> Void) {
    // One that outlived a guard that was killed.
    for pid in allPids() where processFacts(pid).map({ $0.name == "log" && $0.parent == 1 }) == true
      && processCommand(pid)?.contains("dev.aktan.front-guard") == true { kill(pid, SIGKILL) }
    open(on: queue, heard)
    // It may stop telling without ending. The guard logs a line of its own now and then, and
    // starts it again when that does not come back.
    let timer = DispatchSource.makeTimerSource(queue: queue)
    timer.schedule(deadline: .now() + 1, repeating: knockEvery, leeway: .milliseconds(500))
    timer.setEventHandler {
      knock.info("knock")
      guard ProcessInfo.processInfo.systemUptime - heardAt > patience, let stream else { return }
      log("front guard: the log is silent; started again")
      heardAt = ProcessInfo.processInfo.systemUptime
      if stream.isRunning { kill(stream.processIdentifier, SIGKILL) } else { open(on: queue, heard) }
    }
    timer.resume()
    self.timer = timer
  }

  private static func open(on queue: DispatchQueue, _ heard: @escaping (FrontRequest) -> Void) {
    let stream = Process(), out = Pipe()
    stream.executableURL = URL(fileURLWithPath: "/usr/bin/log")
    stream.arguments = ["stream", "--level", "info", "--style", "compact", "--predicate",
                        "\(FrontRequest.predicate) OR subsystem == \"dev.aktan.front-guard\""]
    stream.standardOutput = out
    stream.standardError = FileHandle.nullDevice
    out.fileHandleForReading.readabilityHandler = { file in
      let data = file.availableData
      queue.async {
        guard FrontLog.stream === stream else { return }
        rest.append(data)
        while let end = rest.firstIndex(of: 0x0A) {
          let line = String(decoding: rest[..<end], as: UTF8.self)
          rest.removeSubrange(...end)
          heardAt = ProcessInfo.processInfo.systemUptime
          FrontRequest(line: line).map(heard)
        }
      }
    }
    stream.terminationHandler = { _ in
      queue.asyncAfter(deadline: .now() + 1) {
        guard FrontLog.stream === stream else { return }
        out.fileHandleForReading.readabilityHandler = nil
        rest = Data()
        log("front guard: the log ended (\(stream.terminationStatus)); started again")
        open(on: queue, heard)
      }
    }
    FrontLog.stream = stream
    heardAt = ProcessInfo.processInfo.systemUptime
    do { try stream.run() } catch { log("front guard: no log: \(error)") }
  }
}

/// Where agents and the companion ask the guard, `~/.agent-display/front-guard.sock`,
/// for this user only: one JSON object a line each way.
///
/// - `{"op": "show", "pid": N, "why": TEXT, "session": PID, "pressed": BOOL}` (`agent-screen show`).
/// - `{"op": "choose", "pid": N}`: his click in the companion's menu.
enum FrontSocket {
  struct Ask {
    enum Op {
      case show(why: String, session: pid_t?, pressed: Bool)
      case choose
    }
    let op: Op
    let pid: pid_t
    let asker: pid_t
  }

  private static var path: String { AgentDisplay.stateDir.appendingPathComponent("front-guard.sock").path }
  private static var listener: DispatchSourceRead?
  private static var connections: [Int32: (source: DispatchSourceRead, text: Data)] = [:]

  private static func address() -> sockaddr_un {
    var addr = sockaddr_un()
    addr.sun_family = sa_family_t(AF_UNIX)
    withUnsafeMutableBytes(of: &addr.sun_path) { $0.copyBytes(from: Array(path.utf8.prefix($0.count - 1))) }
    return addr
  }

  static func start(on queue: DispatchQueue, answer: @escaping (Ask) -> [String: Any]) {
    unlink(path)
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    var addr = address()
    let old = umask(0o077)
    let bound = withUnsafePointer(to: &addr) {
      $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size)) }
    }
    umask(old)
    guard fd >= 0, bound == 0, listen(fd, 64) == 0 else {
      return log("front guard: socket: \(String(cString: strerror(errno)))")
    }
    let source = DispatchSource.makeReadSource(fileDescriptor: fd, queue: queue)
    source.setEventHandler {
      let c = accept(fd, nil, nil)
      guard c >= 0 else { return }
      _ = fcntl(c, F_SETFL, fcntl(c, F_GETFL) | O_NONBLOCK)
      _ = fcntl(c, F_SETFD, FD_CLOEXEC)
      let read = DispatchSource.makeReadSource(fileDescriptor: c, queue: queue)
      read.setEventHandler { hear(c, answer) }
      read.setCancelHandler { close(c) }
      connections[c] = (read, Data())
      read.resume()
    }
    source.resume()
    listener = source
  }

  private static func hear(_ c: Int32, _ answer: (Ask) -> [String: Any]) {
    var bytes = [UInt8](repeating: 0, count: 4096)
    let n = read(c, &bytes, bytes.count)
    if n < 0 && (errno == EAGAIN || errno == EINTR) { return }
    connections[c]?.text.append(contentsOf: bytes.prefix(max(0, n)))
    let waiting = connections[c]?.text.count ?? 0
    guard n > 0, waiting < 1 << 16 else {
      connections.removeValue(forKey: c)?.source.cancel()
      return
    }
    while let end = connections[c]?.text.firstIndex(of: 0x0A), let line = connections[c]?.text[..<end] {
      let said = parse(Data(line), c).map(answer) ?? ["error": "not a request"]
      connections[c]?.text.removeSubrange(...end)
      guard var reply = try? JSONSerialization.data(withJSONObject: said, options: .sortedKeys) else { continue }
      reply.append(0x0A)
      reply.withUnsafeBytes { _ = write(c, $0.baseAddress, $0.count) }
    }
  }

  private static func parse(_ line: Data, _ c: Int32) -> Ask? {
    var asker: pid_t = 0
    var size = socklen_t(MemoryLayout<pid_t>.size)
    guard getsockopt(c, SOL_LOCAL, LOCAL_PEERPID, &asker, &size) == 0,
          let said = try? JSONSerialization.jsonObject(with: line) as? [String: Any], let pid = said["pid"] as? Int else { return nil }
    let op: Ask.Op
    switch said["op"] as? String {
    case "show":
      guard let why = said["why"] as? String, !why.isEmpty else { return nil }
      op = .show(why: String(why.prefix(200)), session: (said["session"] as? Int).map { pid_t(truncatingIfNeeded: $0) },
                 pressed: said["pressed"] as? Bool == true)
    case "choose":
      // Only the companion passes on a click of his.
      guard processPath(asker) == processPath(getpid()) else { return nil }
      op = .choose
    default: return nil
    }
    return Ask(op: op, pid: pid_t(truncatingIfNeeded: pid), asker: asker)
  }

  /// Asks the running guard and answers its reply; nil when none answers within 2 s.
  static func ask(_ request: [String: Any]) -> [String: Any]? {
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    guard fd >= 0 else { return nil }
    defer { close(fd) }
    var limit = timeval(tv_sec: 2, tv_usec: 0)
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &limit, socklen_t(MemoryLayout<timeval>.size))
    var addr = address()
    let connected = withUnsafePointer(to: &addr) {
      $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size)) }
    }
    guard connected == 0, var line = try? JSONSerialization.data(withJSONObject: request) else { return nil }
    line.append(0x0A)
    guard line.withUnsafeBytes({ write(fd, $0.baseAddress, $0.count) }) == line.count else { return nil }
    var reply = [UInt8](repeating: 0, count: 4096)
    let n = read(fd, &reply, reply.count)
    return n > 0 ? try? JSONSerialization.jsonObject(with: Data(reply.prefix(n))) as? [String: Any] : nil
  }

  /// `agent-screen show --pid N --why TEXT [--session PID | --pressed]`.
  static func show(_ arguments: [String]) -> Never {
    func option(_ name: String) -> String? {
      arguments.firstIndex(of: name).flatMap { arguments.indices.contains($0 + 1) ? arguments[$0 + 1] : nil }
    }
    guard let pid = option("--pid").flatMap(pid_t.init), let why = option("--why"), !why.isEmpty else {
      print(usage)
      exit(2)
    }
    var request: [String: Any] = ["op": "show", "pid": Int(pid), "why": why]
    request["session"] = option("--session").flatMap { Int($0) }
    request["pressed"] = arguments.contains("--pressed")
    let said = ask(request) ?? {
      // Nobody can tell whether he waits for it, so it waits for him.
      FrontGuard.waits(pid, why)
      return ["shown": false, "reason": "the front guard is not running"]
    }()
    let line = try? JSONSerialization.data(withJSONObject: said, options: .sortedKeys)
    print(line.map { String(decoding: $0, as: UTF8.self) } ?? "{}")
    exit(said["error"] == nil ? 0 : 1)
  }
}

/// Which apps are agents' and which of those he took over, kept so that a guard started again
/// knows. App numbers start over at each login, so the file names the login it is from.
enum KnownApps {
  private static var file: URL { AgentDisplay.stateDir.appendingPathComponent("front-apps") }

  /// The audit session, and when the Mac started.
  private static var login: String {
    var info = auditinfo_addr_t()
    getaudit_addr(&info, Int32(MemoryLayout<auditinfo_addr_t>.size))
    var boot = timeval()
    var size = MemoryLayout<timeval>.size
    sysctlbyname("kern.boottime", &boot, &size, nil, 0)
    return "login \(info.ai_asid) \(boot.tv_sec)"
  }

  /// `valid` when a guard of this login wrote it.
  static func load() -> (valid: Bool, his: Set<FrontServer.App>, agents: Set<FrontServer.App>) {
    let lines = ((try? String(contentsOf: file, encoding: .utf8)) ?? "").split(separator: "\n")
    guard lines.first.map(String.init) == login else { return (false, [], []) }
    func apps(_ kind: String) -> Set<FrontServer.App> {
      Set(lines.filter { $0.hasPrefix(kind + " ") }.compactMap { FrontServer.App($0.dropFirst(kind.count + 1)) })
    }
    return (true, apps("his"), apps("agent"))
  }

  static func save(_ rules: FrontRules) {
    let lines = [login] + rules.his.map { "his \($0)" } + rules.agents.map { "agent \($0)" }
    try? PrivateFile.write(Data(lines.joined(separator: "\n").utf8), to: file)
  }
}

/// Hears the user's presses and the keys that choose an app. It only listens: his input is never
/// held up or changed. Input a program posted says so by its source process and is not his when
/// an agent is behind it.
enum PersonTap {
  enum Key: Sendable {
    /// Command let go after Tab.
    case switched
    /// Return, which opens what Spotlight or a launcher shows.
    case confirm
    /// A key with a modifier, or a function key, which can be some app's shortcut.
    case shortcut
    case typed
  }

  private static var port: CFMachPort?
  private static var switching = false
  private static var queue: DispatchQueue!
  private static var press: ((CGPoint) -> Void)!
  private static var key: ((Key) -> Void)!

  static func start(on queue: DispatchQueue, press: @escaping (CGPoint) -> Void, key: @escaping (Key) -> Void) -> Bool {
    (self.queue, self.press, self.key) = (queue, press, key)
    let kinds: [CGEventType] = [.leftMouseDown, .rightMouseDown, .otherMouseDown, .keyDown, .flagsChanged]
    let mask = kinds.reduce(CGEventMask(0)) { $0 | 1 << $1.rawValue }
    guard let port = CGEvent.tapCreate(tap: .cgSessionEventTap, place: .headInsertEventTap, options: .listenOnly,
                                       eventsOfInterest: mask, callback: { _, type, event, _ in
      PersonTap.hear(type, event)
      return Unmanaged.passUnretained(event)
    }, userInfo: nil) else { return false }
    self.port = port
    CFRunLoopAddSource(CFRunLoopGetMain(), CFMachPortCreateRunLoopSource(nil, port, 0), .commonModes)
    return true
  }

  private static func hear(_ type: CGEventType, _ event: CGEvent) {
    switch type {
    case .tapDisabledByTimeout, .tapDisabledByUserInput:
      if let port { CGEvent.tapEnable(tap: port, enable: true) }
    case .keyDown:
      guard !postedByProgram(event) else { return }
      let code = event.getIntegerValueField(.keyboardEventKeycode)
      let modified = !event.flags.isDisjoint(with: [.maskCommand, .maskControl, .maskAlternate, .maskSecondaryFn])
      switching = switching || code == 48 && event.flags.contains(.maskCommand)
      let kind: Key = code == 36 || code == 76 ? .confirm : modified ? .shortcut : .typed
      queue.async { key(kind) }
    case .flagsChanged:
      guard switching, !event.flags.contains(.maskCommand) else { return }
      switching = false
      queue.async { key(.switched) }
    default:
      guard !postedByProgram(event) else { return }
      let point = event.location
      queue.async { press(point) }
    }
  }

  /// Input an agent's process posted into his. A stand-in for him, a remote desktop or a text
  /// expander, is an app or a program of macOS.
  private static func postedByProgram(_ event: CGEvent) -> Bool {
    let source = pid_t(event.getIntegerValueField(.eventSourceUnixProcessID))
    return source > 0 && agentHost(of: source) != nil
  }
}

/// The app `open` hands a link or a file to when the command names none.
enum Opens {
  static func apps(program: String, command: String, pid: pid_t) -> [URL] {
    guard (program as NSString).lastPathComponent == "open" else { return [] }
    let words = command.split(separator: " ").dropFirst()
    guard !words.contains(where: { ["-a", "-b"].contains($0) }) else { return [] }
    return words.filter { !$0.hasPrefix("-") }.compactMap { word in
      let what = word.contains("://") || word.hasPrefix("mailto:") ? URL(string: String(word))
        : URL(fileURLWithPath: String(word), relativeTo: processCwd(pid).map { URL(fileURLWithPath: $0, isDirectory: true) })
      return what.flatMap(NSWorkspace.shared.urlForApplication(toOpen:))
    }
  }
}
