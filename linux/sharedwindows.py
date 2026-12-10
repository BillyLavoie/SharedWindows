#!/usr/bin/env python3
"""Show Mac windows as native Linux windows and control them. Talks to the Mac agent (see mac/PROTOCOL.md).

    sharedwindows.py                    pick Mac windows from a list (first run: also installs SharedWindows
                                        in your app launcher, and walks you through connecting to your Mac)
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

# GTK's Vulkan renderer (4.24) shows the decoder's two-plane NV12 DMABufs with broken colour (green/yellow);
# its GL renderer shows them right at the same speed. Read when the first window opens; a user's own choice wins.
# GTK 4.18 renamed that renderer from "ngl" to "gl" (and warns about the old name).
os.environ.setdefault("GSK_RENDERER", "gl" if (Gtk.get_major_version(), Gtk.get_minor_version()) >= (4, 18) else "ngl")

CONFIG = os.path.expanduser("~/.config/sharedwindows/config.json")
KEY = os.path.expanduser("~/.ssh/sharedwindows_ed25519")  # set up by the onboarding when the Mac needs a password
APP_DIR = os.path.expanduser("~/.local/share/sharedwindows")
INSTALLED = os.path.join(APP_DIR, "sharedwindows.py")  # the copy the app launcher runs (see install_self)
APPS_DIR = os.path.expanduser("~/.local/share/applications")
NOT_SET_UP = "Not connected to a Mac yet: run sharedwindows.py without arguments to set it up."
# the tunnel's local end: a socket only this user can open (unlike a TCP port, which any local process could use)
SOCK = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or os.path.expanduser("~/.cache/sharedwindows"), "sharedwindows.sock")
MAC_SOCK = ".sharedwindows/agent.sock"  # the agent's socket, in the Mac user's home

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


def decode_chain(codec):
    """Pipeline from the decoder to the sink. VA-API frames stay on the GPU as DMABufs (vapostproc): for 5K video,
    127 fps on 10x less CPU than videoconvert, which managed ~27 fps. Needs GTK's GL renderer (see GSK_RENDERER
    above). Software decoders, and sinks too old for DMABuf, go through videoconvert."""
    dec = decoder_for(codec)
    sink = Gst.ElementFactory.find("gtk4paintablesink")
    if dec.startswith("va") and Gst.ElementFactory.find("vapostproc") and sink and any(
            "DMABuf" in t.get_caps().to_string() for t in sink.get_static_pad_templates()):
        return f"{dec} ! vapostproc ! video/x-raw(memory:DMABuf)"
    return f"{dec} ! videoconvert"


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
    assert parse_avahi('=;eth0;IPv4;Billy\\226\\128\\153s;_sharedwindows._tcp;local;mbp.local;192.168.1.9;22;"user=billy"')[0][0] == "Billy’s"
    assert parse_avahi('=;eth0;IPv4;Billy\\032MacBook;_sharedwindows._tcp;local;mbp.local;192.168.1.9;22;"user=billy"\n'
                       '+;eth0;IPv4;Billy\\032MacBook;_sharedwindows._tcp;local\n') == [("Billy MacBook", "billy@mbp.local")]
    assert desktop_quote('a "b" $c') == '"a \\"b\\" \\$c"' and slug("Visual Studio Code") == "visual-studio-code"
    assert [w["id"] for w in app_windows("messages", [
        {"id": 1, "app": "Messages", "w": 800, "h": 600, "onscreen": True},
        {"id": 2, "app": "Messages", "w": 20, "h": 20, "onscreen": True},     # helper window: too small
        {"id": 3, "app": "Messages", "w": 800, "h": 600, "onscreen": False},  # off-screen: not usable
        {"id": 4, "app": "Mail", "w": 800, "h": 600, "onscreen": True}])] == [1]
    print("selftest ok")


def connect(cmd, timeout=None):
    """A connection to the agent that has sent `cmd`. One-shot commands pass a timeout, so a Mac that went to sleep
    behind a live tunnel raises instead of hanging; streams wait as long as the window is open."""
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(timeout)
    s.connect(SOCK)
    s.sendall(cmd.encode() + b"\n")
    return s


def recv_all(s):
    data = b""
    while chunk := s.recv(65536):
        data += chunk
    return data


def load_config():
    try:
        with open(CONFIG) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def ssh_base(cfg=None):
    """(ssh options, host) for the Mac: the onboarding's choice and key, or $SW_SSH_HOST; None if not set up."""
    if cfg is None:
        cfg = load_config()
        if os.environ.get("SW_SSH_HOST"):
            cfg = {**cfg, "host": os.environ["SW_SSH_HOST"]}
    if not cfg.get("host"):
        return None
    # accept-new: trust a Mac's key the first time (like answering "yes"), but refuse it if it ever changes
    # ServerAlive: notice within ~10 s that the Mac slept or left the network, so the tunnel ends and is rebuilt
    opts = ["ssh", "-o", "ConnectTimeout=5", "-o", "StrictHostKeyChecking=accept-new", "-o", "BatchMode=yes",
            "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2",
            "-o", "ControlPath=none"]  # our own connection: a shared ControlMaster would own (and end) the tunnel
    if cfg.get("identity"):
        opts += ["-i", cfg["identity"]]
    return opts, cfg["host"]


