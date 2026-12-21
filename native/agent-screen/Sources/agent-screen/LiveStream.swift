import AgentScreenCore
import AppKit
import CoreMedia
import ScreenCaptureKit

/// The Agents display as a stream of frames, captured only while the peek shows it. It replaced a
/// screenshot every 0.5 s, which listed every shareable window per picture and showed the
/// screen up to half a second late under arrows drawn now. A frame comes only when the screen
/// changed; while it is still, ScreenCaptureKit sends idle samples, so a stream that goes quiet
/// has stopped (`StreamWatch`) and starts over, saying so meanwhile. A file of its own: the
/// stream's lifecycle runs apart from the panel's layout.
final class LiveStream: NSObject, SCStreamDelegate {
  enum Status: Equatable {
    case starting
    case live
    case noDisplay
    case noPermission
    /// Starting over after the stream stopped or never answered, with why.
    case restarting(String)
  }

  /// One new picture of the display, and the display's bounds as it arrived.
  struct Frame {
    let surface: IOSurface
    let display: CGRect
  }

  /// Called on the main queue.
  var onFrame: (Frame) -> Void = { _ in }
  var onStatus: (Status) -> Void = { _ in }

  private var stream: SCStream?
  /// The stream's sample handler, held as long as the stream: SCStream does not keep it.
  private var output: Output?
  private var display: CGDirectDisplayID?
  private var watch: StreamWatch?
  private var timer: Timer?
  /// Bumped at each start, so answers from a stream given up on are ignored.
  private var generation = 0
  private var pixels = CGSize(width: 1280, height: 720)
  private var fps = 30
  private let samples = DispatchQueue(label: "agent-screen.live-stream")

  /// Streams the Agents display at `fps`, `view` pixels large, until `stop`.
  func start(view: CGSize, fps: Int) {
    pixels = view
    self.fps = fps
    if timer == nil {
      let t = Timer(timeInterval: 1, repeats: true) { [weak self] _ in self?.check() }
      t.tolerance = 0.2
      RunLoop.main.add(t, forMode: .common)
      timer = t
    }
    begin()
  }

  func stop() {
    timer?.invalidate()
    timer = nil
    generation += 1
    end()
  }

  var running: Bool { timer != nil }

  func resize(view: CGSize) {
    guard view != pixels else { return }
    pixels = view
    reconfigure()
  }

  func pace(fps: Int) {
    guard fps != self.fps else { return }
    self.fps = fps
    watch = watch.map { StreamWatch(startedAt: $0.lastHeard, framesPerSecond: fps) }
    reconfigure()
  }

  /// Takes the harness's arrow windows out of the picture again; the peek draws each agent's
  /// arrow itself, with its name. Arrow windows appear as agents start.
  func refreshExclusions() {
    guard let stream, let display else { return }
    let generation = generation
    Task { @MainActor [weak self] in
      guard let filter = try? await Self.filter(display), generation == self?.generation else { return }
      stream.updateContentFilter(filter) { _ in }
    }
  }

  // MARK: lifecycle

  private func begin() {
    generation += 1
    end()
    let generation = generation
    guard CGPreflightScreenCaptureAccess() else {
      watch = nil
      return onStatus(.noPermission)
    }
    guard let id = agentsDisplay() else {
      watch = nil
      return onStatus(.noDisplay)
    }
    display = id
    watch = StreamWatch(startedAt: Date(), framesPerSecond: fps)
    onStatus(.starting)
    let config = configuration()
    let samples = samples
    Task { @MainActor [weak self] in
      do {
        let filter = try await Self.filter(id)
        guard let self, generation == self.generation else { return }
        let stream = SCStream(filter: filter, configuration: config, delegate: self)
        let output = Output { [weak self] surface in self?.sampled(generation, surface) }
        try stream.addStreamOutput(output, type: .screen, sampleHandlerQueue: samples)
        self.stream = stream
        self.output = output
        try await stream.startCapture()
      } catch {
        // The watch starts it over once its patience runs out.
        guard let self, generation == self.generation else { return }
        self.onStatus(.restarting(error.localizedDescription))
      }
    }
  }

