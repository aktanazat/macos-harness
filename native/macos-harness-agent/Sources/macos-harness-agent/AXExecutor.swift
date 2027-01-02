import AppKit
import ApplicationServices
import Foundation

/// The one process-wide owner of every Accessibility (AX) and `NSWorkspace` call this agent
/// makes. Every public method funnels its actual work through `queue`, a single serial
/// `DispatchQueue`, so no two AX or `NSWorkspace` calls — regardless of which connection or
/// `ElementRegistry` they touch — are ever in flight at the same time, matching the guarantee
/// `Handlers.swift` documents: "every live AX call still ends up serialized on a single queue
/// regardless of which connection issued it." Registry mutations (`register`/`resolve`) happen
/// on that same queue for the same reason `ElementRegistry` itself carries no locking of its own.
/// One exception, inside a single queue turn: `unansweredPIDs` reads one attribute of many app
/// elements side by side, touching no registry and no other shared state.
///
/// Every caller-facing method assumes `Handlers.swift` has already gated the request on
/// `AXIsProcessTrusted()` (via `requireTrust()`); nothing here re-checks or prompts for
/// Accessibility permission, activates an application, or raises one to the foreground.
///
/// Mirrors the AX-facing half of `MacOS` in `src/macos_harness/macos.py` — attribute reading,
/// `AXUIElementsForSearchPredicate` search with the bounded-traversal fallback, and the plain
/// element get/set/perform primitives. Higher-level app/window/input surface remains Python-only.
/// `Handlers.swift` hands query calls an already-resolved `app_pid`; the explicit
/// `resolveApplication(query:)` path still uses `AppResolver` for selector resolution.
final class AXExecutor {

  static let shared = AXExecutor()

  /// Serializes every ApplicationServices and NSWorkspace call this process makes, plus every
  /// `ElementRegistry` mutation performed while producing their results. `qos: .userInitiated`
  /// keeps this queue off the default/background priority band, so a foreground automation
  /// request is never left waiting behind unrelated low-priority work in this process.
  private static let queue = DispatchQueue(
    label: "com.macos-harness-agent.ax-executor", qos: .userInitiated)

  private init() {}

  // MARK: - App discovery

  func listApps() throws -> [AppInfo] {
    Self.queue.sync { Self.runningApps() }
  }
  /// Resolves a caller-provided app selector against the current running-app snapshot.
  /// The shared serial queue keeps discovery and resolver input from racing with other AX work.
  func resolveApplication(query: String) throws -> AppInfo {
    try Self.queue.sync {
      try AppResolver.resolve(query: query, candidates: Self.runningApps())
    }
  }

  private static func requireTrust() throws {
    guard AXIsProcessTrusted() else {
      throw AgentError(
        code: "permission.accessibility",
        message: "Accessibility permission is required")
    }
  }

  func frontmostApplicationPID() -> pid_t? {
    Self.queue.sync {
      Self.takeInWorkspaceChanges()
      return NSWorkspace.shared.frontmostApplication?.processIdentifier
    }
  }

  /// The apps among `pids` that cannot answer Accessibility now: reading `AXRole` from the app
  /// element fails with `cannotComplete` once `messagingTimeout` passes. A process that is not
  /// serving Accessibility -- a web content helper, a stopped app -- otherwise costs a broad
  /// sweep that whole timeout, every sweep, one app after another. The reads run side by side,
  /// so those apps cost about one timeout together and the sweep can skip them. Mirrors
  /// `MacOS._unanswered_pids` in `macos.py`.
  func unansweredPIDs(_ pids: [pid_t], messagingTimeout: Double) -> [pid_t] {
    Self.queue.sync {
      var silent = [Bool](repeating: false, count: pids.count)
      silent.withUnsafeMutableBufferPointer { flags in
        DispatchQueue.concurrentPerform(iterations: pids.count) { index in
          let element = AXUIElementCreateApplication(pids[index])
          AXUIElementSetMessagingTimeout(element, Float(messagingTimeout))
          var role: CFTypeRef?
          flags[index] =
            AXUIElementCopyAttributeValue(element, kAXRoleAttribute as CFString, &role)
            == .cannotComplete
        }
      }
      return zip(pids, silent).compactMap { pid, isSilent in isSilent ? pid : nil }
    }
  }

  // MARK: - AX query

  /// One search's matches plus whether they are all of them, matching `SearchMatches` in
  /// `macos.py`: `complete` is true when no limit or failed read left part of the scope
  /// unexamined. `visited` counts returned candidates for optimized searches and visited
  /// nodes for tree walks.
  struct QueryResult: Equatable {
    let matches: [ElementDescriptor]
    let complete: Bool
    let visited: Int
  }

  /// One element's attribute reads. `conclusive` turns false once a read fails in a way that can
  /// hide a search match, matching `_AttributeValues.conclusive` in `macos.py`: a missing or
  /// unsupported attribute is a known absence, and `.failure` is the app answering that it
  /// cannot produce the value, which no read ever returns, so no search can match on it. Any
  /// other error (the app did not answer, the element went away) may hide a match. `failed`
  /// names every read that failed rather than found the attribute absent, matching
  /// `_AttributeValues.failures`.
  struct AttributeValues {
    var values: [String: AnyObject] = [:]
    var failed: Set<String> = []
    var conclusive = true

    mutating func record(_ name: String, status: AXError, value: AnyObject?) {
      switch status {
      case .success:
        if let value { values[name] = value }
      case .noValue, .attributeUnsupported:
        break
      case .failure:
        failed.insert(name)
      default:
        failed.insert(name)
        conclusive = false
      }
    }
  }

  /// The exact-equality half of a search, matching `_ExactSelector` in `macos.py`: each set
  /// field must equal the element's wire field of the same name character for character.
  /// Substring `text` narrows the candidates; this decides them.
  struct ExactSelector: Equatable {
    let title: String?
    let identifier: String?
    let description: String?

    static let none = ExactSelector(title: nil, identifier: nil, description: nil)

    var isActive: Bool { title != nil || identifier != nil || description != nil }

    /// The AX attributes a candidate must be read for before `matches` can judge it.
    var attributeNames: [String] {
      var names: [String] = []
      if title != nil { names.append("AXTitle") }
      if identifier != nil { names.append("AXIdentifier") }
      if description != nil { names.append("AXDescription") }
      return names
    }

    /// Whether `fields` -- wire-keyed, as `mappedFields` builds them -- carries every set
    /// selector's value exactly.
    func matches(_ fields: [String: JSONValue]) -> Bool {
      for (name, expected) in [("title", title), ("identifier", identifier), ("description", description)] {
        guard let expected else { continue }
        guard case .string(let actual)? = fields[name], actual == expected else { return false }
      }
      return true
    }
  }

