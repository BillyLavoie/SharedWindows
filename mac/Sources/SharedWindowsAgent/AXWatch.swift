import ApplicationServices

/// Calls `onEvent` when an app opens or closes windows and menus, or when its shared window moves or resizes.
/// Accessibility notifications need a run loop, so they arrive on a thread of their own.
final class AXWatch {
    private let onEvent: () -> Void
    private var loop: CFRunLoop?
    private var stopped = false

    init(pid: pid_t, window: AXUIElement?, onEvent: @escaping () -> Void) {
        self.onEvent = onEvent
        let ready = DispatchSemaphore(value: 0)
        Thread.detachNewThread { [self] in // holds self until the run loop ends, so the refcon below stays valid
            var observer: AXObserver?
            let callback: AXObserverCallback = { _, _, _, refcon in
                Unmanaged<AXWatch>.fromOpaque(refcon!).takeUnretainedValue().onEvent()
            }
            guard AXObserverCreate(pid, callback, &observer) == .success, let observer else {
                log("pid \(pid): no Accessibility notifications, relying on the slow check"); ready.signal(); return
            }
            let me = Unmanaged.passUnretained(self).toOpaque()
            let app = AXUIElementCreateApplication(pid)
            for n in [kAXWindowCreatedNotification, kAXFocusedWindowChangedNotification, kAXMenuOpenedNotification,
                      kAXMenuClosedNotification, kAXFocusedUIElementChangedNotification] {
                AXObserverAddNotification(observer, app, n as CFString, me)
            }
            if let window { // popups are placed relative to it
                for n in [kAXMovedNotification, kAXResizedNotification] { AXObserverAddNotification(observer, window, n as CFString, me) }
            }
            CFRunLoopAddSource(CFRunLoopGetCurrent(), AXObserverGetRunLoopSource(observer), .defaultMode)
            loop = CFRunLoopGetCurrent()
            ready.signal()
            // in slices, so a stop() that lands before the run loop starts still ends it
            while !stopped { CFRunLoopRunInMode(.defaultMode, 1, false) }
        }
        ready.wait()
    }

    func stop() {
        stopped = true
        if let loop { CFRunLoopStop(loop) }
    }
}
