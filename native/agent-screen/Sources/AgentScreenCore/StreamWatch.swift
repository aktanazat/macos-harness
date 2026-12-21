import Foundation

/// Whether the peek's live stream is answering. ScreenCaptureKit sends a sample at the stream's
/// pace even while nothing on screen changes (an idle frame), so a stream silent for longer than
/// its pauses has stopped, and one that never sent a sample never started. Either way the peek
/// says so and starts it over, instead of showing a picture that quietly froze.
public struct StreamWatch: Equatable, Sendable {
  /// How long the stream may stay silent. On a still display ScreenCaptureKit pauses its idle
  /// samples for up to 4.7 s about every 15 s (measured on 12-21 at 30 fps; a 3 s patience
  /// restarted a healthy stream), and the slowest pace sends one every 0.2 s.
  public static let patience: TimeInterval = 8
  public private(set) var lastHeard: Date
  public private(set) var heard = false

  public init(startedAt: Date) {
    lastHeard = startedAt
  }

  /// A sample came: a new frame or an idle one.
  public mutating func sampled(at now: Date) {
    lastHeard = max(lastHeard, now)
    heard = true
  }

  public func silent(at now: Date) -> Bool {
    now.timeIntervalSince(lastHeard) > Self.patience
  }
}
