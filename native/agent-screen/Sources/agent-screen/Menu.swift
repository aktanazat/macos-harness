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
  static let peek = PeekWindow()

  static func install() {
    let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
    item.menu = menu
    self.item = item
    registerHotKey()
    let t = Timer(timeInterval: 15, repeats: true) { _ in update() }
    t.tolerance = 5
    RunLoop.main.add(t, forMode: .common)
    update()
  }

  /// Rebuilds the menu and the icon from the windows waiting on him and the grabs.
  static func update() {
    let found = windowsOnAgentDisplays().filter { w in
      guard Labels.needsUser(title: w.title), let app = NSRunningApplication(processIdentifier: w.pid) else { return false }
      return WindowGuard.ownedByAgents(app, window: w.id)
    }
    needs = found
    prompts = Popups.flagged
    asked = FrontGuard.waiting()
    handoffs = Browsers.handoffs
    let symbol = found.isEmpty && prompts.isEmpty && asked.isEmpty && handoffs.isEmpty ? "display.2" : "display.trianglebadge.exclamationmark"
    item?.button?.image = NSImage(systemSymbolName: symbol, accessibilityDescription: "Agents' screen")
      ?? NSImage(systemSymbolName: "display.2", accessibilityDescription: "Agents' screen")
    menu.removeAllItems()
    let peekItem = entry("Peek at the Agents' Screen", #selector(MenuTarget.togglePeek))
    peekItem.keyEquivalent = "p"
    peekItem.keyEquivalentModifierMask = [.control, .option, .command]
    menu.addItem(peekItem)
    let back = entry("Bring My Windows Back", #selector(MenuTarget.bringBack))
    back.keyEquivalent = "b"
    back.keyEquivalentModifierMask = [.control, .option, .command]
    menu.addItem(back)
    if !handoffs.isEmpty || !found.isEmpty || !asked.isEmpty || !prompts.isEmpty {
      let jump = entry("Jump to Waiting Handoff", #selector(MenuTarget.jumpToHandoff))
      jump.keyEquivalent = "h"
      jump.keyEquivalentModifierMask = [.control, .option, .command]
      menu.addItem(jump)
    }
    let grabbed = Grabs.book.grabs.count
    if grabbed > 0 {
      menu.addItem(entry(grabbed == 1 ? "Send Back the Grabbed Window" : "Send Back \(grabbed) Grabbed Windows",
                         #selector(MenuTarget.sendBack)))
    }
    if !handoffs.isEmpty || !found.isEmpty || !asked.isEmpty {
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
    let behind = entry("Keep Agents' Apps Behind", #selector(MenuTarget.toggleGuard))
    behind.state = FrontGuard.isOff ? .off : .on
    menu.addItem(behind)
    for e in FrontGuard.latest(5) {
      let line = NSMenuItem(title: focusTitle(e), action: nil, keyEquivalent: "")
      line.isEnabled = false
      line.indentationLevel = 1
      line.toolTip = e.command
      menu.addItem(line)
    }
    peek.refreshGrabs()
  }

  /// "Helium from omp · browser-harness, 10:14 PM".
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

  fileprivate static func jumpToNextHandoff() {
    update()
    if !handoffs.isEmpty {
      openHandoff(0)
    } else if !asked.isEmpty {
      openAsked(0)
    } else if !needs.isEmpty {
      grabWaiting(0)
    } else if !prompts.isEmpty {
      showPrompt(0)
    } else {
      peek.toggle()
    }
  }

  /// Brings an app he chose in the companion to the front, past the front guard when one runs.
  static func bringForward(_ pid: pid_t) {
    if FrontSocket.ask(["op": "choose", "pid": Int(pid)])?["shown"] as? Bool != true {
      NSRunningApplication(processIdentifier: pid)?.activate()
    }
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

private final class MenuTarget: NSObject {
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

  @objc func grabWaiting(_ sender: NSMenuItem) { Menu.grabWaiting(sender.tag) }

  @objc func openAsked(_ sender: NSMenuItem) { Menu.openAsked(sender.tag) }

  @objc func showPrompt(_ sender: NSMenuItem) { Menu.showPrompt(sender.tag) }
}
