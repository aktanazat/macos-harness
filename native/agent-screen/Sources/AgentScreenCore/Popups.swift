import Darwin
import Foundation

/// A window of macOS's own prompts: a password, a permission, an app from the internet. An
/// agent's action can raise one that it cannot see or answer; the companion lists them so the
/// user can find one and the shared service can tell agents why nothing happened. It never
/// presses or dismisses one.
public struct Popup: Codable, Equatable, Sendable {
  public let windowID: UInt32
  public let pid: pid_t
  /// The process that owns the window, one of `SystemPrompts.owners`.
  public let owner: String
  public let title: String
  /// The agent display it is on, by name; nil while it is on his screens.
  public let display: String?
  /// The agent-launched app that raised it, when an agent acted on one just before it appeared.
  public let agentAppPid: pid_t?
  /// When the companion first saw it, in seconds since 1970.
  public let since: Double

  public init(windowID: UInt32, pid: pid_t, owner: String, title: String, display: String?, agentAppPid: pid_t?,
              since: Double) {
    self.windowID = windowID
    self.pid = pid
    self.owner = owner
    self.title = title
    self.display = display
    self.agentAppPid = agentAppPid
    self.since = since
  }

  enum CodingKeys: String, CodingKey {
    case windowID = "window_id"
    case pid, owner, title, display
    case agentAppPid = "agent_app_pid"
    case since
  }

  /// Every key, `null` included, as the shared service reads the file.
  public func encode(to encoder: Encoder) throws {
    var c = encoder.container(keyedBy: CodingKeys.self)
    try c.encode(windowID, forKey: .windowID)
    try c.encode(pid, forKey: .pid)
    try c.encode(owner, forKey: .owner)
    try c.encode(title, forKey: .title)
    try c.encode(display, forKey: .display)
    try c.encode(agentAppPid, forKey: .agentAppPid)
    try c.encode(since, forKey: .since)
  }

  /// Agents' business: on an agent display, or raised by an app an agent launched.
  public var flagged: Bool { display != nil || agentAppPid != nil }
}

/// One prompt window as a scan of the window list found it.
public struct PopupSighting: Equatable, Sendable {
  public let windowID: UInt32
  public let pid: pid_t
  public let owner: String
  public let title: String
  public let display: String?

  public init(windowID: UInt32, pid: pid_t, owner: String, title: String, display: String?) {
    self.windowID = windowID
    self.pid = pid
    self.owner = owner
    self.title = title
    self.display = display
  }
}

public enum SystemPrompts {
  /// The processes that put up macOS's prompts: Gatekeeper and file warnings
  /// (CoreServicesUIAgent), privacy permissions and legacy alerts (UserNotificationCenter),
  /// administrator and keychain passwords (SecurityAgent), the Accessibility request
  /// (universalAccessAuthWarn), and Touch ID or password sheets (coreautha).
  public static let owners: Set<String> = [
    "CoreServicesUIAgent", "UserNotificationCenter", "SecurityAgent", "universalAccessAuthWarn", "coreautha",
  ]

  /// A prompt that appears this soon after an agent acted on an app it launched counts as that
  /// app's. Permission prompts come within a second or two of the call that needs them.
  public static let raisedWithin: TimeInterval = 10

  /// What the prompt is, in words, for the menu and the picture.
  public static func kind(owner: String) -> String {
    switch owner {
    case "CoreServicesUIAgent": return "App security prompt"
    case "UserNotificationCenter": return "Permission prompt"
    case "SecurityAgent": return "Password prompt"
    case "universalAccessAuthWarn": return "Accessibility prompt"
    case "coreautha": return "Touch ID prompt"
    default: return "System prompt"
    }
  }

  /// The agent-launched app that last had an agent act on it within `raisedWithin` before
  /// `firstSeen`, if any.
  public static func raisedBy(firstSeen: Date, actions: [(pid: pid_t, at: Date)], launched: Set<pid_t>) -> pid_t? {
    actions.filter { launched.contains($0.pid) && $0.at <= firstSeen && firstSeen.timeIntervalSince($0.at) <= raisedWithin }
      .max { $0.at < $1.at }?.pid
  }
}

/// Decides whether the companion keeps a slow fallback scan running. When idle
/// (no open prompts, no claimed agent apps, and no recent agent activity),
/// polling stops completely so the companion takes zero timer wakeups.
public enum PopupPolling {
  public static let fallbackInterval: TimeInterval = 10
  public static let activityWindow: TimeInterval = 60

  public static func shouldPoll(
    hasOpenPopups: Bool,
    hasActiveClaims: Bool,
    hasActivePointers: Bool,
    lastActivity: Date?,
    now: Date
  ) -> Bool {
    if hasOpenPopups || hasActiveClaims || hasActivePointers { return true }
    guard let lastActivity else { return false }
    return now.timeIntervalSince(lastActivity) < activityWindow
  }
}

/// The prompts open now, each keeping when it was first seen and who raised it.
public struct PopupBook: Sendable {
  public private(set) var popups: [Popup] = []

  public init() {}

  /// Takes a scan; `raisedBy` is asked only for a prompt seen for the first time. Answers
  /// whether anything changed.
  @discardableResult
  public mutating func update(_ seen: [PopupSighting], now: Date, raisedBy: (Date) -> pid_t?) -> Bool {
    let next = seen.map { s -> Popup in
      let prior = popups.first { $0.windowID == s.windowID && $0.pid == s.pid }
      return Popup(windowID: s.windowID, pid: s.pid, owner: s.owner, title: s.title, display: s.display,
                   agentAppPid: prior.map(\.agentAppPid) ?? raisedBy(now), since: prior?.since ?? now.timeIntervalSince1970)
    }
    guard next != popups else { return false }
    popups = next
    return true
  }
}

/// `~/.agent-display/popups.json`: `{"companion_pid", "updated", "popups": [Popup]}`, which
/// the shared service reads when an agent's action changed nothing.
public struct PopupsFile: Codable, Equatable, Sendable {
  public let companionPid: pid_t
  public let updated: Double
  public let popups: [Popup]

  public init(companionPid: pid_t, updated: Double, popups: [Popup]) {
    self.companionPid = companionPid
    self.updated = updated
    self.popups = popups
  }

  enum CodingKeys: String, CodingKey {
    case companionPid = "companion_pid"
    case updated, popups
  }
}

public enum PrivateFile {
  /// Writes `data` to `url`, readable by its owner only, replacing it whole: a reader sees the
  /// old file or the new one, never part, and never a moment where others may read it.
  public static func write(_ data: Data, to url: URL) throws {
    let temp = url.deletingLastPathComponent().appendingPathComponent(".\(url.lastPathComponent).\(getpid())")
    let fd = open(temp.path, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC | O_NOFOLLOW, 0o600)
    guard fd >= 0 else { throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO) }
    defer { close(fd) }
    guard data.withUnsafeBytes({ Darwin.write(fd, $0.baseAddress, $0.count) }) == data.count,
          rename(temp.path, url.path) == 0 else {
      let code = POSIXErrorCode(rawValue: errno) ?? .EIO
      unlink(temp.path)
      throw POSIXError(code)
    }
  }
}
