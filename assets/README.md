# App icon

`icon.svg` is the one source for both apps' icons.

- **Linux:** the client installs it as `~/.local/share/icons/hicolor/scalable/apps/sharedwindows.svg` the first time it runs from the repo.
- **Mac:** `mac/AppIcon.icns` is generated from it. To regenerate after editing the SVG, render the PNG sizes and let macOS's `iconutil` pack them (it only runs on a Mac):

```sh
mkdir AppIcon.iconset
for sz in 16 32 128 256 512; do
  rsvg-convert -w $sz icon.svg -o AppIcon.iconset/icon_${sz}x${sz}.png
  rsvg-convert -w $((sz*2)) icon.svg -o AppIcon.iconset/icon_${sz}x${sz}@2x.png
done
iconutil -c icns AppIcon.iconset -o ../mac/AppIcon.icns
```
