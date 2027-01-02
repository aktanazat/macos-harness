import AgentScreenCore
import CoreGraphics
import Foundation
import XCTest

final class ClaimsFileTests: XCTestCase {
  /// Lines as agent-display writes them: sets in any order, `-` for none, `quitting` for an
  /// app the companion is quitting. A blank or whitespace-only line is no claim.
  func testParsesAgentDisplayLines() {
    let text = "812 7 4021,977 1 1 77,12\n913 8 - 0 0 -\n   \n914 9 quitting 1 1 3\n-1 5 9 1 1 -\nnot a claim\n"
    XCTAssertEqual(ClaimsFile.parse(text, startOf: { _ in nil }), [
      Claim(pid: 812, start: 7, state: .active(owners: [977, 4021]), launched: true, wholeApp: true,
            windows: [12, 77]),
      Claim(pid: 913, start: 8, state: .active(owners: []), launched: false, wholeApp: false, windows: []),
      Claim(pid: 914, start: 9, state: .quitting, launched: true, wholeApp: true, windows: [3]),
    ])
  }

  func testWritesWhatItReads() {
    let claims = [
      Claim(pid: 5, start: 11, state: .active(owners: [9, 3]), launched: true, wholeApp: false, windows: [40, 2]),
      Claim(pid: 6, start: 12, state: .quitting, launched: true, wholeApp: true, windows: []),
    ]
    XCTAssertEqual(ClaimsFile.format(claims), "5 11 3,9 1 0 2,40\n6 12 quitting 1 1 -")
    XCTAssertEqual(ClaimsFile.parse(ClaimsFile.format(claims), startOf: { _ in nil }), claims)
  }

  /// A line agent-display wrote before start times belongs to the process holding its pid now;
  /// with no such process it is no claim.
  func testReadsLinesWithoutAStartTime() {
    let text = "812 4021 1 1 77\n913 - 0 0 -\n"
    XCTAssertEqual(ClaimsFile.parse(text, startOf: { $0 == 812 ? 44 : nil }), [
      Claim(pid: 812, start: 44, state: .active(owners: [4021]), launched: true, wholeApp: true, windows: [77]),
    ])
  }

  /// A window an agent app opens later joins its claim and keeps who owns it.
  func testAddingKeepsOwnersAndLaunch() {
    let prior = [Claim(pid: 5, start: 11, state: .active(owners: [9]), launched: true, wholeApp: true, windows: [1])]
    XCTAssertEqual(ClaimsFile.adding(prior, pid: 5, start: 11, windows: [2], wholeApp: true, launched: false),
                   [Claim(pid: 5, start: 11, state: .active(owners: [9]), launched: true, wholeApp: true,
                          windows: [1, 2])])
  }

  func testAnAppBeingQuitTakesNoMoreWindows() {
    let prior = [Claim(pid: 5, start: 11, state: .quitting, launched: true, wholeApp: true, windows: [1])]
    XCTAssertEqual(ClaimsFile.adding(prior, pid: 5, start: 11, windows: [2], wholeApp: true, launched: false), prior)
  }

  /// The sweep ends a claim only as it read it: an owner who joined since keeps the app.
  func testEndingRefusesAClaimChangedSinceItWasRead() {
    let read = Claim(pid: 5, start: 11, state: .active(owners: [9]), launched: true, wholeApp: true, windows: [1])
    let joined = Claim(pid: 5, start: 11, state: .active(owners: [9, 10]), launched: true, wholeApp: true,
                       windows: [1])
    XCTAssertNil(ClaimsFile.ending([joined], read, quitting: true))
    XCTAssertEqual(ClaimsFile.ending([read], read, quitting: true),
                   [Claim(pid: 5, start: 11, state: .quitting, launched: true, wholeApp: true, windows: [1])])
    XCTAssertEqual(ClaimsFile.ending([read], read, quitting: false), [])
  }

  /// An app that would not quit (a save sheet) is released at the next sweep and is his from then
  /// on; apps of ended agents are quit; apps with a live owner stay.
  func testSweepReleasesAnAppThatDidNotQuit() {
    let stuck = Claim(pid: 5, start: 11, state: .quitting, launched: true, wholeApp: true, windows: [1])
    let ended = Claim(pid: 6, start: 12, state: .active(owners: [90]), launched: true, wholeApp: true, windows: [2])
    let live = Claim(pid: 7, start: 13, state: .active(owners: [91]), launched: true, wholeApp: true, windows: [3])
    XCTAssertEqual(ClaimsFile.sweep([stuck, ended, live], ownerAlive: { $0 == 91 }),
                   [.release(stuck), .quit(ended)])
  }
}

final class ClaimsStoreTests: XCTestCase {
  private var directory: URL!

  override func setUpWithError() throws {
    directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
  }

  override func tearDownWithError() throws {
    try FileManager.default.removeItem(at: directory)
  }

  /// Two writers adding windows to two apps at once keep every window.
  func testConcurrentWritersLoseNothing() throws {
    let store = ClaimsStore(directory: directory)
    let apps = [getpid(), getppid()]
    let starts = try apps.map { try XCTUnwrap(ProcessStart.of($0)) }
    DispatchQueue.concurrentPerform(iterations: 2) { n in
      for i in 0..<200 {
        store.update { claims in
          claims = ClaimsFile.adding(claims, pid: apps[n], start: starts[n], windows: [UInt32(n * 1000 + i)],
                                     wholeApp: true, launched: true)
        }
      }
    }
    XCTAssertEqual(store.all().map(\.windows.count).sorted(), [200, 200])
  }

  /// A line for a process that ended, or for an earlier process given the same pid, is no claim
  /// and goes at the next write.
  func testOnlyTheClaimedProcessHoldsTheClaim() throws {
    let start = try XCTUnwrap(ProcessStart.of(getpid()))
    let lines = "\(getpid()) \(start) 9 1 1 1\n\(getppid()) 1 9 1 1 2\n"
    try lines.write(to: directory.appendingPathComponent("claims"), atomically: true, encoding: .utf8)
    let store = ClaimsStore(directory: directory)
    XCTAssertEqual(store.all().map(\.pid), [getpid()])
    store.update { _ in }
    let kept = try String(contentsOf: directory.appendingPathComponent("claims"), encoding: .utf8)
    XCTAssertEqual(kept, "\(getpid()) \(start) 9 1 1 1")
  }
}

final class GeometryTests: XCTestCase {
  func testAgentDisplaysSitPastTheBottomRightCorner() {
    let real = [CGRect(x: 0, y: 0, width: 2560, height: 1440), CGRect(x: -1920, y: 200, width: 1920, height: 1080)]
    XCTAssertEqual(Geometry.cornerOrigins(real: real, agentWidths: [2560, 1280]),
                   [CGPoint(x: 2560, y: 1440), CGPoint(x: 5120, y: 1440)])
  }

  func testNoRealScreenPlacesNothing() {
    XCTAssertNil(Geometry.cornerOrigins(real: [], agentWidths: [2560]))
  }

