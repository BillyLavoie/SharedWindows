# SharedWindows

Use your Mac's apps from your Linux desktop, one window at a time. Each Mac window shows up as its own native Linux window: you can tile it, resize it, type in it and use its menus, as if the app were running on Linux. Use it to keep Messages next to your Linux work, use a Mac-only app, or check something on the Mac without leaving your desk.

![Safari from the Mac tiled on a Linux desktop (niri), next to the Mac windows list and a Linux terminal](assets/hero.png)

It isn't screen sharing: there's no remote desktop, only the windows you pick.

## What it does

- **Windows, not desktops.** Each Mac window streams to its own Linux window at full Retina sharpness, and resizing it on Linux resizes it on the Mac.
- **Real input.** Mouse, scrolling, keyboard (with accents and emoji), and shortcuts: Ctrl acts as Cmd, so Ctrl+C, Ctrl+V and Ctrl+N do what you expect.
- **Menus.** Right-click menus, dropdowns and popovers show up in place. Click the pill at the window's top-left to get the app's menu bar.
- **Dialogs.** Settings, Get Info and dialogs an app opens show up as floating windows of their own.
- **Clipboard, both ways.** Text, rich text, images and files.
- **App launcher.** Pin a Mac app to get "Messages (Mac)", with its real icon, in your Linux app launcher. It starts the app on the Mac if it isn't running.
- **Private by design.** Everything goes through SSH, so it's encrypted and needs your Mac login. You can block apps so they never show up on Linux.

## Requirements

**Mac**
- macOS 14 or later.
- To build it yourself instead of downloading it: Xcode or its Command Line Tools (Swift 6). An Apple Development certificate is recommended; without one, the app is signed ad hoc and macOS asks for its permissions again after every rebuild.

**Linux**
- A Wayland desktop (developed on niri).
- Python 3 with GTK 4 (PyGObject).
- GStreamer with the GTK 4 video sink and an H.264/HEVC decoder (VA-API hardware decoding, or libav software decoding).
- `wl-clipboard`, OpenSSH, and optionally `avahi` (to find the Mac automatically) and `libnotify`.

| Distribution | Packages |
|---|---|
| Arch / CachyOS | `python-gobject gtk4 gst-plugin-gtk4 gst-plugins-bad gst-libav wl-clipboard openssh avahi libnotify` |
| Fedora | `python3-gobject gtk4 gstreamer1-plugin-gtk4 gstreamer1-plugins-bad-free gstreamer1-plugin-libav wl-clipboard openssh-clients avahi-tools libnotify` |
| Debian / Ubuntu | `python3-gi gir1.2-gtk-4.0 gstreamer1.0-gtk4 gstreamer1.0-plugins-bad gstreamer1.0-libav wl-clipboard openssh-client avahi-utils libnotify-bin` |

Package names change between releases; the GTK 4 video sink is the one most likely to be missing.

## Setup

### 1. Install the Mac app