  func query(
    pid: pid_t,
    searchKey: String,
    text: String?,
    exact: ExactSelector,
    visibleOnly: Bool,
    limit: Int?,
    direction: String,
    immediateDescendantsOnly: Bool,
    attributes: [String],
    includeActions: Bool,
    maxNodes: Int?,
    messagingTimeout: Double?,
    enhance: Bool,
    registry: ElementRegistry
  ) throws -> QueryResult {
    try Self.queue.sync {
      try performQuery(
        pid: pid, searchKey: searchKey, text: text, exact: exact, visibleOnly: visibleOnly,
        limit: limit, direction: direction, immediateDescendantsOnly: immediateDescendantsOnly,
        attributes: attributes, includeActions: includeActions, maxNodes: maxNodes,
        messagingTimeout: messagingTimeout, enhance: enhance, registry: registry)
    }
  }

  // MARK: - AX element primitives

  func get(handle: Int, attributes: [String], registry: ElementRegistry) throws -> [String:
    JSONValue]
  {
    try Self.queue.sync {
      try performGet(handle: handle, attributes: attributes, registry: registry)
    }
  }

  /// Reads exactly one attribute and never invents a value for it. Where `get` mirrors the
  /// best-effort bulk reader and fills a refused slot with `.null`, this is the counterpart of
  /// the local `MacOS.get` branch in `macos.py`: any status other than `.success` -- including
  /// "no value" and "attribute unsupported" -- throws through `axAgentError` with the raw code,
  /// so a Python caller deciding whether to toggle, or whether a value matches, sees the refused
  /// read instead of a `null` it could mistake for `false`.
  func getValue(handle: Int, attribute: String, registry: ElementRegistry) throws -> JSONValue {
    try Self.queue.sync {
      try Self.requireTrust()
      let element = try Self.resolveElement(handle, registry: registry)
      return try Self.requiredValue(
        element, attribute, handle: handle, copy: Self.copyAttributeStatus)
    }
  }

  func set(handle: Int, attribute: String, value: JSONValue, registry: ElementRegistry) throws {
    try Self.queue.sync {
      try performSet(handle: handle, attribute: attribute, value: value, registry: registry)
    }
  }

  func perform(handle: Int, action: String, registry: ElementRegistry) throws {
    try Self.queue.sync { try performPerform(handle: handle, action: action, registry: registry) }
  }

  // MARK: - App discovery internals (must only run on `queue`)

  /// Lets `NSWorkspace` take in every app launch, quit, and activation it has been told about
  /// since this process last looked. It learns of them from notifications it handles on the
  /// main thread's run loop, and this process never otherwise turns that loop: `Main.swift`
  /// serves the session with blocking reads on the main thread. Without this turn,
  /// `runningApplications` and `frontmostApplication` stay as they were at the first read, so an
  /// app launched later -- the process behind a permission dialog, say -- never appears, and the
  /// press focus guard never sees a target come to the front. Mirrors `MacOS._running_applications`
  /// in `macos.py`.
  ///
  /// The turn must happen on the main thread; a turn on any other thread changes nothing. A
  /// `queue.sync` block runs on its caller's thread, and the only production caller is the
  /// session on the main thread. The turn cannot re-enter this agent: it adds nothing to the
  /// main queue or the main run loop, and the session reads its socket with a blocking `read(2)`,
  /// not a run-loop source, so only AppKit's own bookkeeping runs here.
  private static func takeInWorkspaceChanges() {
    precondition(Thread.isMainThread, "NSWorkspace app state is only fresh on the main thread")
    RunLoop.current.run(mode: .default, before: Date())
  }

  private static func runningApps() -> [AppInfo] {
    takeInWorkspaceChanges()
    return NSWorkspace.shared.runningApplications
      .map(appInfo(from:))
      .filter { !$0.name.isEmpty }
      .sorted { lhs, rhs in
        let lname = lhs.name.lowercased()
        let rname = rhs.name.lowercased()
        return lname == rname ? lhs.pid < rhs.pid : lname < rname
      }
  }

  /// Mirrors `MacOS._app_info`: the display name falls back name -> bundle id -> path -> empty
  /// string, and `bundle_id`/`path` are blanked to `nil` (never an empty string) exactly like
  /// Python's `str(x) if x else None`.
  private static func appInfo(from app: NSRunningApplication) -> AppInfo {
    let bundleID = nonEmpty(app.bundleIdentifier)
    let path = nonEmpty(app.bundleURL?.path)
    let name = firstNonEmpty(app.localizedName, bundleID, path) ?? ""
    return AppInfo(name: name, bundleID: bundleID, pid: app.processIdentifier, path: path)
  }

  private static func nonEmpty(_ value: String?) -> String? {
    guard let value, !value.isEmpty else { return nil }
    return value
  }

  private static func firstNonEmpty(_ values: String?...) -> String? {
    for value in values {
      if let value = nonEmpty(value) { return value }
    }
    return nil
  }

  // MARK: - Search (must only run on `queue`)

  /// Matches `_AX_SEARCH_ROLES` in `macos.py`: the search-key -> role mapping the bounded
  /// fallback uses to filter by role when the optimized predicate search is unavailable.
  private static let searchRoles: [String: String] = {
    let roles = [
      "Button", "CheckBox", "ComboBox", "Image", "Link", "List", "Menu", "MenuItem",
      "RadioButton", "StaticText", "Table", "TextArea", "TextField",
    ]
    return Dictionary(uniqueKeysWithValues: roles.map { ("AX\($0)SearchKey", "AX\($0)") })
  }()

  /// Matches `_AX_MENU_SEARCH_KEYS` in `macos.py`: the searches for menus or their items, which
  /// a closed menu holds too -- a closed menu's command still answers a press.
  private static let menuSearchKeys: Set<String> = ["AXMenuSearchKey", "AXMenuItemSearchKey"]

  /// Matches `_AX_NODE_MAPPING` in `macos.py`: raw AX attribute name -> wire field name.
  private static let axNodeMapping: [String: String] = [
    "AXSubrole": "subrole",
    "AXRoleDescription": "role_description",
    "AXTitle": "title",
    "AXDescription": "description",
    "AXHelp": "help",
    "AXIdentifier": "identifier",
    "AXDOMIdentifier": "dom_identifier",
    "AXURL": "url",
    "AXValue": "value",
    "AXPlaceholderValue": "placeholder",
    "AXEnabled": "enabled",
    "AXFocused": "focused",
    "AXSelected": "selected",
    "AXHidden": "hidden",
    "AXPosition": "position",
    "AXSize": "size",
    "AXFrame": "frame",
  ]

