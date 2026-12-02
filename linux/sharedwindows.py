#!/usr/bin/env python3
"""Show Mac windows as native Linux windows and control them. Talks to the Mac agent (see mac/PROTOCOL.md).

    sharedwindows.py                  list the Mac's windows
    sharedwindows.py Messages 6044    open every window whose id, app or title matches
"""
import json, os, socket, subprocess, sys, threading, time

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gst", "1.0")
from gi.repository import Gdk, GLib, Gst, Gtk

HOST = os.environ.get("SW_SSH_HOST", "mbp")
PORT = 7878
DECODER = os.environ.get("SW_DECODER", "vah265dec")  # hardware decode; SW_DECODER=avdec_h265 for software

# Linux -> Mac modifiers. Ctrl acts as Cmd so Ctrl+C/V/N/W do what you expect, and Super stays free for niri.
MODIFIERS = {
    "Control_L": 55, "Control_R": 54,   # -> Cmd
    "Alt_L": 58, "Alt_R": 61,           # -> Option
    "Shift_L": 56, "Shift_R": 60,       # -> Shift
    "Super_L": 59, "Super_R": 62,       # -> Control
}
SPECIAL = {
    "Return": 36, "KP_Enter": 76, "Tab": 48, "ISO_Left_Tab": 48, "space": 49, "BackSpace": 51, "Escape": 53,
    "Delete": 117, "Home": 115, "End": 119, "Page_Up": 116, "Page_Down": 121,
    "Left": 123, "Right": 124, "Down": 125, "Up": 126,
    "F1": 122, "F2": 120, "F3": 99, "F4": 118, "F5": 96, "F6": 97, "F7": 98, "F8": 100,
    "F9": 101, "F10": 109, "F11": 103, "F12": 111,
}
# US-ANSI positions, used for shortcuts (Cmd+letter); plain typing goes through `text` and ignores layouts.
CHARS = {"a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11, "q": 12,
         "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23,
         "=": 24, "9": 25, "7": 26, "-": 27, "8": 28, "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34,
         "p": 35, "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45, "m": 46,
         ".": 47, "`": 50}


def mac_keycode(keyname, char):
    """Mac virtual keycode for a GDK key name / its lowercase character, or None."""
    return MODIFIERS.get(keyname) or SPECIAL.get(keyname) or (CHARS.get(char) if char else None)


def fit(widget_w, widget_h, video_w, video_h):
    """Scale and offsets of a video letterboxed (contain) into a widget."""
    s = min(widget_w / video_w, widget_h / video_h)
    return s, (widget_w - video_w * s) / 2, (widget_h - video_h * s) / 2


def selftest():
    assert mac_keycode("Control_L", None) == 55 and mac_keycode("Return", None) == 36
    assert mac_keycode("a", "a") == 0 and mac_keycode("n", "n") == 45 and mac_keycode("c", "c") == 8
    assert mac_keycode("v", "v") == 9 and mac_keycode("b", "b") == 11 and mac_keycode("slash", "/") == 44
    assert mac_keycode("grave", "`") == 50 and mac_keycode("q", "q") == 12 and mac_keycode("m", "m") == 46
    assert fit(200, 100, 100, 100) == (1.0, 50.0, 0.0)
    print("selftest ok")


def connect(cmd):
    s = socket.create_connection(("127.0.0.1", PORT))
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    s.sendall(cmd.encode() + b"\n")
    return s


def ensure_tunnel():
    """The agent only listens on the Mac's localhost; reach it through an SSH port forward."""
    for attempt in range(50):
        try:
            socket.create_connection(("127.0.0.1", PORT), timeout=1).close()
            return
        except OSError:
            if attempt == 0:
                subprocess.Popen(["ssh", "-f", "-N", "-L", f"{PORT}:127.0.0.1:{PORT}", HOST])
            time.sleep(0.2)
    sys.exit(f"cannot reach the agent through ssh {HOST}; is SharedWindowsAgent running on the Mac?")


def list_windows():
    s, data = connect("list"), b""
    while chunk := s.recv(65536):
        data += chunk
    return json.loads(data)


