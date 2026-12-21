import Foundation

/// The browsers the browser harness drives, whose windows on the agents' display are the
/// harness's to place: Safari, and the Ladybird copies its installer makes (`Ladybird Harness`,
/// and the test copy `Ladybird Harness Test`). The harness's own sweeps send its windows home and
/// move windows holding only his tabs to his screen, so the companion leaves them alone. Until
/// 11-27 only Safari was listed, and the companion moved every Ladybird agent window to his screen
/// about a second after the harness put it on the Agents display. A browser no harness daemon
/// drives is his alone: in Ladybird mode five of his Safari windows sat on the Agents display,
/// which no harness sweep looks at.
///
/// Since 11-29 the harness runs a daemon for each browser at once, each with its own launchd job;
/// a Mac whose harness predates that runs one daemon, for the browser `browser mode` chose.
public enum HarnessBrowsers {
  public static let home = FileManager.default.homeDirectoryForCurrentUser

  /// The browsers whose harness daemon this Mac runs.
  public static func driven(home: URL = home) -> Set<String> {
    let jobs = home.appendingPathComponent("Library/LaunchAgents")
    let job = { (label: String) in
      FileManager.default.fileExists(atPath: jobs.appendingPathComponent("\(label).plist").path)
    }
    if job("at.aktan.browser-harness.daemon.ladybird") {
      return job("at.aktan.browser-harness.daemon") ? ["safari", "ladybird"] : ["ladybird"]
    }
    return [mode(at: home.appendingPathComponent(".local/share/browser-harness/browser.json"))]
  }

  /// "ladybird" when the one daemon of an older harness drives Ladybird, else "safari".
  static func mode(at url: URL) -> String {
    guard let data = try? Data(contentsOf: url),
          let choice = try? JSONDecoder().decode(Choice.self, from: data),
          choice.mode == "ladybird" else { return "safari" }
    return "ladybird"
  }

  /// browser.json, as `browser mode` writes it.
  private struct Choice: Decodable {
    let mode: String?
  }

  public static func places(bundleID: String?, driven: Set<String> = driven()) -> Bool {
    guard let bundleID else { return false }
    if bundleID == "com.apple.Safari" { return driven.contains("safari") }
    return bundleID.hasPrefix("org.ladybird.Ladybird.Harness") && driven.contains("ladybird")
  }

  /// Whether an app is Harness Browser, which keeps agents' pages in windows off every screen.
  public static func parks(bundleID: String?) -> Bool {
    bundleID == "at.aktan.browser-harness.webkit"
  }
}