  /// Matches `_SENSITIVE_ATTRIBUTES` in `macos.py`: what would give away a password field's
  /// contents. `guardedAttributes` never requests them from one.
  private static let sensitiveAttributeNames: Set<String> = [
    "AXValue", "AXSelectedText", "AXSelectedTextRange", "AXNumberOfCharacters",
  ]

  /// Matches `_FOCUS_IDENTITY_ATTRIBUTES` in `macos.py`: the reads that tell a password field.
  private static let identityAttributeNames = ["AXRole", "AXSubrole"]

  /// Matches `_ACTION_ALIASES` in `macos.py`: a friendly action name -> its AX action constant.
  private static let actionAliases: [String: String] = [
    "press": "AXPress",
    "show menu": "AXShowMenu",
    "confirm": "AXConfirm",
    "cancel": "AXCancel",
    "increment": "AXIncrement",
    "decrement": "AXDecrement",
    "raise": "AXRaise",
  ]

  /// The wire field names the bounded-fallback substring search matches against, in the same
  /// order `_bounded_ax_search` checks them.
  private static let matchFieldOrder = [
    "title", "description", "value", "help", "identifier", "dom_identifier", "placeholder",
  ]

  /// The AX attributes behind `matchFieldOrder`, matching `_AX_MATCH_ATTRIBUTES` in `macos.py`:
  /// of the caller's attributes, the bounded walk reads only these per node.
  private static let matchAttributeNames = Set(
    axNodeMapping.filter { matchFieldOrder.contains($0.value) }.keys)

  /// Matches `ax_search`/`_application_element` in `macos.py`: validate `direction`, build the
  /// application root (messaging timeout + optional enhanced UI), then try the optimized
  /// `AXUIElementsForSearchPredicate` parameterized attribute; only on
  /// `kAXErrorParameterizedAttributeUnsupported` does it fall back to an ordinary traversal.
  /// Direction is validated before the root is created (Python validates it after) so a bad
  /// request never touches the target application's AX state. With an exact selector the app's
  /// search only narrows: every candidate `maxNodes` allows -- every one when it is `nil` -- is
  /// requested, judged here, and `limit` applied after judging. A `nil` `limit` keeps every
  /// match.
  private func performQuery(
    pid: pid_t, searchKey: String, text: String?, exact: ExactSelector, visibleOnly: Bool,
    limit: Int?, direction: String, immediateDescendantsOnly: Bool, attributes: [String],
    includeActions: Bool, maxNodes: Int?, messagingTimeout: Double?, enhance: Bool,
    registry: ElementRegistry
  ) throws -> QueryResult {
    try Self.requireTrust()

    let axDirection: String
    switch direction.lowercased() {
    case "next": axDirection = "AXDirectionNext"
    case "previous": axDirection = "AXDirectionPrevious"
    default:
      throw AgentError(
        code: "bad_request", message: "AX search direction must be 'next' or 'previous'")
    }

    let root = try Self.applicationElement(
      pid: pid, messagingTimeout: messagingTimeout, enhance: enhance)

    let requestedLimit = exact.isActive ? maxNodes : limit
    var predicate: [String: Any] = [
      "AXSearchKey": searchKey,
      "AXVisibleOnly": visibleOnly,
      // AX reads a negative results limit as "every result".
      "AXResultsLimit": requestedLimit ?? -1,
      "AXDirection": axDirection,
      "AXImmediateDescendantsOnly": immediateDescendantsOnly,
    ]
    if let text {
      predicate["AXSearchText"] = text
    }

    var resultRef: CFTypeRef?
    let error = AXUIElementCopyParameterizedAttributeValue(
      root, "AXUIElementsForSearchPredicate" as CFString, predicate as CFDictionary, &resultRef)

    if error == .parameterizedAttributeUnsupported {
      return try Self.boundedSearch(
        root: root, searchKey: searchKey, text: text, exact: exact, visibleOnly: visibleOnly,
        limit: limit, direction: direction, immediateDescendantsOnly: immediateDescendantsOnly,
        attributes: attributes, includeActions: includeActions, maxNodes: maxNodes,
        registry: registry, copy: Self.copyAttributes)
    }
    guard error == .success else {
      throw Self.axAgentError("AXUIElementsForSearchPredicate", error)
    }

    let candidates = (resultRef as? [AnyObject] ?? []).filter(Self.isAXUIElement)
    let described = Self.dedup(attributes + exact.attributeNames)
    var matches: [ElementDescriptor] = []
    var readComplete = true
    for value in candidates {
      let element = value as! AXUIElement
      if exact.isActive {
        let reading = Self.copyAttributes(element, exact.attributeNames)
        readComplete = readComplete && reading.conclusive
        let fields = Self.mappedFields(from: reading.values)
        guard exact.matches(fields) else { continue }
      }
      let handle = registry.register(element)
      matches.append(
        Self.describeElement(
          element, handle: handle, attributes: described, includeActions: includeActions,
          copy: Self.copyAttributes))
    }
    let cut = limit.map { matches.count > $0 } ?? false
    if let limit, cut {
      matches.removeLast(matches.count - limit)
    }
    // The app returns at most `requestedLimit` candidates and says nothing more, so a full
    // page may hide more; a short page is all there was.
    let pageFull = requestedLimit.map { candidates.count >= $0 } ?? false
    let complete = !pageFull && !cut && readComplete
    return QueryResult(matches: matches, complete: complete, visited: candidates.count)
  }

  /// One node visited while walking an ordinary AX tree in `boundedSearch`, matching what
  /// `_snapshot_tree` records per node in `macos.py`. `fields` holds the wire-keyed mapped
  /// attributes the traversal read, from which the substring match text and the exact-selector
  /// judgement are both derived; `element` is retained so a surviving match can be re-described
  /// from scratch exactly like `_describe_element` does, rather than reusing the
  /// (traversal-attribute-reduced) snapshot.
  private struct TraversalNode {
    let handle: Int
    let element: AXUIElement
    let role: String?
    let fields: [String: JSONValue]

    var hidden: Bool {
      switch fields["hidden"] {
      case .bool(let flag)?: return flag
      case .number(let number)?: return number != 0
      default: return false
      }
    }
    var matchText: [String] { matchFieldOrder.compactMap { fields[$0].map(pythonLikeString) } }
  }

  /// The visited nodes and gaps: `nodeCut` or `depthCut` for traversal bounds, `readCut`
  /// for a read that can hide a match. Each can leave candidate matches unexamined.
  private struct TreeSnapshot {
    var nodes: [TraversalNode]
    var nodeCut: Bool
    var depthCut: Bool
    var readCut: Bool
  }

