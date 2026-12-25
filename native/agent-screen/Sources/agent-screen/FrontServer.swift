import AgentScreenCore
import AppKit
import ApplicationServices

/// The private LaunchServices and SkyLight calls behind the front guard, resolved by name: on a
/// macOS without one of them `load` is nil and the guard does nothing.
struct FrontServer {
  typealias App = UInt64
  private typealias Notified = @convention(c) (UInt32, Double, CFTypeRef?, CFTypeRef?, UnsafeMutableRawPointer?, Int32,
                                               UnsafeMutableRawPointer?) -> Void
  private typealias Schedule = @convention(c) (Int32, Notified, UnsafeMutableRawPointer?, CFTypeRef?, DispatchQueue) -> UnsafeMutableRawPointer?
  private typealias Modify = @convention(c) (UnsafeMutableRawPointer, UInt32, UnsafePointer<UInt32>?, UInt32,
                                             UnsafePointer<UInt32>?, CFArray?, CFArray?) -> OSStatus
  private typealias CopyApps = @convention(c) (Int32) -> Unmanaged<CFArray>?
  private typealias CopyItem = @convention(c) (Int32, CFTypeRef, CFString) -> Unmanaged<CFTypeRef>?
  private typealias ToInt = @convention(c) (CFTypeRef) -> UInt64
  private typealias FromInt = @convention(c) (CFAllocator?, UInt64) -> Unmanaged<CFTypeRef>?
  private typealias GetFront = @convention(c) (UnsafeMutablePointer<ProcessSerialNumber>) -> OSStatus
  private typealias GetKeyFocus = @convention(c) (UnsafeMutablePointer<ProcessSerialNumber>, UnsafeMutablePointer<UInt64>) -> OSStatus
  private typealias SetFront = @convention(c) (UnsafePointer<ProcessSerialNumber>, UInt32, UInt32) -> OSStatus
  private typealias FindWindow = @convention(c) (Int32, UInt32, Int32, UInt32, UnsafePointer<CGPoint>,
                                                 UnsafeMutablePointer<CGPoint>, UnsafeMutablePointer<UInt32>,
                                                 UnsafeMutablePointer<UInt32>) -> OSStatus
  private typealias Connection = @convention(c) () -> Int32
  private typealias ConnectionPid = @convention(c) (UInt32, UnsafeMutablePointer<pid_t>) -> OSStatus
  private typealias PidOf = @convention(c) (UnsafePointer<ProcessSerialNumber>, UnsafeMutablePointer<pid_t>) -> OSStatus

  /// What LaunchServices tells of, as `lsappinfo listen` names it.
  enum Notice: UInt32, CaseIterable {
    /// An app was launched through LaunchServices; its parent is the process that asked.
    case launched = 0x10c
    /// An app's process registered, by whatever way it was started.
    case born = 0x101
    case died = 0x102
    case cameToFront = 0x200
  }

  /// The login session the caller runs in.
  private static let session: Int32 = -2

  private let schedule: Schedule
  private let modify: Modify
  private let runningApps: CopyApps
  private let orderedApps: CopyApps
  private let item: CopyItem
  private let toInt: ToInt
  private let fromInt: FromInt
  private let getFront: GetFront
  private let setFront: SetFront
  private let keyFocus: GetKeyFocus
  private let findWindow: FindWindow
  private let mainConnection: Connection
  private let connectionPid: ConnectionPid
  private let pidOf: PidOf

  static let load: FrontServer? = {
    dlopen("/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight", RTLD_LAZY)
    func call<T>(_ name: String, _: T.Type) -> T? {
      dlsym(UnsafeMutableRawPointer(bitPattern: -2), name).map { unsafeBitCast($0, to: T.self) }
    }
    guard let schedule = call("_LSScheduleNotificationFunctionOnQueue_f", Schedule.self),
          let modify = call("_LSModifyNotification", Modify.self),
          let runningApps = call("_LSCopyRunningApplicationArray", CopyApps.self),
          let orderedApps = call("_LSCopyApplicationArrayInFrontToBackOrder", CopyApps.self),
          let item = call("_LSCopyApplicationInformationItem", CopyItem.self),
          let toInt = call("_LSASNToUInt64", ToInt.self),
          let fromInt = call("_LSASNCreateWithUInt64", FromInt.self),
          let getFront = call("_SLPSGetFrontProcess", GetFront.self),
          let setFront = call("_SLPSSetFrontProcessWithOptions", SetFront.self),
          let keyFocus = call("SLPSGetKeyFocusProcess", GetKeyFocus.self),
          let findWindow = call("SLSFindWindowAndOwner", FindWindow.self),
          let mainConnection = call("SLSMainConnectionID", Connection.self),
          let connectionPid = call("SLSConnectionGetPID", ConnectionPid.self),
          let pidOf = call("GetProcessPID", PidOf.self) else { return nil }
    return FrontServer(schedule: schedule, modify: modify, runningApps: runningApps,
                       orderedApps: orderedApps, item: item,
                       toInt: toInt, fromInt: fromInt, getFront: getFront,
                       setFront: setFront, keyFocus: keyFocus, findWindow: findWindow,
                       mainConnection: mainConnection, connectionPid: connectionPid, pidOf: pidOf)
  }()

