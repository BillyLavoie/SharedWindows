import AppKit
import CoreGraphics

func startServer(port: UInt16) {
    let fd = socket(AF_INET, SOCK_STREAM, 0)
    var yes: Int32 = 1
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, socklen_t(MemoryLayout<Int32>.size))
    var addr = sockaddr_in()
    addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
    addr.sin_family = sa_family_t(AF_INET)
    addr.sin_port = port.bigEndian
    // localhost only: this port streams windows and injects input, so it is reached through `ssh -L`, never the LAN
    addr.sin_addr.s_addr = inet_addr("127.0.0.1")
    let bound = withUnsafePointer(to: &addr) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size)) }
    }
    guard fd >= 0, bound == 0, listen(fd, 16) == 0 else { log("bind/listen failed errno=\(errno)"); exit(1) }
    log("listening on 127.0.0.1:\(port)")
    Thread.detachNewThread {
        while true {
            let c = accept(fd, nil, nil)
            if c < 0 { continue }
            var one: Int32 = 1
            setsockopt(c, SOL_SOCKET, SO_NOSIGPIPE, &one, socklen_t(MemoryLayout<Int32>.size))
            setsockopt(c, IPPROTO_TCP, TCP_NODELAY, &one, socklen_t(MemoryLayout<Int32>.size))
            Thread.detachNewThread { handle(Conn(fd: c)) }
        }
    }
}

final class Conn {
    let fd: Int32
    private var buf = [UInt8]()
    private let lock = NSLock()
    private var isClosed = false

    init(fd: Int32) { self.fd = fd }

    func readLine() -> String? {
        while true {
            if let i = buf.firstIndex(of: 10) {
                let line = String(decoding: buf[..<i], as: UTF8.self)
                buf.removeSubrange(...i)
                return line
            }
            var tmp = [UInt8](repeating: 0, count: 4096)
            let n = read(fd, &tmp, tmp.count)
            if n <= 0 { return nil }
            buf += tmp[..<n]
        }
    }

    @discardableResult
    func write(_ data: Data) -> Bool {
        lock.lock(); defer { lock.unlock() }
        if isClosed { return false }
        return data.withUnsafeBytes { p -> Bool in
            var off = 0
            while off < p.count {
                let n = Darwin.write(fd, p.baseAddress! + off, p.count - off)
                if n <= 0 { return false }
                off += n
            }
            return true
        }
    }

    /// Wakes any blocked readLine(); safe to call from any thread, any number of times.
    func shutdown() { Darwin.shutdown(fd, SHUT_RDWR) }

    func close() {
        lock.lock(); defer { lock.unlock() }
        if !isClosed { isClosed = true; Darwin.close(fd) }
    }
}

func handle(_ c: Conn) {
    defer { c.close() }
    guard let first = c.readLine() else { return }
    let parts = first.split(separator: " ")
    let id = parts.count >= 2 ? CGWindowID(parts[1]) : nil
    let parent = parts.count >= 3 ? CGWindowID(parts[2]) : nil
    switch (parts.first, id) {
    case ("list", _):
        c.write(Data((listWindowsJSON() + "\n").utf8))
    case ("icon", _) where first.count > 5:
        let name = String(first.dropFirst(5))
        if let png = appIconPNG(name) { c.write(png) } else { c.write(Data("error: no Mac app named \(name)\n".utf8)) }
    case ("apps", _):
        c.write(Data((appsJSON() + "\n").utf8))
    case ("quit", _) where first.count > 5:
        // a polite quit, like Cmd+Q: the app may ask to save documents first
        let name = String(first.dropFirst(5))
        let apps = NSWorkspace.shared.runningApplications.filter {
            $0.activationPolicy == .regular && $0.localizedName?.lowercased() == name.lowercased()
        }
        apps.forEach { $0.terminate() }
        c.write(Data((apps.isEmpty ? "error: \(name) is not running\n" : "ok\n").utf8))
    case ("open", _) where first.count > 5:
        // launch (or, if running, reopen the main window of) an app by name, like `open -a Messages`
        let name = String(first.dropFirst(5))
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/open")
        p.arguments = ["-a", name] // argument array, no shell: the name is never interpreted
        do { try p.run(); p.waitUntilExit() } catch { log("open \(name): \(error)") }
        c.write(Data((p.terminationStatus == 0 ? "ok\n" : "error: no Mac app named \(name)\n").utf8))
    case ("stream", let id?):
        let s = WindowStream(windowID: id, parentID: parent, conn: c)
        s.start()
        while c.readLine() != nil {} // block until the client hangs up (or the stream shuts us down)
        s.stop()
    case ("input", let id?):
        let target = InputTarget(windowID: id)
        target.watchPopups(conn: c)
        while let line = c.readLine() { target.handle(line) }
        target.done = true
    default:
        c.write(Data("error: expected `list`, `apps`, `open <app>`, `quit <app>`, `icon <app>`, `stream <id>` or `input <id>`\n".utf8))
    }
}