  // The work Mac on 2026-11-18: laptop below a wide monitor; macOS snapped the agent display
  // to the laptop's corner, and treating that as wrong re-placed it every few seconds.
  func testCornerOnlyContactIsNotABorder() {
    let laptop = CGRect(x: 0, y: 0, width: 1352, height: 878)
    let monitor = CGRect(x: -1055, y: -1440, width: 3440, height: 1440)
    let agents = CGRect(x: 1352, y: 878, width: 2560, height: 1440)
    XCTAssertFalse(Geometry.sharesEdge(agents, laptop))
    XCTAssertFalse(Geometry.sharesEdge(agents, monitor))
    XCTAssertTrue(Geometry.sharesEdge(CGRect(x: 1352, y: 0, width: 2560, height: 1440), laptop))
  }

  func testWindowKeepsItsPlaceOnTheUsersScreen() {
    let agent = CGRect(x: 2560, y: 1440, width: 2560, height: 1440)
    let area = CGRect(x: 0, y: 25, width: 1512, height: 920)
    XCTAssertEqual(Geometry.userFrame(window: CGRect(x: 2660, y: 1540, width: 800, height: 600), agentBounds: agent, area: area),
                   CGRect(x: 100, y: 125, width: 800, height: 600))
    XCTAssertEqual(Geometry.userFrame(window: CGRect(x: 4000, y: 1500, width: 2000, height: 1300), agentBounds: agent, area: area),
                   CGRect(x: 0, y: 25, width: 1512, height: 920))
  }

  /// The live view captures the display's shape at the size shown, never above its own pixels.
  func testCaptureSizeFitsThePictureAndStopsAtTheDisplay() {
    let display = CGSize(width: 2560, height: 1440)
    XCTAssertEqual(Geometry.captureSize(display: display, view: CGSize(width: 1360, height: 1200)),
                   CGSize(width: 1360, height: 765))
    XCTAssertEqual(Geometry.captureSize(display: display, view: CGSize(width: 6000, height: 4000)), display)
  }

  func testPeekClicksMapToTheDisplayAndBack() {
    let display = CGRect(x: 2560, y: 1440, width: 2560, height: 1440)
    let shown = CGRect(x: 4, y: 4, width: 640, height: 360)
    let point = Geometry.displayPoint(viewPoint: CGPoint(x: 164, y: 274), shown: shown, display: display)
    XCTAssertEqual(point, CGPoint(x: 3200, y: 1800))
    XCTAssertEqual(Geometry.viewPoint(displayPoint: CGPoint(x: 3200, y: 1800), shown: shown, display: display), CGPoint(x: 164, y: 274))
    XCTAssertNil(Geometry.displayPoint(viewPoint: CGPoint(x: 700, y: 10), shown: shown, display: display))
  }
}

/// The peek's live stream: a frozen picture must say so and start over, a still screen must not.
final class StreamWatchTests: XCTestCase {
  private let t0 = Date(timeIntervalSince1970: 1_000_000)

  func testAStreamThatNeverAnswersIsSilentAfterEightSeconds() {
    let watch = StreamWatch(startedAt: t0)
    XCTAssertFalse(watch.silent(at: t0.addingTimeInterval(8)))
    XCTAssertTrue(watch.silent(at: t0.addingTimeInterval(8.1)))
  }

  /// A still screen sends idle samples, which count as answers, with pauses of up to 4.7 s that
  /// a healthy stream takes (measured 12-21).
  func testIdleSamplesAndTheirPausesKeepAStillScreenLive() {
    var watch = StreamWatch(startedAt: t0)
    for second in [1.0, 2, 3] { watch.sampled(at: t0.addingTimeInterval(second)) }
    XCTAssertFalse(watch.silent(at: t0.addingTimeInterval(7.76)))
    watch.sampled(at: t0.addingTimeInterval(7.76))
    XCTAssertFalse(watch.silent(at: t0.addingTimeInterval(15.7)))
    XCTAssertTrue(watch.silent(at: t0.addingTimeInterval(15.8)))
  }
}

final class GrabBookTests: XCTestCase {
  private let t0 = Date(timeIntervalSince1970: 1_000_000)
  private let home = CGRect(x: 2600, y: 1500, width: 900, height: 700)

  func testUnusedWindowGoesBackAfterTwoMinutes() {
    var book = GrabBook()
    book.grab(windowID: 7, pid: 40, home: home, safari: false, at: t0)
    XCTAssertEqual(book.due(at: t0.addingTimeInterval(119)).map(\.windowID), [])
    XCTAssertEqual(book.due(at: t0.addingTimeInterval(120)).map(\.windowID), [7])
  }

  func testUseKeepsItOnHisScreen() {
    var book = GrabBook()
    book.grab(windowID: 7, pid: 40, home: home, safari: false, at: t0)
    book.used(7, at: t0.addingTimeInterval(100))
    XCTAssertEqual(book.due(at: t0.addingTimeInterval(200)).map(\.windowID), [])
    XCTAssertEqual(book.due(at: t0.addingTimeInterval(220)).map(\.windowID), [7])
  }

  /// The Safari helper takes an agent window it finds off the agents' screen at its 60 s check
  /// as moved there by him.
  func testSafariWindowGoesBackBeforeTheHelpersCheck() {
    var book = GrabBook()
    book.grab(windowID: 8, pid: 41, home: home, safari: true, at: t0)
    XCTAssertEqual(book.due(at: t0.addingTimeInterval(59)).map(\.windowID), [8])
  }

  func testSecondGrabKeepsTheFirstHome() {
    var book = GrabBook()
    book.grab(windowID: 7, pid: 40, home: home, safari: false, at: t0)
    book.grab(windowID: 7, pid: 40, home: CGRect(x: 10, y: 40, width: 900, height: 700), safari: false, at: t0.addingTimeInterval(5))
    XCTAssertEqual(book.release(7)?.home, home)
    XCTAssertNil(book.release(7))
  }

  func testClosedWindowsAreForgotten() {
    var book = GrabBook()
    book.grab(windowID: 7, pid: 40, home: home, safari: false, at: t0)
    book.grab(windowID: 9, pid: 40, home: home, safari: false, at: t0)
    book.keep(alive: [9])
    XCTAssertEqual(book.grabs.map(\.windowID), [9])
  }
}

final class TrailTests: XCTestCase {
  private let t0 = Date(timeIntervalSince1970: 1_000_000)

  private func entry(_ text: String, sender: pid_t, at seconds: TimeInterval, receipt: Bool = false, agent: String = "a") -> TrailEntry {
    TrailEntry(time: t0.addingTimeInterval(seconds), agent: agent, senderPid: sender, appPid: 99, fromReceipt: receipt,
               text: text, count: 1)
  }

  /// A `mac.do.type` sends its own keys through `mac.type`; the trail shows the one line
  /// that names the field, not both.
  func testReceiptReplacesTheRawInputItSent() {
    var trail = Trail()
    trail.add(entry("clicked in Notes", sender: 1, at: 0))
    trail.add(entry("pressed cmd+a in Notes", sender: 1, at: 8.8))
    trail.add(entry("typed in Notes", sender: 2, at: 9.5, agent: "b"))
    trail.add(entry("typed in Notes", sender: 1, at: 9.5))
    trail.add(entry("typed into “Body” in Notes", sender: 1, at: 10, receipt: true), receiptDuration: 1)
    XCTAssertEqual(trail.entries.map(\.text),
                   ["typed into “Body” in Notes", "typed in Notes", "pressed cmd+a in Notes", "clicked in Notes"])
    XCTAssertEqual(trail.entries.map(\.senderPid), [1, 2, 1, 1])
  }