  private static func psn(_ app: App) -> ProcessSerialNumber {
    ProcessSerialNumber(highLongOfPSN: UInt32(app >> 32), lowLongOfPSN: UInt32(truncatingIfNeeded: app))
  }

  private static func app(_ psn: ProcessSerialNumber) -> App? {
    let app = App(psn.highLongOfPSN) << 32 | App(psn.lowLongOfPSN)
    return app == 0 ? nil : app
  }

  // MARK: the front

  var front: App? {
    var psn = ProcessSerialNumber()
    return getFront(&psn) == noErr ? Self.app(psn) : nil
  }

  /// The app the keyboard goes to, which is another than the front one while a panel such as
  /// Spotlight's takes it.
  var keyboard: App? {
    var psn = ProcessSerialNumber()
    var theft: UInt64 = 0
    return keyFocus(&psn, &theft) == noErr ? Self.app(psn) : nil
  }

  @discardableResult
  func bringForward(_ app: App, window: CGWindowID = 0) -> Bool {
    let userGenerated: UInt32 = 0x200
    return withUnsafePointer(to: Self.psn(app)) { setFront($0, window, window == 0 ? 0 : userGenerated) } == noErr
  }

  // MARK: apps

  func running() -> [App] {
    (runningApps(Self.session)?.takeRetainedValue() as? [AnyObject] ?? []).map { toInt($0) }
  }

  /// Apps with windows or a menu bar, the front one first.
  func frontToBack() -> [App] {
    (orderedApps(Self.session)?.takeRetainedValue() as? [AnyObject] ?? []).map { toInt($0) }
  }

  func pid(_ app: App) -> pid_t? {
    var pid: pid_t = 0
    return withUnsafePointer(to: Self.psn(app), { pidOf($0, &pid) }) == noErr && pid > 0 ? pid : nil
  }

  func app(pid: pid_t) -> App? { running().first { self.pid($0) == pid } }

  /// An app he can see and use, with or without a Dock icon.
  func isVisibleApp(_ app: App) -> Bool { ["Foreground", "UIElement"].contains(value(app, "ApplicationType") as? String) }

  /// Apps without one offer him others: the Dock, Spotlight, launchers, menu bar apps.
  func hasDockIcon(_ app: App) -> Bool { value(app, "ApplicationType") as? String == "Foreground" }

  func value(_ app: App, _ key: String) -> Any? {
    guard let asn = fromInt(nil, app)?.takeRetainedValue() else { return nil }
    return item(Self.session, asn, key as CFString)?.takeRetainedValue()
  }

  func name(_ app: App) -> String {
    value(app, "LSDisplayName") as? String ?? pid(app).map { "pid \($0)" } ?? "an app"
  }

  /// The window a click at `point` reaches and the process it belongs to.
  func window(at point: CGPoint) -> (id: CGWindowID, pid: pid_t)? {
    var inside = CGPoint.zero
    var window: UInt32 = 0, connection: UInt32 = 0
    var pid: pid_t = 0
    let found = withUnsafePointer(to: point) { findWindow(mainConnection(), 0, 1, 0, $0, &inside, &window, &connection) }
    guard found == noErr, window != 0, connectionPid(connection, &pid) == noErr, pid > 0 else { return nil }
    return (window, pid)
  }

  func pid(connection: UInt32) -> pid_t? {
    var pid: pid_t = 0
    return connectionPid(connection, &pid) == noErr && pid > 0 ? pid : nil
  }

  // MARK: notices

  /// One notice: the app it is about, 0 for none, and for `launched` the pid that asked for the
  /// launch, for `cameToFront` the app that was in front.
  struct Event {
    let notice: Notice
    let app: App
    let parent: pid_t?
    let other: App?
  }

  private final class Listener {
    let server: FrontServer
    let heard: (Event) -> Void
    init(_ server: FrontServer, _ heard: @escaping (Event) -> Void) { (self.server, self.heard) = (server, heard) }
  }

  /// Calls `heard` on `queue` for each notice, for the life of the process.
  func listen(on queue: DispatchQueue, _ heard: @escaping (Event) -> Void) -> Bool {
    let context = Unmanaged.passRetained(Listener(self, heard)).toOpaque()
    let callback: Notified = { code, _, data, affected, context, _, _ in
      guard let notice = Notice(rawValue: code), let context else { return }
      let listener = Unmanaged<Listener>.fromOpaque(context).takeUnretainedValue()
      let info = data as? [String: Any] ?? [:]
      func app(_ key: String) -> App? {
        (info[key] as AnyObject?).flatMap { $0 is NSNull ? nil : listener.server.toInt($0) }
      }
      let about = affected.map({ listener.server.toInt($0) }) ?? app("LSASN") ?? 0
      guard about != 0 else { return }
      let parent = app("LSParentASN").map { UInt32(truncatingIfNeeded: $0 >> 32) == 1
        ? pid_t(truncatingIfNeeded: $0) : listener.server.pid($0) } ?? nil
      listener.heard(Event(notice: notice, app: about, parent: parent, other: app("LSOtherASN")))
    }
    guard let id = schedule(Self.session, callback, context, nil, queue) else {
      log("front guard: LaunchServices gave no notices")
      return false
    }
    let codes = Notice.allCases.map(\.rawValue)
    let status = modify(id, UInt32(codes.count), codes, 0, nil, nil, nil)
    if status != noErr { log("front guard: LaunchServices notices failed (\(status))") }
    return status == noErr
  }
}