  /// Searches an ordinary AX tree when the optimized parameterized predicate is unsupported,
  /// matching `_bounded_ax_search` in `macos.py` one for one: a given `maxNodes` must be
  /// positive (there is no tree to walk otherwise), a zero `limit` yields no results (and no
  /// certainty) rather than an error, the root itself is never a candidate, and `previous`
  /// walks the flattened traversal in reverse. `nil` for `maxNodes` walks the whole tree, and
  /// `nil` for `limit` keeps every match. The result is complete only when the walk saw the
  /// whole tree and the limit did not stop it before a further match. The walk
  /// reads only what judging a node takes -- its role, whether it is hidden, and the requested
  /// attributes a match can rest on. A static text's value is its label, so a text search reads
  /// it when needed even if returned attributes omit values. Each match is described afresh.
  /// A search for what is visible, unless it is for menus or menu items, leaves out
  /// closed-menu contents, matching `_on_screen_only` in `macos.py`. `copy` reads every
  /// attribute the walk and the match descriptions take.
  static func boundedSearch(
    root: AXUIElement, searchKey: String, text: String?, exact: ExactSelector, visibleOnly: Bool,
    limit: Int?, direction: String, immediateDescendantsOnly: Bool, attributes: [String],
    includeActions: Bool, maxNodes: Int?, registry: ElementRegistry, copy: AttributeBatch
  ) throws -> QueryResult {
    if let maxNodes, maxNodes <= 0 {
      throw AgentError(code: "bad_request", message: "AX fallback max_nodes must be positive")
    }
    let role = searchRoles[searchKey]
    guard role != nil || searchKey == "AXAnyTypeSearchKey" else {
      throw AgentError(
        code: "unsupported_op", message: "AX fallback does not support \(searchKey)",
        details: ["search_key": .string(searchKey)])
    }
    let resultLimit = limit.flatMap { $0 < 0 ? nil : $0 }
    guard resultLimit != 0 else { return QueryResult(matches: [], complete: false, visited: 0) }

    let needle = text?.lowercased()
    let described = dedup(attributes + exact.attributeNames)

    var traversalAttributes = dedup(
      attributes.filter { matchAttributeNames.contains($0) } + exact.attributeNames)
    if !traversalAttributes.contains("AXHidden") {
      traversalAttributes.append("AXHidden")
    }

    let snapshot = snapshotTree(
      root: root,
      maxDepth: immediateDescendantsOnly ? 1 : nil,
      maxNodes: maxNodes,
      includeMenuBar: true,
      skipClosedMenus: visibleOnly && !menuSearchKeys.contains(searchKey),
      attributes: traversalAttributes,
      registry: registry,
      copy: copy)
    var nodes = snapshot.nodes
    let visited = nodes.count
    guard !nodes.isEmpty else { return QueryResult(matches: [], complete: false, visited: 0) }
    nodes.removeFirst()  // the root itself is never a fallback match candidate

    if direction.lowercased() == "previous" {
      nodes.reverse()
    }

    var matches: [ElementDescriptor] = []
    var cut = false
    var readComplete = true
    let readStaticLabels = needle != nil && !traversalAttributes.contains("AXValue")
    for node in nodes {
      // Static text keeps its visible label in AXValue, not AXTitle. Read only that role's
      // value for matching, without adding values to the caller's returned fields.
      guard role == nil || node.role == role else { continue }
      guard !visibleOnly || !node.hidden else { continue }
      guard exact.matches(node.fields) else { continue }
      if let needle, !node.matchText.contains(where: { $0.lowercased().contains(needle) }) {
        guard readStaticLabels && node.role == "AXStaticText" else { continue }
        let reading = copy(node.element, ["AXValue"])
        readComplete = readComplete && reading.conclusive
        guard let value = reading.values["AXValue"],
          pythonLikeString(jsonable(value)).lowercased().contains(needle)
        else { continue }
      }
      if let resultLimit, matches.count >= resultLimit {
        cut = true
        break
      }
      matches.append(
        describeElement(
          node.element, handle: node.handle, attributes: described, includeActions: includeActions,
          copy: copy)
      )
    }
    // A depth cut only matters when the walk was meant to go deep: an immediate-descendants
    // search stops at depth 1 by design.
    let complete =
      !cut && readComplete && !snapshot.nodeCut && !snapshot.readCut
      && (immediateDescendantsOnly || !snapshot.depthCut)
    return QueryResult(matches: matches, complete: complete, visited: visited)
  }

  /// Depth-first, cycle-guarded walk mirroring `_snapshot_tree` in `macos.py`: bounded by
  /// `maxDepth` and `maxNodes` when given (`nil` is no bound), descending into `AXChildren`
  /// (or, at the root only, `AXWindows` when there are no children), and — unless
  /// `includeMenuBar` — never visiting an `AXMenuBar` element or its descendants; with
  /// `skipClosedMenus`, never a closed menu's items either. The walk keeps its own stack, so a
  /// tree of any depth walks in document order without running out of thread stack. Every
  /// visited node is registered in `registry` regardless of whether it later survives
  /// `boundedSearch`'s filtering, exactly like `_remember_element` runs unconditionally inside
  /// `_snapshot_tree`. `AXChildren`/`AXWindows` are fetched only to steer this traversal; they
  /// are never mapped attributes, so `mappedFields`/`extraFields` never surface them on the
  /// resulting nodes. Reports which bound, if any, refused a node, so the caller can tell a
  /// finished walk from one that stopped short.
  private static func snapshotTree(
    root: AXUIElement, maxDepth: Int?, maxNodes: Int?, includeMenuBar: Bool,
    skipClosedMenus: Bool, attributes: [String], registry: ElementRegistry, copy: AttributeBatch
  ) -> TreeSnapshot {
    var requestedNames = dedup(attributes)
    for name in ["AXRole", "AXChildren", "AXWindows"] where !requestedNames.contains(name) {
      requestedNames.append(name)
    }

    var snapshot = TreeSnapshot(nodes: [], nodeCut: false, depthCut: false, readCut: false)
    var seen = Set<AXUIElement>()
    var pending: [(element: AXUIElement, depth: Int)] = [(root, 0)]

    while case let (element, depth)? = pending.popLast() {
      guard !seen.contains(element) else { continue }
      if let maxDepth, depth > maxDepth {
        snapshot.depthCut = true
        continue
      }
      if let maxNodes, snapshot.nodes.count >= maxNodes {
        snapshot.nodeCut = true
        continue
      }
      seen.insert(element)

      let reading = guardedAttributes(element, requestedNames, copy: copy)
      snapshot.readCut = snapshot.readCut || !reading.conclusive
      let raw = reading.values
      let role = raw["AXRole"].map(jsonable)?.stringValue
      if role == "AXMenuBar" && !includeMenuBar { continue }
      // AppKit keeps a closed menu in the tree, items and all, though none of it is on screen.
      if skipClosedMenus && role == "AXMenu" && isClosedMenu(element) { continue }

      let handle = registry.register(element)
      snapshot.nodes.append(
        TraversalNode(handle: handle, element: element, role: role, fields: mappedFields(from: raw)))

      let childrenToVisit: [AnyObject]?
      if let children = raw["AXChildren"] as? [AnyObject], !children.isEmpty {
        childrenToVisit = children
      } else if depth == 0 {
        childrenToVisit = raw["AXWindows"] as? [AnyObject]
      } else {
        childrenToVisit = nil
      }
      if let childrenToVisit {
        // Pushed last-first, so the first child is the next one walked.
        for child in childrenToVisit.reversed() where isAXUIElement(child) {
          pending.append((child as! AXUIElement, depth + 1))
        }
      }
    }
    return snapshot
  }

