#!/usr/bin/env python3
"""Show Mac windows as native Linux windows and control them. Talks to the Mac agent (see mac/PROTOCOL.md).

    sharedwindows.py                    pick Mac windows from a list
    sharedwindows.py --app Messages     open the app's windows; launch it on the Mac first if it has none
    sharedwindows.py --install Messages add "Messages (Mac)" to the Linux app launcher (runs --app Messages)
    sharedwindows.py --list             print the Mac's windows
    sharedwindows.py Messages 6044      open every window whose id, app or title matches
"""
import base64, hashlib, json, os, re, shutil, socket, subprocess, sys, threading, time

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gst", "1.0")
from gi.repository import Gdk, GLib, Gst, Gtk, Pango

HOST = os.environ.get("SW_SSH_HOST", "mbp")
PORT = 7878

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
         ".": 47, "`": 50, " ": 49}


def mac_keycode(keyname, char):
    """Mac virtual keycode for a GDK key name / its lowercase character, or None."""
    return MODIFIERS.get(keyname) or SPECIAL.get(keyname) or (CHARS.get(char) if char else None)


def fit(widget_w, widget_h, video_w, video_h):
    """Scale and offsets of a video letterboxed (contain) into a widget."""
    s = min(widget_w / video_w, widget_h / video_h)
    return s, (widget_w - video_w * s) / 2, (widget_h - video_h * s) / 2


def stream_codec(data):
    """"h264" or "h265" from the stream's first NAL unit (the agent starts every stream with its parameter
    sets), or None if more data is needed."""
    i = data.find(b"\x00\x00\x01")
    if i < 0 or i + 3 >= len(data):
        return None
    nal = data[i + 3]
    return "h264" if nal & 0x1F == 7 else "h265" if (nal >> 1) & 0x3F == 32 else None  # SPS / VPS


def decoder_for(codec):
    """$SW_DECODER, else the first installed of: VA-API hardware, software (libav), whatever decodebin finds."""
    if os.environ.get("SW_DECODER"):
        return os.environ["SW_DECODER"]
    return next((d for d in (f"va{codec}dec", f"avdec_{codec}") if Gst.ElementFactory.find(d)), "decodebin")


def selftest():
    assert stream_codec(b"\x00\x00\x00\x01\x67\x64") == "h264" and stream_codec(b"\x00\x00\x00\x01\x40\x01") == "h265"
    assert stream_codec(b"\x00\x00") is None
    assert mac_keycode("Control_L", None) == 55 and mac_keycode("Return", None) == 36
    assert mac_keycode("a", "a") == 0 and mac_keycode("n", "n") == 45 and mac_keycode("c", "c") == 8
    assert mac_keycode("v", "v") == 9 and mac_keycode("b", "b") == 11 and mac_keycode("slash", "/") == 44
    assert CHARS.get(" ") == 49 and CHARS.get("J".lower()) == 38
    assert mac_keycode("grave", "`") == 50 and mac_keycode("q", "q") == 12 and mac_keycode("m", "m") == 46
    assert fit(200, 100, 100, 100) == (1.0, 50.0, 0.0)
    assert app_id("Visual Studio Code") == "sharedwindows.visual_studio_code" and app_id("1Password") == "sharedwindows._1password"
    assert not is_real_window({"regular": False, "w": 800, "h": 600, "onscreen": True})
    assert is_real_window({"w": 800, "h": 600, "onscreen": True})
    assert same_app("BambuStudio", "Bambu Studio") and not same_app("Mail", "Messages")
    assert clip_digest({"text/html": "x"}, []) != clip_digest({"text/plain;charset=utf-8": "x"}, [])
    assert desktop_quote('a "b" $c') == '"a \\"b\\" \\$c"' and slug("Visual Studio Code") == "visual-studio-code"
    assert [w["id"] for w in app_windows("messages", [
        {"id": 1, "app": "Messages", "w": 800, "h": 600, "onscreen": True},
        {"id": 2, "app": "Messages", "w": 20, "h": 20, "onscreen": True},     # helper window: too small
        {"id": 3, "app": "Messages", "w": 800, "h": 600, "onscreen": False},  # off-screen: not usable
        {"id": 4, "app": "Mail", "w": 800, "h": 600, "onscreen": True}])] == [1]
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