def tunnel_up():
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(1)
            s.connect(SOCK)
        return True
    except OSError:
        return False


def ensure_tunnel():
    """The agent only listens on a socket in the Mac user's home; reach it through SSH. False if it can't."""
    if tunnel_up():
        return True
    if not (base := ssh_base()):
        return False
    opts, host = base
    try:  # ssh needs the Mac's socket as an absolute path
        home = subprocess.run(opts + [host, 'echo "$HOME"'], capture_output=True, text=True, timeout=20,
                              stdin=subprocess.DEVNULL).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False
    if not home:
        return False
    os.makedirs(os.path.dirname(SOCK), mode=0o700, exist_ok=True)
    subprocess.Popen(opts + ["-f", "-N", "-o", "ExitOnForwardFailure=yes", "-o", "StreamLocalBindUnlink=yes",
                             "-L", f"{SOCK}:{home}/{MAC_SOCK}", host], stdin=subprocess.DEVNULL)
    for _ in range(50):
        time.sleep(0.2)
        if tunnel_up():
            return True
    return False


def parse_avahi(out):
    """[(name, "user@host")] from `avahi-browse -rtp _sharedwindows._tcp` output."""
    macs = {}
    for line in out.splitlines():
        f = line.split(";")
        if len(f) > 9 and f[0] == "=":
            # avahi escapes each byte of the UTF-8 name as \DDD (a space is \032, ’ is \226\128\153)
            name = re.sub(r"\\(\d{3})", lambda m: chr(int(m.group(1))), f[3]).encode("latin-1").decode("utf-8", "replace")
            user = re.search(r'"user=([^"]*)"', f[9])
            macs[name] = f"{user.group(1)}@{f[6]}" if user else f[6]
    return sorted(macs.items())


def discover_macs():
    """Macs announcing the agent on the local network (it advertises _sharedwindows._tcp over Bonjour)."""
    try:
        return parse_avahi(subprocess.run(["avahi-browse", "-rtp", "_sharedwindows._tcp"],
                                          capture_output=True, text=True, timeout=10).stdout)
    except (OSError, subprocess.TimeoutExpired):
        return []  # no avahi: the address can still be typed


def ssh_works(cfg):
    opts, host = ssh_base(cfg)
    r = subprocess.run(opts + [host, "true"], capture_output=True, timeout=20, stdin=subprocess.DEVNULL)
    return r.returncode == 0


