import ApplicationServices
import XCTest

@testable import macos_harness_agent

// MARK: - Assumed production API (per-connection element registry)
//
//   final class ElementRegistry {
//       init()
//       var generation: Int { get }
//       func register(_ element: AXUIElement) -> Int
//       func resolve(_ handle: Int) -> AXUIElement?
//       func reset()
//   }
//
// Creating an AX element reference does not query another process or require Accessibility trust,
// so these tests exercise the registry with its production element type.

final class ElementRegistryTests: XCTestCase {

  func testHandlesAreMonotonicAndDistinct() {
    let registry = ElementRegistry()
    let a = registry.register(AXUIElementCreateSystemWide())
    let b = registry.register(AXUIElementCreateSystemWide())
    let c = registry.register(AXUIElementCreateSystemWide())
    XCTAssertNotEqual(a, b)
    XCTAssertNotEqual(b, c)
    XCTAssertNotEqual(a, c)
    XCTAssertLessThan(a, b)
    XCTAssertLessThan(b, c)
  }

  func testResolveReturnsTheRegisteredIdentity() {
    let registry = ElementRegistry()
    let element = AXUIElementCreateSystemWide()
    let handle = registry.register(element)
    XCTAssertTrue(registry.resolve(handle) === element)
  }

  func testResolveDistinguishesDistinctRegistrations() {
    let registry = ElementRegistry()
    let first = AXUIElementCreateApplication(101)
    let second = AXUIElementCreateApplication(202)
    let firstHandle = registry.register(first)
    let secondHandle = registry.register(second)
    XCTAssertTrue(registry.resolve(firstHandle) === first)
    XCTAssertTrue(registry.resolve(secondHandle) === second)
    XCTAssertFalse(registry.resolve(firstHandle) === second)
  }

  func testResolveUnknownHandleReturnsNil() {
    let registry = ElementRegistry()
    let handle = registry.register(AXUIElementCreateSystemWide())
    XCTAssertNil(registry.resolve(handle + 1_000_000))
  }

  func testResetBumpsGenerationAndInvalidatesPriorHandles() {
    let registry = ElementRegistry()
    let before = registry.generation
    let stale = registry.register(AXUIElementCreateSystemWide())
    registry.reset()
    XCTAssertEqual(registry.generation, before + 1)
    XCTAssertNil(registry.resolve(stale), "a handle issued before reset must not resolve afterward")
  }

  func testHandlesNeverAliasAcrossAReset() {
    let registry = ElementRegistry()
    var issued = Set<Int>()
    for _ in 0..<5 {
      issued.insert(registry.register(AXUIElementCreateSystemWide()))
    }
    registry.reset()
    for _ in 0..<5 {
      let handle = registry.register(AXUIElementCreateSystemWide())
      XCTAssertFalse(
        issued.contains(handle), "a post-reset handle reused a pre-reset handle number")
      issued.insert(handle)
    }
  }

  func testMultipleResetsKeepAdvancingGenerationMonotonically() {
    let registry = ElementRegistry()
    let start = registry.generation
    registry.reset()
    registry.reset()
    registry.reset()
    XCTAssertEqual(registry.generation, start + 3)
  }

  func testResetOnAnEmptyRegistryIsHarmless() {
    let registry = ElementRegistry()
    let start = registry.generation
    registry.reset()
    XCTAssertEqual(registry.generation, start + 1)
    let handle = registry.register(AXUIElementCreateSystemWide())
    XCTAssertNotNil(registry.resolve(handle))
  }

  func testManyRegistrationsRemainDistinctWithoutCrashing() {
    let registry = ElementRegistry()
    let element = AXUIElementCreateSystemWide()
    var seen = Set<Int>()
    for _ in 0..<10_000 {
      let handle = registry.register(element)
      XCTAssertFalse(seen.contains(handle))
      seen.insert(handle)
    }
    XCTAssertEqual(seen.count, 10_000)
  }
}
