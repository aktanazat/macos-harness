import AgentScreenCore
import AppKit

/// The browser harness's agents, read from each daemon's `/agents.json` over loopback with no
/// credentials, as its own `/agents` page reads it (the daemon answers only local requests with
/// no foreign origin). Their actions join the trail; while the peek is open, each active agent
/// shows as a card beside the Mac screen, with its page's thumbnail when its daemon lists one.
/// A daemon that is down refuses at once and shows no card. No file of the companion's owned
/// this: it is a source of its own, like the activity socket.
enum Browsers {
  struct Card {
    let port: Int
    /// The agent's name in the trail, which colours it.
    let agent: String
    /// The name shown, told apart from another session's of the same name.
    let label: String
    let status: String
    let last: String?
    let picture: NSImage?
  }

  private(set) static var cards: [Card] = []
  /// Called on the main queue when the cards change.
  static var onChange: () -> Void = {}

  private static let folder = HarnessBrowsers.home.appendingPathComponent(".local/share/browser-harness", isDirectory: true)
  private static var feed = BrowserFeed(started: Date())
  private struct Page: Hashable {
    let port: Int
    let tab: Int
  }

  private static var overviews: [Int: BrowserOverview] = [:]
  private static var pictures: [Page: NSImage] = [:]
  /// Requests still out; a slow daemon gets no second one of the same meanwhile.
  private static var asking: Set<String> = []
  private static var timer: Timer?
  private static var peeking = false
  private static let session = URLSession(configuration: .ephemeral)

  /// Reads every 5 s for the trail, every second while the peek shows the cards.
  static func start() {
    schedule()
  }

  static func peek(open: Bool) {
    guard open != peeking else { return }
    peeking = open
    if !open { pictures = [:] }
    schedule()
    if open { poll() }
  }

  /// The harness's own page of its agents, for a click on a card.
  static func page(_ port: Int) -> URL? { URL(string: "http://127.0.0.1:\(port)/agents") }

  private static func schedule() {
    timer?.invalidate()
    let interval: TimeInterval = peeking ? 1 : 5
    let t = Timer(timeInterval: interval, repeats: true) { _ in poll() }
    t.tolerance = interval / 4
    RunLoop.main.add(t, forMode: .common)
    timer = t
  }

  private static func poll() {
    let ports = BrowserDaemons.ports(in: folder)
    for port in overviews.keys where !ports.contains(port) { overviews[port] = nil }
    for port in ports {
      get(port, "/agents.json") { data in
        let overview = data.flatMap(BrowserOverview.decode)
        overviews[port] = overview
        if let overview { take(overview, port: port) }
        rebuild()
      }
    }
  }

  /// New calls go into the trail; with the peek open, the pages of active agents are fetched.
  private static func take(_ overview: BrowserOverview, port: Int) {
    for (agent, call) in feed.news(overview) where !BrowserWording.quiet.contains(call.tool) {
      let text = BrowserWording.phrase(tool: call.tool, page: overview.liveTab(call.tab)?.title, failed: call.failed)
      Activity.addBrowser(TrailEntry(time: call.time, agent: name(agent), senderPid: agent.owner ?? 0, appPid: nil,
                                     fromReceipt: false, text: text, count: 1))
    }
    guard peeking else { return }
    for agent in overview.agents where agent.active {
      guard let live = overview.liveTab(agent.last?.tab),
            let query = live.thumbSecret.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed) else { continue }
      get(port, "/agents/thumb?tab=\(live.tab)&secret=\(query)") { data in
        guard let data, let image = NSImage(data: data) else { return }
        pictures[Page(port: port, tab: live.tab)] = image
        rebuild()
      }
    }
  }

  private static func rebuild() {
    let shown = Set(overviews.flatMap { port, overview in
      overview.agents.filter(working).compactMap { $0.last?.tab.map { Page(port: port, tab: $0) } }
    })
    pictures = pictures.filter { shown.contains($0.key) }
    let agents = overviews.sorted { $0.key < $1.key }.flatMap { port, overview in
      overview.agents.filter(working).map { (port, overview, $0) }
    }
    // Sessions in the same folder share a name; the pid tells them apart.
    let named = agents.map { name($0.2) }
    cards = zip(agents, named).map { item, name in
      let (port, overview, agent) = item
      let call = agent.last
      let shared = named.filter { $0 == name }.count > 1
      return Card(port: port, agent: name,
                  label: shared ? "\(Labels.displayName(name)) (\(agent.owner.map(String.init) ?? agent.id))" : Labels.displayName(name),
                  status: agent.status,
                  last: call.map { BrowserWording.phrase(tool: $0.tool, page: overview.liveTab($0.tab)?.title, failed: $0.failed) },
                  picture: call?.tab.flatMap { pictures[Page(port: port, tab: $0)] })
    }
    onChange()
  }

  /// An agent still at work whose session still runs; a daemon keeps listing an agent whose
  /// session died until the hour passes.
  private static func working(_ agent: BrowserOverview.Agent) -> Bool {
    agent.active && agent.owner.map { kill($0, 0) == 0 } != false
  }

  /// The Rex tab's title when the agent runs in one, else its session's name as Mac agents of
  /// that session get it, so one agent reads the same in both.
  private static func name(_ agent: BrowserOverview.Agent) -> String {
    if let rex = agent.rex, !rex.isEmpty { return rex }
    guard let owner = agent.owner else { return agent.process ?? "browser agent" }
    return kill(owner, 0) == 0 ? Activity.sessionName(owner) : "\(agent.process ?? "agent") \(owner)"
  }

  private static func get(_ port: Int, _ path: String, _ done: @escaping (Data?) -> Void) {
    let key = "\(port)\(path.prefix { $0 != "&" })"
    guard !asking.contains(key), let url = URL(string: "http://127.0.0.1:\(port)\(path)") else { return }
    asking.insert(key)
    var request = URLRequest(url: url)
    request.cachePolicy = .reloadIgnoringLocalCacheData
    session.dataTask(with: request) { data, response, _ in
      let ok = (response as? HTTPURLResponse)?.statusCode == 200
      DispatchQueue.main.async {
        asking.remove(key)
        done(ok ? data : nil)
      }
    }.resume()
  }
}