class Remote:
    """One Mac window drawn into a Gtk.Picture: its video stream, plus its input connection for the pointer."""

    def __init__(self, wid, scale, points, on_end, on_event=None, content_fit=Gtk.ContentFit.CONTAIN, parent_id=None):
        self.wid, self.scale, self.points = wid, scale, points  # points: Mac size until the first frame says otherwise
        self.closed = False
        self.pipeline = Gst.parse_launch(
            "appsrc name=src is-live=true do-timestamp=true format=time "
            "caps=video/x-h265,stream-format=byte-stream,alignment=none "
            f"! h265parse ! {DECODER} ! videoconvert ! gtk4paintablesink name=sink sync=false")
        self.src = self.pipeline.get_by_name("src")
        self.picture = Gtk.Picture(paintable=self.pipeline.get_by_name("sink").props.paintable,
                                   content_fit=content_fit, can_shrink=True, hexpand=True, vexpand=True)
        self.picture.set_cursor(Gdk.Cursor.new_from_name("default"))
        self.pipeline.set_state(Gst.State.PLAYING)
        # popups (parent_id set) are video only: their clicks go through the parent window's input
        self.input = connect(f"input {wid}") if parent_id is None else None
        self.stream = connect(f"stream {wid} {parent_id}" if parent_id else f"stream {wid}")
        threading.Thread(target=self.pump_video, args=(on_end,), daemon=True).start()
        if on_event:
            threading.Thread(target=self.pump_events, args=(on_event,), daemon=True).start()

        self.last_pointer = (0, 0)
        click = Gtk.GestureClick(button=0)
        click.connect("pressed", lambda g, n, x, y: self.mouse("down", g, n, x, y))
        click.connect("released", lambda g, n, x, y: self.mouse("up", g, n, x, y))
        self.picture.add_controller(click)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", lambda c, x, y: self.send(t="move", **self.to_mac(x, y)))
        self.picture.add_controller(motion)
        scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.BOTH_AXES)
        scroll.connect("scroll", self.on_scroll)
        self.picture.add_controller(scroll)

    def pump_video(self, on_end):
        while True:
            try:
                data = self.stream.recv(1 << 20)
            except OSError:
                data = b""
            if not data:
                break
            self.src.emit("push-buffer", Gst.Buffer.new_wrapped(data))
        if not self.closed:
            GLib.idle_add(on_end)  # the Mac window closed (or the agent went away)

    def pump_events(self, on_event):
        try:
            for line in self.input.makefile("rb"):
                GLib.idle_add(on_event, json.loads(line))
        except (OSError, ValueError):
            pass

    def send(self, **msg):
        if not self.input:
            return
        try:
            self.input.sendall(json.dumps(msg).encode() + b"\n")
        except OSError:
            pass

    def layout(self):
        """(scale, x offset, y offset) mapping Mac points to picture coordinates."""
        p = self.picture.get_paintable()
        if p.get_intrinsic_width() > 0:
            self.points = (p.get_intrinsic_width() / self.scale, p.get_intrinsic_height() / self.scale)
        return fit(self.picture.get_width() or 1, self.picture.get_height() or 1, *self.points)

    def to_mac(self, x, y):
        s, ox, oy = self.layout()
        self.last_pointer = (x, y)
        return {"x": round((x - ox) / s, 1), "y": round((y - oy) / s, 1)}

    def mouse(self, kind, gesture, n, x, y):
        if self.picture.get_focusable():
            self.picture.grab_focus()
        b = {1: 0, 3: 1}.get(gesture.get_current_button(), 2)
        self.send(t=kind, b=b, n=n, **self.to_mac(x, y))

    def on_scroll(self, ctl, dx, dy):
        k = 1 if ctl.get_unit() == Gdk.ScrollUnit.SURFACE else 40  # touchpad pixels vs wheel notches
        self.send(t="scroll", dx=round(-dx * k), dy=round(-dy * k), **self.to_mac(*self.last_pointer))
        return True

    def close(self):
        if self.closed:
            return
        self.closed = True
        for s in filter(None, (self.input, self.stream)):
            try:
                s.shutdown(socket.SHUT_RDWR)
                s.close()
            except OSError:
                pass
        self.pipeline.set_state(Gst.State.NULL)


class Popup:
    """The part of a Mac menu/dropdown/popover that lies over its window, drawn on top of the window's video.

    It is click-through: a click at that spot goes to the window, and on the Mac the menu is on top there.
    shortcut: anything reaching past the window's edge is cut off; Wayland popups could show it, but GTK/niri
    reposition them, which misplaced submenus.
    """

    def __init__(self, parent, ev):
        self.parent = parent
        self.remote = Remote(ev["id"], parent.remote.scale, (ev["w"], ev["h"]), lambda: None,
                             content_fit=Gtk.ContentFit.FILL, parent_id=parent.info["id"])
        pic = self.remote.picture
        pic.set_can_target(False)
        pic.set_halign(Gtk.Align.START)
        pic.set_valign(Gtk.Align.START)
        pic.set_hexpand(False)
        pic.set_vexpand(False)
        pic.set_visible(False)  # until the first frame: an empty popup would flash black
        self.first_frame = pic.get_paintable().connect("invalidate-size", lambda *_: pic.set_visible(True))
        parent.overlay.add_overlay(pic)
        self.place(ev)

    def place(self, ev):
        self.remote.points = (ev["w"], ev["h"])
        s, ox, oy = self.parent.remote.layout()
        pic = self.remote.picture
        w, h = max(1, round(ev["w"] * s)), max(1, round(ev["h"] * s))
        pic.set_size_request(w, h)
        pic.set_margin_start(max(0, round(ox + ev["x"] * s)))
        pic.set_margin_top(max(0, round(oy + ev["y"] * s)))

    def close(self):
        self.remote.close()
        self.parent.overlay.remove_overlay(self.remote.picture)