def install_key(addr, password):
    """Creates our own SSH key if needed and installs it on the Mac with the password, once. (ok, error)"""
    if not os.path.exists(KEY):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "sharedwindows", "-f", KEY], check=True)
    # ssh reads the password from SSH_ASKPASS; it reaches it through the environment, never a file or argument
    askpass = os.path.expanduser("~/.cache/sharedwindows/askpass.sh")
    os.makedirs(os.path.dirname(askpass), exist_ok=True)
    with open(askpass, "w") as f:
        f.write('#!/bin/sh\nprintf "%s\\n" "$SW_PASSWORD"\n')
    os.chmod(askpass, 0o700)
    env = {**os.environ, "SSH_ASKPASS": askpass, "SSH_ASKPASS_REQUIRE": "force", "SW_PASSWORD": password,
           "DISPLAY": os.environ.get("DISPLAY", ":0")}
    r = subprocess.run(["ssh-copy-id", "-i", KEY + ".pub", "-o", "StrictHostKeyChecking=accept-new", addr],
                       env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        detail = (r.stderr.strip().splitlines() or ["check the address and password"])[-1]
        return False, f"Couldn't log in to the Mac: {detail}"
    return True, ""


def connect_mac(addr, password):
    """Sets up the connection to a Mac. (ok, message, needs a password)"""
    cfg = {"host": addr, **({"identity": KEY} if os.path.exists(KEY) else {})}
    try:
        if not ssh_works(cfg):
            if not password:
                return False, ("Enter your Mac password and press Connect. It's used once, to set up a key, "
                               "and isn't stored."), True
            ok, error = install_key(addr, password)
            if not ok:
                return False, error, True
            cfg["identity"] = KEY
            if not ssh_works(cfg):
                return False, "The key was set up but the Mac still refuses it. Is Remote Login on?", True
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"Couldn't reach the Mac: {e}", False
    os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
    with open(CONFIG, "w") as f:
        json.dump(cfg, f)
    subprocess.run(["pkill", "-f", f"^ssh .*-L {SOCK}:"], check=False)  # a tunnel to another Mac
    if not ensure_tunnel():
        return False, ("Connected to the Mac, but SharedWindows isn't answering there. "
                       "Open SharedWindows on the Mac and press Connect again."), False
    return True, "Connected.", False


class Onboarding(Gtk.ApplicationWindow):
    """Finds the Mac on the network (or takes its address), sets up SSH access and checks the agent answers."""

    def __init__(self, app, on_done, problem=None):
        super().__init__(application=app, title="Connect to your Mac", default_width=520, default_height=520)
        self.on_done = on_done
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin_start=20, margin_end=20,
                      margin_top=20, margin_bottom=20)
        intro = Gtk.Label(wrap=True, xalign=0)
        intro.set_markup("SharedWindows shows your Mac's windows here, each as its own window.\n\n"
                         "On the Mac, open <b>SharedWindows</b> and turn on <b>Remote Login</b>: its "
                         "<b>Settings › Connection</b> tab shows how. Then pick your Mac:"
                         + (f"\n\n<b>{GLib.markup_escape_text(problem)}</b>" if problem else ""))
        box.append(intro)
        head = Gtk.Box(spacing=8)
        self.found = Gtk.Label(xalign=0, hexpand=True, css_classes=["dim-label"])
        again = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Look again")
        again.connect("clicked", lambda *_: self.find())
        head.append(self.found)
        head.append(again)
        box.append(head)
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE, css_classes=["boxed-list"])
        self.list.connect("row-selected", lambda lb, row: row and self.address.set_text(row.address))
        box.append(Gtk.ScrolledWindow(child=self.list, vexpand=True, min_content_height=120))
        self.address = Gtk.Entry(placeholder_text="or type its address: user@mac-name.local",
                                 text=load_config().get("host", ""))
        self.address.connect("activate", lambda *_: self.start())
        box.append(self.address)
        self.password = Gtk.PasswordEntry(show_peek_icon=True, visible=False,
                                          placeholder_text="Mac password (used once, to set up a key)")
        self.password.connect("activate", lambda *_: self.start())
        box.append(self.password)
        self.status = Gtk.Label(wrap=True, xalign=0)
        box.append(self.status)
        self.button = Gtk.Button(label="Connect", halign=Gtk.Align.END, css_classes=["suggested-action"])
        self.button.connect("clicked", lambda *_: self.start())
        box.append(self.button)
        self.set_child(box)
        self.find()

    def find(self):
        self.found.set_text("Looking for Macs on your network…")
        threading.Thread(target=lambda: GLib.idle_add(self.show_macs, discover_macs()), daemon=True).start()

    def show_macs(self, macs):
        self.list.remove_all()
        for name, addr in macs:
            label = Gtk.Label(xalign=0, margin_start=10, margin_end=10, margin_top=6, margin_bottom=6)
            label.set_markup(f"<b>{GLib.markup_escape_text(name)}</b>\n<small>{GLib.markup_escape_text(addr)}</small>")
            row = Gtk.ListBoxRow(child=label)
            row.address = addr
            self.list.append(row)
        self.found.set_text(f"Found {len(macs)} Mac{'' if len(macs) == 1 else 's'}:" if macs else
                            "No Mac found on your network. Type its address below; the Mac's "
                            "Settings › Connection tab shows it.")
        if len(macs) == 1 and not self.address.get_text():
            self.list.select_row(self.list.get_row_at_index(0))

    def start(self):
        addr = self.address.get_text().strip()
        if not addr:
            return self.status.set_text("Pick your Mac above or type its address.")
        self.button.set_sensitive(False)
        self.status.set_text(f"Connecting to {addr}…")
        password = self.password.get_text()
        threading.Thread(target=lambda: GLib.idle_add(self.finished, *connect_mac(addr, password)), daemon=True).start()

    def finished(self, ok, message, needs_password):
        self.button.set_sensitive(True)
        self.status.set_text(message)
        if needs_password:
            self.password.set_visible(True)
            self.password.grab_focus()
        if ok:
            self.close()
            self.on_done()


