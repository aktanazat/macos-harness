import Foundation

/// The browser harness's agents, as its daemons report them on `127.0.0.1:<port>/agents.json`,
/// the page its own `/agents` view polls. The peek shows them beside the Mac screen and puts
/// their actions in the trail, so one view covers Mac and browser agents. The harness owns these
/// endpoints; this reads only what the page reads, and nothing breaks when a daemon is down.
public struct BrowserOverview: Decodable, Equatable, Sendable {
  public struct Agent: Decodable, Equatable, Sendable {
    public let id: String
    /// The agent's session process.
    public let owner: pid_t?
    public let process: String?
    /// The title of the Rex tab the agent runs in.
    public let rex: String?
    public let status: String
    public let last: Call?

    public init(id: String, owner: pid_t?, process: String?, rex: String?, status: String, last: Call?) {
      self.id = id
      self.owner = owner
      self.process = process
      self.rex = rex
      self.status = status
      self.last = last
    }

    /// Still at work, or held by the user; not stopped or ended.
    public var active: Bool { status != "stopped" && status != "ended" }
  }

  /// One tool call. Its arguments and error text are never read: they can hold typed text.
  public struct Call: Decodable, Equatable, Sendable {
    /// Milliseconds since 1970.
    public let t: Double
    public let tool: String
    public let tab: Int?
    public let outcome: String?
    public let error: String?

    public init(t: Double, tool: String, tab: Int?, outcome: String?, error: String?) {
      self.t = t
      self.tool = tool
      self.tab = tab
      self.outcome = outcome
      self.error = error
    }

    public var time: Date { Date(timeIntervalSince1970: t / 1000) }
    public var failed: Bool { error != nil }
  }

  /// A page the harness can show a thumbnail of (`/agents/thumb?tab=&secret=`).
  public struct LiveTab: Decodable, Equatable, Sendable {
    public let tab: Int
    public let title: String
    public let thumbSecret: String
  }

  public let agents: [Agent]
  /// Only the WebKit daemon (Harness Browser) lists pages with thumbnails.
  public let liveTabs: [LiveTab]?

  public static func decode(_ data: Data) -> BrowserOverview? {
    try? JSONDecoder().decode(BrowserOverview.self, from: data)
  }

  public func liveTab(_ tab: Int?) -> LiveTab? {
    tab.flatMap { tab in liveTabs?.first { $0.tab == tab } }
  }
}

public enum BrowserDaemons {
  /// The daemons' HTTP ports, from the files each keeps in its data folder
  /// (`~/.local/share/browser-harness/spaces-<port>.json`). A port whose daemon is gone refuses
  /// the connection at once.
  public static func ports(in folder: URL) -> [Int] {
    let names = (try? FileManager.default.contentsOfDirectory(atPath: folder.path)) ?? []
    return names.compactMap { name -> Int? in
      guard name.hasPrefix("spaces-"), name.hasSuffix(".json") else { return nil }
      return Int(name.dropFirst("spaces-".count).dropLast(".json".count)).flatMap { (1...65535).contains($0) ? $0 : nil }
    }.sorted()
  }
}

/// Which browser calls are new since the last read. `last` is the only call an overview
/// carries, so calls an agent made between two reads show as the newest of them.
public struct BrowserFeed: Sendable {
  private var seen: [String: Double] = [:]
  private let since: Double

  /// Calls made before `started` (the companion's start) are history, not news.
  public init(started: Date) {
    since = started.timeIntervalSince1970 * 1000
  }

  public mutating func news(_ overview: BrowserOverview) -> [(agent: BrowserOverview.Agent, call: BrowserOverview.Call)] {
    overview.agents.compactMap { agent in
      guard let call = agent.last, call.t > (seen[agent.id] ?? since) else { return nil }
      seen[agent.id] = call.t
      return (agent, call)
    }
  }
}

public enum BrowserWording {
  /// Calls that read or look up and change nothing; as for Mac agents, the trail is for what
  /// agents did. The card still names an agent's last call, whatever it was.
  public static let quiet: Set<String> = [
    "now", "memory", "tabs", "tab_metadata", "history", "info", "wait", "handoff_wait", "net", "console",
    "cookies", "check_layout", "audit", "profiles", "locate", "learn", "learn_api", "route", "save_source",
    "action_admit", "action_finish", "space", "snapshot", "extract", "harvest", "map", "shot", "shots", "pdf",
    "fetch", "web_search", "web_research", "web_research_data", "web_answer", "web_fetch", "search_page",
  ]

  /// "clicked in “Inbox”": the tool as a verb, and the page by its title when the harness
  /// lists it. Never the call's arguments, which can hold what was typed.
  public static func phrase(tool: String, page: String?, failed: Bool) -> String {
    let verb: String
    // The harness's tool names (daemon/tools.ts TOOLS). A tool's name says nothing to a person,
    // so one with no words here is work.
    switch tool {
    case "web_search", "web_research", "web_research_data", "web_answer", "search_page":
      return (failed ? "tried: " : "") + "searched the web"
    case "open", "goto": verb = "opened a page"
    case "close": verb = "closed a page"
    case "click", "real_input": verb = "clicked"
    case "hover": verb = "pointed"
    case "type", "refill", "fill_form": verb = "typed"
    case "select": verb = "chose an option"
    case "press": verb = "pressed a key"
    case "upload": verb = "uploaded a file"
    case "download": verb = "downloaded a file"
    case "eval", "run": verb = "ran a script"
    case "keep": verb = "kept a page open"
    case "activate": verb = "brought the browser forward"
    case "shot", "shots", "pdf": verb = "took a picture"
    case "snapshot", "extract", "harvest", "map", "fetch", "web_fetch", "info": verb = "read a page"
    case "passwords", "keep_secret", "card_form": verb = "used a saved login"
    case "learn", "memory", "save_source": verb = "made a note about a site"
    case "wait", "handoff_wait": verb = "waited"
    default: verb = "worked"
    }
    let place = page.map { title -> String in
      let t = title.trimmingCharacters(in: .whitespacesAndNewlines)
      return t.isEmpty ? " in the browser" : " in “\(t.count > 60 ? String(t.prefix(59)) + "…" : t)”"
    } ?? " in the browser"
    return (failed ? "tried: " : "") + verb + place
  }
}
