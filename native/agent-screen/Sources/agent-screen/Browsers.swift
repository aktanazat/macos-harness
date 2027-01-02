import AgentScreenCore
import AppKit
import Darwin

/// The browser harness's agents, fed in real time via a local Unix domain socket (`hud.sock`)
/// with automatic HTTP `/agents.json` fallback for daemons without push support. Their actions
/// join the trail; active handoffs surface immediately in the menu bar; while the peek is open,
/// each active agent shows as a card beside the Mac screen with its page's thumbnail.
enum Browsers {
  struct Card {
    let port: Int
    /// The agent's name in the trail, which colours it.
    let agent: String
    /// The name shown, told apart from another session's of the same name.
    let label: String
    let owner: pid_t?
    /// Rex tab title when the agent runs inside Rex.
    let rex: String?
    let status: String
    let last: String?
    let picture: NSImage?
  }

  private struct AgentSignature: Equatable {
    let port: Int
    let label: String
    let owner: pid_t?
    let rex: String?
    let status: String
  }

  private(set) static var cards: [Card] = []
  private(set) static var handoffs: [BrowserHandoff] = []
  private(set) static var rexHandoffs: [RexHandoff] = []
  /// Called on the main queue when the cards change (including thumbnails).
  static var onChange: () -> Void = {}
  /// Called on the main queue when active browser agents or their Rex sessions change.
  static var onAgentsChange: () -> Void = {}
  /// Called on the main queue when active browser handoffs change.
  static var onHandoffChange: () -> Void = {}
  private static var lastSignature: [AgentSignature] = []

  private static let folder = HarnessBrowsers.home.appendingPathComponent(".local/share/browser-harness", isDirectory: true)
  private static var feed = BrowserFeed(started: Date())
  private struct Page: Hashable {
    let port: Int
    let tab: Int
  }

  private final class PushClient {
    let fd: Int32
    var port: Int?
    var buffer = Data()
    var outbox = Data()
    var source: DispatchSourceRead?
    var writeSource: DispatchSourceWrite?
    var openSources = 1
    var closed = false
    init(fd: Int32) { self.fd = fd }
  }

  private static var overviews: [Int: BrowserOverview] = [:]
  private static var liveHandoffs: [Page: BrowserHandoff] = [:]
  private static var handoffOwner: [Page: Int32] = [:]
  private static var liveRexHandoffs: [String: RexHandoff] = [:]
  private static var rexHandoffOwner: [String: Int32] = [:]
  private static var pictures: [Page: NSImage] = [:]
  /// Requests still out; a slow daemon gets no second one of the same meanwhile.
  private static var asking: Set<String> = []
  private static var timer: Timer?
  private static var peeking = false
  private static let session = URLSession(configuration: .ephemeral)
  private static var serverSource: DispatchSourceRead?
  private static var clients: [Int32: PushClient] = [:]

  static var socketPath: String {
    let base = ProcessInfo.processInfo.environment["MACOS_HARNESS_HOME"].map { ($0 as NSString).expandingTildeInPath }
      ?? FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support/macos-harness").path
    return (base as NSString).appendingPathComponent("hud.sock")
  }

  /// Starts the `hud.sock` push listener and fallback HTTP poll for daemons not connected via push.
  static func start() {
    startPushServer()
    schedule()
  }

  static func stop() {
    timer?.invalidate()
    timer = nil
    for client in clients.values {
      client.writeSource?.cancel()
      client.writeSource = nil
      client.source?.cancel()
    }
    clients.removeAll()
    liveHandoffs.removeAll()
    handoffOwner.removeAll()
    liveRexHandoffs.removeAll()
    rexHandoffOwner.removeAll()
    rexHandoffs = []
    serverSource?.cancel()
    serverSource = nil
    unlink(socketPath)
  }

  static func peek(open: Bool) {
    guard open != peeking else { return }
    peeking = open
    if !open { pictures = [:] }
    broadcast(["op": "peek", "open": open])
    schedule()
    if open {
      for (port, overview) in overviews { fetchThumbs(overview, port: port) }
      poll()
    }
  }

  /// The harness's own page of its agents, for a click on a card.
  static func page(_ port: Int) -> URL? { URL(string: "http://127.0.0.1:\(port)/agents") }