def list_windows():
    return json.loads(recv_all(connect("list", timeout=10)))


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
    reply = connect(f"open {name}", timeout=35).recv(4096).decode().strip()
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
    data = recv_all(connect(f"icon {name}", timeout=10))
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
    return json.loads(recv_all(connect("apps", timeout=10)))


def launch_app(name):
    """Opens an app the way its launcher entry does: one instance per app, launched on the Mac if needed."""
    subprocess.Popen([sys.executable, script_path(), "--app", name])


def script_path():
    """The installed copy once there is one, so launcher entries keep working wherever this file was run from."""
    return INSTALLED if os.path.exists(INSTALLED) else os.path.abspath(__file__)


def install_self():
    """Installs (or updates) this script in APP_DIR, links it as ~/.local/bin/sharedwindows, and adds
    "SharedWindows" to the app launcher; pinned apps' launcher entries are pointed at the installed copy."""
    me = os.path.abspath(__file__)
    os.makedirs(APP_DIR, exist_ok=True)
    if me != INSTALLED:
        with open(me, "rb") as f:
            new = f.read()
        old = open(INSTALLED, "rb").read() if os.path.exists(INSTALLED) else None
        if new != old:  # running a newer (or different) copy updates the installed one
            with open(INSTALLED + ".tmp", "wb") as f:
                f.write(new)
            os.chmod(INSTALLED + ".tmp", 0o755)
            os.replace(INSTALLED + ".tmp", INSTALLED)
    link = os.path.expanduser("~/.local/bin/sharedwindows")
    if not os.path.lexists(link):
        os.makedirs(os.path.dirname(link), exist_ok=True)
        os.symlink(INSTALLED, link)
    os.makedirs(APPS_DIR, exist_ok=True)
    # the app icon ships next to the script in the repo (assets/icon.svg); the installed copy finds it installed
    icon_src = os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "assets", "icon.svg")
    icon_dst = os.path.expanduser("~/.local/share/icons/hicolor/scalable/apps/sharedwindows.svg")
    if os.path.exists(icon_src):
        os.makedirs(os.path.dirname(icon_dst), exist_ok=True)
        shutil.copyfile(icon_src, icon_dst)
    entry = ("[Desktop Entry]\nType=Application\nName=SharedWindows\nComment=Your Mac's windows, here\n"
             f"Exec={desktop_quote(sys.executable)} {desktop_quote(INSTALLED)}\n"
             f"Icon={'sharedwindows' if os.path.exists(icon_dst) else 'computer'}\nTerminal=false\n"
             "Categories=Network;RemoteAccess;\nStartupWMClass=sharedwindows.py\n")
    path = os.path.join(APPS_DIR, "sharedwindows.desktop")
    if not os.path.exists(path) or open(path).read() != entry:
        with open(path, "w") as f:
            f.write(entry)
    for name in pinned_apps():  # entries made from another copy of the script
        p = shortcut_path(name)
        text = open(p).read()
        exec_line = "Exec=" + " ".join(map(desktop_quote, [sys.executable, INSTALLED, "--app", name]))
        fixed = re.sub(r"^Exec=.*$", lambda _: exec_line, text, flags=re.M)
        if fixed != text:
            with open(p, "w") as f:
                f.write(fixed)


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
    try:
        icon = fetch_icon(name) or "computer"
    except OSError:
        icon = "computer"  # the Mac isn't answering: a generic icon, the entry still works
    path = shortcut_path(name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    exec_line = " ".join(map(desktop_quote, [sys.executable, script_path(), "--app", name]))
    with open(path, "w") as f:
        f.write("[Desktop Entry]\nType=Application\n"
                f"Name={name} (Mac)\nComment={name} from the Mac, via SharedWindows\n"
                f"Exec={exec_line}\nIcon={icon}\nTerminal=false\n"
                f"StartupWMClass={app_id(name)}\nX-SharedWindows-App={name}\n")
    print(f"installed {path}")


def in_background(work, then):
    """Runs work() off the main thread, then then(result) back on it."""
    def run():
        try:
            result = work()
        except OSError as e:  # e.g. the launcher folder isn't writable: say so, and still run then()
            print(f"SharedWindows: {e}", file=sys.stderr)
            result = None
        GLib.idle_add(lambda: then(result) and False)
    threading.Thread(target=run, daemon=True).start()


class Picker(Gtk.ApplicationWindow):
    """The Mac's windows (click one to open it here), installed apps to launch (type to search), per-app
    pin/quit buttons, and a bar of pinned apps at the bottom. Stays open to pick more."""

    def __init__(self, app):
        super().__init__(application=app, title="Mac windows", default_width=560, default_height=640)
        header = Gtk.HeaderBar()
        refresh = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Refresh")
        refresh.connect("clicked", lambda *_: self.refresh())
        header.pack_start(refresh)
        mac = Gtk.Button(icon_name="network-server-symbolic", tooltip_text="Connect to a different Mac")
        mac.connect("clicked", lambda *_: Onboarding(app, self.refresh).present())
        header.pack_end(mac)
        self.set_titlebar(header)

        self.search = Gtk.SearchEntry(placeholder_text="Filter windows, or type to find an app to launch",
                                      margin_start=8, margin_end=8, margin_top=8, margin_bottom=8)
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE, activate_on_single_click=True)
        self.list.set_filter_func(self.matches)
        self.list.connect("row-activated", lambda lb, row: open_remote(app, row.win) if row.win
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
        in_background(self.fetch, self.fill)  # a sleeping Mac takes seconds to time out: never freeze the window

    @staticmethod
    def fetch():
        try:
            wins = sorted((w for w in list_windows() if is_real_window(w)), key=lambda w: (w["app"].lower(), w["title"]))
            return wins, list_apps()
        except (OSError, ValueError):
            return [], []  # the Mac isn't answering: an empty list, Refresh tries again

    def fill(self, found):
        wins, apps = found
        self.list.remove_all()
        self.icon_widgets.clear()
        with_windows = {w["app"] for w in wins}
        for w in wins:
            self.add_row(w["app"], w, f"<b>{GLib.markup_escape_text(w['app'])}</b>  {GLib.markup_escape_text(w['title'])}"
, running=True)
        for a in apps:  # shown only while searching: launching an app that has no window open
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
        button.connect("clicked", lambda *_: in_background(
            lambda: uninstall_shortcut(app) if pinned else install_shortcut(app), lambda _: self.refresh()))
        return button

    def quit_app(self, app):
        def ask():
            try:
                return connect(f"quit {app}", timeout=10).recv(4096).decode().strip()
            except OSError as e:
                return f"Couldn't reach the Mac: {e}"

        def done(reply):
            if reply != "ok":
                Gtk.AlertDialog(message=reply).show(self)
            GLib.timeout_add(1500, lambda: self.refresh() and False)  # give it a moment to close its windows
        in_background(ask, done)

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
        try:
            self.stream = connect(f"stream {wid} {parent_id}" if parent_id else f"stream {wid}")
        except OSError:
            self.input and self.input.close()
            raise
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
                "appsrc name=src is-live=true do-timestamp=true format=time block=true max-bytes=2000000 "
                f"caps=video/x-{codec},stream-format=byte-stream,alignment=none "
                f"! {parse} ! {decode_chain(codec)} ! gtk4paintablesink name=sink sync=false")
            self.src = self.pipeline.get_by_name("src")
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
            # blocks while the decoder is behind (block=true): the socket then fills and the Mac skips frames,
            # instead of this queue growing (and the picture lagging) without end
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
clipboard_dirty = True  # the Linux clipboard changed since share_clipboard last read it