  /// A browser call read a few seconds late goes below the Mac actions that came after it.
  func testALateOlderLineGoesBelowNewerOnes() {
    var trail = Trail()
    trail.add(entry("clicked in Notes", sender: 1, at: 10))
    trail.add(entry("opened a page in the browser", sender: 2, at: 8, agent: "b"))
    XCTAssertEqual(trail.entries.map(\.text), ["clicked in Notes", "opened a page in the browser"])
  }

  func testRepeatsCountUpOneLine() {
    var trail = Trail()
    trail.add(entry("pressed a key in Notes", sender: 1, at: 0))
    trail.add(entry("pressed a key in Notes", sender: 1, at: 1))
    trail.add(entry("pressed a key in Notes", sender: 1, at: 20))
    XCTAssertEqual(trail.entries.map(\.count), [1, 2])
  }

  func testWordingNamesTheControlNotTheText() {
    let field = ActivityEvent.Target(role: "AXSecureTextField", title: nil, description: nil)
    XCTAssertEqual(TrailWording.phrase(op: "fill", target: field, app: "Safari", window: nil, key: nil, failed: false),
                   "typed into a password field in Safari")
    let button = ActivityEvent.Target(role: "AXButton", title: "Save", description: nil)
    XCTAssertEqual(TrailWording.phrase(op: "click", target: button, app: "TextEdit", window: "Untitled", key: nil, failed: true),
                   "tried: clicked “Save” in TextEdit")
    XCTAssertEqual(TrailWording.phrase(op: "click", target: nil, app: "TextEdit", window: "Untitled", key: nil, failed: false),
                   "clicked in TextEdit — Untitled")
  }

  /// `mac_menu` (a `menu_search` receipt) and scripts left no line; lookups and dry runs, which
  /// change nothing, still leave none.
  func testMenuChoicesAndScriptsShowButLookupsAndDryRunsDoNot() {
    XCTAssertTrue(TrailWording.shows(op: "menu_search", outcome: "done"))
    XCTAssertTrue(TrailWording.shows(op: "run", outcome: "done"))
    XCTAssertTrue(TrailWording.shows(op: "script", outcome: "failed"))
    XCTAssertFalse(TrailWording.shows(op: "press", outcome: "planned"))
    XCTAssertFalse(TrailWording.shows(op: "expect", outcome: "done"))
  }

  func testMenuScriptAndAgentDisplayWording() {
    let item = ActivityEvent.Target(role: "AXMenuItem", title: "Save…", description: nil)
    XCTAssertEqual(TrailWording.phrase(op: "menu_search", target: item, app: "TextEdit", window: nil, key: nil, failed: false),
                   "chose “Save…” from the menu in TextEdit")
    XCTAssertEqual(TrailWording.phrase(op: "script", target: nil, app: "Notes", window: nil, key: nil, failed: true),
                   "tried: ran a script in Notes")
    XCTAssertEqual(TrailWording.phrase(op: "launch", target: nil, app: "Xcode", window: nil, key: nil, failed: false),
                   "opened Xcode")
  }