def is_real_window(w):
    # skips helper processes (AutoFill, save panels: no Dock icon), apps' tiny utility windows, and off-screen
    # windows: mostly invisible untitled windows apps keep around, otherwise minimized/other-Space ones that
    # can't stream until they are back on screen
    return w.get("regular", True) and w["onscreen"] and w["w"] >= 100 and w["h"] >= 60


def same_app(a, b):
    """Names compared without case, spaces or punctuation: an app's file name and the name it runs under
    can differ ("BambuStudio" vs "Bambu Studio"), and launcher entries may hold either."""
    return re.sub(r"\W", "", a.lower()) == re.sub(r"\W", "", b.lower())


def app_windows(name, wins):
    """An app's usable windows; none means find_or_launch asks the Mac to (re)open the app."""
    return [w for w in wins if same_app(w["app"], name) and is_real_window(w)]


def find_or_launch(name):
    wins = app_windows(name, list_windows())
    if wins:
        return wins
    reply = connect(f"open {name}").recv(4096).decode().strip()
    if reply != "ok":
        raise RuntimeError(reply)
    for _ in range(300):  # big apps (e.g. Bambu Studio) can take a while to show their first window
        time.sleep(0.2)
        if wins := app_windows(name, list_windows()):
            return wins
    raise RuntimeError(f"{name} opened on the Mac but showed no window within a minute")