let appDirs = ["/Applications", "/Applications/Utilities", "/System/Applications", "/System/Applications/Utilities",
               FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Applications").path]

/// Installed apps (by the name `open -a` takes) and whether each is running, for the client's app search.
func appsJSON() -> String {
    let running = Set(NSWorkspace.shared.runningApplications.filter { $0.activationPolicy == .regular }
        .compactMap { $0.localizedName })
    var names = running
    for dir in appDirs {
        for f in (try? FileManager.default.contentsOfDirectory(atPath: dir)) ?? [] where f.hasSuffix(".app") {
            names.insert(String(f.dropLast(4)))
        }
    }
    let apps = names.sorted { $0.lowercased() < $1.lowercased() }.map { ["name": $0, "running": running.contains($0)] }
    return String(decoding: (try? JSONSerialization.data(withJSONObject: apps)) ?? Data("[]".utf8), as: UTF8.self)
}

/// The app's icon as a 256x256 PNG. Finds the app by its display name, running or installed.
func appIconPNG(_ name: String) -> Data? {
    let running = NSWorkspace.shared.runningApplications.first { $0.localizedName?.lowercased() == name.lowercased() }
    let fm = FileManager.default
    guard let path = running?.bundleURL?.path
            ?? appDirs.map({ "\($0)/\(name).app" }).first(where: { fm.fileExists(atPath: $0) }) else { return nil }
    let icon = NSWorkspace.shared.icon(forFile: path)
    guard let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: 256, pixelsHigh: 256, bitsPerSample: 8,
                                     samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB,
                                     bytesPerRow: 0, bitsPerPixel: 0) else { return nil }
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
    icon.draw(in: NSRect(x: 0, y: 0, width: 256, height: 256))
    NSGraphicsContext.restoreGraphicsState()
    return rep.representation(using: .png, properties: [:])
}

func windowInfo(_ id: CGWindowID) -> [String: Any]? {
    (CGWindowListCopyWindowInfo([.optionIncludingWindow], id) as? [[String: Any]])?.first
}

/// Global top-left-origin coordinates, the same space CGEvent uses.
func windowBounds(_ id: CGWindowID) -> CGRect? {
    guard let b = windowInfo(id)?[kCGWindowBounds as String] else { return nil }
    return CGRect(dictionaryRepresentation: b as! CFDictionary)
}