  /// agent-display exits right after it sends, so it names its agent session itself.
  func testDecodesTheSessionAgentDisplayNames() {
    let data = Data(#"{"v":1,"kind":"action","pid":12,"host":900,"t":5.5,"op":"launch","source":"raw","app_pid":40,"app":"Xcode","outcome":"succeeded"}"#.utf8)
    XCTAssertEqual(ActivityEvent.decode(data)?.host, 900)
  }

  func testDecodesWhatTheHarnessSends() {
    let data = Data(#"{"v":1,"kind":"action","pid":12,"agent":"codex","t":5.5,"op":"type","source":"raw","app_pid":40,"window_id":7,"target":null,"outcome":"succeeded","duration_s":null,"key":null}"#.utf8)
    let e = ActivityEvent.decode(data)
    XCTAssertEqual(e?.appPid, 40)
    XCTAssertEqual(e?.windowID, 7)
    XCTAssertEqual(e?.agent, "codex")
    XCTAssertNil(ActivityEvent.decode(Data(#"{"v":2,"kind":"action","pid":1,"t":0}"#.utf8)))
  }
}

/// Browser agents, as the harness's daemons report them on /agents.json.
final class BrowserAgentsTests: XCTestCase {
  /// Trimmed from a WebKit daemon's answer on 2026-12-21: arguments and error text are there,
  /// and must never reach the trail.
  private let sample = Data(#"""
  {"now":1797885492705,"agents":[
    {"id":"a1","owner":61925,"process":"omp","rex":null,"status":"working","since":1,"active":2,"raised":0,
     "last":{"t":1797884466950,"tool":"type","args":"tab=52847 text=<7 chars>","tab":52792,"outcome":"ok","ms":20}},
    {"id":"a2","owner":62760,"process":"login","rex":"Sona tests","status":"paused","since":1,"active":2,"raised":0,
     "last":{"t":1797883540157,"tool":"eval","args":"tab=411","tab":411,"code":"effect_unknown","error":"hunter2 rejected"}},
    {"id":"a3","owner":63020,"process":"omp","rex":null,"status":"ended","since":1,"active":2,"raised":0,"last":null}],
   "windows":null,"recentTabs":[],"keptTabs":[],
   "liveTabs":[{"tab":52792,"title":"Apply to Substance","url":"https://substance.fund/apply","thumbSecret":"s3cr3t"}]}
  """#.utf8)

  func testReadsAgentsTheirLastCallAndPagesWithPictures() throws {
    let overview = try XCTUnwrap(BrowserOverview.decode(sample))
    XCTAssertEqual(overview.agents.filter(\.active).map(\.id), ["a1", "a2"])
    XCTAssertEqual(overview.liveTab(overview.agents[0].last?.tab)?.thumbSecret, "s3cr3t")
    XCTAssertNil(overview.liveTab(overview.agents[1].last?.tab))
    XCTAssertEqual(overview.agents[1].last?.failed, true)
  }

  /// The trail line names the action and the page, never the call's text or error.
  func testWordingNamesThePageNotWhatWasTyped() throws {
    let overview = try XCTUnwrap(BrowserOverview.decode(sample))
    let typed = try XCTUnwrap(overview.agents[0].last)
    XCTAssertEqual(BrowserWording.phrase(tool: typed.tool, page: overview.liveTab(typed.tab)?.title, failed: typed.failed),
                   "typed in “Apply to Substance”")
    let failed = try XCTUnwrap(overview.agents[1].last)
    XCTAssertEqual(BrowserWording.phrase(tool: failed.tool, page: nil, failed: failed.failed), "tried: ran a script in the browser")
    XCTAssertEqual(BrowserWording.phrase(tool: "tab_metadata", page: "Inbox", failed: false), "worked in “Inbox”")
  }

  /// At the companion's start, the agents' earlier calls are history; each later call is news once.
  func testOnlyCallsSinceTheStartAreNewsAndEachOnce() throws {
    let overview = try XCTUnwrap(BrowserOverview.decode(sample))
    var feed = BrowserFeed(started: Date(timeIntervalSince1970: 1_797_884_000))
    XCTAssertEqual(feed.news(overview).map(\.agent.id), ["a1"])
    XCTAssertEqual(feed.news(overview).map(\.agent.id), [])
  }

  func testDaemonPortsComeFromTheirFiles() throws {
    let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: folder) }
    for name in ["spaces-37336.json", "spaces-37334.json", "history-37338.json", "spaces-x.json", "spaces-99999.json"] {
      try Data().write(to: folder.appendingPathComponent(name))
    }
    XCTAssertEqual(BrowserDaemons.ports(in: folder), [37334, 37336])
  }

  func testParsesRexSessionAndBlockFromProcessEnvironment() {
    let session = "session:01a2d58c-1277-7cc5-89bb-812e5a68511c"
    let block = "block:01a2d58c-1278-70a7-926f-2226f62e9f5b"
    let env = "/opt/homebrew/bin/omp --flag PATH=/usr/bin REX_SESSION=\(session) REX_BLOCK=\(block) TERM=xterm-256color"
    XCTAssertEqual(RexTarget.parse(psEnvironment: env), RexTarget(session: session, block: block))
    XCTAssertNil(RexTarget.parse(psEnvironment: "/opt/homebrew/bin/omp REX_SESSION=session:bad REX_BLOCK=\(block)"))
    XCTAssertNil(RexTarget.parse(psEnvironment: "/opt/homebrew/bin/omp REX_SESSION=\(session)"))
  }
}

/// macOS's own prompts, which an agent cannot see or answer.
final class PopupsTests: XCTestCase {
  private let t0 = Date(timeIntervalSince1970: 1_000_000)

  private func sighting(_ id: UInt32, display: String? = nil, title: String = "") -> PopupSighting {
    PopupSighting(windowID: id, pid: 300, owner: "SecurityAgent", title: title, display: display)
  }

  /// A prompt keeps when it first showed and who raised it; one that closed leaves the list.
  func testBookKeepsFirstSightAndDropsClosedPrompts() {
    var book = PopupBook()
    XCTAssertTrue(book.update([sighting(7), sighting(8, display: "Agents")], now: t0) { _ in 41 })
    XCTAssertFalse(book.update([sighting(7), sighting(8, display: "Agents")], now: t0.addingTimeInterval(5)) { _ in 99 })
    XCTAssertTrue(book.update([sighting(8, display: "Agents", title: "Xcode")], now: t0.addingTimeInterval(6)) { _ in 99 })
    XCTAssertEqual(book.popups.map(\.windowID), [8])
    XCTAssertEqual(book.popups[0].since, t0.timeIntervalSince1970)
    XCTAssertEqual(book.popups[0].agentAppPid, 41)
    XCTAssertEqual(book.popups[0].title, "Xcode")
  }

  /// Raised by an agent's app: an agent acted on an app it launched shortly before.
  func testAPromptBelongsToTheAgentAppActedOnJustBefore() {
    let actions: [(pid: pid_t, at: Date)] = [(40, t0.addingTimeInterval(-30)), (41, t0.addingTimeInterval(-4)),
                                             (42, t0.addingTimeInterval(-1))]
    XCTAssertEqual(SystemPrompts.raisedBy(firstSeen: t0, actions: actions, launched: [40, 41]), 41)
    XCTAssertNil(SystemPrompts.raisedBy(firstSeen: t0, actions: actions, launched: [40]))
  }

  func testOnlyPromptsOnAgentDisplaysOrFromAgentAppsAreFlagged() {
    var book = PopupBook()
    book.update([sighting(1), sighting(2, display: "Agents")], now: t0) { _ in nil }
    book.update([sighting(1), sighting(2, display: "Agents"), sighting(3)], now: t0) { _ in 41 }
    XCTAssertEqual(book.popups.filter(\.flagged).map(\.windowID), [2, 3])
  }

  /// The service reads exactly these keys, `null` included.
  func testFileHoldsEveryKeyTheServiceReads() throws {
    let popup = Popup(windowID: 8, pid: 300, owner: "SecurityAgent", title: "", display: "Agents", agentAppPid: nil, since: 5)
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys]
    let json = String(decoding: try encoder.encode(PopupsFile(companionPid: 12, updated: 6, popups: [popup])), as: UTF8.self)
    XCTAssertEqual(json, #"{"companion_pid":12,"popups":[{"agent_app_pid":null,"display":"Agents","owner":"SecurityAgent","pid":300,"since":5,"title":"","window_id":8}],"updated":6}"#)
  }

  /// Owner-only even over a file others could read, and replaced whole.
  func testPrivateFileIsOwnerOnlyAndReplacedWhole() throws {
    let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: folder) }
    let url = folder.appendingPathComponent("popups.json")
    try Data("old and longer".utf8).write(to: url)
    chmod(url.path, 0o644)
    try PrivateFile.write(Data("new".utf8), to: url)
    XCTAssertEqual(try String(contentsOf: url, encoding: .utf8), "new")
    let mode = try XCTUnwrap(FileManager.default.attributesOfItem(atPath: url.path)[.posixPermissions] as? Int)
    XCTAssertEqual(mode, 0o600)
    XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: folder.path), ["popups.json"])
  }

  /// Zero polling when idle; slow 10s fallback only while an agent session, claim, or prompt is active.
  func testFallbackPollingRunsOnlyWhileActiveOrPromptOpen() {
    XCTAssertEqual(PopupPolling.fallbackInterval, 10)
    XCTAssertFalse(PopupPolling.shouldPoll(hasOpenPopups: false, hasActiveClaims: false,
                                           hasActivePointers: false, lastActivity: nil, now: t0))
    XCTAssertTrue(PopupPolling.shouldPoll(hasOpenPopups: true, hasActiveClaims: false,
                                          hasActivePointers: false, lastActivity: nil, now: t0))
    XCTAssertTrue(PopupPolling.shouldPoll(hasOpenPopups: false, hasActiveClaims: true,
                                          hasActivePointers: false, lastActivity: nil, now: t0))
    XCTAssertTrue(PopupPolling.shouldPoll(hasOpenPopups: false, hasActiveClaims: false,
                                          hasActivePointers: true, lastActivity: nil, now: t0))
    XCTAssertTrue(PopupPolling.shouldPoll(hasOpenPopups: false, hasActiveClaims: false,
                                          hasActivePointers: false, lastActivity: t0.addingTimeInterval(-30), now: t0))
    XCTAssertFalse(PopupPolling.shouldPoll(hasOpenPopups: false, hasActiveClaims: false,
                                           hasActivePointers: false, lastActivity: t0.addingTimeInterval(-61), now: t0))
  }
}

final class LabelsTests: XCTestCase {
  func testSafariTitlesNameTheAgentOrGroup() {
    XCTAssertEqual(Labels.safariOwner(title: "agent 99234, window 2 — Opinion | The Times").agentPid, 99234)
    XCTAssertEqual(Labels.safariOwner(title: "web search (agent) — web search (agent)").group, "web search (agent)")
    XCTAssertEqual(Labels.safariOwner(title: "omp · authentication").group, "omp · authentication")
  }

  /// omp names a Mac agent `<agent id>:<session id>`; he sees the agent id.
  func testShownNameDropsTheSessionID() {
    XCTAssertEqual(Labels.displayName("Main:019b2f6e-4c1d-7c2a-9e1f-1234567890ab"), "Main")
    XCTAssertEqual(Labels.displayName("MonitorBuild:1766350000123"), "MonitorBuild")
    XCTAssertEqual(Labels.displayName("codex"), "codex")
    XCTAssertEqual(Labels.displayName("build:2"), "build:2")
    XCTAssertEqual(Labels.displayName(":019b2f6e-4c1d"), ":019b2f6e-4c1d")
  }

  func testWaitingOnHimMeansSignInOrRobotCheck() {
    XCTAssertTrue(Labels.needsUser(title: "omp · authentication"))
    XCTAssertTrue(Labels.needsUser(title: "agent 4, window 1 — Just a moment..."))
    XCTAssertFalse(Labels.needsUser(title: "agent 4, window 1 — The New York Times"))
  }

  func testSessionNameUsesFolderInParenthesesWithoutMiddot() {
    XCTAssertEqual(Labels.session(host: "omp", pid: 42, cwd: "/Users/aktan/Developer/macos-harness"), "omp (macos-harness)")
    XCTAssertEqual(Labels.session(host: "omp", pid: 42, cwd: nil), "omp 42")
    XCTAssertEqual(Labels.session(host: "omp", pid: 42, cwd: ""), "omp 42")
    XCTAssertEqual(Labels.session(host: "omp", pid: 42, cwd: "/"), "omp 42")
  }

  /// Values from macos_harness.pointer.PointerIdentity(name).color, so an arrow in the peek has
  /// the colour of the live one.
  func testColourMatchesTheHarnessArrow() {
    let cases: [(String, (Double, Double, Double))] = [
      ("codex", (0.1624, 0.58, 0.18721144790649413)),
      ("AgentScreen", (0.1624, 0.2763015035629272, 0.58)),
      ("omp · macos-harness", (0.3888206661224365, 0.1624, 0.58)),
    ]
    for (name, want) in cases {
      let got = Labels.color(of: name)
      XCTAssertEqual(got.red, want.0, accuracy: 1e-9, name)
      XCTAssertEqual(got.green, want.1, accuracy: 1e-9, name)
      XCTAssertEqual(got.blue, want.2, accuracy: 1e-9, name)
    }
  }
}

final class PowerTests: XCTestCase {
  /// Pauses only an idle agent app in the background with no window of his open in it.
  func testOnlyIdleBackgroundAgentAppsPause() {
    let now = Date(timeIntervalSince1970: 1_000_000)
    let idle = now.addingTimeInterval(-601)
    func app(_ pid: pid_t, launched: Bool = true, frontmost: Bool = false, grabbed: Bool = false,
             hasUserWindow: Bool = false, lastActivity: Date) -> Power.App {
      Power.App(pid: pid, launched: launched, frontmost: frontmost, grabbed: grabbed, hasUserWindow: hasUserWindow,
                lastActivity: lastActivity)
    }
    let apps = [
      app(1, lastActivity: idle),
      app(2, launched: false, lastActivity: idle),
      app(3, frontmost: true, lastActivity: idle),
      app(4, grabbed: true, lastActivity: idle),
      app(5, lastActivity: now.addingTimeInterval(-300)),
      app(6, hasUserWindow: true, lastActivity: idle),
    ]
    XCTAssertEqual(Power.toPause(apps, now: now), [1])
  }
}

/// On 11-30 the guard had moved 212 agent windows to his monitor because their app came forward;
/// only a display change, or his own click, brings a window to his screen now.
final class DisplayChangeTests: XCTestCase {
  private let his = CGRect(x: 0, y: 0, width: 2560, height: 1440)
  private let agents = CGRect(x: 2560, y: 1440, width: 2560, height: 1440)

  func testAWindowOnHisScreenBeforeTheChangeAndOnAgentsAfterGoesBack() {
    var change = DisplayChange()
    change.began(windows: [7: CGRect(x: 100, y: 100, width: 800, height: 600)], his: [his])
    XCTAssertEqual(change.strays(onAgentDisplays: [7]), [7])
  }

  func testAnAgentWindowThatWasOnAgentsBeforeStays() {
    var change = DisplayChange()
    change.began(windows: [7: CGRect(x: 100, y: 100, width: 800, height: 600),
                           9: CGRect(x: agents.minX + 20, y: agents.minY + 40, width: 800, height: 600)],
                 his: [his])
    XCTAssertEqual(change.strays(onAgentDisplays: [9]), [])
  }

  /// An app coming forward is no display change: with none begun, no window on Agents moves.
  func testWithNoDisplayChangeNoWindowMoves() {
    XCTAssertEqual(DisplayChange().strays(onAgentDisplays: [7, 9]), [])
  }
}

/// The browser harness drives Safari and Ladybird Harness, each through a daemon of its own since
/// 11-29; on 11-27 the companion moved every Ladybird agent window to his screen a second after
/// the harness put it on the Agents display, and in Ladybird mode under one daemon it left five of
/// his Safari windows on the Agents display. Other browsers, his own Ladybird among them, are his.
final class HarnessBrowsersTests: XCTestCase {
  func testWithADaemonForEachBrowserTheHarnessPlacesSafariAndItsLadybirdCopies() {
    let both: Set<String> = ["safari", "ladybird"]
    XCTAssertTrue(HarnessBrowsers.places(bundleID: "com.apple.Safari", driven: both))
    XCTAssertTrue(HarnessBrowsers.places(bundleID: "org.ladybird.Ladybird.Harness", driven: both))
    XCTAssertTrue(HarnessBrowsers.places(bundleID: "org.ladybird.Ladybird.HarnessTest", driven: both))
    XCTAssertFalse(HarnessBrowsers.places(bundleID: "org.ladybird.Ladybird", driven: both))
    XCTAssertFalse(HarnessBrowsers.places(bundleID: "com.google.Chrome", driven: both))
    XCTAssertFalse(HarnessBrowsers.places(bundleID: nil, driven: both))
  }

  func testABrowserNoDaemonDrivesIsHis() {
    XCTAssertFalse(HarnessBrowsers.places(bundleID: "com.apple.Safari", driven: ["ladybird"]))
    XCTAssertFalse(HarnessBrowsers.places(bundleID: "org.ladybird.Ladybird.Harness", driven: ["safari"]))
  }

  func testTheDaemonsAreTheLaunchdJobsOrTheOneDaemonsMode() throws {
    let home = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    let jobs = home.appendingPathComponent("Library/LaunchAgents")
    let data = home.appendingPathComponent(".local/share/browser-harness")
    try FileManager.default.createDirectory(at: jobs, withIntermediateDirectories: true)
    try FileManager.default.createDirectory(at: data, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: home) }
    let job = { (label: String) in try Data().write(to: jobs.appendingPathComponent("\(label).plist")) }
    // One daemon, before 11-29: the browser browser.json names, Safari by default.
    XCTAssertEqual(HarnessBrowsers.driven(home: home), ["safari"])
    try job("at.aktan.browser-harness.daemon")
    try Data(#"{"bundle":"org.ladybird.Ladybird.Harness","mode":"ladybird"}"#.utf8).write(to: data.appendingPathComponent("browser.json"))
    XCTAssertEqual(HarnessBrowsers.driven(home: home), ["ladybird"])
    // A daemon for each browser: both, whatever the default.
    try job("at.aktan.browser-harness.daemon.ladybird")
    XCTAssertEqual(HarnessBrowsers.driven(home: home), ["safari", "ladybird"])
    try FileManager.default.removeItem(at: jobs.appendingPathComponent("at.aktan.browser-harness.daemon.plist"))
    XCTAssertEqual(HarnessBrowsers.driven(home: home), ["ladybird"])
  }

  /// 12-21: removing a spare display put seven Harness Browser windows on his monitor.
  func testAWindowParkedOffEveryScreenGoesBackOnceAChangePullsItOntoOne() {
    let screen = CGRect(x: 0, y: 0, width: 2560, height: 1440)
    let away = CGRect(x: -32000, y: 32420, width: 1440, height: 1020)
    var change = DisplayChange()
    change.began(windows: [1: away, 2: away, 3: CGRect(x: 10, y: 10, width: 400, height: 300)], his: [screen])
    let pulled = CGRect(x: 480, y: 30, width: 1440, height: 1020)
    XCTAssertEqual(change.pulledIn(windows: [1: pulled, 2: away, 3: pulled], displays: [screen]), [1: away])
  }
}

final class FrontRulesTests: XCTestCase {
  private func rules(_ his: [UInt64], agents: [UInt64] = []) -> FrontRules {
    var r = FrontRules()
    his.forEach { r.started($0, byAgent: false) }
    agents.forEach { r.started($0, byAgent: true) }
    return r
  }

  /// With no agent app running nothing is restricted, so an app he opens is never refused.
  /// A list that lacks the front app takes the front from it.
  /// The list fills one app at a time, and on a busy Mac that takes a while: WindowServer refuses
  /// the apps not on it yet, so one he picks goes on ahead of the rest.
  /// As the list empties, one he picks that is off it already goes on again, to come off last.
  /// An agent's app he chose stays his while another agent app keeps the list up.
  /// A guard started again must not take from him the app he took over and is typing in.
  /// A long script of an agent's that happens to run while he opens something is not the cause.
  func testOnlyACommandThatNamesTheAppBroughtItForward() {
    func names(_ program: String, _ command: String) -> Bool {
      BringsForward.names(program: program, command: command, app: "Helium", bundleID: "net.imput.helium",
                          bundlePath: "/Applications/Helium.app")
    }
    XCTAssertTrue(names("/usr/bin/open", "open -a Helium"))
    XCTAssertTrue(names("/usr/bin/open", "open /Applications/Helium.app"))
    XCTAssertTrue(names("/usr/bin/osascript", "osascript -e tell application id \"net.imput.Helium\" to activate"))
    XCTAssertFalse(names("/usr/bin/osascript", "osascript -e tell application \"Music\" to play"))
    XCTAssertFalse(names("/usr/bin/open", "open -a Calculator"))
    XCTAssertFalse(names("/usr/bin/grep", "grep -r Helium ."))
  }

  /// `utmctl` brought UTM forward from inside its own bundle, linked from elsewhere on the path.
  func testAToolInsideAnAppAsksThatApp() {
    // What agents run all day from inside Xcode.
    for tool in ["Developer/usr/bin/xcodebuild", "Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swift",
                 "Developer/Library/Frameworks/Python3.framework/Versions/3.9/Resources/Python.app/Contents/MacOS/Python"] {
      let path = "/Applications/Xcode.app/Contents/" + tool
      XCTAssertFalse(BringsForward.names(program: path, command: path + " x", app: "Xcode", bundleID: "com.apple.dt.Xcode",
                                         bundlePath: "/Applications/Xcode.app"))
    }
    // A word in a link or a path is not the app of that name.
    func namesCode(_ program: String, _ command: String) -> Bool {
      BringsForward.names(program: program, command: command, app: "Code", bundleID: "com.microsoft.VSCode",
                          bundlePath: "/Applications/Visual Studio Code.app")
    }
    XCTAssertFalse(namesCode("/usr/bin/open", "open /Users/me/code/x.html"))
    XCTAssertFalse(namesCode("/usr/bin/open", "open -a Codex"))
    XCTAssertFalse(namesCode("/usr/bin/osascript", "osascript -e tell application \"Codex\" to activate"))
    XCTAssertTrue(namesCode("/usr/bin/open", "open -n -a Code --args ."))
    XCTAssertTrue(namesCode("/usr/bin/open", "open -b com.microsoft.VSCode"))
    XCTAssertTrue(namesCode("/usr/bin/open", "open /Applications/Visual Studio Code.app"))
    let utmctl = "/Applications/UTM.app/Contents/MacOS/utmctl"
    let code = "/bin/bash /Applications/Visual Studio Code.app/Contents/Resources/app/bin/code ."
    XCTAssertTrue(BringsForward.could(program: utmctl, command: "utmctl start Windows"))
    XCTAssertTrue(BringsForward.names(program: utmctl, command: "utmctl start Windows", app: "UTM", bundleID: nil,
                                      bundlePath: "/Applications/UTM.app"))
    XCTAssertFalse(BringsForward.names(program: utmctl, command: "utmctl start Windows", app: "Rex", bundleID: nil,
                                       bundlePath: "/Applications/Rex.app"))
    XCTAssertTrue(BringsForward.names(program: "/bin/bash", command: code, app: "Code", bundleID: nil,
                                      bundlePath: "/Applications/Visual Studio Code.app"))
    XCTAssertFalse(BringsForward.could(program: "/usr/bin/git", command: "git status"))
    let script = "/usr/bin/osascript"
    XCTAssertTrue(BringsForward.could(program: script, command: "osascript -e tell application \"Notes\" to activate"))
    XCTAssertFalse(BringsForward.could(program: script, command: "osascript -e tell application \"Notes\" to get name of note 1"))
    XCTAssertTrue(BringsForward.could(program: script, command: "osascript /tmp/notes.scpt"))
    // Started without a window, over and over in a browser's tests.
    let helium = "/Applications/Helium.app/Contents/MacOS/Helium"
    XCTAssertTrue(BringsForward.could(program: helium, command: helium))
    XCTAssertFalse(BringsForward.could(program: helium, command: helium + " --headless=new --user-data-dir=/tmp/x"))
    XCTAssertFalse(BringsForward.could(program: helium, command: helium + " --type=renderer"))
    XCTAssertFalse(BringsForward.could(program: "/usr/bin/open", command: "open -g -a Helium"))
  }

  /// Rex and Messages restart themselves through a helper; an agent that opens an app he closed
  /// a moment ago does not get the front for it.
  func testHisAppThatStartsAgainIsStillHis() {
    var r = Restarts()
    func isHis(_ path: String, _ session: Bool, chose: TimeInterval = 0, at t: TimeInterval) -> [Bool] {
      let (his, back) = r.isHis(path, byAgentSession: session, choseAt: chose, at: t)
      return [his, back]
    }
    r.ended("/Applications/Rex.app", inFront: false, at: 100)
    XCTAssertEqual(isHis("/Applications/Rex.app", false, at: 105), [true, false])
    XCTAssertEqual(isHis("/Applications/Rex.app", true, at: 105), [false, false])
    XCTAssertEqual(isHis("/Applications/Rex.app", false, at: 161), [false, false])
    XCTAssertEqual(isHis("/Applications/Helium.app", false, at: 105), [false, false])
    r.ended("/Applications/Sona.app", inFront: true, at: 200)
    XCTAssertEqual(isHis("/Applications/Sona.app", true, at: 230), [true, true])
    // He went on to another app meanwhile.
    XCTAssertEqual(isHis("/Applications/Sona.app", true, chose: 210, at: 230), [false, false])
    XCTAssertEqual(isHis("/Applications/Sona.app", false, chose: 210, at: 230), [true, false])
  }

  func testAWindowWaitsUntilShownOrChosen() throws {
    let encoder = JSONEncoder()
    func text(_ events: [FocusEvent]) throws -> Substring {
      Substring(try events.map { String(decoding: try encoder.encode($0), as: UTF8.self) }.joined(separator: "\n"))
    }
    let asked = FocusEvent(time: 1, kind: .waiting, app: "Helium", pid: 4, command: "sign in to LinkedIn")
    let other = FocusEvent(time: 2, kind: .waiting, app: "Preview", pid: 5, command: "check the scan")
    XCTAssertEqual(FocusEvent.waiting(try text([asked, other])), [asked, other])
    XCTAssertEqual(FocusEvent.waiting(try text([asked, other, FocusEvent(time: 3, kind: .his, app: "Helium", pid: 4)])), [other])
    XCTAssertEqual(FocusEvent.waiting(try text([asked, asked])), [asked])
  }

  /// An app of his that an agent acts on can take neither the front nor his keyboard, and is
  /// his again at once when the hold ends or he chooses it.
  /// The log may tell of it late, and just after midnight.
  /// His link and an agent's `open` look the same to macOS; only the time tells them apart.
  /// Only the session he answered may come forward, and only while he waits there.
  func testAWindowComesForwardOnlyForTheSessionHeJustAnswered() {
    var a = Answered()
    XCTAssertFalse(a.waits(for: 7, choseAt: 0, now: 1))
    a.returned(at: 100, read: [7: 100.02, 8: 90, 9: 101])
    XCTAssertTrue(a.waits(for: 7, choseAt: 99, now: 104))
    XCTAssertFalse(a.waits(for: 8, choseAt: 99, now: 104))
    // He went to Messages.
    XCTAssertFalse(a.waits(for: 7, choseAt: 101, now: 104))
    XCTAssertFalse(a.waits(for: 7, choseAt: 99, now: 131))
    // A Return that no session's terminal read went elsewhere.
    a.returned(at: 200, read: [7: 100.02, 8: 90])
    XCTAssertFalse(a.waits(for: 7, choseAt: 99, now: 201))
    // Two that read at once: it is not known which he answered.
    a.returned(at: 300, read: [7: 300.01, 8: 300.02])
    XCTAssertFalse(a.waits(for: 7, choseAt: 99, now: 301))
  }

  /// The ledger says which command it was and not what it carried.
  func testTheLedgerKeepsNoSecretsFromCommands() {
    XCTAssertEqual(FocusEvent.brief("open https://accounts.example.com/magic?token=sk_live_1#x", program: nil),
                   "open https://accounts.example.com/…")
    XCTAssertEqual(FocusEvent.brief("open -a Safari https://x.example.com/magic/tok_1", program: nil), "open -a Safari https://x.example.com/…")
    XCTAssertEqual(FocusEvent.brief("/usr/bin/osascript -e tell application \"Messages\" to send \"my PIN is 4471\"", program: nil),
                   "/usr/bin/osascript … application \"Messages\"")
    XCTAssertEqual(FocusEvent.brief("osascript /tmp/x.scpt secret", program: nil), "osascript")
    XCTAssertEqual(FocusEvent.brief("open -a Helium", program: nil), "open -a Helium")
    XCTAssertEqual(FocusEvent.brief("open -n -a Tool --args --password hunter2", program: nil), "open -n -a Tool")
    XCTAssertEqual(FocusEvent.brief("/Applications/My Tool.app/Contents/MacOS/Tool --api-key=sk-1", program: "/Applications/My Tool.app/Contents/MacOS/Tool"),
                   "/Applications/My Tool.app/Contents/MacOS/Tool")
  }

  func testHisActCoversOnlyWhatFollowsSoon() {
    var i = FrontIntent()
    XCTAssertFalse(i.covers(100))
    i.acted(at: 100)
    XCTAssertTrue(i.covers(100 + FrontIntent.landsWithin))
    XCTAssertFalse(i.covers(100.01 + FrontIntent.landsWithin))
  }

  /// An agent's app he chose stays his, whatever an agent does with it after.
  func testAnAgentsAppHeChoseIsHisFromThenOn() {
    var r = FrontRules()
    r.started(1, byAgent: false)
    r.started(9, byAgent: true)
    XCTAssertEqual(r.agents, [9])
    r.handOver(9)
    r.started(9, byAgent: true)
    XCTAssertEqual(r.agents, [])
    r.handOver(1)
    XCTAssertEqual(r.his, [9])
    r.ended(9)
    r.started(9, byAgent: true)
    XCTAssertEqual(r.agents, [9])
  }

  /// A guard started again must not take from him the app he took over and is typing in.
  func testKeptAppsStayHisWhenTheGuardStartsAgain() {
    var r = FrontRules()
    r.keep([9])
    r.started(9, byAgent: true)
    r.started(10, byAgent: true)
    XCTAssertEqual(r.agents, [10])
  }

  /// The connection that asked, not the one the line before it tells of.
  func testReadsWhoAskedFromWindowServersLog() {
    let log = """
      Timestamp               Ty Process[PID:TID]
      2026-12-24 23:32:30.101 Df WindowServer[172:304] [com.apple.SkyLight.processes:Focus] 9f[SetFrontProcessWithInfo]: [DataSource] Making <private> 0x0-0x7bb7bb the front process in session 0x186a2
      2026-12-24 23:32:30.581 Df WindowServer[172:304] [com.apple.SkyLight.processes:Focus] 1850b[SetFrontProcess]: [DataSource] Making <private> 0x1-0xc00c the front process in session 0x186a2
      2026-12-24 23:32:30.700 Df WindowServer[172:304] [com.apple.SkyLight.processes:Focus] 0[outside of RPC]: [DataSource] Making <private> 0x0-0x48048 the front process in session 0x186a2
      2026-12-24 23:32:30.750 I  My Script[5586:a3a8] [com.apple.launchservices:cas] LAUNCH: Failed to send bringForwardRequest for process 0x0-0x3db3db to ask it to bring itself forward, maybe.
      2026-12-24 23:32:30.800 E  WindowServer[172:304] [com.apple.SkyLight:processes] 99713[SetFrontProcessWithInfo]: CPS: Denying Thief the right to be in front because it is not in the list of permittedFrontASNs
      """
    XCTAssertEqual(log.split(separator: "\n").compactMap { FrontRequest(line: $0) }, [
      FrontRequest(app: 0x7bb7bb, asker: .connection(0x9f), clock: 84720 + 30.101),
      FrontRequest(app: 0x1_0000c00c, asker: .connection(0x1850b), clock: 84720 + 30.581),
      FrontRequest(app: 0x3db3db, asker: .program(5586), clock: 84720 + 30.75),
    ])
  }

  /// The log may tell of it late, and just after midnight.
  func testARequestIsAsOldAsItsLineSays() {
    let r = FrontRequest(app: 1, asker: .connection(1), clock: 86399.5)
    XCTAssertEqual(r.age(at: 86399.75), 0.25)
    XCTAssertEqual(r.age(at: 0.5), 1)
    XCTAssertEqual(r.age(at: 86399.25), 0)
  }

  /// His link and an agent's `open` look the same to macOS; only the time tells them apart.
  func testAnAppAfterHisActIsHisChoiceUnlessACommandJustStarted() {
    func his(at t: Double, choice: Double, commands: [Double] = [], born: Double? = nil) -> Bool {
      HisChoice.decide(at: t, choice: choice, commands: commands, born: born)
    }
    XCTAssertTrue(his(at: 10.2, choice: 10))
    // Both at once: the last to act.
    XCTAssertTrue(his(at: 10.2, choice: 10, commands: [9.9]))
    XCTAssertTrue(his(at: 10.2, choice: 10, commands: [9.9, 10.1]))
    XCTAssertFalse(his(at: 10.6, choice: 10, commands: [9.9, 10.4]))
    XCTAssertTrue(his(at: 9.95, choice: 10))
    XCTAssertFalse(his(at: 9.8, choice: 10))
    XCTAssertFalse(his(at: 12, choice: 10))
    // An agent's app that starts as he clicks somewhere else.
    XCTAssertFalse(his(at: 10.2, choice: 10, born: 10.1))
    XCTAssertTrue(his(at: 10.2, choice: 10, born: 5))
  }

  /// The menu lists what agents did, newest first; a half-written line is not one.
  func testLatestSkipsHisOwnActsAndBrokenLines() throws {
    let events = [
      FocusEvent(time: 1, kind: .gaveBack, app: "Helium", pid: 4, session: "omp · x", sessionPid: 3, command: "open"),
      FocusEvent(time: 2, kind: .his, app: "Helium", pid: 4),
      FocusEvent(time: 3, kind: .gaveBack, app: "Safari", pid: 5, front: "Rex", ms: 9),
      FocusEvent(time: 4, kind: .unexplained, app: "Mail", pid: 6),
    ]
    let text = try events.map { String(decoding: try JSONEncoder().encode($0), as: UTF8.self) }.joined(separator: "\n") + "\n{\"time\":5,"
    XCTAssertEqual(FocusEvent.latest(Substring(text), 5).map(\.app), ["Safari", "Helium"])
    XCTAssertEqual(FocusEvent.latest(Substring(text), 1).map(\.time), [3])
  }

  func testHudMessagesDecodeHelloOverviewHandoffAndClear() throws {
    let hello = HudMessage.decode(Data(#"{"op":"hello","port":37338,"pid":901}"#.utf8))
    XCTAssertEqual(hello, .hello(port: 37338, pid: 901))

    let handoff = HudMessage.decode(Data(#"{"op":"handoff","port":37338,"tab":148545,"title":"Mercury","url":"https://app.mercury.com/onboarding","why":"Complete KYC selfie","pid":4242}"#.utf8))
    let expected = BrowserHandoff(port: 37338, tab: 148545, title: "Mercury", url: "https://app.mercury.com/onboarding", why: "Complete KYC selfie", pid: 4242)
    XCTAssertEqual(handoff, .handoff(expected))
    XCTAssertEqual(expected.displayTitle, "Mercury — Complete KYC selfie")

    let clear = HudMessage.decode(Data(#"{"op":"handoff_clear","port":37338,"tab":148545}"#.utf8))
    XCTAssertEqual(clear, .handoffClear(port: 37338, tab: 148545))

    let overviewData = Data(#"{"op":"overview","port":37338,"overview":{"agents":[{"id":"a1","owner":123,"process":"omp","rex":null,"status":"working","last":{"t":1000,"tool":"click","tab":7}}]}}"#.utf8)
    guard case .overview(let port, let ov)? = HudMessage.decode(overviewData) else {
      return XCTFail("expected overview")
    }
    XCTAssertEqual(port, 37338)
    XCTAssertEqual(ov.agents.count, 1)
    XCTAssertEqual(ov.agents[0].id, "a1")

    XCTAssertNil(HudMessage.decode(Data(#"{"op":"unknown","port":37338}"#.utf8)))
  }

  func testHudMessagesDecodeRexWaitingAndClear() {
    let msg = HudMessage.decode(Data(#"{"op":"rexWaiting","sessionId":"session:abc","blockId":"block:123","label":"pdf-goat","why":"Approve deploy"}"#.utf8))
    XCTAssertEqual(msg, .rexWaiting(RexHandoff(sessionId: "session:abc", blockId: "block:123", label: "pdf-goat", why: "Approve deploy")))
    let clear = HudMessage.decode(Data(#"{"op":"rexWaitingClear","sessionId":"session:abc","blockId":"block:123"}"#.utf8))
    XCTAssertEqual(clear, .rexWaitingClear(sessionId: "session:abc", blockId: "block:123"))
  }

  func testGrabBookPinSkipsAutoReturn() {
    let t0 = Date(timeIntervalSince1970: 1_000_000)
    let home = CGRect(x: 2600, y: 1500, width: 900, height: 700)
    var book = GrabBook()
    book.grab(windowID: 7, pid: 40, home: home, safari: false, at: t0)
    book.grab(windowID: 8, pid: 41, home: home, safari: true, at: t0)
    XCTAssertTrue(book.togglePin(8))
    XCTAssertTrue(book.isPinned(8))
    // Past both idle limits: only unpinned window 7 is due.
    XCTAssertEqual(book.due(at: t0.addingTimeInterval(300)).map(\.windowID), [7])
    // Unpinning restores auto-return eligibility.
    XCTAssertFalse(book.togglePin(8))
    XCTAssertEqual(book.due(at: t0.addingTimeInterval(300)).map(\.windowID), [7, 8])
    // Release removes pin state too.
    book.pin(7)
    _ = book.release(7)
    XCTAssertFalse(book.isPinned(7))
  }

  func testTrailFiltersByAgentAndErrors() {
    let t0 = Date(timeIntervalSince1970: 1_000_000)
    var trail = Trail()
    trail.add(TrailEntry(time: t0, agent: "alpha", senderPid: 1, appPid: 10, fromReceipt: true, text: "clicked “Save” in Notes", count: 1, windowID: 42, failed: false))
    trail.add(TrailEntry(time: t0.addingTimeInterval(1), agent: "beta", senderPid: 2, appPid: 20, fromReceipt: true, text: "tried: clicked “Send” in Mail", count: 1, windowID: 99, failed: true))
    XCTAssertEqual(trail.activeAgents, ["beta", "alpha"])
    XCTAssertEqual(trail.entries(matching: .all).count, 2)
    XCTAssertEqual(trail.entries(matching: .agent("alpha")).map(\.windowID), [42])
    XCTAssertEqual(trail.entries(matching: .errors).map(\.agent), ["beta"])
  }
}
