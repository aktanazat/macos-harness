import Foundation

/// Incrementally splits arbitrary byte chunks — as read off a socket — into
/// complete newline-terminated NDJSON frames, buffering any trailing
/// partial line across calls. A line of any size frames: the only peer is
/// the harness process that made the socket pair (see `Session`), and a
/// search result is as large as what the caller asked for.
struct LineFramer {
  private var buffer = Data()
  /// How far `buffer` is known to hold no newline, so a long line is
  /// scanned once however many chunks it arrives in.
  private var scanned = 0

  /// Appends `data` to the internal buffer and returns every complete
  /// line it can now extract, in order, with the trailing newline
  /// stripped. Returns an empty array when no line has completed yet.
  mutating func feed(_ data: Data) -> [Data] {
    buffer.append(data)

    var lines: [Data] = []
    while let newlineIndex = buffer[(buffer.startIndex + scanned)...].firstIndex(
      of: UInt8(ascii: "\n"))
    {
      lines.append(Data(buffer[buffer.startIndex..<newlineIndex]))
      buffer.removeSubrange(buffer.startIndex...newlineIndex)
      scanned = 0
    }
    scanned = buffer.count
    return lines
  }
}
