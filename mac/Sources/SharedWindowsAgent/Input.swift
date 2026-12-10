import AppKit
import ApplicationServices

// Private but long-stable AX SPI: the only way to map an AXUIElement window to its CGWindowID.
@_silgen_name("_AXUIElementGetWindow")
func _AXUIElementGetWindow(_ el: AXUIElement, _ id: UnsafeMutablePointer<CGWindowID>) -> AXError

private let defiPath = "/Applications/Defi.app/Contents/MacOS/defi"
/// Installed *and* running; checked live so quitting or launching Defi needs no agent restart.
private var defiAvailable: Bool {
    Prefs.useDefi && !NSRunningApplication.runningApplications(withBundleIdentifier: "com.qeude.defi").isEmpty
        && FileManager.default.isExecutableFile(atPath: defiPath)
}

/// Runs the Defi window manager's CLI and returns its stdout, or nil on failure.
/// Synchronous because the next event must land on the refocused window.
@discardableResult
func defi(_ args: String...) -> String? {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: defiPath)
    p.arguments = args
    let out = Pipe(), err = Pipe()
    p.standardOutput = out
    p.standardError = err
    do { try p.run() } catch { log("defi \(args): \(error)"); return nil }
    let data = out.fileHandleForReading.readDataToEndOfFile() // drain before waiting so a big listing can't block the pipe
    p.waitUntilExit()
    guard p.terminationStatus == 0 else {
        log("defi \(args.joined(separator: " ")) exit \(p.terminationStatus): \(String(decoding: err.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self))")
        return nil
    }
    return String(decoding: data, as: UTF8.self)
}

// Shared windows float in Defi so they can take the Linux window's exact size; tiling only controls width.
private let floatLock = NSLock()
private var floatRefs: [CGWindowID: Int] = [:] // windows *we* floated -> number of active streams

func defiIsTiled(_ id: CGWindowID) -> Bool {
    guard let out = defi("list-windows", "--json"),
          let j = (try? JSONSerialization.jsonObject(with: Data(out.utf8))) as? [String: Any],
          let wins = j["windows"] as? [[String: Any]] else { return false }
    return wins.contains { ($0["id"] as? NSNumber)?.uint32Value == id && ($0["floating"] as? Bool) == false }
}

/// Returns true when it took a reference that `defiEndSharing` must release.
func defiBeginSharing(_ id: CGWindowID) -> Bool {
    guard defiAvailable, windowLayer(id) == 0 else { return false } // menus aren't Defi's; skip the slow CLI call
    floatLock.lock(); defer { floatLock.unlock() }
    if let n = floatRefs[id] { floatRefs[id] = n + 1; return true }
    // toggle-floating acts on Defi's focused window, so only toggle once focusing *this* window worked
    guard defiIsTiled(id), defi("focus-window-id", "\(id)") != nil, defi("toggle-floating") != nil else { return false }
    floatRefs[id] = 1
    log("defi: floated \(id) while shared")
    return true
}

func defiEndSharing(_ id: CGWindowID) {
    floatLock.lock(); defer { floatLock.unlock() }
    guard let n = floatRefs[id] else { return }
    if n > 1 { floatRefs[id] = n - 1; return }
    floatRefs[id] = nil
    if defi("focus-window-id", "\(id)") != nil, defi("toggle-floating") != nil { log("defi: re-tiled \(id)") }
}


/// Usable area (minus menu bar and Dock) of the screen under the window's center, in CG top-left coordinates.
func visibleFrame(containing b: CGRect) -> CGRect? {
    DispatchQueue.main.sync {
        guard let primary = NSScreen.screens.first?.frame.height else { return nil }
        let toCG = { (f: CGRect) in CGRect(x: f.minX, y: primary - f.maxY, width: f.width, height: f.height) }
        let center = CGPoint(x: b.midX, y: b.midY)
        return NSScreen.screens.map { (toCG($0.frame), toCG($0.visibleFrame)) }
            .first { $0.0.contains(center) }?.1
    }
}

func axWindowElement(_ windowID: CGWindowID) -> AXUIElement? {
    guard let pid = windowPID(windowID) else { return nil }
    var v: CFTypeRef?
    guard AXUIElementCopyAttributeValue(AXUIElementCreateApplication(pid), kAXWindowsAttribute as CFString, &v) == .success,
          let wins = v as? [AXUIElement] else { return nil }
    return wins.first { var id: CGWindowID = 0; return _AXUIElementGetWindow($0, &id) == .success && id == windowID }
}