  /// Activates Rex directly on an explicit sessionId + optional blockId (from `rexWaiting` inbox).
  static func openRexTarget(sessionId: String, blockId: String?, label: String?) {
    DispatchQueue.global(qos: .userInitiated).async {
      if let rexBin = findRexBinary() {
        _ = runCapture(rexBin, ["--autostart=false", "do", "session.select", "session_id=\(sessionId)"])
        if let blockId, !blockId.isEmpty {
          _ = runCapture(rexBin, ["--autostart=false", "focus", "-s", sessionId, blockId])
        } else if let label = label?.trimmingCharacters(in: .whitespacesAndNewlines), !label.isEmpty {
          _ = runCapture(rexBin, ["--autostart=false", "focus", label])
        }
      }
      DispatchQueue.main.async {
        if let app = NSRunningApplication.runningApplications(withBundleIdentifier: "com.superlogical.rex").first {
          Menu.bringForward(app.processIdentifier)
        } else if let appURL = NSWorkspace.shared.urlForApplication(withBundleIdentifier: "com.superlogical.rex") {
          NSWorkspace.shared.openApplication(at: appURL, configuration: NSWorkspace.OpenConfiguration())
        }
      }
    }
  }

  /// Activates Rex on the session/tab owning this agent, running CLI lookups off the main thread.
  static func openInRex(owner: pid_t?, label: String?) {
    DispatchQueue.global(qos: .userInitiated).async {
      if let rexBin = findRexBinary() {
        var focused = false
        if let owner, owner > 0, kill(owner, 0) == 0,
           let env = runCapture("/bin/ps", ["-E", "-ww", "-o", "command=", "-p", String(owner)]),
           let target = RexTarget.parse(psEnvironment: env) {
          _ = runCapture(rexBin, ["--autostart=false", "do", "session.select", "session_id=\(target.session)"])
          _ = runCapture(rexBin, ["--autostart=false", "focus", "-s", target.session, target.block])
          focused = true
        }
        if !focused, let label = label?.trimmingCharacters(in: .whitespacesAndNewlines), !label.isEmpty {
          if let sessionID = findRexSessionID(rexBin: rexBin, label: label) {
            _ = runCapture(rexBin, ["--autostart=false", "do", "session.select", "session_id=\(sessionID)"])
          } else {
            _ = runCapture(rexBin, ["--autostart=false", "focus", label])
          }
        }
      }
      DispatchQueue.main.async {
        if let app = NSRunningApplication.runningApplications(withBundleIdentifier: "com.superlogical.rex").first {
          Menu.bringForward(app.processIdentifier)
        } else if let appURL = NSWorkspace.shared.urlForApplication(withBundleIdentifier: "com.superlogical.rex") {
          NSWorkspace.shared.openApplication(at: appURL, configuration: NSWorkspace.OpenConfiguration())
        }
      }
    }
  }

  private static func findRexBinary() -> String? {
    let home = HarnessBrowsers.home.path
    let candidates = [
      "\(home)/Library/Application Support/com.superlogical.rex/RexServer/Versions/Current/Rex Server.app/Contents/MacOS/rex",
      "\(home)/.local/bin/rex",
      "/opt/homebrew/bin/rex",
      "/usr/local/bin/rex",
    ]
    return candidates.first { FileManager.default.isExecutableFile(atPath: $0) }
  }

  private static func findRexSessionID(rexBin: String, label: String) -> String? {
    struct List: Decodable {
      struct Session: Decodable {
        let session_id: String
        let label: String
      }
      let sessions: [Session]
    }
    guard let out = runCapture(rexBin, ["--autostart=false", "session", "ls", "--json"]),
          let data = out.data(using: .utf8),
          let list = try? JSONDecoder().decode(List.self, from: data) else { return nil }
    return list.sessions.first { $0.label == label }?.session_id
      ?? list.sessions.first { $0.label.caseInsensitiveCompare(label) == .orderedSame }?.session_id
  }

  private static func runCapture(_ executable: String, _ arguments: [String]) -> String? {
    let proc = Process()
    proc.executableURL = URL(fileURLWithPath: executable)
    proc.arguments = arguments
    let pipe = Pipe()
    proc.standardOutput = pipe
    proc.standardError = FileHandle.nullDevice
    do {
      try proc.run()
    } catch {
      return nil
    }
    let data = pipe.fileHandleForReading.readDataToEndOfFile()
    proc.waitUntilExit()
    guard proc.terminationStatus == 0 else { return nil }
    return String(data: data, encoding: .utf8)
  }