  private func end() {
    stream?.stopCapture { _ in }
    stream = nil
    output = nil
    display = nil
  }

  /// Once a second: starts over when the stream went quiet, or when the Agents display came,
  /// went or changed id (its host restarted).
  private func check() {
    let now = Date()
    if agentsDisplay() != display {
      return begin()
    }
    guard let watch, watch.silent(at: now) else { return }
    onStatus(.restarting(watch.heard ? "it stopped answering" : "it never answered"))
    begin()
  }

  private func sampled(_ generation: Int, _ surface: IOSurface?) {
    guard generation == self.generation, let display else { return }
    watch?.sampled(at: Date())
    guard let surface else { return }
    onStatus(.live)
    onFrame(Frame(surface: surface, display: CGDisplayBounds(display)))
  }

  func stream(_ stream: SCStream, didStopWithError error: Error) {
    Task { @MainActor in
      guard stream === self.stream else { return }
      self.onStatus(.restarting(error.localizedDescription))
      self.begin()
    }
  }

  // MARK: configuration

  private func configuration() -> SCStreamConfiguration {
    let config = SCStreamConfiguration()
    if let display {
      let size = Geometry.captureSize(display: CGSize(width: CGDisplayPixelsWide(display), height: CGDisplayPixelsHigh(display)),
                                      view: pixels)
      config.width = Int(size.width)
      config.height = Int(size.height)
    }
    config.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(fps))
    config.showsCursor = false
    config.queueDepth = 3
    return config
  }

  private func reconfigure() {
    stream?.updateConfiguration(configuration()) { _ in }
  }

  private static func filter(_ id: CGDirectDisplayID) async throws -> SCContentFilter {
    let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
    guard let display = content.displays.first(where: { $0.displayID == id }) else {
      throw CocoaError(.fileNoSuchFile, userInfo: [NSLocalizedDescriptionKey: "the Agents display is not shareable"])
    }
    let arrows = content.windows.filter { $0.title?.hasPrefix("macOS Harness Pointer") == true }
    return SCContentFilter(display: display, excludingWindows: arrows)
  }
}

/// ScreenCaptureKit's sample handler, on the stream's own queue. Hands the main queue one
/// sample at a time: while one waits there, newer idle samples are dropped and a newer frame
/// replaces the waiting one, so a busy main queue never builds a backlog of pictures.
private final class Output: NSObject, SCStreamOutput {
  private let lock = NSLock()
  /// The sample waiting for the main queue: a frame's surface, or nil for an idle sample.
  private var pending: IOSurface??
  private let deliver: (IOSurface?) -> Void

  init(deliver: @escaping (IOSurface?) -> Void) {
    self.deliver = deliver
  }

  func stream(_ stream: SCStream, didOutputSampleBuffer buffer: CMSampleBuffer, of type: SCStreamOutputType) {
    guard type == .screen,
          let info = CMSampleBufferGetSampleAttachmentsArray(buffer, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]],
          let raw = info.first?[.status] as? Int, let status = SCFrameStatus(rawValue: raw) else { return }
    let surface: IOSurface? = status == .complete
      ? CMSampleBufferGetImageBuffer(buffer).flatMap { CVPixelBufferGetIOSurface($0)?.takeUnretainedValue() }
      : nil
    guard status == .complete || status == .idle else { return }
    lock.lock()
    let waiting = pending != nil
    if let surface {
      pending = .some(surface)
    } else if !waiting {
      pending = .some(nil)
    }
    lock.unlock()
    guard !waiting else { return }
    DispatchQueue.main.async { [self] in
      lock.lock()
      let next = pending
      pending = nil
      lock.unlock()
      if let next { deliver(next) }
    }
  }
}
