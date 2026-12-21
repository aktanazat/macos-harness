import CoreGraphics

/// The windows on his screens as a display change began (lid closed, monitor unplugged, wake,
/// the Agents display's host restarting). macOS relocates windows from a lost screen to any
/// remaining one, the Agents display included; only the windows noted here, found on an agent
/// display after the change, go back to his screen. Nothing else moves a window to him except
/// his own click.
public struct DisplayChange: Equatable, Sendable {
  public private(set) var onHisScreens: Set<UInt32> = []
  /// Windows an app kept off every screen, where macOS may pull them onto one.
  public private(set) var parked: [UInt32: CGRect] = [:]

  public init() {}

  /// Notes the windows, by window server id and frame, whose centre is on one of `his` screens.
  /// A change can begin on several displays at once; every note adds to the record.
  public mutating func began(windows: [UInt32: CGRect], his: [CGRect], agents: [CGRect] = []) {
    for (id, frame) in windows where his.contains(where: { $0.contains(CGPoint(x: frame.midX, y: frame.midY)) }) {
      onHisScreens.insert(id)
    }
    for (id, frame) in windows where !(his + agents).contains(where: frame.intersects) { parked[id] = frame }
  }

  /// Where to put back each parked window that the change left on a screen.
  public func pulledIn(windows: [UInt32: CGRect], displays: [CGRect]) -> [UInt32: CGRect] {
    parked.filter { id, _ in windows[id].map { frame in displays.contains(where: frame.intersects) } ?? false }
  }

  /// Of the windows on agent displays once the change completed, those that were on his screens
  /// before it, in the order given.
  public func strays(onAgentDisplays ids: [UInt32]) -> [UInt32] {
    ids.filter(onHisScreens.contains)
  }
}