/// Whether a new window of a shared app should open on Linux: real windows and dialogs (Settings, Get Info,
/// alerts) do; floating helper panels don't: they're part of the main window's video already. The Writing Tools
/// panel calls itself a dialog, but unlike real ones it has no title, no close button and isn't modal.
func isStandaloneWindow(_ id: CGWindowID) -> Bool {
    guard let w = axWindowElement(id) else { return false }
    func attr(_ name: String) -> CFTypeRef? {
        var v: CFTypeRef?
        return AXUIElementCopyAttributeValue(w, name as CFString, &v) == .success ? v : nil
    }
    let sr = attr(kAXSubroleAttribute) as? String ?? ""
    let title = attr(kAXTitleAttribute) as? String ?? ""
    let hasClose = attr(kAXCloseButtonAttribute) != nil
    let ok = (sr == kAXDialogSubrole && (hasClose || !title.isEmpty || attr(kAXModalAttribute) as? Bool == true))
        || (sr == kAXStandardWindowSubrole && hasClose && !title.isEmpty)
    if !ok { log("window \(id): not opened on Linux (subrole \(sr), title \"\(title)\", close button \(hasClose))") }
    return ok
}

/// Text as key events carry it: up to 20 UTF-16 units each, never splitting a character (emoji, accents).
func textChunks(_ s: String) -> [[UInt16]] {
    var chunks: [[UInt16]] = []
    for ch in s {
        let u = Array(String(ch).utf16)
        if chunks.isEmpty || chunks[chunks.count - 1].count + u.count > 20 { chunks.append([]) }
        chunks[chunks.count - 1] += u
    }
    return chunks
}

/// "asleep" when the Mac's display sleeps, "locked" at the lock screen, nil when windows are being drawn.
func macSleepState() -> String? {
    if CGDisplayIsAsleep(CGMainDisplayID()) != 0 { return "asleep" }
    let session = CGSessionCopyCurrentDictionary() as? [String: Any]
    return session?["CGSSessionScreenIsLocked"] as? Bool == true ? "locked" : nil
}

/// Replays client input onto one window.
/// shortcut: raises the window and posts global events at its screen position, so it moves the Mac's real
/// cursor and fights anyone using the Mac; upgrade to per-pid posting / a virtual display in phase 2.
final class InputTarget {
    let windowID: CGWindowID
    private let src = CGEventSource(stateID: .hidSystemState)
    private var buttons = 0
    private var flags: CGEventFlags = []

    private static let modifierFlags: [UInt16: CGEventFlags] = [
        55: .maskCommand, 54: .maskCommand, 56: .maskShift, 60: .maskShift,
        58: .maskAlternate, 61: .maskAlternate, 59: .maskControl, 62: .maskControl, 63: .maskSecondaryFn,
    ]

    var done = false
    private var blockedCheckedAt = Date.distantPast
    private var blocked = false
    private var recentBounds: (rect: CGRect, at: Date)?
    /// Menus/popups (layer > 0) must never be refocused: raising their app's window would dismiss them.
    private lazy var isTopLevel = windowLayer(windowID) == 0

    init(windowID: CGWindowID) { self.windowID = windowID }

    private let wake = DispatchSemaphore(value: 0)
    private let wakeLock = NSLock()
    private var busyUntil = Date.distantPast // look often until then: something on screen is likely changing

    /// Something may have opened, closed or moved (an Accessibility notification, a click or a key): look now,
    /// then every 30 ms for half a second, while menus open and animate.
    func poke() {
        wakeLock.withLock {
            let idle = busyUntil < Date()
            busyUntil = Date() + 0.5
            if idle { wake.signal() } // while busy the loop is already looking every 30 ms
        }
    }

    func stop() { done = true; wake.signal() }