class RemoteWindow(Gtk.ApplicationWindow):
    def __init__(self, app, info):
        super().__init__(application=app, title=f"{info['app']} — {info['title']}".rstrip(" —"))
        self.info = info
        self.set_default_size(int(info["w"]), int(info["h"]))
        self.held_mods = set()
        self.sent_size = self.seen_size = None
        self.popups = {}

        self.remote = Remote(info["id"], info.get("scale", 2), (info["w"], info["h"]), self.close, self.on_event)
        self.picture = self.remote.picture
        self.picture.set_focusable(True)
        self.overlay = Gtk.Overlay(child=self.picture)  # popups (menus) are drawn on top of the window here
        self.set_child(self.overlay)

        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)  # before GTK's Tab/focus keys
        keys.connect("key-pressed", lambda c, kv, code, st: self.key(kv, True))
        keys.connect("key-released", lambda c, kv, code, st: self.key(kv, False))
        self.add_controller(keys)

        self.connect("notify::is-active", self.on_active)
        self.connect("close-request", self.on_close)
        GLib.timeout_add(250, self.track_size)

    def send(self, **msg):
        self.remote.send(**msg)

    def on_event(self, ev):
        if ev.get("t") == "popup":
            if ev["id"] in self.popups:
                self.popups[ev["id"]].place(ev)
            else:
                self.popups[ev["id"]] = Popup(self, ev)
        elif ev.get("t") == "popup_closed" and (p := self.popups.pop(ev["id"], None)):
            p.close()
        return GLib.SOURCE_REMOVE

    def key(self, keyval, down):
        name = Gdk.keyval_name(keyval) or ""
        ch = chr(Gdk.keyval_to_unicode(keyval)) if Gdk.keyval_to_unicode(keyval) else ""
        if name in MODIFIERS:
            (self.held_mods.add if down else self.held_mods.discard)(name)
            self.send(t="key", code=MODIFIERS[name], down=down)
            return True
        shortcut = self.held_mods - {"Shift_L", "Shift_R"}
        if ch and ch.isprintable() and not shortcut:
            if down:
                self.send(t="text", s=ch)  # layout-independent typing, accents and all
            return True
        code = mac_keycode(name, chr(Gdk.keyval_to_unicode(Gdk.keyval_to_lower(keyval))) if ch else None)
        if code is not None:
            self.send(t="key", code=code, down=down)
        return True

    def release_mods(self):
        """Never leave Cmd/Shift stuck down on the Mac when this window loses focus."""
        for name in list(self.held_mods):
            self.send(t="key", code=MODIFIERS[name], down=False)
        self.held_mods.clear()

    def on_active(self, *_):
        if self.is_active():
            self.send(t="focus")
            self.picture.grab_focus()
        else:
            self.release_mods()

    # --- size: make the Mac window match this one, so the video is pixel-exact ---
    def track_size(self):
        size = (self.picture.get_width(), self.picture.get_height())
        # send once the size has held still for a tick, so a drag-resize sends one request, not dozens
        if size[0] > 0 and size == self.seen_size and size != self.sent_size:
            self.sent_size = size
            # one video pixel per screen pixel: Mac points = our device pixels / the Mac display's backing scale
            k = self.get_surface().get_scale() / self.remote.scale
            self.send(t="resize", w=round(size[0] * k), h=round(size[1] * k))
        self.seen_size = size
        return GLib.SOURCE_CONTINUE

    def on_close(self, *_):
        self.release_mods()
        for p in self.popups.values():
            p.close()
        self.popups.clear()
        self.remote.close()
        return False



def main():
    if "--selftest" in sys.argv:
        return selftest()
    ensure_tunnel()
    wins = [w for w in list_windows() if w["onscreen"] or len(sys.argv) > 1]
    if len(sys.argv) == 1:
        for w in wins:
            print(f"{w['id']:>7}  {w['app']:<20} {w['title'][:60]}")
        return
    terms = [a.lower() for a in sys.argv[1:]]
    picked = [w for w in wins if any(t == str(w["id"]) or t in w["app"].lower() or t in w["title"].lower() for t in terms)]
    if not picked:
        sys.exit("no matching Mac window; run without arguments to list them")

    Gst.init(None)
    app = Gtk.Application(application_id=None)

    def activate(a):
        for w in picked:
            RemoteWindow(a, w).present()
    app.connect("activate", activate)
    app.run([])


if __name__ == "__main__":
    main()