  /// Whether `menu` is closed, matching `MacOS._closed_menu` in `macos.py`: AppKit keeps a closed
  /// menu at zero size and gives an open one its size on screen. A menu whose size does not read
  /// counts as open.
  private static func isClosedMenu(_ menu: AXUIElement) -> Bool {
    let (status, value) = copyAttributeStatus(menu, "AXSize")
    guard status == .success, let value else { return false }
    return jsonable(value) == .object(["width": .number(0), "height": .number(0)])
  }

  /// Sets up the application-root AX element exactly like `_application_element` in
  /// `macos.py`: an optional per-element messaging timeout, then — unless `enhance` is false —
  /// reads `AXEnhancedUserInterface` and, only if it is not already enabled, enables it (plus
  /// `AXManualAccessibility` on an Electron app) and waits 50ms for the target app to settle.
  /// Never activates or raises the target application; `AXUIElementCreateApplication` performs
  /// no messaging of its own and cannot fail.
  private static func applicationElement(
    pid: pid_t, messagingTimeout: Double?, enhance: Bool
  ) throws -> AXUIElement {
    resume(pid)
    let root = AXUIElementCreateApplication(pid)
    if let messagingTimeout {
      let error = AXUIElementSetMessagingTimeout(root, Float(messagingTimeout))
      guard error == .success else {
        throw axAgentError("Set AX messaging timeout", error)
      }
    }
    guard enhance else { return root }

    var enhancedRef: CFTypeRef?
    let readError = AXUIElementCopyAttributeValue(
      root, "AXEnhancedUserInterface" as CFString, &enhancedRef)
    let alreadyEnhanced = enhancedRef.flatMap { $0 as? Bool } ?? false
    if readError == .success, !alreadyEnhanced {
      // Best-effort, exactly like the Python reference: the result of enabling the
      // enhanced-UI attribute is intentionally not checked.
      _ = AXUIElementSetAttributeValue(
        root, "AXEnhancedUserInterface" as CFString, true as CFTypeRef)
      if runsElectron(pid) {
        _ = AXUIElementSetAttributeValue(
          root, "AXManualAccessibility" as CFString, true as CFTypeRef)
      }
      Thread.sleep(forTimeInterval: 0.05)
    }
    return root
  }

  /// Whether `pid` runs from an app bundle that ships Electron, matching `_runs_electron` in
  /// `macos.py`: the kernel's executable path, not AppKit's pid lookup, which misses apps
  /// launched a moment ago.
  private static func runsElectron(_ pid: pid_t) -> Bool {
    var path = [CChar](repeating: 0, count: 4096)  // PROC_PIDPATHINFO_MAXSIZE
    guard proc_pidpath(pid, &path, UInt32(path.count)) > 0 else { return false }
    let framework = URL(fileURLWithPath: String(cString: path))
      .deletingLastPathComponent().deletingLastPathComponent()
      .appendingPathComponent("Frameworks/Electron Framework.framework").path
    var isDirectory: ObjCBool = false
    return FileManager.default.fileExists(atPath: framework, isDirectory: &isDirectory)
      && isDirectory.boolValue
  }

  /// Builds one wire match, matching `_describe_element` in `macos.py`: re-reads `AXRole` plus
  /// exactly the caller's requested `attributes` straight from `element` (never reused from a
  /// traversal snapshot, which may have been taken with a different, traversal-only attribute
  /// set), maps the recognized subset onto wire field names, carries any other requested
  /// attribute under `attributes`, and includes `actions` only when asked and non-empty.
  private static func describeElement(
    _ element: AXUIElement, handle: Int, attributes: [String], includeActions: Bool,
    copy: AttributeBatch
  ) -> ElementDescriptor {
    var requestedNames = ["AXRole"]
    for name in dedup(attributes) where name != "AXRole" {
      requestedNames.append(name)
    }
    let requested = Set(requestedNames)
    let raw = guardedAttributes(element, requestedNames, copy: copy).values.filter {
      requested.contains($0.key)
    }
    let role = raw["AXRole"].map(jsonable)?.stringValue
    let fields = mappedFields(from: raw)
    let extra = extraFields(from: raw)
    let actions = includeActions ? actionNames(element) : []
    return ElementDescriptor(
      handle: handle, actions: actions, role: role, fields: fields, attributes: extra)
  }

  // MARK: - Element primitive internals (must only run on `queue`)

  /// Matches `get_attributes`/`_copy_attributes` in `macos.py`: every requested name is
  /// represented in the result, `.null` where AX reports no value, regardless of how many
  /// times the caller listed the same name.
  private func performGet(
    handle: Int, attributes: [String], registry: ElementRegistry
  ) throws -> [String: JSONValue] {
    try Self.requireTrust()

    let element = try Self.resolveElement(handle, registry: registry)
    let names = Self.dedup(attributes)
    guard !names.isEmpty else { return [:] }
    let raw = Self.copyAttributes(element, names).values
    var result: [String: JSONValue] = [:]
    for name in names {
      result[name] = raw[name].map(Self.jsonable) ?? .null
    }
    return result
  }

