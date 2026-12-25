import Foundation

/// Whose app each running one is.
public struct FrontRules: Equatable, Sendable {
  /// An app as LaunchServices numbers it, never reused within a login session.
  public typealias App = UInt64

  public private(set) var running: Set<App> = []
  /// The agents' apps, which he has not taken over.
  public private(set) var agents: Set<App> = []
  /// Agents' apps he chose himself: his from then on, whatever an agent does with them.
  public private(set) var his: Set<App> = []

  public init() {}

  /// His by an earlier run of the guard, or in front of him as this one starts.
  public mutating func keep(_ apps: Set<App>) { his.formUnion(apps) }

  public mutating func started(_ app: App, byAgent: Bool) {
    running.insert(app)
    if byAgent && !his.contains(app) { agents.insert(app) }
  }

  public mutating func ended(_ app: App) {
    running.remove(app)
    agents.remove(app)
    his.remove(app)
  }

  public mutating func handOver(_ app: App) {
    if agents.remove(app) != nil { his.insert(app) }
  }
}

/// When the user last did something that explains what an app does next.
public struct FrontIntent: Sendable {
  /// A choice in the Dock, the app switcher or Spotlight lands within this long; an app opened
  /// that way is his by its launcher, however long it takes.
  public static let landsWithin: TimeInterval = 1.5

  public private(set) var last = -Double.infinity

  public init() {}

  public mutating func acted(at t: TimeInterval) { last = max(last, t) }

  /// He may have asked for what is happening now.
  public func covers(_ t: TimeInterval, within: TimeInterval = landsWithin) -> Bool { t - last <= within }
}

/// His apps that just quit. One that starts again right away is still his: apps restart
/// themselves through a helper that nobody seems to have started, and an agent that rebuilds the
/// app he has in front opens it again.
public struct Restarts: Sendable {
  public static let within: TimeInterval = 60

  private struct Ended {
    let path: String
    let inFront: Bool
    let at: TimeInterval
  }
  private var ended: [Ended] = []

  public init() {}

  public mutating func ended(_ path: String, inFront: Bool, at t: TimeInterval) {
    ended.removeAll { $0.path == path || t - $0.at > Self.within }
    ended.append(Ended(path: path, inFront: inFront, at: t))
  }

  /// Whether the app now starting from `path` is his again: `back` when it was in front and he
  /// has chosen no other since, so it comes forward again.
  public func isHis(_ path: String, byAgentSession: Bool, choseAt: TimeInterval, at t: TimeInterval) -> (his: Bool, back: Bool) {
    guard let e = ended.last(where: { $0.path == path && t - $0.at <= Self.within }) else { return (false, false) }
    let back = e.inFront && choseAt < e.at
    return (back || !byAgentSession, back)
  }
}

/// The agent session he answered last, such as "go ahead" before a sign-in. Its window may come
/// forward (`agent-screen show`) while he still waits for it; any other has to wait in the menu.
public struct Answered: Sendable {
  public static let recent: TimeInterval = 30
  /// A terminal reads his Return within this long.
  public static let readsWithin: TimeInterval = 0.5

  public private(set) var session: pid_t?
  private var at = -Double.infinity

  public init() {}

  /// He pressed Return at `t`; `read` is when each session's terminal last read input.
  public mutating func returned(at t: TimeInterval, read: [pid_t: TimeInterval]) {
    let took = read.filter { $0.value >= t - 0.05 && $0.value <= t + Self.readsWithin }
    // Only one terminal has his keyboard.
    session = took.count == 1 ? took.first?.key : nil
    at = t
  }

  /// Whether he waits for `session`: he answered it a moment ago and has gone nowhere else since.
  public func waits(for session: pid_t, choseAt: TimeInterval, now: TimeInterval) -> Bool {
    self.session == session && now - at <= Self.recent && choseAt <= at
  }
}

/// One line of `~/.agent-display/focus.jsonl`: an app an agent opened or brought forward, and
/// what became of the front.
public struct FocusEvent: Codable, Equatable, Sendable {
  public enum Kind: String, Codable, Sendable {
    /// An agent brought an app forward; the front went back after `ms`.
    case gaveBack = "gave_back"
    /// He chose an agent's app; it is his now.
    case his
    /// An agent had a window for him and it came forward (`agent-screen show`).
    case shown
    /// An agent has a window for him, which waits in the menu; `command` says what for.
    case waiting
    /// An app came forward with no act of his before it and no agent found behind it.
    case unexplained
  }

  public let time: Double
  public let kind: Kind
  public let app: String
  public let pid: pid_t
  /// The agent session: its name and its harness's pid.
  public let session: String?
  public let sessionPid: pid_t?
  /// The command that opened the app or brought it forward.
  public let command: String?
  /// The app he was in.
  public let front: String?
  public let ms: Int?

