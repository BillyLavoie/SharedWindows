import Foundation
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
        c.write(Data("error: expected `list`, `stream <id>` or `input <id>`\n".utf8))
    }
}

func windowInfo(_ id: CGWindowID) -> [String: Any]? {
    (CGWindowListCopyWindowInfo([.optionIncludingWindow], id) as? [[String: Any]])?.first
}

/// Global top-left-origin coordinates, the same space CGEvent uses.
func windowBounds(_ id: CGWindowID) -> CGRect? {
    guard let b = windowInfo(id)?[kCGWindowBounds as String] else { return nil }
    return CGRect(dictionaryRepresentation: b as! CFDictionary)
}

/// The part of a popup (menu) that lies over its parent window, in global coordinates.
func popupRect(_ popup: CGWindowID, over parent: CGWindowID?) -> CGRect? {
    guard let b = windowBounds(popup) else { return nil }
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
            "scale": backingScale(b),
        ]
    }
    let data = (try? JSONSerialization.data(withJSONObject: wins)) ?? Data("[]".utf8)
    return String(decoding: data, as: UTF8.self)
}
