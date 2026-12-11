import ApplicationServices
import Foundation
import XCTest

@testable import macos_harness_agent

/// How far `AXExecutor.boundedSearch` walks a scripted tree, with no live target or trust
/// grant involved: the whole tree unless the caller gives a node budget. `HiddenNodeTests` and
/// `SecureFieldTests` cover what the walk judges; this covers how much of the tree it reads.
final class FallbackWalkTests: XCTestCase {

  /// A button search over `depth` groups, one inside the next, holding `rows` buttons.
  private func searchButtons(depth: Int, rows: Int, maxNodes: Int?) throws -> AXExecutor.QueryResult {
    var nextPID: pid_t = 300_000
    func element() -> AXUIElement {
      nextPID += 1
      return AXUIElementCreateApplication(nextPID)
    }
    let root = element()
    var roles: [AXUIElement: String] = [root: "AXWindow"]
    var children: [AXUIElement: [AXUIElement]] = [:]
    var parent = root
    for _ in 0..<depth {
      let group = element()
      roles[group] = "AXGroup"
      children[parent] = [group]
      parent = group
    }
    let buttons = (0..<rows).map { _ in element() }
    for button in buttons { roles[button] = "AXButton" }
    children[parent] = buttons

    return try AXExecutor.boundedSearch(
      root: root, searchKey: "AXButtonSearchKey", text: nil, exact: .none, visibleOnly: false,
      limit: nil, direction: "next", immediateDescendantsOnly: false,
      attributes: ["AXTitle"], includeActions: false, maxNodes: maxNodes,
      registry: ElementRegistry()
    ) { element, names in
      var reading = AXExecutor.AttributeValues()
      for name in names {
        let value: AnyObject?
        switch name {
        case "AXRole": value = roles[element] as NSString?
        case "AXChildren": value = (children[element] ?? []) as NSArray
        default: value = nil
        }
        reading.record(name, status: .success, value: value)
      }
      return reading
    }
  }

  func testAWalkReadsATreeDeeperThanFifty() throws {
    // The walk stopped at depth 50, so a button deeper down was never found.
    let result = try searchButtons(depth: 60, rows: 1, maxNodes: nil)
    XCTAssertEqual(result.matches.count, 1)
    XCTAssertTrue(result.complete)
  }

  func testAWalkReadsPastFiveThousandNodes() throws {
    // Unset, the node budget was 5,000.
    let result = try searchButtons(depth: 0, rows: 5_100, maxNodes: nil)
    XCTAssertEqual(result.matches.count, 5_100)
    XCTAssertTrue(result.complete)
  }

  func testAGivenNodeBudgetStillCutsAndSaysSo() throws {
    let result = try searchButtons(depth: 0, rows: 100, maxNodes: 50)
    XCTAssertEqual(result.visited, 50)
    XCTAssertFalse(result.complete)
  }
}
