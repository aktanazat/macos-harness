import Foundation

/// Per-connection registry mapping opaque integer handles to retained AX element references
/// (or, in tests, plain `AnyObject` stand-ins).
///
/// Handles are minted from a monotonically increasing counter that is never rewound, so a
/// handle issued before `reset()` can never alias a handle issued afterward even though
/// `reset()` discards every previously registered element and bumps `generation`. Every
/// registration stays until the next `reset()`, so a handle from a search of any size resolves
/// for as long as its generation lives; a search resets the registry by default.
final class ElementRegistry {

  /// Bumped on every `reset()`; never decreases. Consumers use this to detect that the
  /// element namespace underneath a connection has been invalidated (e.g. after a fresh
  /// `ax_query`/`ax_search`).
  private(set) var generation: Int = 0

  private var nextHandle: Int = 1
  private var elements: [Int: AnyObject] = [:]

  init() {}

  /// Registers `element`, returning a fresh handle strictly greater than every handle issued
  /// so far (within this registry's lifetime, across resets).
  func register(_ element: AnyObject) -> Int {
    let handle = nextHandle
    nextHandle += 1
    elements[handle] = element
    return handle
  }

  /// Resolves `handle` to the element it was registered with, or `nil` if the handle is
  /// unknown or predates the most recent `reset()`.
  func resolve(_ handle: Int) -> AnyObject? {
    elements[handle]
  }

  /// Invalidates every currently registered handle and bumps `generation`. The handle counter
  /// itself is left untouched so future handles never alias ones issued before this call.
  func reset() {
    generation += 1
    elements.removeAll()
  }
}