Download `SharedWindows-<version>.dmg` from the [latest release](https://github.com/BillyLavoie/SharedWindows/releases/latest), open it and drag **SharedWindows** to **Applications**, then open it from there. It's notarized by Apple, so it opens without warnings.

Or build it yourself: on the Mac, clone this repository and run:

```sh
mac/build.sh install
```

This builds the app, signs it, copies it to `/Applications/Utilities/SharedWindows.app` (it asks for your password) and starts it. It then lives in the menu bar and opens automatically when you log in.

The first time it starts, macOS asks for three things. Allow all of them:

| Permission | Why |
|---|---|
| **Screen Recording** | To capture the windows you open on Linux. |
| **Accessibility** | To pass your clicks and keys to them, and to read app menus. |
| **Local Network** | So Linux can find this Mac automatically. |

### 2. Turn on Remote Login

The Linux side connects through SSH. Turn on **System Settings › General › Sharing › Remote Login**.

If it's off, SharedWindows opens its **Settings › Connection** tab with instructions. That tab also shows whether everything is set up, and the address Linux connects to.

### 3. Run it on Linux

Clone this repository and run:

```sh
python3 linux/sharedwindows.py
```

The first run:
1. **Installs SharedWindows for your user:** the client goes in `~/.local/share/sharedwindows`, a `sharedwindows` command in `~/.local/bin`, and a **SharedWindows** entry in your app launcher.
2. **Opens Connect to your Mac.** It lists Macs found on your network; pick yours, or type its address (shown in the Mac's Connection settings, like `you@Your-Mac.local`).
3. **Asks for your Mac password once.** It uses it to install a dedicated SSH key (`~/.ssh/sharedwindows_ed25519`) and doesn't store it.

After that, open **SharedWindows** from your app launcher.

## Using it

- **Pick windows:** SharedWindows lists the Mac's open windows; click one to open it here. Type in the search box to also find installed apps to launch.
- **Pin apps:** the ☆ next to an app pins it. It then appears in the bar at the bottom and as "*App* (Mac)" in your app launcher. Opening a pinned app again brings its window forward rather than opening a second copy.
- **Quit an app:** the quit button next to an app sends it a normal quit request, like Cmd+Q.
- **App menus:** click the pill at the top-left of a window (where the Mac shows its window buttons).
- **Keys:** Ctrl → Cmd, Alt → Option, Super → Control. Super stays free for your window manager.
- **Clipboard:** copy on either side and paste on the other. Inside a Mac window, use Ctrl+C / Ctrl+V.

From a terminal:

```sh
sharedwindows                    # the window picker
sharedwindows --app Messages     # open an app's windows, launching it on the Mac if needed
sharedwindows --install Mail     # add "Mail (Mac)" to the app launcher
sharedwindows --list             # print the Mac's windows
```

## Settings

The Mac app's menu-bar icon opens **Settings**:

| Tab | What's there |
|---|---|
| **Connection** | Remote Login, permissions and Linux status; the address to connect to. |
| **General** | Codec (HEVC, or H.264 for Linux machines that can't decode HEVC), maximum frame rate, bitrate range, open at login, and the [Defi](https://github.com/qeude/Defi) integration. |
| **Blocked Apps** | Apps that never show up on Linux. Their windows can't be listed, streamed or controlled, and they can't be launched or quit from Linux. |

## Troubleshooting

| Problem | What to check |
|---|---|
| "Couldn't reach" your Mac | The Mac is awake and unlocked, SharedWindows is running (menu-bar icon), and Remote Login is on. |
| Your Mac isn't listed in Connect | Avahi isn't installed or running on Linux, or the Mac app wasn't allowed Local Network access. Type the address instead. |
| A window is black or frozen | The Mac's screen is locked or asleep: macOS draws nothing while it's locked. |
| Clicks or keys don't arrive | Accessibility is off for SharedWindows (Settings › Connection shows it). |
| Video doesn't play | The GStreamer GTK 4 sink or decoders are missing. To force software decoding, run with `SW_DECODER=avdec_h265` (HEVC) or `avdec_h264` (H.264). |

The Mac app logs to `~/Library/Logs/SharedWindowsAgent.log`.

## How it works

The Mac app (`mac/`) is a small Swift menu-bar app. It captures each requested window with ScreenCaptureKit and encodes it in hardware with VideoToolbox (HEVC or H.264). It replays input with Quartz events and the Accessibility API.

It only listens on a Unix socket in your Mac home folder (`~/.sharedwindows/agent.sock`) that only your user can open. The Linux client (`linux/sharedwindows.py`, Python with GTK 4 and GStreamer) reaches it through an SSH tunnel that ends in a socket only you can open on Linux too, decodes the video in hardware where it can, and sends input and clipboard contents back.

The wire protocol is plain text and JSON lines plus raw video; it's documented in [`mac/PROTOCOL.md`](mac/PROTOCOL.md).

## Development

- **Mac:** `mac/build.sh` builds and signs `mac/build/SharedWindowsAgent.app`, and runs a small self-test. It signs with your Apple Development certificate. If you have several, it asks which one the first time and remembers your choice in `mac/.signing-identity`; delete that file to choose again. `SIGN_IDENTITY` overrides it.
- **Linux:** `python3 linux/sharedwindows.py --selftest` checks key mapping, video placement and parsing. Running the client from the repo also updates the installed copy.
- **Icon:** `assets/icon.svg` is the source for both apps' icons; see [`assets/README.md`](assets/README.md).

## Limitations

- **Menus are cut off at the window's edge.** A menu that reaches past the shared window's edge is clipped there.
- **Copying files** is limited to 64 MB per copy, and folders are skipped.
- **The Mac must stay awake and unlocked:** macOS draws nothing while it's locked or its display sleeps. Shared windows dim and show a "Zzz" meanwhile, and if the Mac goes fully to sleep they wait and reconnect when it wakes.
- **Input moves the Mac's own pointer** and brings the window you're using to the front, so the Mac isn't comfortable to use by someone else at the same time.

## License

SharedWindows is free software under the [GNU General Public License v3.0](LICENSE): you can use, study, change and share it, and anything you distribute that's built from it must be shared under the same license.
