import Foundation

/// Whether the peek's live stream is answering. ScreenCaptureKit sends a sample at the stream's
/// pace even while nothing on screen changes (an idle frame), so a stream silent for several
/// frame intervals has stopped, and one that never sent a sample never started. Either way the
/// peek says so and starts it over, instead of showing a picture that quietly froze.
public struct StreamWatch: Equatable, Sendable {
  /// How long the stream may stay silent: long enough for ScreenCaptureKit to start (it lists
  /// the shareable content first), and four frame intervals at a slow pace.
  public let patience: TimeInterval
  public private(set) var lastHeard: Date
  public private(set) var heard = false

  public init(startedAt: Date, framesPerSecond: Int) {
    patience = max(3, 4 / Double(max(framesPerSecond, 1)))
    lastHeard = startedAt
  }

  /// A sample came: a new frame or an idle one.
  public mutating func sampled(at now: Date) {
    lastHeard = max(lastHeard, now)
    heard = true
  }

  public func silent(at now: Date) -> Bool {
    now.timeIntervalSince(lastHeard) > patience
  }
}