def clipboard_changed(*_):
    global clipboard_dirty
    clipboard_dirty = True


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


def open_remote(app, info, parent=None):
    """Shows a Mac window here, or says why not (the Mac is asleep, or the window just closed)."""
    try:
        RemoteWindow(app, info, parent).present()
    except OSError as e:
        notify(info["app"], f"Couldn't open the window: {e}")


def notify(title, text):
    print(f"{title}: {text}", file=sys.stderr)
    subprocess.run(["notify-send", "-a", "SharedWindows", title, text], check=False)


class RemoteWindow(Gtk.ApplicationWindow):
    def __init__(self, app, info, parent=None):
        super().__init__(application=app, title=f"{info['app']} — {info['title']}".rstrip(" —"))
        self.info = info
        if parent:  # a window the app opened while shared: a dialog of this one, which niri floats and centres
            self.set_transient_for(parent)
        self.set_default_size(int(info["w"]), int(info["h"]))
        self.held_mods = set()
        self.sent_size = self.seen_size = None
        self.popups = {}

        self.sleeping = None  # why the Mac draws nothing ("locked", "asleep"), or None
        self.reconnecting = False
        try:
            self.remote = self.make_remote()
        except OSError:
            self.destroy()  # never shown: it mustn't keep the app running
            raise
        open_windows[info["id"]] = self
        self.picture = self.remote.picture
        self.overlay = Gtk.Overlay(child=self.picture)  # popups (menus) are drawn on top of the window here
        # dimmed, with a dozing "Zzz", while the Mac is locked or asleep: says why the picture is frozen
        self.zzz = Gtk.Label(css_classes=["sw-zzz"], use_markup=True, label=
                             "<span size='900%' weight='bold'>Z</span><span size='650%' weight='bold' rise='30000'>z"
                             "</span><span size='450%' weight='bold' rise='60000'>z</span>")
        self.sleep_text = Gtk.Label(css_classes=["sw-sleep-text"])
        self.sleep_layer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, css_classes=["sw-sleep"],
                                   can_target=False, visible=False, valign=Gtk.Align.FILL, halign=Gtk.Align.FILL)
        center = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, vexpand=True, valign=Gtk.Align.CENTER)
        center.append(self.zzz)
        center.append(self.sleep_text)
        self.sleep_layer.append(center)
        self.overlay.add_overlay(self.sleep_layer)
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

        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)  # before GTK's Tab/focus keys
        keys.connect("key-pressed", lambda c, kv, code, st: self.key(c, kv, True))
        keys.connect("key-released", lambda c, kv, code, st: self.key(c, kv, False))
        self.add_controller(keys)
        # typed text goes through the input method, so dead keys, compose and IMEs work (see key())
        # shortcut: an IME's preedit (text being composed) isn't shown; only the committed text reaches the Mac
        self.im = Gtk.IMMulticontext()
        self.im.set_client_widget(self)
        self.im.connect("commit", lambda im, text: self.send(
            t="text", s=text, code=CHARS.get(text.lower(), 0) if len(text) == 1 else 0))

        self.connect("notify::is-active", self.on_active)
        self.connect("close-request", self.on_close)
        GLib.timeout_add(250, self.track_size)

    def make_remote(self):
        info = self.info
        remote = Remote(info["id"], info.get("scale", 2), (info["w"], info["h"]), self.stream_ended, self.on_event)
        remote.picture.set_focusable(True)
        remote.on_paintable = lambda p: p.connect(
            "invalidate-size", lambda p: p.get_intrinsic_height() > 0 and self.frame.set_ratio(
                p.get_intrinsic_width() / p.get_intrinsic_height()))
        return remote

    def send(self, **msg):
        self.remote.send(**msg)

    def set_sleeping(self, why):
        self.sleeping = why
        self.sleep_layer.set_visible(why is not None)
        self.sleep_text.set_text({"locked": "Your Mac is locked", "asleep": "Your Mac is asleep"}.get(why, "") or
                                 "Waiting for your Mac to wake up…")

    def stream_ended(self):
        """The video stopped: the Mac window closed (close this one too), or the Mac went to sleep (wait for it)."""
        if not self.sleeping:
            return self.close()
        self.set_sleeping("gone")  # the connection is gone too: try again until the Mac answers
        if not self.reconnecting:
            self.reconnecting = True
            GLib.timeout_add_seconds(3, self.try_reconnect)

    def try_reconnect(self):
        if self.info["id"] not in open_windows:  # closed meanwhile
            return GLib.SOURCE_REMOVE
        in_background(ensure_tunnel, self.reconnected)
        return GLib.SOURCE_REMOVE  # reconnected() schedules the next try

    def reconnected(self, tunnel_up):
        if self.info["id"] not in open_windows:
            return
        try:
            remote = self.make_remote() if tunnel_up else None
        except OSError:
            remote = None
        if not remote:
            GLib.timeout_add_seconds(3, self.try_reconnect)
            return
        self.reconnecting = False
        for p in self.popups.values():
            p.close()
        self.popups.clear()
        old, self.remote, self.picture = self.remote, remote, remote.picture
        self.overlay.set_child(self.picture)
        old.close()
        self.sent_size = None  # send our size again
        self.set_sleeping(None)  # the agent says right away if the Mac is still locked
        if self.is_active():
            self.picture.grab_focus()

    def on_event(self, ev):
        if ev.get("t") == "sleep":
            self.set_sleeping(ev.get("why", "asleep"))
        elif ev.get("t") == "wake":
            self.set_sleeping(None)
        elif ev.get("t") == "popup":
            if ev["id"] in self.popups:
                self.popups[ev["id"]].place(ev)
            else:
                self.popups[ev["id"]] = Popup(self, ev)
        elif ev.get("t") == "popup_closed" and (p := self.popups.pop(ev["id"], None)):
            p.close()
        elif ev.get("t") == "window" and ev["id"] not in open_windows and is_real_window(ev):
            open_remote(self.get_application(), ev, parent=self)
        elif ev.get("t") == "window_closed" and (w := open_windows.get(ev["id"])):
            w.close()
        elif ev.get("t") == "clipboard":
            clipboard_from_mac(ev)
        return GLib.SOURCE_REMOVE

    def key(self, controller, keyval, down):
        name = Gdk.keyval_name(keyval) or ""
        ch = chr(Gdk.keyval_to_unicode(keyval)) if Gdk.keyval_to_unicode(keyval) else ""
        if name in MODIFIERS:
            (self.held_mods.add if down else self.held_mods.discard)(name)
            self.send(t="key", code=MODIFIERS[name], down=down)
            return True
        if down and name in ("v", "V") and self.held_mods & {"Control_L", "Control_R"}:
            self.share_clipboard()  # before the Cmd+V itself, on the same ordered connection
        shortcut = self.held_mods - {"Shift_L", "Shift_R"}
        # text keys go to the input method (its commit sends the text); shortcuts and keys like Return, Tab and the
        # arrows go to the Mac as keys, unless an IME is mid-composition and needs them
        composing = bool(self.im.get_preedit_string()[0])
        if not shortcut and (composing or name not in SPECIAL or ch.isprintable()) \
                and self.im.filter_keypress(controller.get_current_event()):
            return True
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
        global last_clipboard, clipboard_dirty
        # unchanged since the last paste: skip reading it again (a few wl-paste runs, and any copied files)
        if not clipboard_dirty or Gdk.Display.get_default().get_clipboard().is_local():
            return  # or it's what the Mac copied (we set it): the Mac already has it
        try:
            items, files = clipboard_for_mac()
        except (OSError, subprocess.TimeoutExpired, GLib.Error):
            return
        clipboard_dirty = False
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
            self.im.focus_in()
        else:
            self.im.focus_out()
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
        if not ensure_tunnel():
            sys.exit(NOT_SET_UP)
        return install_shortcut(args[1])
    if not args or args[0] == "--app":  # the app, not a one-off command: keep it installed and up to date
        try:
            install_self()
        except OSError as e:
            print(f"couldn't install SharedWindows in {APP_DIR}: {e}", file=sys.stderr)
    app = Gtk.Application(application_id=app_id(args[1]) if len(args) == 2 and args[0] == "--app" else None)
    app.register(None)
    if app.get_is_remote():  # this app is already open here: bring its window forward instead of a second view
        return app.run([])  # forwards "activate" to the running instance and exits cleanly
    picked = None  # None = show the picker
    if args and not args[0] == "--app" and not ensure_tunnel():
        sys.exit(NOT_SET_UP)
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
        css = Gtk.CssProvider()  # Mac windows show without a black backdrop (see RemoteWindow)
        css.load_from_string("window.sw-remote { background: none; }"
                             ".sw-sleep { background: rgba(0, 0, 0, 0.55); color: white; text-shadow: 0 2px 8px rgba(0, 0, 0, 0.6); }"
                             ".sw-sleep-text { font-size: 150%; font-weight: 600; }"
                             ".sw-zzz { animation: sw-doze 2.4s ease-in-out infinite; }"
                             "@keyframes sw-doze { 0%, 100% { opacity: 0.5; transform: translateY(4px); }"
                             " 50% { opacity: 1; transform: translateY(-4px); } }")
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        Gdk.Display.get_default().get_clipboard().connect("changed", clipboard_changed)
        if a.get_windows():  # launched again: show what's already open
            return a.get_windows()[0].present()
        if not launch:  # the picker and the Connect window are SharedWindows' own: its icon
            Gtk.Window.set_default_icon_name("sharedwindows")
        if not ensure_tunnel():  # first run, or the Mac can't be reached: set up / fix the connection first
            cfg = load_config()
            a.hold()
            Onboarding(a, lambda: (a.release(), start(a)), problem=cfg.get("host") and
                       f"Couldn't reach {cfg['host']}. Is the Mac awake, with SharedWindows running?").present()
            return
        start(a)

    def start(a):
        nonlocal waiting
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
            open_remote(a, w)
    def wait_for_app(a):
        try:
            wins, error = find_or_launch(launch), None
        except (RuntimeError, OSError) as e:
            wins, error = [], str(e)
        GLib.idle_add(opened, a, wins, error)

    def opened(a, wins, error):
        if error:
            notify(f"{launch} (Mac)", error)
        for w in wins:
            open_remote(a, w)
        a.release()  # with no window opened, this ends the app

    app.connect("activate", activate)
    app.connect("shutdown", handoff_clipboard)
    app.run([])


if __name__ == "__main__":
    main()