def slug(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def app_id(name):
    """GApplication id for an app's launcher: one running instance per Mac app, also the Wayland app_id."""
    s = slug(name).replace("-", "_")
    return f"sharedwindows.{'_' if s[:1].isdigit() else ''}{s or 'app'}"


def desktop_quote(arg):
    """Quote one Exec= argument per the Desktop Entry spec."""
    return '"' + re.sub(r'(["`$\\])', r"\\\1", arg) + '"'


def icon_png(name):
    """The Mac app's icon as PNG bytes, or None if the Mac doesn't know the app."""
    s, data = connect(f"icon {name}"), b""
    while chunk := s.recv(65536):
        data += chunk
    return data if data.startswith(b"\x89PNG") else None


def fetch_icon(name):
    """Saves the Mac app's icon and returns its icon name, or None if the Mac doesn't know the app."""
    data = icon_png(name)
    if not data:
        print(f"no icon for {name}")
        return None
    # in the user's icon theme, used by name: many launchers (e.g. Quickshell-based ones) ignore Icon= file paths
    path = os.path.expanduser(f"~/.local/share/icons/hicolor/256x256/apps/{app_id(name)}.png")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return app_id(name)


def list_apps():
    s, data = connect("apps"), b""
    while chunk := s.recv(65536):
        data += chunk
    return json.loads(data)


def launch_app(name):
    """Opens an app the way its launcher entry does: one instance per app, launched on the Mac if needed."""
    subprocess.Popen([sys.executable, os.path.abspath(__file__), "--app", name])


def pinned_apps():
    """Apps pinned to the launcher: the ones with a SharedWindows launcher entry."""
    d, names = os.path.expanduser("~/.local/share/applications"), []
    for f in sorted(os.listdir(d) if os.path.isdir(d) else []):
        if f.startswith("sharedwindows.") and f.endswith(".desktop"):
            kf = GLib.KeyFile()
            try:
                kf.load_from_file(os.path.join(d, f), GLib.KeyFileFlags.NONE)
                names.append(kf.get_string("Desktop Entry", "X-SharedWindows-App"))
            except GLib.Error:
                pass  # not ours or from an older version without the key
    return names


def uninstall_shortcut(name):
    for path in (shortcut_path(name), os.path.expanduser(f"~/.local/share/icons/hicolor/256x256/apps/{app_id(name)}.png")):
        if os.path.exists(path):
            os.remove(path)


def shortcut_path(name):
    return os.path.expanduser(f"~/.local/share/applications/{app_id(name)}.desktop")


def install_shortcut(name):
    ensure_tunnel()
    icon = fetch_icon(name) or "computer"
    path = shortcut_path(name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    exec_line = " ".join(map(desktop_quote, [sys.executable, os.path.abspath(__file__), "--app", name]))
    with open(path, "w") as f:
        f.write("[Desktop Entry]\nType=Application\n"
                f"Name={name} (Mac)\nComment={name} from the Mac, via SharedWindows\n"
                f"Exec={exec_line}\nIcon={icon}\nTerminal=false\n"
                f"StartupWMClass={app_id(name)}\nX-SharedWindows-App={name}\n")
    print(f"installed {path}")


class Picker(Gtk.ApplicationWindow):
    """The Mac's windows (click one to open it here), installed apps to launch (type to search), per-app
    pin/quit buttons, and a bar of pinned apps at the bottom. Stays open to pick more."""

    def __init__(self, app):
        super().__init__(application=app, title="Mac windows", default_width=560, default_height=640)
        header = Gtk.HeaderBar()
        refresh = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Refresh")
        refresh.connect("clicked", lambda *_: self.refresh())
        header.pack_start(refresh)
        self.set_titlebar(header)

        self.search = Gtk.SearchEntry(placeholder_text="Filter windows, or type to find an app to launch",
                                      margin_start=8, margin_end=8, margin_top=8, margin_bottom=8)
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE, activate_on_single_click=True)
        self.list.set_filter_func(self.matches)
        self.list.connect("row-activated", lambda lb, row: RemoteWindow(app, row.win).present() if row.win
                          else launch_app(row.app))
        self.search.connect("search-changed", lambda *_: self.list.invalidate_filter())
        self.search.connect("activate", lambda *_: self.open_first())
        self.pinned = Gtk.Box(spacing=6, margin_start=8, margin_end=8, margin_top=6, margin_bottom=6)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(self.search)
        box.append(Gtk.ScrolledWindow(child=self.list, vexpand=True))
        box.append(Gtk.Separator())
        box.append(Gtk.ScrolledWindow(child=self.pinned, vscrollbar_policy=Gtk.PolicyType.NEVER))
        self.set_child(box)
        self.icons = {}         # app name -> Gdk.Texture, kept across refreshes
        self.icon_widgets = {}  # app name -> Gtk.Images waiting for / showing that icon
        self.refresh()

    def refresh(self):
        self.list.remove_all()
        self.icon_widgets.clear()
        wins = sorted((w for w in list_windows() if is_real_window(w)), key=lambda w: (w["app"].lower(), w["title"]))
        with_windows = {w["app"] for w in wins}
        for w in wins:
            self.add_row(w["app"], w, f"<b>{GLib.markup_escape_text(w['app'])}</b>  {GLib.markup_escape_text(w['title'])}"
, running=True)
        for a in list_apps():  # shown only while searching: launching an app that has no window open
            if a["name"] not in with_windows:
                self.add_row(a["name"], None, f"<b>{GLib.markup_escape_text(a['name'])}</b>  <i>"
                             + ("open a window" if a["running"] else "launch") + "</i>", running=a["running"])

        while child := self.pinned.get_first_child():
            self.pinned.remove(child)
        for name in pinned_apps():
            b = Gtk.Button(child=self.icon_for(name, 40), tooltip_text=f"{name} (Mac)", css_classes=["flat"])
            b.connect("clicked", lambda _b, n=name: launch_app(n))
            self.pinned.append(b)
        self.pinned.get_parent().get_parent().set_visible(self.pinned.get_first_child() is not None)

    def add_row(self, app, win, markup, running):
        label = Gtk.Label(xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        label.set_markup(markup)
        row_box = Gtk.Box(spacing=10, margin_start=10, margin_end=12, margin_top=4, margin_bottom=4)
        row_box.append(self.icon_for(app, 32, load=win is not None))  # app rows load theirs once visible
        row_box.append(label)
        row_box.append(self.pin_button(app))
        if running:
            quit_ = Gtk.Button(icon_name="application-exit-symbolic", tooltip_text=f"Quit {app} on the Mac",
                               valign=Gtk.Align.CENTER, css_classes=["flat"])
            quit_.connect("clicked", lambda *_: self.quit_app(app))
            row_box.append(quit_)
        row = Gtk.ListBoxRow(child=row_box)
        row.win, row.app = win, app
        self.list.append(row)

    def icon_for(self, app, size, load=True):
        img = Gtk.Image(pixel_size=size, icon_name="application-x-executable")
        self.icon_widgets.setdefault(app, []).append(img)
        if app in self.icons:
            img.set_from_paintable(self.icons[app])
        elif load:
            self.want_icon(app)
        return img

    def want_icon(self, app):
        if app not in self.icons:
            self.icons[app] = None  # requested; a background fetch fills it in without blocking the list
            threading.Thread(target=lambda: (png := icon_png(app)) and GLib.idle_add(
                self.set_icon, app, Gdk.Texture.new_from_bytes(GLib.Bytes.new(png))), daemon=True).start()

    def set_icon(self, app, texture):
        self.icons[app] = texture
        for img in self.icon_widgets.get(app, []):
            img.set_from_paintable(texture)

    def pin_button(self, app):
        """Pins/unpins the app: pinned apps get a launcher entry ("<app> (Mac)") and a spot in the bottom bar."""
        pinned = os.path.exists(shortcut_path(app))
        button = Gtk.Button(icon_name="starred-symbolic" if pinned else "non-starred-symbolic", valign=Gtk.Align.CENTER,
                            css_classes=["flat"], tooltip_text=f"Unpin {app}" if pinned else
                            f"Pin {app}: add it to the bottom bar and the app launcher")
        button.connect("clicked", lambda *_: (uninstall_shortcut(app) if pinned else install_shortcut(app),
                                              self.refresh()))
        return button

    def quit_app(self, app):
        reply = connect(f"quit {app}").recv(4096).decode().strip()
        if reply != "ok":
            Gtk.AlertDialog(message=reply).show(self)
        GLib.timeout_add(1500, lambda: self.refresh() and False)  # give it a moment to close its windows

    def matches(self, row):
        q = self.search.get_text().lower()
        if row.win:
            return q in row.app.lower() or q in row.win["title"].lower()
        if q and q in row.app.lower():
            self.want_icon(row.app)
            return True
        return False

    def open_first(self):
        i = 0
        while row := self.list.get_row_at_index(i):
            if row.get_child_visible():  # the filter hides rows by making them child-invisible
                return row.activate()
            i += 1


class Remote:
    """One Mac window drawn into a Gtk.Picture: its video stream, plus its input connection for the pointer."""

    def __init__(self, wid, scale, points, on_end, on_event=None, content_fit=Gtk.ContentFit.CONTAIN, parent_id=None):
        self.wid, self.scale = wid, scale
        self.points = points  # the Mac window's shape, until the video gives it
        self.closed = False
        self.pipeline = None  # built once the stream's first bytes show the codec
        self.on_paintable = None
        self.picture = Gtk.Picture(content_fit=content_fit, can_shrink=True, hexpand=True, vexpand=True)
        self.picture.set_cursor(Gdk.Cursor.new_from_name("default"))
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

    def start_pipeline(self, codec, ready):
        if not self.closed:
            parse = "h264parse" if codec == "h264" else "h265parse"
            self.pipeline = Gst.parse_launch(
                "appsrc name=src is-live=true do-timestamp=true format=time "
                f"caps=video/x-{codec},stream-format=byte-stream,alignment=none "
                f"! {parse} ! {decoder_for(codec)} ! videoconvert ! gtk4paintablesink name=sink sync=false")
            paintable = self.pipeline.get_by_name("sink").props.paintable
            self.picture.set_paintable(paintable)
            if self.on_paintable:
                self.on_paintable(paintable)
            self.pipeline.set_state(Gst.State.PLAYING)
        ready.set()
        return GLib.SOURCE_REMOVE

    def pump_video(self, on_end):
        head = b""
        while True:
            try:
                data = self.stream.recv(1 << 20)
            except OSError:
                data = b""
            if not data:
                break
            if not self.pipeline:
                head += data
                if not (codec := stream_codec(head)):
                    continue
                ready = threading.Event()
                GLib.idle_add(self.start_pipeline, codec, ready)  # GTK objects live on the main thread
                ready.wait()
                if not self.pipeline:
                    break  # closed meanwhile
                data = head
            self.pipeline.get_by_name("src").emit("push-buffer", Gst.Buffer.new_wrapped(data))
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

    def video_rect(self):
        """(x, y, width, height) of the video inside the picture. Only the video's shape matters: its
        resolution may be scaled (H.264 caps big windows), so nothing here assumes pixels per point."""
        p = self.picture.get_paintable()
        vw, vh = (p.get_intrinsic_width(), p.get_intrinsic_height()) if p and p.get_intrinsic_width() > 0 else self.points
        s, ox, oy = fit(self.picture.get_width() or 1, self.picture.get_height() or 1, vw, vh)
        return ox, oy, vw * s, vh * s

    def to_mac(self, x, y):
        """Pointer position as fractions of the Mac window."""
        ox, oy, w, h = self.video_rect()
        self.last_pointer = (x, y)
        return {"x": round((x - ox) / w, 5), "y": round((y - oy) / h, 5)}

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
        if self.pipeline:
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
        self.remote.on_paintable = lambda p: p.connect("invalidate-size", lambda *_: pic.set_visible(True))
        parent.overlay.add_overlay(pic)
        self.place(ev)

    def place(self, ev):
        self.remote.points = (ev["w"], ev["h"])
        ox, oy, vw, _ = self.parent.remote.video_rect()
        s = vw / ev["pw"]  # screen pixels per Mac point, from the window's width in points
        pic = self.remote.picture
        w, h = max(1, round(ev["w"] * s)), max(1, round(ev["h"] * s))
        pic.set_size_request(w, h)
        pic.set_margin_start(max(0, round(ox + ev["x"] * s)))
        pic.set_margin_top(max(0, round(oy + ev["y"] * s)))

    def close(self):
        self.remote.close()
        self.parent.overlay.remove_overlay(self.remote.picture)


last_clipboard = None  # digest of the clipboard that last went either way (shared by all windows)
open_windows = {}  # Mac window id -> RemoteWindow, so a window reported twice opens once


CLIP_DIR = os.path.expanduser("~/.cache/sharedwindows/clipboard")
MAX_FILE_BYTES = 64 << 20  # per copy, as on the Mac
TEXT_MIMES = ("text/plain;charset=utf-8", "text/plain", "UTF8_STRING", "STRING", "TEXT")
mac_clip_fallback = None  # (mime, bytes) to hand to wl-copy if we exit while owning the clipboard


def clip_digest(items, files):
    return hashlib.sha1(json.dumps([items, files], sort_keys=True).encode()).hexdigest()


def clipboard_from_mac(ev):
    """Puts what was copied on the Mac on the Linux clipboard, in every format it came in: text, rich text,
    images, files (saved under CLIP_DIR and offered as file URIs, as file managers do)."""
    global last_clipboard, mac_clip_fallback
    items, files = ev.get("items", {}), ev.get("files", [])
    digest = clip_digest(items, files)
    if digest == last_clipboard:  # every shared window reports the same copy: set it once
        return
    last_clipboard = digest  # the Mac already has it: the next Ctrl+V needn't send it back
    data = {mime: base64.b64decode(b) for mime, b in items.items()}
    offer = []
    if files:
        shutil.rmtree(CLIP_DIR, ignore_errors=True)
        os.makedirs(CLIP_DIR)
        uris = []
        for f in files:
            name = os.path.basename(f["name"])  # never a path from the other side
            if name not in ("", ".", ".."):
                with open(os.path.join(CLIP_DIR, name), "wb") as out:
                    out.write(base64.b64decode(f["data"]))
                uris.append(GLib.filename_to_uri(os.path.join(CLIP_DIR, name)))
        offer += [("text/uri-list", ("\r\n".join(uris) + "\r\n").encode()),
                  ("x-special/gnome-copied-files", ("copy\n" + "\n".join(uris)).encode())]
    if text := data.pop("text/plain;charset=utf-8", None):
        offer += [(mime, text) for mime in TEXT_MIMES]
    offer += list(data.items())
    if not offer:
        return
    # the one format that matters most, for when only one can be offered
    mime_order = ("text/uri-list", "image/png", "text/plain;charset=utf-8", "text/html", "text/rtf")
    mac_clip_fallback = min(offer, key=lambda o: mime_order.index(o[0]) if o[0] in mime_order else len(mime_order))
    if any(w.is_active() for w in open_windows.values()):
        # Wayland lets only the focused app set the clipboard; GTK can then offer every format
        Gdk.Display.get_default().get_clipboard().set_content(Gdk.ContentProvider.new_union(
            [Gdk.ContentProvider.new_for_bytes(mime, GLib.Bytes.new(b)) for mime, b in offer]))
    else:
        # copied with none of our windows focused (e.g. at the Mac itself): wl-copy needs no focus, one format
        mime, b = mac_clip_fallback
        subprocess.run(["wl-copy", "-t", mime], input=b, timeout=2, check=False)
        mac_clip_fallback = None  # wl-copy holds it, nothing to hand off


def handoff_clipboard(*_):
    """Our process serves the clipboard it set; when it exits, hand the main format to wl-copy so it survives."""
    if mac_clip_fallback and Gdk.Display.get_default().get_clipboard().is_local():
        mime, data = mac_clip_fallback
        subprocess.run(["wl-copy", "-t", mime], input=data, timeout=2, check=False)


def wl_paste(mime):
    return subprocess.run(["wl-paste", "-n", "-t", mime], capture_output=True, timeout=2).stdout


def clipboard_for_mac():
    """The Linux clipboard as a `clipboard` message's items and files: text, rich text, a PNG image, and local
    files copied in a file manager (up to MAX_FILE_BYTES in all)."""
    types = subprocess.run(["wl-paste", "--list-types"], capture_output=True, text=True, timeout=2).stdout.split()
    items, files, total = {}, [], 0
    if "text/uri-list" in types:
        for uri in wl_paste("text/uri-list").decode(errors="replace").split():
            path = GLib.filename_from_uri(uri)[0] if uri.startswith("file://") else None
            if path and os.path.isfile(path) and total + os.path.getsize(path) <= MAX_FILE_BYTES:
                total += os.path.getsize(path)
                with open(path, "rb") as f:
                    files.append({"name": os.path.basename(path), "data": base64.b64encode(f.read()).decode()})
    for mime in ("image/png", "text/html", "text/rtf"):
        if mime in types:
            items[mime] = base64.b64encode(wl_paste(mime)).decode()
    if text_mime := next((m for m in TEXT_MIMES if m in types), None):
        items["text/plain;charset=utf-8"] = base64.b64encode(wl_paste(text_mime)).decode()
    return items, files


class RemoteWindow(Gtk.ApplicationWindow):
    def __init__(self, app, info, parent=None):
        super().__init__(application=app, title=f"{info['app']} — {info['title']}".rstrip(" —"))
        self.info = info
        open_windows[info["id"]] = self
        if parent:  # a window the app opened while shared: a dialog of this one, which niri floats and centres
            self.set_transient_for(parent)
        self.set_default_size(int(info["w"]), int(info["h"]))
        self.held_mods = set()
        self.sent_size = self.seen_size = None
        self.popups = {}

        self.remote = Remote(info["id"], info.get("scale", 2), (info["w"], info["h"]), self.close, self.on_event)
        self.picture = self.remote.picture
        self.picture.set_focusable(True)
        self.overlay = Gtk.Overlay(child=self.picture)  # popups (menus) are drawn on top of the window here
        # the video area takes the Mac window's exact shape; around it (and in its rounded corners) the window is
        # transparent rather than black
        self.frame = Gtk.AspectFrame(child=self.overlay, ratio=info["w"] / info["h"], obey_child=False)
        self.set_child(self.frame)
        self.add_css_class("sw-remote")
        self.overlay.set_name(f"sw{info['id']}")
        self.overlay.set_overflow(Gtk.Overflow.HIDDEN)  # clips the video and popups to the rounded corners
        self.radius, self.radius_css = None, Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), self.radius_css,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_USER)
        self.remote.on_paintable = lambda p: p.connect(
            "invalidate-size", lambda p: p.get_intrinsic_height() > 0 and self.frame.set_ratio(
                p.get_intrinsic_width() / p.get_intrinsic_height()))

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
        elif ev.get("t") == "window" and ev["id"] not in open_windows and is_real_window(ev):
            RemoteWindow(self.get_application(), ev, parent=self).present()
        elif ev.get("t") == "window_closed" and (w := open_windows.get(ev["id"])):
            w.close()
        elif ev.get("t") == "clipboard":
            clipboard_from_mac(ev)
        return GLib.SOURCE_REMOVE

    def key(self, keyval, down):
        name = Gdk.keyval_name(keyval) or ""
        ch = chr(Gdk.keyval_to_unicode(keyval)) if Gdk.keyval_to_unicode(keyval) else ""
        if name in MODIFIERS:
            (self.held_mods.add if down else self.held_mods.discard)(name)
            self.send(t="key", code=MODIFIERS[name], down=down)
            return True
        if down and name in ("v", "V") and self.held_mods & {"Control_L", "Control_R"}:
            self.share_clipboard()  # before the Cmd+V itself, on the same ordered connection
        shortcut = self.held_mods - {"Shift_L", "Shift_R"}
        if ch and ch.isprintable() and not shortcut:
            if down:
                # the text keeps typing layout-independent (accents and all); the key code is for apps that
                # react to keys rather than text, like Space opening Quick Look
                self.send(t="text", s=ch, code=CHARS.get(ch.lower(), 0))
            return True
        code = mac_keycode(name, chr(Gdk.keyval_to_unicode(Gdk.keyval_to_lower(keyval))) if ch else None)
        if code is not None:
            self.send(t="key", code=code, down=down)
        return True

    def share_clipboard(self):
        """Puts the Linux clipboard on the Mac's, but only if it changed since it last went either way, so
        something copied on the Mac meanwhile isn't overwritten."""
        global last_clipboard
        if Gdk.Display.get_default().get_clipboard().is_local():
            return  # it's what the Mac copied (we set it): the Mac already has it
        try:
            items, files = clipboard_for_mac()
        except (OSError, subprocess.TimeoutExpired, GLib.Error):
            return
        if (items or files) and clip_digest(items, files) != last_clipboard:
            last_clipboard = clip_digest(items, files)
            self.send(t="clipboard", items=items, files=files)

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
    def update_corners(self):
        """Rounds the video's corners like the Mac window's (~16 points), at the size it's shown here.
        shortcut: points are estimated from the video's width, so an H.264-downscaled window gets slightly
        rounder corners; fine until someone notices."""
        p = self.picture.get_paintable()
        if not p or p.get_intrinsic_width() <= 0:
            return
        r = round(16 * self.picture.get_width() / (p.get_intrinsic_width() / self.remote.scale))
        if r != self.radius:
            self.radius = r
            self.radius_css.load_from_string(f"#sw{self.info['id']} {{ border-radius: {r}px; }}")

    def track_size(self):
        self.update_corners()
        # the space we have, not the video's current shape, so the Mac window can take a new shape
        size = (self.frame.get_width(), self.frame.get_height())
        # send once the size has held still for a tick, so a drag-resize sends one request, not dozens
        if size[0] > 0 and size == self.seen_size and size != self.sent_size:
            self.sent_size = size
            # one video pixel per screen pixel: Mac points = our device pixels / the Mac display's backing scale
            k = self.get_surface().get_scale() / self.remote.scale
            self.send(t="resize", w=round(size[0] * k), h=round(size[1] * k))
        self.seen_size = size
        return GLib.SOURCE_CONTINUE

    def on_close(self, *_):
        open_windows.pop(self.info["id"], None)
        Gtk.StyleContext.remove_provider_for_display(Gdk.Display.get_default(), self.radius_css)
        self.release_mods()
        for p in self.popups.values():
            p.close()
        self.popups.clear()
        self.remote.close()
        return False