  public init(time: Double, kind: Kind, app: String, pid: pid_t, session: String? = nil, sessionPid: pid_t? = nil,
              command: String? = nil, front: String? = nil, ms: Int? = nil) {
    self.time = time
    self.kind = kind
    self.app = app
    self.pid = pid
    self.session = session
    self.sessionPid = sessionPid
    self.command = command
    self.front = front
    self.ms = ms
  }

  enum CodingKeys: String, CodingKey {
    case time, kind, app, pid, session, command, front, ms
    case sessionPid = "session_pid"
  }

  /// A command as the ledger keeps it: enough to know which it was, without what it carried. A
  /// script's text, all of a link but its site, and any other program's arguments can hold a
  /// password or a message.
  public static func brief(_ command: String, program: String?) -> String {
    let words = command.split(separator: " ", omittingEmptySubsequences: true)
    guard let first = words.first else { return "" }
    switch (first as NSString).lastPathComponent {
    case "osascript":
      let app = command.range(of: #"application (id )?"[^"]*""#, options: .regularExpression).map { command[$0] }
      return app.map { "\(first) … \($0)" } ?? String(first)
    case "open":
      let kept = words.map { word -> Substring in
        guard let site = word.range(of: "://"), let cut = word[site.upperBound...].firstIndex(where: { "/?#".contains($0) }) else { return word }
        return word[..<cut] + "/…"
      }
      // What follows is for the app it opens.
      return String(kept.prefix { $0 != "--args" }.joined(separator: " ").prefix(200))
    default: return program ?? String(first)
    }
  }

  /// Windows that wait for him: asked for, and neither shown nor chosen by him since.
  public static func waiting(_ text: Substring) -> [FocusEvent] {
    let decoder = JSONDecoder()
    var open: [FocusEvent] = []
    for line in text.split(separator: "\n") {
      guard let e = try? decoder.decode(FocusEvent.self, from: Data(line.utf8)) else { continue }
      if [.waiting, .shown, .his].contains(e.kind) { open.removeAll { $0.pid == e.pid } }
      if e.kind == .waiting { open.append(e) }
    }
    return open
  }

  /// The newest `count` events an agent caused, newest first, from the ledger's text. A line cut
  /// short by a crash is skipped.
  public static func latest(_ text: Substring, _ count: Int) -> [FocusEvent] {
    let decoder = JSONDecoder()
    return Array(text.split(separator: "\n").reversed().lazy
      .compactMap { try? decoder.decode(FocusEvent.self, from: Data($0.utf8)) }
      .filter { $0.kind == .gaveBack }.prefix(count))
  }
}

/// Whether a command brings a given app forward: `open` and `osascript` name it, and a tool that
/// ships inside an app, as `utmctl` in UTM or `code` in Visual Studio Code, asks that app. Nothing
/// else tells who brought an app that already ran forward, so any other command is not taken for
/// the cause.
public enum BringsForward {
  /// Worth remembering at all: `program` is the path of the command's executable. `open -g` and
  /// `-R` leave the app behind, a browser started without a window, or one of its helpers, has
  /// nothing to show, and a script whose text only asks an app for something leaves it behind too.
  public static func could(program: String, command: String) -> Bool {
    let words = command.split(separator: " ")
    if (program as NSString).lastPathComponent == "open" {
      return !words.contains { $0 == "-g" || $0 == "-R" || $0 == "--background" }
    }
    if words.contains(where: { $0.hasPrefix("--headless") || $0.hasPrefix("--type=") }) { return false }
    if (program as NSString).lastPathComponent == "osascript" {
      // One in a file does not show what it does.
      return !words.contains("-e") || ["activate", "frontmost", "open", "reveal", "reopen", "run"].contains {
        command.range(of: "\\b\($0)\\b", options: [.regularExpression, .caseInsensitive]) != nil
      }
    }
    return inApp(program) || inApp(command)
  }

  public static func names(program: String, command: String, app: String, bundleID: String?, bundlePath: String?) -> Bool {
    if let bundlePath, [program, command].contains(where: { isTool($0, of: bundlePath) }) { return true }
    let program = (program as NSString).lastPathComponent
    let command = command.lowercased()
    let app = app.lowercased(), bundleID = bundleID?.lowercased() ?? app
    let file = bundlePath.map { ($0 as NSString).lastPathComponent.lowercased() } ?? app + ".app"
    func says(_ words: String...) -> Bool { words.contains { command.contains($0) } }
    switch program {
    case "open":
      // Its arguments come joined by spaces.
      return command.contains("/\(file)") || ["-a \(app) ", "-a \(file) ", "-b \(bundleID) "].contains { (command + " ").contains($0) }
    case "osascript":
      return says("\"\(app)\"", "'\(app)'", "\"\(file)\"", "'\(file)'", "\"\(bundleID)\"", "'\(bundleID)'", "/\(file)")
    default: return false
    }
  }

