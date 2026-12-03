import AppKit

/// An app's menu bar, read through Accessibility, shown as a pop-up menu. Picking an item presses the real one.
/// Shown when the Linux side clicks the screen-recording pill where a shared window's traffic lights are:
/// a menu bar sits at the top of the Mac's screen, not in the window, so it never reaches Linux otherwise.
final class AppMenu: NSObject {
    private static var shown: AppMenu? // keeps the menu's targets alive while it is open
    static var isOpen: Bool { shown != nil }
    private let pid: pid_t

    private init(pid: pid_t) { self.pid = pid }

    /// `at` is in global CG (top-left origin) coordinates. Returns at once; the menu tracks on the main thread.
    static func show(pid: pid_t, at p: CGPoint) {
        DispatchQueue.main.async {
            let m = AppMenu(pid: pid)
            guard let menu = m.menuBar() else { log("app menu: no menu bar for pid \(pid)"); return }
            shown = m
            NSApp.activate() // a pop-up menu from an inactive app doesn't take clicks
            let height = NSScreen.screens.first?.frame.height ?? 0 // CG -> Cocoa (bottom-left origin)
            menu.popUp(positioning: nil, at: NSPoint(x: p.x, y: height - p.y), in: nil)
            shown = nil
        }
    }

    private func menuBar() -> NSMenu? {
        var bar: CFTypeRef?
        guard AXUIElementCopyAttributeValue(AXUIElementCreateApplication(pid), kAXMenuBarAttribute as CFString, &bar)
                == .success, let bar else { return nil }
        let menu = NSMenu()
        for top in children(bar as! AXUIElement).dropFirst() { // the first is the Apple menu, not the app's
            let item = NSMenuItem(title: title(top), action: nil, keyEquivalent: "")
            item.submenu = children(top).first.map { build($0, depth: 0) }
            menu.addItem(item)
        }
        return menu.items.isEmpty ? nil : menu
    }

    private func build(_ axMenu: AXUIElement, depth: Int) -> NSMenu {
        let menu = NSMenu()
        menu.autoenablesItems = false
        for el in children(axMenu) {
            let t = title(el)
            if t.isEmpty { menu.addItem(.separator()); continue } // AX separators are untitled items
            let item = NSMenuItem(title: t, action: #selector(press(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = el
            item.isEnabled = attr(el, kAXEnabledAttribute) as? Bool ?? true
            if let key = attr(el, "AXMenuItemCmdChar") as? String, !key.isEmpty, key.count == 1 {
                let mods = attr(el, "AXMenuItemCmdModifiers") as? Int ?? 0 // bit 3 = no Cmd, 0 shift, 1 option, 2 control
                item.keyEquivalent = key.lowercased()
                item.keyEquivalentModifierMask = NSEvent.ModifierFlags(rawValue: 0)
                    .union(mods & 8 == 0 ? .command : []).union(mods & 1 != 0 ? .shift : [])
                    .union(mods & 2 != 0 ? .option : []).union(mods & 4 != 0 ? .control : [])
            }
            if depth < 4, let sub = children(el).first { // submenus (e.g. Format > Font)
                item.submenu = build(sub, depth: depth + 1)
                item.action = nil
            }
            menu.addItem(item)
        }
        return menu
    }

    @objc private func press(_ item: NSMenuItem) {
        // most commands act on the app's key window, so make the app active again first
        AXUIElementSetAttributeValue(AXUIElementCreateApplication(pid), kAXFrontmostAttribute as CFString, kCFBooleanTrue)
        AXUIElementPerformAction(item.representedObject as! AXUIElement, kAXPressAction as CFString)
    }

    private func attr(_ el: AXUIElement, _ name: String) -> CFTypeRef? {
        var v: CFTypeRef?
        return AXUIElementCopyAttributeValue(el, name as CFString, &v) == .success ? v : nil
    }

    private func children(_ el: AXUIElement) -> [AXUIElement] { attr(el, kAXChildrenAttribute) as? [AXUIElement] ?? [] }
    private func title(_ el: AXUIElement) -> String { attr(el, kAXTitleAttribute) as? String ?? "" }
}