  /// Matches `MacOS.set`/`set_value` in `macos.py`.
  private func performSet(
    handle: Int, attribute: String, value: JSONValue, registry: ElementRegistry
  ) throws {
    try Self.requireTrust()

    let element = try Self.resolveElement(handle, registry: registry)
    let nativeValue: CFTypeRef
    if attribute == "AXSelectedTextRange", case .object(let fields) = value {
      guard fields.count == 2,
        let start = fields["location"]?.numberValue, let location = Int(exactly: start),
        let count = fields["length"]?.numberValue, let length = Int(exactly: count),
        location >= 0, length >= 0, location <= Int.max - length
      else {
        throw AgentError(
          code: "bad_request",
          message: "AXSelectedTextRange requires nonnegative integer location and length")
      }
      var range = CFRange(location: location, length: length)
      guard let encoded = AXValueCreate(.cfRange, &range) else {
        throw Self.axAgentError("Encode text selection", .failure)
      }
      nativeValue = encoded
    } else {
      nativeValue = value.foundationValue as CFTypeRef
    }
    let error = AXUIElementSetAttributeValue(element, attribute as CFString, nativeValue)
    guard error == .success else {
      throw Self.axAgentError("Set \(attribute) on element \(handle)", error)
    }
  }

  /// Matches `perform_action` in `macos.py`: resolves `action` through `actionAliases`
  /// case-insensitively (falling back to `action` verbatim for an already-raw AX action name),
  /// rejects it up front if the element does not currently expose it, then performs it.
  private func performPerform(handle: Int, action: String, registry: ElementRegistry) throws {
    try Self.requireTrust()
    let element = try Self.resolveElement(handle, registry: registry)
    let normalized = Self.actionAliases[action.lowercased()] ?? action
    let available = Self.actionNames(element)
    guard available.contains(normalized) else {
      throw AgentError(
        code: "element.unknown",
        message: "Element \(handle) does not expose \(normalized); available actions: \(available)")
    }
    let error = AXUIElementPerformAction(element, normalized as CFString)
    guard error == .success else {
      throw Self.axAgentError("Perform \(normalized) on element \(handle)", error)
    }
  }

  /// Matches `MacOS._element`: an unknown or already-evicted handle, or one that (defensively)
  /// did not resolve to a real AX element, fails closed with `element.unknown` rather than
  /// crashing.
  private static func resolveElement(_ handle: Int, registry: ElementRegistry) throws -> AXUIElement
  {
    guard let object = registry.resolve(handle) else {
      throw AgentError(
        code: "element.unknown",
        message: "Unknown element handle \(handle); take a fresh query first")
    }
    guard isAXUIElement(object) else {
      throw AgentError(
        code: "element.unknown", message: "Element handle \(handle) is not an AX element")
    }
    let element = object as! AXUIElement
    var pid: pid_t = 0
    if AXUIElementGetPid(element, &pid) == .success { resume(pid) }
    return element
  }

  /// Wakes `pid` if the agent screen companion paused it (SIGSTOP) to save battery: a stopped
  /// app answers no Accessibility call. SIGCONT does nothing to a running process. The mark
  /// touched first in `~/.agent-display/acting`, as `_resume` in `macos.py` does, tells the
  /// companion an agent is about to act on `pid`, so a pause it takes meanwhile undoes itself.
  private static func resume(_ pid: pid_t) {
    let mark = FileManager.default.homeDirectoryForCurrentUser
      .appendingPathComponent(".agent-display/acting/\(pid)").path
    let fd = open(mark, O_WRONLY | O_CREAT | O_CLOEXEC | O_NOFOLLOW, 0o600)
    if fd >= 0 {
      futimes(fd, nil)
      close(fd)
    }
    kill(pid, SIGCONT)
  }

  // MARK: - Attribute reading (must only run on `queue`)

  /// Reads every requested attribute, retaining whether any read failed. Missing or unsupported
  /// attributes are known absences; other AX errors leave search completeness unproved.
  private static func copyAttributes(
    _ element: AXUIElement, _ names: [String]
  ) -> AttributeValues {
    var result = AttributeValues()
    guard !names.isEmpty else { return result }

    var valuesRef: CFArray?
    let batchError = AXUIElementCopyMultipleAttributeValues(
      element, names as CFArray, [], &valuesRef)
    if batchError == .success, let values = valuesRef as? [AnyObject], values.count == names.count {
      for (name, value) in zip(names, values) {
        let status = slotError(value) ?? .success
        result.record(name, status: status, value: status == .success ? value : nil)
      }
      return result
    }

    for name in names {
      let (status, value) = copyAttributeStatus(element, name)
      result.record(name, status: status, value: value)
    }
    return result
  }

  /// One batch of attribute reads from one element. `boundedSearch` takes this as a parameter so
  /// `AgentTests` can walk a scripted tree without a live target or a trust grant; production
  /// always passes `copyAttributes`.
  typealias AttributeBatch = (AXUIElement, [String]) -> AttributeValues

  /// Structural container & chrome roles that never carry an AXValue in macOS Accessibility,
  /// skipping a wasted second Mach IPC on ~45% of nodes while preserving AXSecureTextField privacy.
  private static let valuelessRoles: Set<String> = [
    "AXApplication", "AXWindow", "AXSheet", "AXDrawer", "AXGroup", "AXSplitGroup",
    "AXScrollArea", "AXLayoutArea", "AXToolbar", "AXTabGroup", "AXTable", "AXOutline",
    "AXList", "AXBrowser", "AXColumn", "AXMenuBar", "AXMenuBarItem", "AXMenu",
    "AXImage", "AXGrowArea", "AXMatte", "AXRuler", "AXPopover",
  ]

  /// Matches `MacOS._read_guarded` in `macos.py`: reads every name in `names` that is not
  /// sensitive, with the role and subrole when one is, then the sensitive ones only from an
  /// element whose role and subrole read in full and name no `AXSecureTextField`. A role or
  /// subrole read that failed leaves them unread and the reading inconclusive.
  private static func guardedAttributes(
    _ element: AXUIElement, _ names: [String], copy: AttributeBatch
  ) -> AttributeValues {
    let sensitive = names.filter(sensitiveAttributeNames.contains)
    guard !sensitive.isEmpty else { return copy(element, names) }
    var reading = copy(
      element, dedup(names.filter { !sensitiveAttributeNames.contains($0) } + identityAttributeNames))
    guard !identityAttributeNames.contains(where: reading.failed.contains) else {
      reading.conclusive = false
      return reading
    }
    let identity = identityAttributeNames.compactMap { reading.values[$0].map(jsonable)?.stringValue }
    guard !identity.contains("AXSecureTextField") else { return reading }
    if sensitive == ["AXValue"], let role = reading.values["AXRole"].map(jsonable)?.stringValue,
      valuelessRoles.contains(role)
    {
      return reading
    }
    let values = copy(element, sensitive)
    reading.values.merge(values.values) { _, value in value }
    reading.failed.formUnion(values.failed)
    reading.conclusive = reading.conclusive && values.conclusive
    return reading
  }

