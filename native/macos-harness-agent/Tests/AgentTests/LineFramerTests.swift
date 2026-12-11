import XCTest

@testable import macos_harness_agent

// `LineFramer` incrementally splits arbitrary byte chunks (as read off a socket) into complete
// newline-terminated frames, buffering partial lines across calls. A line of any size frames.
//
//   struct LineFramer {
//       mutating func feed(_ data: Data) -> [Data]   // complete lines, newline stripped
//   }

final class LineFramerTests: XCTestCase {

  func testSingleChunkContainingOneLine() {
    var framer = LineFramer()
    let lines = framer.feed(
      Data(#"{"v":1,"id":1,"op":"ping","params":{}}"#.utf8) + Data("\n".utf8))
    XCTAssertEqual(lines.count, 1)
    XCTAssertEqual(
      String(decoding: lines[0], as: UTF8.self), #"{"v":1,"id":1,"op":"ping","params":{}}"#)
  }

  func testLineSplitAcrossMultipleFeeds() {
    var framer = LineFramer()
    let first = framer.feed(Data(#"{"v":1,"id":2,"#.utf8))
    XCTAssertTrue(first.isEmpty, "an incomplete line must not be surfaced yet")
    let second = framer.feed(Data(#""op":"ping","params":{}}"#.utf8) + Data("\n".utf8))
    XCTAssertEqual(second.count, 1)
    XCTAssertEqual(
      String(decoding: second[0], as: UTF8.self), #"{"v":1,"id":2,"op":"ping","params":{}}"#)
  }

  func testMultipleLinesInOneChunk() {
    var framer = LineFramer()
    let payload = Data("line-one\n".utf8) + Data("line-two\n".utf8)
    let lines = framer.feed(payload)
    XCTAssertEqual(lines.map { String(decoding: $0, as: UTF8.self) }, ["line-one", "line-two"])
  }

  func testTrailingPartialLineIsHeldUntilItsNewlineArrives() {
    var framer = LineFramer()
    let lines = framer.feed(Data("complete\npartial-tail".utf8))
    XCTAssertEqual(lines.map { String(decoding: $0, as: UTF8.self) }, ["complete"])
    let rest = framer.feed(Data("\n".utf8))
    XCTAssertEqual(rest.map { String(decoding: $0, as: UTF8.self) }, ["partial-tail"])
  }

  func testALineOfAnySizeFramesWhole() {
    // A line past 8 MiB ended the connection.
    var framer = LineFramer()
    let size = 9 * 1024 * 1024
    let chunk = Data(repeating: 0x78, count: 64 * 1024)
    for _ in 0..<(size / chunk.count) {
      XCTAssertTrue(framer.feed(chunk).isEmpty)
    }
    let lines = framer.feed(Data("\nnext".utf8))
    XCTAssertEqual(lines.map(\.count), [size])
    XCTAssertEqual(
      framer.feed(Data("\n".utf8)).map { String(decoding: $0, as: UTF8.self) }, ["next"])
  }
}