def main():
    args = sys.argv[1:]
    if args == ["--selftest"]:
        return selftest()
    if len(args) == 2 and args[0] == "--install":
        return install_shortcut(args[1])
    app = Gtk.Application(application_id=app_id(args[1]) if len(args) == 2 and args[0] == "--app" else None)
    app.register(None)
    if app.get_is_remote():  # this app is already open here: bring its window forward instead of a second view
        return app.run([])  # forwards "activate" to the running instance and exits cleanly
    ensure_tunnel()
    picked = None  # None = show the picker
    if args == ["--list"]:
        for w in list_windows():
            if is_real_window(w):
                print(f"{w['id']:>7}  {w['app']:<20} {w['title'][:60]}")
        return
    launch = args[1] if len(args) == 2 and args[0] == "--app" else None
    if launch:
        picked = []  # filled once the app has a window, from inside the main loop (see activate)
    elif args:
        terms = [a.lower() for a in args]
        picked = [w for w in list_windows() if is_real_window(w) and any(
            t == str(w["id"]) or t in w["app"].lower() or t in w["title"].lower() for t in terms)]
        if not picked:
            sys.exit("no matching Mac window; run with --list to see them")

    Gst.init(None)

    waiting = False

    def activate(a):
        nonlocal waiting
        css = Gtk.CssProvider()  # Mac windows show without a black backdrop (see RemoteWindow)
        css.load_from_string("window.sw-remote { background: none; }")
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        if a.get_windows():  # launched again: show what's already open
            return a.get_windows()[0].present()
        if launch and not waiting:
            # wait for the app's window off the main loop, so a second launch meanwhile gets an answer over D-Bus
            waiting = True
            a.hold()
            threading.Thread(target=wait_for_app, args=(a,), daemon=True).start()
            return
        if launch:
            return  # launched again while still waiting
        if picked is None:
            Picker(a).present()
        for w in picked or []:
            RemoteWindow(a, w).present()
    def wait_for_app(a):
        try:
            wins, error = find_or_launch(launch), None
        except (RuntimeError, OSError) as e:
            wins, error = [], str(e)
        GLib.idle_add(opened, a, wins, error)

    def opened(a, wins, error):
        if error:
            print(error, file=sys.stderr)
            subprocess.run(["notify-send", "-a", "SharedWindows", f"{launch} (Mac)", error], check=False)
        for w in wins:
            RemoteWindow(a, w).present()
        a.release()  # with no window opened, this ends the app

    app.connect("activate", activate)
    app.connect("shutdown", handoff_clipboard)
    app.run([])


if __name__ == "__main__":
    main()