  private static func inApp(_ text: String) -> Bool { text.contains(".app/Contents/") }

  /// A program inside the app that works on it, as `utmctl` in UTM or `code` in Visual Studio Code.
  /// Xcode also carries compilers, and a whole Python.app, that have nothing to do with it.
  private static func isTool(_ text: String, of bundlePath: String) -> Bool {
    guard let inside = text.range(of: bundlePath + "/Contents/") else { return false }
    let rest = text[inside.upperBound...]
    return !rest.hasPrefix("Developer/") && !rest.prefix { $0 != " " }.contains(".app/")
  }
}

/// Who asked for an app to come forward, as a line of the log tells of it. WindowServer names the
/// connection that asked for the app it puts in front:
/// `… WindowServer[172:304] … 12dd6f[SetFrontProcess]: [DataSource] Making <private> 0x0-0x7bb7bb the front process in session …`.
/// An app that a program had AppKit activate asks for itself there; the program says so first:
/// `… python3.12[5586:a3a8] … LAUNCH: Failed to send bringForwardRequest for process 0x0-0x3db3db to ask it to bring itself forward, maybe.`
public struct FrontRequest: Equatable, Sendable {
  public enum Asker: Equatable, Sendable {
    case connection(UInt32)
    case program(pid_t)
  }

  private static let granted = " the front process in session "
  private static let activated = "bringForwardRequest for process "
  /// What the log is searched for.
  public static let predicate = "process == \"WindowServer\" AND eventMessage CONTAINS \"\(granted)\""
    + " OR subsystem == \"com.apple.launchservices\" AND eventMessage CONTAINS \"\(activated)\""

  public let app: UInt64
  public let asker: Asker
  /// When, in seconds since midnight; a busy Mac may tell of it late.
  public let clock: TimeInterval

  public init(app: UInt64, asker: Asker, clock: TimeInterval) { (self.app, self.asker, self.clock) = (app, asker, clock) }

  /// `line` starts with the date and the time.
  public init?(line: some StringProtocol) {
    let words = line.split(separator: " ")
    let time = (words.dropFirst().first ?? "").split(separator: ":").compactMap { TimeInterval($0) }
    guard time.count == 3 else { return nil }
    let clock = time[0] * 3600 + time[1] * 60 + time[2]
    if let end = line.range(of: Self.granted), let call = line.range(of: "[SetFrontProcess"),
       let app = Self.number(line[..<end.lowerBound].split(separator: " ").last ?? ""),
       let connection = UInt32(line[..<call.lowerBound].split(separator: " ").last ?? "", radix: 16) {
      self.init(app: app, asker: .connection(connection), clock: clock)
    } else if let start = line.range(of: Self.activated), let app = Self.number(line[start.upperBound...].prefix { $0 != " " }),
              // `name[pid:thread]`, and a name may have spaces.
              let bracket = line.firstIndex(of: "["), let pid = pid_t(line[bracket...].dropFirst().prefix { $0 != ":" }) {
      self.init(app: app, asker: .program(pid), clock: clock)
    } else {
      return nil
    }
  }

  /// `0x0-0x7bb7bb`.
  private static func number(_ text: some StringProtocol) -> UInt64? {
    let parts = text.split(separator: "-").map { UInt64($0.dropFirst(2), radix: 16) }
    guard parts.count == 2, let high = parts[0], let low = parts[1] else { return nil }
    return high << 32 | low
  }

  /// How long ago that was, `now` being in seconds since midnight too.
  public func age(at now: TimeInterval) -> TimeInterval {
    let age = now - clock
    return age < -43200 ? age + 86400 : max(0, age)
  }
}

/// Who brought an app forward that another program asked macOS for. A link he clicks and an
/// agent's `open` ask in the same way, so it goes by what each just did; when both did, he is
/// right if he acted last.
public enum HisChoice {
  /// What he picks comes forward within this long, so a command that started in the meantime did
  /// not bring it.
  public static let lands: TimeInterval = 0.3

  /// `choice` is his last act that can bring an app forward, `commands` when agents' commands
  /// that name the app started, `born` when an agent's app itself did: what asks for it right
  /// then is its launch.
  public static func decide(at t: TimeInterval, choice: TimeInterval, commands: [TimeInterval], born: TimeInterval?) -> Bool {
    // An app that was coming forward as he picked it counts too.
    (-0.1...FrontIntent.landsWithin).contains(t - choice) && !commands.contains { $0 > choice + lands } && born.map { t - $0 > 2 } != false
  }
}