  /// One `AXUIElementCopyAttributeValue` call: the status AX reported and whatever value it
  /// produced. `requiredValue` takes this as a parameter so `AgentTests` can hand it a refused
  /// status without a live target or a trust grant; production always passes
  /// `copyAttributeStatus`.
  typealias AttributeCopy = (AXUIElement, String) -> (AXError, AnyObject?)

  private static func copyAttributeStatus(_ element: AXUIElement, _ name: String) -> (
    AXError, AnyObject?
  ) {
    var value: CFTypeRef?
    let error = AXUIElementCopyAttributeValue(element, name as CFString, &value)
    return (error, value)
  }


  /// The strict single read behind `getValue`: `.success` converts the value exactly like every
  /// other reader (a genuine `null` stays `.null`, `false` and `0` stay values); every other
  /// status is thrown through `axAgentError`, so `.cannotComplete` reads as `timeout` and the
  /// rest as `ax.error`, each carrying the raw `AXError` code.
  static func requiredValue(
    _ element: AXUIElement, _ attribute: String, handle: Int, copy: AttributeCopy
  ) throws -> JSONValue {
    let (status, value) = copy(element, attribute)
    guard status == .success else {
      throw axAgentError("Read \(attribute) from element \(handle)", status)
    }
    return value.map(jsonable) ?? .null
  }

  private static func actionNames(_ element: AXUIElement) -> [String] {
    var namesRef: CFArray?
    let error = AXUIElementCopyActionNames(element, &namesRef)
    guard error == .success, let names = namesRef as? [String] else { return [] }
    return names
  }

  /// Projects `raw` through `axNodeMapping`, matching the wire-field half of
  /// `_describe_element`/`_snapshot_tree`'s node construction: only the recognized attributes
  /// that were actually requested (present in `raw`) and non-empty after `jsonable` survive.
  private static func mappedFields(from raw: [String: AnyObject]) -> [String: JSONValue] {
    var fields: [String: JSONValue] = [:]
    for (source, target) in axNodeMapping {
      guard let rawValue = raw[source] else { continue }
      let value = jsonable(rawValue)
      guard !isEmptyJSON(value) else { continue }
      fields[target] = value
    }
    return fields
  }

  /// The non-mapped, explicitly-requested attributes, matching `_describe_element`'s `extra`
  /// dict: every key in `raw` other than `AXRole` and whatever `axNodeMapping` already claimed,
  /// filtered the same way `mappedFields` is.
  private static func extraFields(from raw: [String: AnyObject]) -> [String: JSONValue] {
    var extra: [String: JSONValue] = [:]
    for (name, rawValue) in raw where axNodeMapping[name] == nil && name != "AXRole" {
      let value = jsonable(rawValue)
      guard !isEmptyJSON(value) else { continue }
      extra[name] = value
    }
    return extra
  }

  private static func dedup(_ values: [String]) -> [String] {
    var seen = Set<String>()
    var result: [String] = []
    for value in values where seen.insert(value).inserted {
      result.append(value)
    }
    return result
  }

  /// Matches the Python fields-filter `value not in (None, "", [], {})`: `false`/`0` are never
  /// empty, only an absent value, empty string, empty array, or empty object are.
  private static func isEmptyJSON(_ value: JSONValue) -> Bool {
    switch value {
    case .null: return true
    case .string(let text): return text.isEmpty
    case .array(let items): return items.isEmpty
    case .object(let fields): return fields.isEmpty
    case .bool, .number: return false
    }
  }

  // MARK: - AX value <-> JSONValue conversion (must only run on `queue`)

  /// Converts one raw AX-returned value into wire JSON, matching `_jsonable` in `macos.py`:
  /// booleans and numbers pass through as JSON scalars, strings and decoded byte data become
  /// JSON strings, arrays drop any embedded AX elements before converting their remaining
  /// members, dictionaries convert key-for-key, and a wrapped `AXValue` (point/size/rect/range)
  /// becomes the matching small JSON object. Anything else — including a lone `AXUIElement`,
  /// which callers never hand this directly except embedded in an array — falls back to a
  /// readable description, mirroring Python's final `str(value)`.
  private static func jsonable(_ value: AnyObject) -> JSONValue {
    if value is NSNull { return .null }
    if CFGetTypeID(value) == CFBooleanGetTypeID(), let flag = value as? Bool { return .bool(flag) }
    if let number = value as? NSNumber { return .number(number.doubleValue) }
    if let text = value as? String { return .string(text) }
    if let data = value as? Data { return .string(String(decoding: data, as: UTF8.self)) }
    if let array = value as? [AnyObject] {
      return .array(array.filter { !isAXUIElement($0) }.map(jsonable))
    }
    if let dictionary = value as? [AnyHashable: AnyObject] {
      var object: [String: JSONValue] = [:]
      for (key, item) in dictionary {
        object[String(describing: key)] = jsonable(item)
      }
      return .object(object)
    }
    if let axValue = axValueCast(value) {
      return jsonableAXValue(axValue)
    }
    return .string(String(describing: value))
  }

  private static func jsonableAXValue(_ axValue: AXValue) -> JSONValue {
    switch AXValueGetType(axValue) {
    case .cgPoint:
      var point = CGPoint.zero
      guard AXValueGetValue(axValue, .cgPoint, &point) else {
        return .string(String(describing: axValue))
      }
      return .object(["x": .number(Double(point.x)), "y": .number(Double(point.y))])
    case .cgSize:
      var size = CGSize.zero
      guard AXValueGetValue(axValue, .cgSize, &size) else {
        return .string(String(describing: axValue))
      }
      return .object(["width": .number(Double(size.width)), "height": .number(Double(size.height))])
    case .cgRect:
      var rect = CGRect.zero
      guard AXValueGetValue(axValue, .cgRect, &rect) else {
        return .string(String(describing: axValue))
      }
      return .object([
        "x": .number(Double(rect.origin.x)),
        "y": .number(Double(rect.origin.y)),
        "width": .number(Double(rect.size.width)),
        "height": .number(Double(rect.size.height)),
      ])
    case .cfRange:
      var range = CFRange(location: 0, length: 0)
      guard AXValueGetValue(axValue, .cfRange, &range) else {
        return .string(String(describing: axValue))
      }
      return .object([
        "location": .number(Double(range.location)), "length": .number(Double(range.length)),
      ])
    default:
      return .string(String(describing: axValue))
    }
  }

