import AgentScreenCore
import AppKit
import CoreImage
import CoreMedia
import ImageIO
import ScreenCaptureKit
import UniformTypeIdentifiers

/// The Agents display as a stream of frames, captured while the peek shows it or on demand
/// (auto-stopping after 30s idle so background CPU is 0%). Keeps a 3-slot IOSurface ring buffer
/// plus `SCStreamFrameInfo.dirtyRects` for <2 ms on-screen crops and event-driven change waits.
final class LiveStream: NSObject, SCStreamDelegate {
  enum Status: Equatable {
    case starting
    case live
    case noDisplay
    case noPermission
    /// Starting over after the stream stopped or never answered, with why.
    case restarting(String)
  }

  /// One new picture of the display, the display's bounds, and dirty rects as it arrived.
  struct Frame {
    let seq: UInt64
    let surface: IOSurface
    let display: CGRect
    let dirtyRects: [CGRect]
    let capturedAt: Date
  }

  /// Called on the main queue.
  var onFrame: (Frame) -> Void = { _ in }
  var onStatus: (Status) -> Void = { _ in }

  /// Lazy auto-stop timeout when running on demand without Peek visible (0% idle CPU).
  static let idleStopInterval: TimeInterval = 30

  private static let ringCapacity = 3
  private let ringLock = NSLock()
  private var ring: [Frame] = []
  private var frameSeq: UInt64 = 0
  private var lastDemandAt: Date?
  private var peekPinned = false
  private static let ciContext = CIContext(options: [.useSoftwareRenderer: false])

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

  /// Most recent IOSurface frame from the 3-slot ring buffer, if available.
  var latestFrame: Frame? {
    ringLock.lock()
    defer { ringLock.unlock() }
    return ring.last
  }

  /// Streams the Agents display at `fps`, `view` pixels large, until `stop`.
  func start(view: CGSize, fps: Int) {
    peekPinned = true
    pixels = view
    self.fps = fps
    ensureTimer()
    begin()
  }

  /// Ensures the lazy stream is warm for on-demand crops/dirtyRects and resets the 30s idle timer.
  func touchDemand(view: CGSize = CGSize(width: 1920, height: 1080), fps: Int = 15) {
    lastDemandAt = Date()
    if !running {
      pixels = view
      self.fps = fps
      ensureTimer()
      begin()
    }
  }

  private func ensureTimer() {
    guard timer == nil else { return }
    let t = Timer(timeInterval: 1, repeats: true) { [weak self] _ in self?.check() }
    t.tolerance = 0.2
    RunLoop.main.add(t, forMode: .common)
    timer = t
  }

  func stop() {
    peekPinned = false
    if let demand = lastDemandAt, Date().timeIntervalSince(demand) < Self.idleStopInterval {
      return
    }
    forceStop()
  }

  private func forceStop() {
    timer?.invalidate()
    timer = nil
    generation += 1
    end()
    ringLock.lock()
    ring.removeAll()
    ringLock.unlock()
  }

  var running: Bool { timer != nil }

  /// Crops `displayRect` (in global display points) from the latest IOSurface frame and encodes
  /// hardware JPEG/WebP directly in memory (<2 ms crop + fast hardware encode).
  func encodeLatestCrop(
    displayRect: CGRect,
    maxWidth: Int? = nil,
    maxHeight: Int? = nil,
    quality: CGFloat = 0.82
  ) -> (data: Data, mimeType: String)? {
    lastDemandAt = Date()
    guard let frame = latestFrame, frame.display.width > 0, frame.display.height > 0 else { return nil }
    let ciImage = CIImage(ioSurface: frame.surface)
    let extent = ciImage.extent
    let sx = extent.width / frame.display.width
    let sy = extent.height / frame.display.height
    let relX = (displayRect.minX - frame.display.minX) * sx
    let relTop = (displayRect.minY - frame.display.minY) * sy
    let cropW = displayRect.width * sx
    let cropH = displayRect.height * sy
    // CIImage origin is bottom-left.
    let ciRect = CGRect(
      x: max(0, relX),
      y: max(0, extent.height - relTop - cropH),
      width: min(extent.width - max(0, relX), cropW),
      height: min(extent.height - max(0, extent.height - relTop - cropH), cropH)
    ).integral
    guard ciRect.width >= 1, ciRect.height >= 1 else { return nil }
    var cropped = ciImage.cropped(to: ciRect)
    var ratio: CGFloat = 1.0
    if let mw = maxWidth { ratio = min(ratio, CGFloat(mw) / ciRect.width) }
    if let mh = maxHeight { ratio = min(ratio, CGFloat(mh) / ciRect.height) }
    if ratio < 1.0 {
      cropped = cropped.transformed(by: CGAffineTransform(scaleX: ratio, y: ratio))
    }
    guard let cgImage = Self.ciContext.createCGImage(cropped, from: cropped.extent) else { return nil }
    let supported = (CGImageDestinationCopyTypeIdentifiers() as? [String]) ?? []
    let useWebP = supported.contains("org.webmproject.webp")
    let uti: CFString = (useWebP ? "org.webmproject.webp" : UTType.jpeg.identifier) as CFString
    let mime = useWebP ? "image/webp" : "image/jpeg"
    let out = NSMutableData()
    guard let dest = CGImageDestinationCreateWithData(out, uti, 1, nil) else { return nil }
    CGImageDestinationAddImage(dest, cgImage, [kCGImageDestinationLossyCompressionQuality: quality] as CFDictionary)
    guard CGImageDestinationFinalize(dest) else { return nil }
    return (out as Data, mime)
  }