/// The visible menu inside a popup window, whose bounds carry wide transparent shadow margins; nil if not a menu.
func menuFrame(_ popup: CGWindowID, _ b: CGRect) -> CGRect? {
    guard let pid = windowPID(popup) else { return nil }
    var hit: AXUIElement?
    guard AXUIElementCopyElementAtPosition(AXUIElementCreateApplication(pid), Float(b.midX), Float(b.midY), &hit) == .success,
          var e = hit else { return nil }
    for _ in 0..<8 { // from the item under the popup's center up to its AXMenu
        var role: CFTypeRef?
        AXUIElementCopyAttributeValue(e, kAXRoleAttribute as CFString, &role)
        if (role as? String) == kAXMenuRole {
            var pos: CFTypeRef?, size: CFTypeRef?
            guard AXUIElementCopyAttributeValue(e, kAXPositionAttribute as CFString, &pos) == .success,
                  AXUIElementCopyAttributeValue(e, kAXSizeAttribute as CFString, &size) == .success else { return nil }
            var p = CGPoint.zero, s = CGSize.zero
            AXValueGetValue(pos as! AXValue, .cgPoint, &p)
            AXValueGetValue(size as! AXValue, .cgSize, &s)
            return CGRect(origin: p, size: s)
        }
        var parent: CFTypeRef?
        guard AXUIElementCopyAttributeValue(e, kAXParentAttribute as CFString, &parent) == .success, let next = parent
        else { return nil }
        e = next as! AXUIElement
    }
    return nil
}

/// The part of a popup (menu) that lies over its parent window, in global coordinates. For menus, only the
/// menu itself: its margins would show the window beneath from a second, out-of-sync stream (e.g. animated backgrounds).
func popupRect(_ popup: CGWindowID, over parent: CGWindowID?) -> CGRect? {
    guard var b = windowBounds(popup) else { return nil }
    if let m = menuFrame(popup, b) { b = b.intersection(m) }
    guard let parent else { return b }
    guard let p = windowBounds(parent) else { return nil }
    let r = b.intersection(p)
    return r.width > 1 && r.height > 1 ? r : nil
}

func windowLayer(_ id: CGWindowID) -> Int? {
    (windowInfo(id)?[kCGWindowLayer as String] as? NSNumber)?.intValue
}

func windowPID(_ id: CGWindowID) -> pid_t? {
    (windowInfo(id)?[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value
}

/// Pixels per point of the display under the window's center (2 on Retina); 2 if it is off every display.
func backingScale(_ b: CGRect) -> CGFloat {
    var d: CGDirectDisplayID = 0
    var n: UInt32 = 0
    CGGetDisplaysWithPoint(CGPoint(x: b.midX, y: b.midY), 1, &d, &n)
    guard n > 0, let m = CGDisplayCopyDisplayMode(d), m.width > 0 else { return 2 }
    return CGFloat(m.pixelWidth) / CGFloat(m.width)
}

func listWindowsJSON() -> String {
    let infos = CGWindowListCopyWindowInfo([.optionAll, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] ?? []
    let wins: [[String: Any]] = infos.compactMap { w in
        guard (w[kCGWindowLayer as String] as? Int) == 0,
              let bd = w[kCGWindowBounds as String],
              let b = CGRect(dictionaryRepresentation: bd as! CFDictionary),
              b.width > 1, b.height > 1 else { return nil }
        return [
            "id": w[kCGWindowNumber as String] ?? 0,
            "pid": w[kCGWindowOwnerPID as String] ?? 0,
            "app": w[kCGWindowOwnerName as String] ?? "",
            "title": w[kCGWindowName as String] ?? "",
            "x": b.minX, "y": b.minY, "w": b.width, "h": b.height,
            "onscreen": w[kCGWindowIsOnscreen as String] as? Bool ?? false,
            // false for helper processes (AutoFill, save panels, ...) that have windows but no Dock icon
            "regular": (w[kCGWindowOwnerPID as String] as? NSNumber).flatMap {
                NSRunningApplication(processIdentifier: $0.int32Value)?.activationPolicy == .regular } ?? false,
            "scale": backingScale(b),
        ]
    }
    let data = (try? JSONSerialization.data(withJSONObject: wins)) ?? Data("[]".utf8)
    return String(decoding: data, as: UTF8.self)
}