    /// Reports this window's menus, dropdowns and popovers (same app, higher layer, overlapping it) back to the
    /// client as `popup` / `popup_closed` events, positioned relative to this window, so it can show them too.
    /// Driven by Accessibility notifications and input; a slow look every 0.5 s catches what sends neither
    /// (tooltips, some popovers).
    func watchPopups(conn: Conn) {
        guard isTopLevel, let pid = windowPID(windowID) else { return }
        Clipboard.subscribe(conn)
        Thread.detachNewThread { [self] in
            let ax = AXWatch(pid: pid, window: axWindow()) { [weak self] in self?.poke() }
            defer { ax.stop(); Clipboard.unsubscribe(conn) }
            var known: [CGWindowID: CGRect] = [:]
            var parentSize = CGSize.zero
            var seenWindows: Set<CGWindowID>? // the app's windows on screen when sharing began, plus those reported
            var reported = Set<CGWindowID>()   // windows reported to the client and still on screen
            var windowsCheckedAt = Date.distantPast
            var sleeping: String? // what the client was last told: "locked", "asleep" or nil (awake)
            while !done {
                var now: [CGWindowID: CGRect] = [:]
                let parent = windowBounds(windowID) ?? .zero
                if parent.size != parentSize { parentSize = parent.size; known = [:] } // popups are placed by it: resend
                if parent.width > 0 {
                    let infos = CGWindowListCopyWindowInfo([.optionOnScreenOnly], kCGNullWindowID) as? [[String: Any]] ?? []
                    for w in infos {
                        // the app's own popups, plus our menu-bar pop-up (AppMenu) shown over this window
                        guard [pid, getpid()].contains((w[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value ?? 0),
                              let layer = (w[kCGWindowLayer as String] as? NSNumber)?.intValue, layer > 0,
                              let id = (w[kCGWindowNumber as String] as? NSNumber)?.uint32Value,
                              let bd = w[kCGWindowBounds as String],
                              let b = CGRect(dictionaryRepresentation: bd as! CFDictionary),
                              b.width > 1, b.height > 1 else { continue }
                        // only what lies over this window, trimmed to the menu itself; same rect the stream captures
                        if let r = popupRect(id, over: windowID) { now[id] = r.offsetBy(dx: -parent.minX, dy: -parent.minY) }
                    }
                }
                var events: [[String: Any]] = []
                for (id, r) in now where known[id] != r {
                    events.append(["t": "popup", "id": id, "x": r.minX, "y": r.minY, "w": r.width, "h": r.height,
                                   "pw": parentSize.width, "ph": parentSize.height]) // the window's size, to place it by
                }
                for id in known.keys where now[id] == nil { events.append(["t": "popup_closed", "id": id]) }
                // locked or display asleep: macOS draws nothing, so the picture freezes; say why
                let state = macSleepState()
                if state != sleeping {
                    sleeping = state
                    events.append(state.map { ["t": "sleep", "why": $0] } ?? ["t": "wake"])
                }
                // new windows of the app (Get Info, Settings, dialogs...): the client opens them too, centred on this
                // one; at most every ~0.3 s, since listing windows costs more than the popup check
                if sleeping == nil, -windowsCheckedAt.timeIntervalSinceNow >= 0.3 { // asleep, nothing opens
                    windowsCheckedAt = Date()
                    let mine = windowEntries(pid: pid).filter {
                        ($0["w"] as? CGFloat ?? 0) >= 100 && ($0["h"] as? CGFloat ?? 0) >= 60
                    }
                    let ids = mine.compactMap { ($0["id"] as? NSNumber)?.uint32Value }
                    if let seen = seenWindows {
                        for (e, id) in zip(mine, ids) where !seen.contains(id) && isStandaloneWindow(id) {
                            events.append(e.merging(["t": "window"]) { $1 })
                            reported.insert(id)
                        }
                    }
                    seenWindows = (seenWindows ?? []).union(ids)
                    // closed, or only hidden (many Settings windows just hide on Cmd+W, so their stream never
                    // ends): close it on Linux too, and report it again if it comes back
                    for id in reported.subtracting(ids) {
                        events.append(["t": "window_closed", "id": id])
                        reported.remove(id)
                        seenWindows?.remove(id)
                    }
                }
                for e in events {
                    guard let d = try? JSONSerialization.data(withJSONObject: e), conn.write(d + Data("\n".utf8)) else { return }
                }
                known = now
                // our own menu-bar pop-up sends the app no notifications: look often while it is open
                let busy = AppMenu.isOpen || wakeLock.withLock { busyUntil > Date() }
                _ = wake.wait(timeout: .now() + (busy ? 0.03 : 0.5))
            }
        }
    }

    func handle(_ line: String) {
        // the app may get blocked mid-session; checked once a second, not on every mouse move
        if -blockedCheckedAt.timeIntervalSinceNow > 1 { blocked = isBlocked(window: windowID); blockedCheckedAt = Date() }
        guard !blocked else { return }
        guard let m = (try? JSONSerialization.jsonObject(with: Data(line.utf8))) as? [String: Any],
              let t = m["t"] as? String else { log("input \(windowID): bad message \(line.prefix(200))"); return }
        let num = { (k: String) in (m[k] as? NSNumber)?.doubleValue ?? 0 }
        if t != "move" && t != "scroll" { poke() } // clicks and keys are what open and close menus
        WindowStream.wake(window: windowID) // input usually changes the picture: capture at full rate again

        switch t {
        case "focus":
            focus()
        case "move", "down", "up", "scroll":
            // mid-drag, keep the position the drag started at: dragging the title bar moves the window, and
            // following it would move the pointer with it, so the window would run away
            let dragging = buttons != 0 && t != "down"
            // otherwise moves and scrolls (100+ a second) reuse the window's position for up to 50 ms
            let b: CGRect
            if let r = recentBounds, dragging || ((t == "move" || t == "scroll") && -r.at.timeIntervalSinceNow < 0.05) {
                b = r.rect
            } else {
                guard let fresh = windowBounds(windowID) else { return }
                b = fresh
                recentBounds = (fresh, Date())
            }
            // fractions of the window, so the client never needs the window's size or the video's resolution
            let p = CGPoint(x: b.minX + num("x") * b.width, y: b.minY + num("y") * b.height)
            if t == "scroll" {
                let e = CGEvent(scrollWheelEvent2Source: src, units: .pixel, wheelCount: 2,
                                wheel1: Int32(num("dy")), wheel2: Int32(num("dx")), wheel3: 0)
                e?.location = p
                e?.flags = flags
                e?.post(tap: .cghidEventTap)
                return
            }
            // the pill macOS draws over a shared window's traffic lights: show the app's menus there instead
            // of clicking close/minimize/zoom underneath
            if isTopLevel, p.x - b.minX < 90, p.y - b.minY < 44 {
                if t == "down", let pid = windowPID(windowID) {
                    AppMenu.show(pid: pid, at: CGPoint(x: b.minX + 10, y: b.minY + 44))
                }
                return
            }
            let btn = min(Int(num("b")), 2)
            if t == "down" { focus(); buttons |= 1 << btn }
            let type: CGEventType
            switch t {
            case "down": type = [.leftMouseDown, .rightMouseDown, .otherMouseDown][btn]
            case "up": type = [.leftMouseUp, .rightMouseUp, .otherMouseUp][btn]
            default: type = buttons & 1 != 0 ? .leftMouseDragged : buttons & 2 != 0 ? .rightMouseDragged
                : buttons & 4 != 0 ? .otherMouseDragged : .mouseMoved
            }
            let e = CGEvent(mouseEventSource: src, mouseType: type, mouseCursorPosition: p,
                            mouseButton: CGMouseButton(rawValue: UInt32(btn))!)
            e?.setIntegerValueField(.mouseEventClickState, value: Int64(max(1, Int(num("n")))))
            e?.flags = flags
            e?.post(tap: .cghidEventTap)
            if t == "up" { buttons &= ~(1 << btn) }
        case "key" where !keyboardReady(), "text" where !keyboardReady():
            return
        case "key":
            let code = UInt16(num("code")), down = m["down"] as? Bool ?? true
            if let f = Self.modifierFlags[code] { if down { flags.insert(f) } else { flags.remove(f) } }
            let e = CGEvent(keyboardEventSource: src, virtualKey: code, keyDown: down)
            e?.flags = flags
            e?.post(tap: .cghidEventTap)
        case "text":
            for chunk in textChunks(m["s"] as? String ?? "") {
                for down in [true, false] {
                    // the key code matters to apps that handle keys, not text (Space = Quick Look in Messages)
                    let e = CGEvent(keyboardEventSource: src, virtualKey: UInt16(num("code")), keyDown: down)
                    e?.keyboardSetUnicodeString(stringLength: chunk.count, unicodeString: chunk)
                    e?.post(tap: .cghidEventTap)
                }
            }
        case "clipboard":
            Clipboard.write(m)
        case "resize":
            // ask Defi's live state: a window can be left floating (e.g. the agent restarted mid-share)
            if defiAvailable && defiIsTiled(windowID) {
                // Defi tiles windows and would undo an AX resize, so ask Defi to size the column/row instead
                // set-* act on Defi's focused window: never run them unless focusing *this* window worked
                guard defi("focus-window-id", "\(windowID)") != nil else { return }
                defi("set-column-width", "\(Int(num("w")))")
                defi("set-window-height", "\(Int(num("h")))")
                return
            }
            guard let w = axWindow() else { log("input \(windowID): resize: AX window not found"); return }
            var size = CGSize(width: num("w"), height: num("h"))
            // macOS caps a window at the screen space right/below its origin, so slide it over first when needed
            // (all the way to the top-left of the usable area when it is asked to be bigger than the screen)
            if let bounds = windowBounds(windowID), let vis = visibleFrame(containing: bounds) {
                var origin = bounds.origin
                if origin.x + size.width > vis.maxX { origin.x = max(vis.minX, vis.maxX - size.width) }
                if origin.y + size.height > vis.maxY { origin.y = max(vis.minY, vis.maxY - size.height) }
                if origin != bounds.origin, let v = AXValueCreate(.cgPoint, &origin) {
                    AXUIElementSetAttributeValue(w, kAXPositionAttribute as CFString, v)
                }
            }
            if let v = AXValueCreate(.cgSize, &size) {
                let err = AXUIElementSetAttributeValue(w, kAXSizeAttribute as CFString, v)
                if err != .success { log("input \(windowID): resize failed AXError \(err.rawValue)") }
            }
        default:
            log("input \(windowID): unknown type \(t)")
        }
    }

    private func axWindow() -> AXUIElement? { axWindowElement(windowID) }

    /// Defi animates the window into view; a click posted mid-slide would land beside its target.
    private func waitUntilStill() {
        var last = windowBounds(windowID)
        for _ in 0..<40 { // at most ~0.8 s
            usleep(20_000)
            let now = windowBounds(windowID)
            if now == last { return }
            last = now
        }
    }

    /// True when this is the topmost normal window on screen; lets clicks skip the (slow) refocus.
    private func isFrontmost() -> Bool {
        // the app must be the active one too: the top window of the stacking order can belong to an inactive app
        guard isActiveApp() else { return false }
        let infos = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] ?? []
        let top = infos.first { ($0[kCGWindowLayer as String] as? Int) == 0 }
        return (top?[kCGWindowNumber as String] as? NSNumber)?.uint32Value == windowID
    }

    private func isActiveApp() -> Bool {
        windowPID(windowID).map { $0 == NSWorkspace.shared.frontmostApplication?.processIdentifier } ?? false
    }

    /// Keys go to the active app, whatever it is: only post them when that is this window's app.
    private func keyboardReady() -> Bool {
        if isActiveApp() || AppMenu.isOpen { return true } // keys navigate our menu-bar pop-up while it's open
        focus()
        if isActiveApp() { return true }
        log("input \(windowID): dropped a key, its app could not be brought to the front")
        return false
    }

    private func focus() {
        // never while our menu-bar pop-up is open: activating the app would close it
        guard isTopLevel, !AppMenu.isOpen, !isFrontmost(), let pid = windowPID(windowID) else { return }
        // Defi parks windows of other workspaces off-screen; its focus brings the window back where clicks can land
        if defiAvailable, defi("focus-window-id", "\(windowID)") != nil { waitUntilStill() }
        // AX frontmost works from a background agent; NSRunningApplication.activate is subject to cooperative activation
        AXUIElementSetAttributeValue(AXUIElementCreateApplication(pid), kAXFrontmostAttribute as CFString, kCFBooleanTrue)
        if !isActiveApp(), let url = NSRunningApplication(processIdentifier: pid)?.bundleURL {
            // macOS can ignore the AX request; activating like a Dock click is honoured
            let cfg = NSWorkspace.OpenConfiguration()
            cfg.activates = true
            NSWorkspace.shared.openApplication(at: url, configuration: cfg) { _, _ in }
            for _ in 0..<25 where !isActiveApp() { usleep(20_000) } // at most ~0.5 s
        }
        if let w = axWindow() {
            AXUIElementSetAttributeValue(w, kAXMainAttribute as CFString, kCFBooleanTrue)
            AXUIElementPerformAction(w, kAXRaiseAction as CFString)
        }
    }
}