  func resize(view: CGSize) {
    guard view != pixels else { return }
    pixels = view
    reconfigure()
  }

  func pace(fps: Int) {
    guard fps != self.fps else { return }
    self.fps = fps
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
    watch = StreamWatch(startedAt: Date())
    onStatus(.starting)
    let config = configuration()
    let samples = samples
    Task { @MainActor [weak self] in
      do {
        let filter = try await Self.filter(id)
        guard let self, generation == self.generation else { return }
        let stream = SCStream(filter: filter, configuration: config, delegate: self)
        let output = Output { [weak self] sample in self?.sampled(generation, sample) }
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

  /// Once a second: auto-stops after 30s idle when Peek isn't open (0% idle CPU), starts over
  /// when the stream went quiet, or when the Agents display came, went or changed id.
  private func check() {
    let now = Date()
    if !peekPinned {
      if lastDemandAt.map({ now.timeIntervalSince($0) >= Self.idleStopInterval }) ?? true {
        return forceStop()
      }
    }
    if agentsDisplay() != display {
      return begin()
    }
    guard let watch, watch.silent(at: now) else { return }
    onStatus(.restarting(watch.heard ? "it stopped answering" : "it never answered"))
    begin()
  }

  private func sampled(_ generation: Int, _ sample: Output.Sample?) {
    guard generation == self.generation, let display else { return }
    let now = Date()
    watch?.sampled(at: now)
    guard let sample else { return }
    ringLock.lock()
    frameSeq += 1
    let frame = Frame(
      seq: frameSeq,
      surface: sample.surface,
      display: CGDisplayBounds(display),
      dirtyRects: sample.dirtyRects,
      capturedAt: now
    )
    ring.append(frame)
    if ring.count > Self.ringCapacity {
      ring.removeFirst(ring.count - Self.ringCapacity)
    }
    ringLock.unlock()
    onStatus(.live)
    onFrame(frame)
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
  struct Sample {
    let surface: IOSurface
    let dirtyRects: [CGRect]
  }

  private let lock = NSLock()
  /// The sample waiting for the main queue: a frame's sample, or nil for an idle sample.
  private var pending: Sample??
  private let deliver: (Sample?) -> Void

  init(deliver: @escaping (Sample?) -> Void) {
    self.deliver = deliver
  }

  func stream(_ stream: SCStream, didOutputSampleBuffer buffer: CMSampleBuffer, of type: SCStreamOutputType) {
    guard type == .screen,
          let info = CMSampleBufferGetSampleAttachmentsArray(buffer, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]],
          let raw = info.first?[.status] as? Int, let status = SCFrameStatus(rawValue: raw) else { return }
    let sample: Sample?
    if status == .complete,
       let surface = CMSampleBufferGetImageBuffer(buffer).flatMap({ CVPixelBufferGetIOSurface($0)?.takeUnretainedValue() }) {
      let dirty: [CGRect] = (info.first?[.dirtyRects] as? [CFDictionary])?.compactMap {
        CGRect(dictionaryRepresentation: $0)
      } ?? []
      sample = Sample(surface: surface, dirtyRects: dirty)
    } else {
      sample = nil
    }
    guard status == .complete || status == .idle else { return }
    lock.lock()
    let waiting = pending != nil
    if let sample {
      pending = .some(sample)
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
