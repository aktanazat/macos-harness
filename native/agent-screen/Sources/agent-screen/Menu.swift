import AgentScreenCore
import AppKit
import Carbon

/// The menu bar item: peek at the agents' screen, bring the user's windows back (also on
/// Control-Option-Command-B anywhere), send grabbed windows back, and a quiet mark on the icon
/// when an agent window waits on him (a sign-in, a passkey, a robot check) or a system pop-up
/// is the agents' business; choosing one brings it to his screen.
enum Menu {
  private static var item: NSStatusItem?
  private static var hotKeyBack: EventHotKeyRef?
  private static var hotKeyHandoff: EventHotKeyRef?
  private static var hotKeyPeek: EventHotKeyRef?
  private static let target = MenuTarget()
  private static let menu = NSMenu()
  private static var needs: [ServerWindow] = []
  private static var prompts: [Popup] = []
  private static var asked: [FocusEvent] = []
  private static var handoffs: [BrowserHandoff] = []
  private static var rexWaiting: [RexHandoff] = []
  private static var rexCards: [Browsers.Card] = []
  private static var handoffCycleIndex = 0
  private static var pendingUpdate: DispatchWorkItem?
  static let peek = PeekWindow()

  static func install() {
    let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
    menu.delegate = target
    item.menu = menu
    self.item = item
    registerHotKey()
    let t = Timer(timeInterval: 60, repeats: true) { _ in update() }
    t.tolerance = 15
    RunLoop.main.add(t, forMode: .common)
    update()
  }

  /// Coalesces rapid event-driven refreshes on the main queue.
  static func scheduleUpdate() {
    guard pendingUpdate == nil else { return }
    let work = DispatchWorkItem {
      pendingUpdate = nil
      update()
    }
    pendingUpdate = work
    DispatchQueue.main.asyncAfter(deadline: .now() + 0.1, execute: work)
  }