  /// Best-effort `str(value)` used only for the bounded-fallback substring text match
  /// (`_bounded_ax_search`'s `needle in str(value).casefold()`), where a mapped field is
  /// occasionally non-string (for example a numeric or boolean `AXValue`). Scalars mirror
  /// Python's `str()` formatting, including capitalized `True`/`False`; a mapped field never
  /// legitimately nests an array or object in practice, so that shape falls back to a plain
  /// description rather than Python's exact list/dict repr syntax.
  private static func pythonLikeString(_ value: JSONValue) -> String {
    switch value {
    case .null: return "None"
    case .bool(let flag): return flag ? "True" : "False"
    case .string(let text): return text
    case .number(let number):
      if let integral = Int64(exactly: number) {
        return String(integral)
      }
      return String(number)
    case .array, .object:
      return String(describing: value)
    }
  }

  private static func axValueCast(_ value: AnyObject) -> AXValue? {
    guard CFGetTypeID(value) == AXValueGetTypeID() else { return nil }
    return (value as! AXValue)
  }

  private static func slotError(_ value: AnyObject) -> AXError? {
    guard let axValue = axValueCast(value), AXValueGetType(axValue) == .axError else {
      return nil
    }
    var error = AXError.failure
    _ = AXValueGetValue(axValue, .axError, &error)
    return error
  }

  private static func isAXUIElement(_ value: AnyObject) -> Bool {
    CFGetTypeID(value) == AXUIElementGetTypeID()
  }

  // MARK: - AX error mapping

  /// Maps a non-success `AXError` onto the agent's wire error vocabulary:
  /// `kAXErrorCannotComplete` — messaging failed, or the target app is busy, unresponsive, or
  /// hit the messaging timeout — becomes `timeout`; every other failure becomes `ax.error`
  /// carrying the raw `AXError` code. `_ax_error` in `macos.py` always raises a plain
  /// `MacOSError` wrapping the code; the native agent has the richer two-code wire vocabulary
  /// `Protocol.swift` already documents, so this splits across it instead.
  private static func axAgentError(_ operation: String, _ error: AXError) -> AgentError {
    let code = error == .cannotComplete ? "timeout" : "ax.error"
    return AgentError(
      code: code, message: "\(operation) failed with AXError \(error.rawValue)",
      axError: Int(error.rawValue))
  }
}

/// Event-driven incremental AX shadow tree per application PID.
///
/// Tracks leaf vs structural AXObserver notifications, refreshes only changed elements on
/// value/title/focus mutations, dirty-flags structural mutations, evicts invalid elements
/// (`kAXErrorInvalidUIElement`), and enforces a 30s TTL.
final class AXShadowTree {
  static let defaultTTL: TimeInterval = 30.0

  static let leafNotifications: Set<String> = [
    kAXValueChangedNotification as String,
    kAXTitleChangedNotification as String,
    kAXFocusedUIElementChangedNotification as String,
    kAXSelectedChildrenChangedNotification as String,
    kAXSelectedRowsChangedNotification as String,
  ]

  static let structuralNotifications: Set<String> = [
    kAXCreatedNotification as String,
    kAXUIElementDestroyedNotification as String,
    kAXLayoutChangedNotification as String,
    kAXFocusedWindowChangedNotification as String,
    kAXWindowCreatedNotification as String,
    kAXSheetCreatedNotification as String,
    "AXMenuOpened",
    "AXMenuClosed",
    kAXRowCountChangedNotification as String,
  ]

  struct NodeDelta: Equatable {
    enum Kind: String, Equatable {
      case added = "+"
      case modified = "~"
      case removed = "-"
    }
    let kind: Kind
    let key: String
    let fields: [String: JSONValue]?
  }

  struct WindowState {
    var treeRev: Int
    var updatedAt: Date
    var nodes: [String: [String: JSONValue]]
    var dirtyStructural: Bool
  }

  private let ttl: TimeInterval
  private var rev = 0
  private var windows: [String: WindowState] = [:]
  private var dirtyLeafKeys: [String: Set<String>] = [:]

  init(ttl: TimeInterval = AXShadowTree.defaultTTL) {
    self.ttl = ttl
  }

  func recordSnapshot(
    windowKey: String,
    nodes: [String: [String: JSONValue]],
    at now: Date = Date()
  ) -> (treeRev: Int, deltas: [NodeDelta]) {
    let previous = windows[windowKey]?.nodes ?? [:]
    var deltas: [NodeDelta] = []
    for (key, fields) in nodes {
      if let old = previous[key] {
        if old != fields {
          deltas.append(NodeDelta(kind: .modified, key: key, fields: fields))
        }
      } else {
        deltas.append(NodeDelta(kind: .added, key: key, fields: fields))
      }
    }
    for key in previous.keys where nodes[key] == nil {
      deltas.append(NodeDelta(kind: .removed, key: key, fields: nil))
    }
    deltas.sort { ($0.key, $0.kind.rawValue) < ($1.key, $1.kind.rawValue) }
    rev += 1
    windows[windowKey] = WindowState(
      treeRev: rev, updatedAt: now, nodes: nodes, dirtyStructural: false)
    dirtyLeafKeys[windowKey] = []
    return (rev, deltas)
  }

  func noteNotification(_ notification: String, windowKey: String, elementKey: String?) {
    guard var state = windows[windowKey] else { return }
    if Self.leafNotifications.contains(notification), let elementKey {
      dirtyLeafKeys[windowKey, default: []].insert(elementKey)
    } else {
      state.dirtyStructural = true
      windows[windowKey] = state
    }
  }

  /// Returns cached nodes if fresh within TTL, incrementally refreshing any dirty leaf keys
  /// and evicting any element whose refresh reports invalid (`nil`).
  func resolve(
    windowKey: String,
    at now: Date = Date(),
    refreshLeaf: (String) -> [String: JSONValue]?
  ) -> (treeRev: Int, nodes: [String: [String: JSONValue]], deltas: [NodeDelta])? {
    guard var state = windows[windowKey] else { return nil }
    if state.dirtyStructural || now.timeIntervalSince(state.updatedAt) > ttl {
      return nil
    }
    let dirty = dirtyLeafKeys[windowKey] ?? []
    if dirty.isEmpty {
      return (state.treeRev, state.nodes, [])
    }
    var deltas: [NodeDelta] = []
    for key in dirty.sorted() {
      guard let refreshed = refreshLeaf(key) else {
        // Evict invalid element and require full rebuild.
        state.nodes.removeValue(forKey: key)
        state.dirtyStructural = true
        windows[windowKey] = state
        return nil
      }
      if state.nodes[key] != refreshed {
        state.nodes[key] = refreshed
        deltas.append(NodeDelta(kind: .modified, key: key, fields: refreshed))
      }
    }
    dirtyLeafKeys[windowKey] = []
    if !deltas.isEmpty {
      rev += 1
      state.treeRev = rev
      state.updatedAt = now
    }
    windows[windowKey] = state
    return (state.treeRev, state.nodes, deltas)
  }
}
