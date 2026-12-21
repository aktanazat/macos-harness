import Darwin
import Foundation

/// Hosts the shared Mac service (`macos-harness serve`) under launchd.
///
/// macOS credits a child process's use of Accessibility and Screen Recording to the app that
/// started it, so the service runs on the grants this signed binary already holds, and they
/// survive a harness update. This process only waits: the service ends when the pipe on its
/// stdin closes, so neither outlives the other, and launchd starts both again.
enum Serve {
  private static var signalSources: [DispatchSourceSignal] = []

  static func run() -> Never {
    let service = Process()
    service.executableURL = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".local/bin/macos-harness")
    service.arguments = ["serve", "--with-parent"]
    let lifeline = Pipe()
    service.standardInput = lifeline
    service.terminationHandler = { exit($0.terminationReason == .exit ? $0.terminationStatus : 1) }
    for sig in [SIGTERM, SIGINT, SIGHUP] {
      signal(sig, SIG_IGN)
      let src = DispatchSource.makeSignalSource(signal: sig, queue: .main)
      src.setEventHandler { service.terminate() }
      src.resume()
      signalSources.append(src)
    }
    do { try service.run() } catch {
      log("could not start the Mac service: \(error.localizedDescription)")
      exit(1)
    }
    dispatchMain()
  }
}