  /// Rebuilds the menu and the icon from the windows waiting on him and the grabs.
  static func update() {
    pendingUpdate?.cancel()
    pendingUpdate = nil
    let found = windowsOnAgentDisplays().filter { w in
      guard Labels.needsUser(title: w.title), let app = NSRunningApplication(processIdentifier: w.pid) else { return false }
      return WindowGuard.ownedByAgents(app, window: w.id)
    }
    needs = found
    prompts = Popups.flagged
    asked = FrontGuard.waiting()
    handoffs = Browsers.handoffs
    rexWaiting = Browsers.rexHandoffs
    rexCards = Browsers.cards.filter { $0.rex != nil }
    let attentionCount = found.count + handoffs.count + rexWaiting.count + prompts.count + asked.count
    if let button = item?.button {
      let symbol = attentionCount == 0 ? "display.2" : "display.trianglebadge.exclamationmark"
      let desc = attentionCount == 0 ? "Agents' screen" : "Agents' screen (\(attentionCount) waiting)"
      button.image = NSImage(systemSymbolName: symbol, accessibilityDescription: desc)
        ?? NSImage(systemSymbolName: "display.2", accessibilityDescription: desc)
      if attentionCount > 0 {
        button.imagePosition = .imageLeading
        button.font = .monospacedDigitSystemFont(ofSize: 12, weight: .medium)
        button.title = " \(attentionCount)"
        item?.length = NSStatusItem.variableLength
      } else {
        button.imagePosition = .imageOnly
        button.title = ""
        item?.length = NSStatusItem.squareLength
      }
    }
    menu.removeAllItems()
    let peekItem = entry("Peek at Agents' Screen", #selector(MenuTarget.togglePeek))
    peekItem.keyEquivalent = "p"
    peekItem.keyEquivalentModifierMask = [.control, .option, .command]
    menu.addItem(peekItem)
    let back = entry("Bring Windows Back", #selector(MenuTarget.bringBack))
    back.keyEquivalent = "b"
    back.keyEquivalentModifierMask = [.control, .option, .command]
    menu.addItem(back)
    if attentionCount > 0 {
      let jump = entry("Open Waiting Handoff", #selector(MenuTarget.jumpToHandoff))
      jump.keyEquivalent = "h"
      jump.keyEquivalentModifierMask = [.control, .option, .command]
      menu.addItem(jump)
    }
    let grabbed = Grabs.book.grabs.count
    if grabbed > 0 {
      menu.addItem(entry(grabbed == 1 ? "Return Grabbed Window" : "Return \(grabbed) Grabbed Windows",
                         #selector(MenuTarget.sendBack)))
    }
    if rexCards.count == 1, let rex = rexCards[0].rex {
      let title = rex.count > 40 ? String(rex.prefix(39)) + "…" : rex
      let m = entry("Open in Rex: \(title)", #selector(MenuTarget.openRexCard(_:)))
      m.tag = 0
      menu.addItem(m)
    } else if rexCards.count > 1 {
      let rexItem = NSMenuItem(title: "Open in Rex", action: nil, keyEquivalent: "")
      let sub = NSMenu()
      for (i, card) in rexCards.enumerated() {
        let raw = card.rex ?? card.label
        let title = raw.count > 50 ? String(raw.prefix(49)) + "…" : raw
        let m = entry(title, #selector(MenuTarget.openRexCard(_:)))
        m.tag = i
        sub.addItem(m)
      }
      rexItem.submenu = sub
      menu.addItem(rexItem)
    }
    if !handoffs.isEmpty || !rexWaiting.isEmpty || !found.isEmpty || !asked.isEmpty {
      menu.addItem(.separator())
      let header = NSMenuItem(title: "Waiting on You", action: nil, keyEquivalent: "")
      header.isEnabled = false
      menu.addItem(header)
      for (i, h) in handoffs.enumerated() {
        let raw = h.displayTitle
        let title = raw.count > 60 ? String(raw.prefix(59)) + "…" : raw
        let m = entry(title, #selector(MenuTarget.openHandoff(_:)))
        m.tag = i
        menu.addItem(m)
      }
      for (i, r) in rexWaiting.enumerated() {
        let raw = r.displayTitle
        let title = raw.count > 60 ? String(raw.prefix(59)) + "…" : raw
        let m = entry(title, #selector(MenuTarget.openRexWaiting(_:)))
        m.tag = i
        menu.addItem(m)
      }
      for (i, w) in found.enumerated() {
        let title = w.title.count > 60 ? String(w.title.prefix(59)) + "…" : w.title
        let m = entry(title, #selector(MenuTarget.grabWaiting(_:)))
        m.tag = i
        menu.addItem(m)
      }
      for (i, e) in asked.enumerated() {
        let m = entry("\(e.app): \((e.command ?? "").prefix(50))", #selector(MenuTarget.openAsked(_:)))
        m.tag = i
        menu.addItem(m)
      }
    }
    if !prompts.isEmpty {
      menu.addItem(.separator())
      let header = NSMenuItem(title: "System Pop-ups", action: nil, keyEquivalent: "")
      header.isEnabled = false
      menu.addItem(header)
      for (i, p) in prompts.enumerated() {
        let m = entry(promptTitle(p), #selector(MenuTarget.showPrompt(_:)))
        m.tag = i
        menu.addItem(m)
      }
    }
    menu.addItem(.separator())
    let behind = entry("Keep Agent Apps Behind", #selector(MenuTarget.toggleGuard))
    behind.state = FrontGuard.isOff ? .off : .on
    menu.addItem(behind)
    let recent = FrontGuard.latest(5)
    if !recent.isEmpty {
      let recentItem = NSMenuItem(title: "Recent Focus", action: nil, keyEquivalent: "")
      let sub = NSMenu()
      for e in recent {
        let line = NSMenuItem(title: focusTitle(e), action: nil, keyEquivalent: "")
        line.isEnabled = false
        line.toolTip = e.command
        sub.addItem(line)
      }
      recentItem.submenu = sub
      menu.addItem(recentItem)
    }
    peek.refreshGrabs()
  }

  /// "Helium from omp (browser-harness), 10:14 PM".
  private static func focusTitle(_ e: FocusEvent) -> String {
    let time = Date(timeIntervalSince1970: e.time).formatted(date: .omitted, time: .shortened)
    return "\(e.app) from \(e.session ?? "an agent"), \(time)"
  }

  /// "Password prompt: Xcode wants to make changes (on Agents)".
  static func promptTitle(_ p: Popup) -> String {
    let title = p.title.count > 50 ? String(p.title.prefix(49)) + "…" : p.title
    let what = SystemPrompts.kind(owner: p.owner) + (title.isEmpty ? "" : ": \(title)")
    if let display = p.display { return "\(what) (on \(display))" }
    let app = p.agentAppPid.flatMap { NSRunningApplication(processIdentifier: $0)?.localizedName }
    return app.map { "\(what) (from \($0))" } ?? what
  }

  fileprivate static func showPrompt(_ index: Int) {
    guard prompts.indices.contains(index) else { return }
    Popups.show(prompts[index])
  }

  fileprivate static func openAsked(_ index: Int) {
    guard asked.indices.contains(index) else { return }
    bringForward(asked[index].pid)
  }

  fileprivate static func openHandoff(_ index: Int) {
    guard handoffs.indices.contains(index) else { return }
    let h = handoffs[index]
    if let pid = h.pid, pid > 0, kill(pid, 0) == 0 {
      bringForward(pid)
    } else if let page = Browsers.page(h.port) {
      NSWorkspace.shared.open(page)
    }
  }

  fileprivate static func openRexWaiting(_ index: Int) {
    guard rexWaiting.indices.contains(index) else { return }
    let r = rexWaiting[index]
    Browsers.openRexTarget(sessionId: r.sessionId, blockId: r.blockId, label: r.label)
  }

  /// Cycles across all unified handoff inbox items (Browser, Rex waiting, FrontGuard, Mac windows,
  /// System pop-ups) on ⌃⌥⌘H.
  fileprivate static func jumpToNextHandoff() {
    update()
    enum Target {
      case browser(Int)
      case rex(Int)
      case asked(Int)
      case window(Int)
      case popup(Int)
    }
    var queue: [Target] = []
    for i in handoffs.indices { queue.append(.browser(i)) }
    for i in rexWaiting.indices { queue.append(.rex(i)) }
    for i in asked.indices { queue.append(.asked(i)) }
    for i in needs.indices { queue.append(.window(i)) }
    for i in prompts.indices { queue.append(.popup(i)) }
    guard !queue.isEmpty else {
      handoffCycleIndex = 0
      peek.toggle()
      return
    }
    let idx = handoffCycleIndex % queue.count
    handoffCycleIndex = (idx + 1) % queue.count
    switch queue[idx] {
    case .browser(let i): openHandoff(i)
    case .rex(let i): openRexWaiting(i)
    case .asked(let i): openAsked(i)
    case .window(let i): grabWaiting(i)
    case .popup(let i): showPrompt(i)
    }
  }

  /// Brings an app he chose in the companion to the front, past the front guard when one runs.
  static func bringForward(_ pid: pid_t) {
    if FrontSocket.ask(["op": "choose", "pid": Int(pid)])?["shown"] as? Bool != true {
      NSRunningApplication(processIdentifier: pid)?.activate()
    }
  }

  fileprivate static func openRexCard(_ index: Int) {
    guard rexCards.indices.contains(index) else { return }
    let card = rexCards[index]
    Browsers.openInRex(owner: card.owner, label: card.rex)
  }

  fileprivate static func grabWaiting(_ index: Int) {
    guard needs.indices.contains(index) else { return }
    Grabs.grab(needs[index].id, pid: needs[index].pid)
    update()
  }

  private static func entry(_ title: String, _ action: Selector) -> NSMenuItem {
    let m = NSMenuItem(title: title, action: action, keyEquivalent: "")
    m.target = target
    return m
  }

  private static func registerHotKey() {
    var spec = EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed))
    InstallEventHandler(GetApplicationEventTarget(), { _, event, _ in
      var hotKeyID = EventHotKeyID()
      if let event, GetEventParameter(event, EventParamName(kEventParamDirectObject), EventParamType(typeEventHotKeyID),
                                      nil, MemoryLayout<EventHotKeyID>.size, nil, &hotKeyID) == noErr {
        let id = hotKeyID.id
        DispatchQueue.main.async {
          switch id {
          case 1: Menu.target.bringBack()
          case 2: Menu.target.jumpToHandoff()
          case 3: Menu.target.togglePeek()
          default: break
          }
        }
      }
      return noErr
    }, 1, &spec, nil, nil)
    let mods = UInt32(controlKey | optionKey | cmdKey)
    let sig = OSType(0x4147_4453)
    if RegisterEventHotKey(UInt32(kVK_ANSI_B), mods, EventHotKeyID(signature: sig, id: 1),
                           GetApplicationEventTarget(), 0, &hotKeyBack) != noErr {
      log("bring-back shortcut unavailable: another app holds Control-Option-Command-B")
    }
    if RegisterEventHotKey(UInt32(kVK_ANSI_H), mods, EventHotKeyID(signature: sig, id: 2),
                           GetApplicationEventTarget(), 0, &hotKeyHandoff) != noErr {
      log("handoff shortcut unavailable: another app holds Control-Option-Command-H")
    }
    if RegisterEventHotKey(UInt32(kVK_ANSI_P), mods, EventHotKeyID(signature: sig, id: 3),
                           GetApplicationEventTarget(), 0, &hotKeyPeek) != noErr {
      log("peek shortcut unavailable: another app holds Control-Option-Command-P")
    }
  }
}

private final class MenuTarget: NSObject, NSMenuDelegate {
  func menuWillOpen(_ menu: NSMenu) { Menu.update() }

  @objc func togglePeek() { Menu.peek.toggle() }

  @objc func jumpToHandoff() { Menu.jumpToNextHandoff() }

  @objc func bringBack() {
    let n = WindowGuard.bringAllBack()
    log("bring back: moved \(n) window\(n == 1 ? "" : "s")")
  }

  @objc func sendBack() { Grabs.sendAllBack() }

  @objc func toggleGuard() {
    FrontGuard.isOff.toggle()
    Menu.update()
  }

  @objc func openHandoff(_ sender: NSMenuItem) { Menu.openHandoff(sender.tag) }

  @objc func openRexWaiting(_ sender: NSMenuItem) { Menu.openRexWaiting(sender.tag) }

  @objc func openRexCard(_ sender: NSMenuItem) { Menu.openRexCard(sender.tag) }

  @objc func grabWaiting(_ sender: NSMenuItem) { Menu.grabWaiting(sender.tag) }

  @objc func openAsked(_ sender: NSMenuItem) { Menu.openAsked(sender.tag) }

  @objc func showPrompt(_ sender: NSMenuItem) { Menu.showPrompt(sender.tag) }
}
