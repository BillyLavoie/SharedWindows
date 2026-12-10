# Agent wire protocol (v0)

The agent listens on the Unix socket **`~/.sharedwindows/agent.sock`** on the Mac, which only its user can open. Reach it from Linux through SSH (the remote path must be absolute):

    ssh -N -o StreamLocalBindUnlink=yes -L $XDG_RUNTIME_DIR/sharedwindows.sock:/Users/you/.sharedwindows/agent.sock mbp

Each TCP connection starts with one command line (`\n`-terminated) that picks its mode.

## `list`
Replies with one JSON line, then closes:

    [{"id":1234,"pid":567,"app":"TextEdit","title":"Untitled","x":100,"y":80,"w":800,"h":600,"onscreen":true,"scale":2}, ...]

`regular` is false for helper processes that have windows but no Dock icon, such as AutoFill or save panels.

`scale` is the display's pixels per point. The video's pixel size divided by `scale` gives the window's size in points.

`x, y, w, h` are in points, in global Mac screen coordinates (top-left origin). These are layer-0 (normal app) windows only.

## `open <app name>`
Launches the app, like a Dock click. If the app is already running, it reopens the app's main window. Replies `ok` or `error: ...`, then closes. New windows show up in `list` a moment later.

## `apps`
Replies with one JSON line listing installed and running apps, then closes: `[{"name":"Messages","running":true}, ...]`. A name is the one the app runs under, which is also the `app` of its windows in `list` (BambuStudio.app runs as "Bambu Studio"). `open`, `quit` and `icon` take it; `open` and `icon` also accept the file name.

## `quit <app name>`
Asks the running app to quit, the way Cmd+Q does. The app may still ask to save documents. Replies `ok` or `error: ...`.

## `icon <app name>`
Replies with the app's icon as a 256×256 PNG, or with `error: ...`, then closes.

## `stream <id>`
The agent sends raw **HEVC (H.265)** or **H.264** Annex B (no framing) until either side closes. The codec is the Mac's setting at the time the stream starts. Every stream starts with its parameter sets, so the first NAL unit tells you the codec: a VPS (type 32) means HEVC, an SPS (type 7) means H.264. Details:
- It starts with a keyframe and repeats the parameter sets (VPS/SPS/PPS) on every keyframe.
- Resolution is the window's native pixel size (points × backing scale, rounded to even). With H.264, windows over 4096 px on a side or 36,864 macroblocks are scaled down, keeping their shape, so don't derive the window's size in points from the video. When the window resizes, it changes in-stream with a new keyframe.
- Frames arrive only when the window content changes, so a static window sends nothing after the first frame.
- When the connection can't keep up, frames are skipped until the next keyframe rather than queued, so the picture stays current.
- The stream declares BT.709 colour.
- The window's content is captured even when it is covered. The stream pauses while the window is minimized.

To test it:

    (echo "stream 1234"; cat) | nc -U ~/.sharedwindows/agent.sock | ffplay -fflags nobuffer -flags low_delay -probesize 32 -

## `input <id>`
The client sends JSON lines. `x`/`y` are **fractions** (0–1) of the window, from its top-left corner including the title bar, which is the same area the video shows. That keeps input independent of the video's resolution.

| message | effect |
|---|---|
| `{"t":"focus"}` | Bring the app and window to the front. Send this when the local window gains focus, since keys go to the Mac's frontmost window. |
| `{"t":"move","x":..,"y":..}` | Moves the pointer. It becomes a drag while a button is held. |
| `{"t":"down","x":..,"y":..,"b":0,"n":1}` | Button down. `b`: 0 left, 1 right, 2 middle. `n`: click count (2 = double-click). It also focuses the window. |
| `{"t":"up","x":..,"y":..,"b":0,"n":1}` | Button up. |
| `{"t":"scroll","x":..,"y":..,"dx":0,"dy":-40}` | Pixel scroll at that point. |
| `{"t":"key","code":0,"down":true}` | macOS virtual keycode (kVK_*). Modifier keys (55 Cmd, 56 Shift, 58 Opt, 59 Ctrl, ...) are tracked and applied to later events. |
| `{"t":"text","s":"j","code":38}` | Types a Unicode string, independent of the Mac's keyboard layout. The optional `code` (kVK_*) is the key it came from, for apps that react to keys rather than text, such as Space for Quick Look. |
| `{"t":"clipboard","items":{"text/plain;charset=utf-8":"<base64>","text/html":"…","text/rtf":"…","image/png":"…"},"files":[{"name":"a.pdf","data":"<base64>"}]}` | Puts this on the Mac clipboard in every format given. The whole message is one line. Files are saved in a cache folder and copied as file URLs, like Finder does. The Linux client sends it just before a Cmd+V, and only if the clipboard has changed. |
| `{"t":"resize","w":800,"h":600}` | Resizes the Mac window, in points. The stream follows within about 0.2 s. |

The agent also writes events back on the input connection, as JSON lines. They report the window's menus, dropdowns, popovers and tooltips, which macOS draws as separate windows:

    {"t":"popup","id":5678,"x":300,"y":120,"w":371,"h":595,"pw":1000,"ph":800}   appeared or moved (points, relative to this window; pw/ph = this window's size)
    {"t":"popup_closed","id":5678}

When something is copied on the Mac while a window is shared, the agent sends it so the client can put it on its own clipboard. Text that came from the client, and items password managers mark as concealed or transient, are never sent:

    {"t":"clipboard","items":{...},"files":[...]}   same shape as the input message: text, HTML, RTF, PNG, files up to 64 MB

`x, y, w, h` cover only the part of the popup that lies over this window. Open `stream <popup id> <this window id>` to get video of exactly that part. Its background shows only this window, so it can be drawn on top of the window's video as is. Popups need no input connection. Clicks on the window at a popup's position land on the popup on the Mac, because it is on top there.

When the app opens another normal window while this one is shared (Get Info, Settings, a dialog…), the agent reports it with the same fields as `list`:

    {"t":"window","id":9012,"pid":567,"app":"Finder","title":"Programming Info","w":265,"h":600,"scale":2,...}
    {"t":"window_closed","id":9012}   closed or hidden (if it shows again, it's reported again)

macOS draws nothing while the Mac is locked or its display sleeps, so the video freezes. The agent says so, once when it starts and again when it ends (and right away if the window is shared while it's already the case):

    {"t":"sleep","why":"locked"}   or "asleep": the display is off (the Mac may go fully to sleep next, which ends the connection)
    {"t":"wake"}

Clicking the screen-recording pill macOS draws over the window's traffic lights (the top-left 90×44 points) shows the app's menu bar as a pop-up menu, reported like any other popup. Choosing an item triggers the real menu item.

Input currently brings the window to the front and moves the Mac's real cursor.