  private static func startPushServer() {
    let path = socketPath
    try? FileManager.default.createDirectory(atPath: (path as NSString).deletingLastPathComponent,
                                             withIntermediateDirectories: true)
    unlink(path)
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    guard fd >= 0 else { return log("hud socket: \(String(cString: strerror(errno)))") }
    var addr = sockaddr_un()
    addr.sun_family = sa_family_t(AF_UNIX)
    let bytes = Array(path.utf8)
    guard bytes.count < MemoryLayout.size(ofValue: addr.sun_path) else {
      close(fd)
      return log("hud socket path too long: \(path)")
    }
    withUnsafeMutableBytes(of: &addr.sun_path) { buf in
      buf.copyBytes(from: bytes)
      buf[bytes.count] = 0
    }
    let old = umask(0o077)
    let bound = withUnsafePointer(to: &addr) {
      $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size)) }
    }
    umask(old)
    guard bound == 0, listen(fd, 16) == 0 else {
      close(fd)
      return log("hud socket listen: \(String(cString: strerror(errno)))")
    }
    _ = fcntl(fd, F_SETFL, fcntl(fd, F_GETFL) | O_NONBLOCK)
    let src = DispatchSource.makeReadSource(fileDescriptor: fd, queue: .main)
    src.setEventHandler { acceptClients(fd) }
    src.setCancelHandler {
      close(fd)
      unlink(path)
    }
    src.resume()
    serverSource = src
  }

  private static func acceptClients(_ serverFd: Int32) {
    while true {
      let cfd = accept(serverFd, nil, nil)
      guard cfd >= 0 else { break }
      var nosig: Int32 = 1
      setsockopt(cfd, SOL_SOCKET, SO_NOSIGPIPE, &nosig, socklen_t(MemoryLayout<Int32>.size))
      _ = fcntl(cfd, F_SETFL, fcntl(cfd, F_GETFL) | O_NONBLOCK)
      let client = PushClient(fd: cfd)
      let src = DispatchSource.makeReadSource(fileDescriptor: cfd, queue: .main)
      src.setEventHandler { readClient(client) }
      src.setCancelHandler { releaseSource(client) }
      client.source = src
      clients[cfd] = client
      src.resume()
      if peeking { sendLine(to: client, ["op": "peek", "open": true]) }
    }
  }

  private static func readClient(_ client: PushClient) {
    var chunk = [UInt8](repeating: 0, count: 16384)
    while true {
      let n = read(client.fd, &chunk, chunk.count)
      if n > 0 {
        client.buffer.append(contentsOf: chunk[0..<n])
        if client.buffer.count > 4 * 1024 * 1024 {
          disconnectClient(client)
          return
        }
        while let nl = client.buffer.firstIndex(of: 0x0A) {
          let line = client.buffer.subdata(in: client.buffer.startIndex..<nl)
          client.buffer.removeSubrange(client.buffer.startIndex...nl)
          if !line.isEmpty, let msg = HudMessage.decode(line) {
            handlePush(msg, from: client)
          }
        }
      } else if n == 0 {
        disconnectClient(client)
        return
      } else if errno == EAGAIN || errno == EWOULDBLOCK {
        return
      } else if errno == EINTR {
        continue
      } else {
        disconnectClient(client)
        return
      }
    }
  }

  private static func disconnectClient(_ client: PushClient) {
    guard clients.removeValue(forKey: client.fd) != nil else { return }
    client.closed = true
    client.writeSource?.cancel()
    client.writeSource = nil
    client.source?.cancel()
    var handoffChanged = false
    for (page, ownerFd) in handoffOwner where ownerFd == client.fd {
      handoffOwner.removeValue(forKey: page)
      if liveHandoffs.removeValue(forKey: page) != nil {
        handoffChanged = true
      }
    }
    for (key, ownerFd) in rexHandoffOwner where ownerFd == client.fd {
      rexHandoffOwner.removeValue(forKey: key)
      if liveRexHandoffs.removeValue(forKey: key) != nil {
        handoffChanged = true
      }
    }
    if let port = client.port {
      let stillConnected = clients.values.contains { $0.port == port }
      if !stillConnected {
        overviews[port] = nil
        for page in Array(liveHandoffs.keys) where page.port == port {
          liveHandoffs.removeValue(forKey: page)
          handoffOwner.removeValue(forKey: page)
          handoffChanged = true
        }
        rebuild()
      }
    }
    if handoffChanged {
      publishHandoffs()
    }
  }

  private static func handlePush(_ msg: HudMessage, from client: PushClient) {
    switch msg {
    case .hello(let port, _):
      client.port = port
    case .overview(let port, let overview):
      client.port = port
      overviews[port] = overview
      take(overview, port: port)
      rebuild()
    case .handoff(let h):
      client.port = h.port
      let page = Page(port: h.port, tab: h.tab)
      liveHandoffs[page] = h
      handoffOwner[page] = client.fd
      publishHandoffs()
    case .handoffClear(let port, let tab):
      let page = Page(port: port, tab: tab)
      handoffOwner.removeValue(forKey: page)
      if liveHandoffs.removeValue(forKey: page) != nil {
        publishHandoffs()
      }
    case .rexWaiting(let h):
      liveRexHandoffs[h.key] = h
      rexHandoffOwner[h.key] = client.fd
      publishHandoffs()
    case .rexWaitingClear(let sessionId, let blockId):
      let exactKey = blockId.flatMap { $0.isEmpty ? nil : "\(sessionId)::\($0)" }
      var removed = false
      if let exactKey {
        rexHandoffOwner.removeValue(forKey: exactKey)
        removed = liveRexHandoffs.removeValue(forKey: exactKey) != nil
      } else {
        for key in Array(liveRexHandoffs.keys) where liveRexHandoffs[key]?.sessionId == sessionId {
          rexHandoffOwner.removeValue(forKey: key)
          liveRexHandoffs.removeValue(forKey: key)
          removed = true
        }
      }
      if removed { publishHandoffs() }
    }
  }

  private static func publishHandoffs() {
    handoffs = liveHandoffs.values.sorted { ($0.port, $0.tab) < ($1.port, $1.tab) }
    rexHandoffs = liveRexHandoffs.values.sorted { ($0.label, $0.key) < ($1.label, $1.key) }
    onHandoffChange()
  }

  private static func sendLine(to client: PushClient, _ payload: [String: Any]) {
    guard !client.closed,
          var data = try? JSONSerialization.data(withJSONObject: payload, options: [.withoutEscapingSlashes]) else { return }
    data.append(0x0A)
    if client.outbox.count + data.count > 64 * 1024 {
      disconnectClient(client)
      return
    }
    client.outbox.append(data)
    flushClient(client)
  }

  private static func releaseSource(_ client: PushClient) {
    client.openSources -= 1
    if client.openSources == 0 {
      close(client.fd)
    }
  }

  private static func flushClient(_ client: PushClient) {
    guard !client.closed else { return }
    while !client.outbox.isEmpty {
      let written: Int = client.outbox.withUnsafeBytes { raw in
        guard let base = raw.baseAddress else { return 0 }
        return Darwin.write(client.fd, base, client.outbox.count)
      }
      if written > 0 {
        client.outbox.removeFirst(written)
      } else if written < 0 && errno == EINTR {
        continue
      } else if written < 0 && (errno == EAGAIN || errno == EWOULDBLOCK) {
        if client.writeSource == nil {
          let ws = DispatchSource.makeWriteSource(fileDescriptor: client.fd, queue: .main)
          client.openSources += 1
          ws.setEventHandler { flushClient(client) }
          ws.setCancelHandler { releaseSource(client) }
          client.writeSource = ws
          ws.resume()
        }
        return
      } else {
        disconnectClient(client)
        return
      }
    }
    if let ws = client.writeSource {
      client.writeSource = nil
      ws.cancel()
    }
  }

  private static func broadcast(_ payload: [String: Any]) {
    for client in Array(clients.values) { sendLine(to: client, payload) }
  }

  private static func schedule() {
    timer?.invalidate()
    let interval: TimeInterval = peeking ? 1 : 5
    let t = Timer(timeInterval: interval, repeats: true) { _ in poll() }
    t.tolerance = interval / 4
    RunLoop.main.add(t, forMode: .common)
    timer = t
  }

  private static func poll() {
    let pushedPorts = Set(clients.values.compactMap(\.port))
    let ports = BrowserDaemons.ports(in: folder)
    for port in overviews.keys where !ports.contains(port) && !pushedPorts.contains(port) { overviews[port] = nil }
    for port in ports {
      // Daemons connected over hud.sock push overviews in real time; only poll HTTP for legacy daemons or peek thumbs.
      if pushedPorts.contains(port) {
        if peeking, let overview = overviews[port] { fetchThumbs(overview, port: port) }
        continue
      }
      get(port, "/agents.json") { data in
        guard !clients.values.contains(where: { $0.port == port }) else { return }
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
                                     fromReceipt: false, text: text, count: 1, failed: call.failed))
    }
    fetchThumbs(overview, port: port)
  }

  private static func fetchThumbs(_ overview: BrowserOverview, port: Int) {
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
      let rex = agent.rex?.trimmingCharacters(in: .whitespacesAndNewlines)
      let rexTitle = (rex?.isEmpty == false) ? rex : nil
      return Card(port: port, agent: name,
                  label: shared ? "\(Labels.displayName(name)) (\(agent.owner.map(String.init) ?? agent.id))" : Labels.displayName(name),
                  owner: agent.owner,
                  rex: rexTitle,
                  status: agent.status,
                  last: call.map { BrowserWording.phrase(tool: $0.tool, page: overview.liveTab($0.tab)?.title, failed: $0.failed) },
                  picture: call?.tab.flatMap { pictures[Page(port: port, tab: $0)] })
    }
    let signature = cards.map { AgentSignature(port: $0.port, label: $0.label, owner: $0.owner, rex: $0.rex, status: $0.status) }
    let agentsChanged = signature != lastSignature
    lastSignature = signature
    onChange()
    if agentsChanged { onAgentsChange() }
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
