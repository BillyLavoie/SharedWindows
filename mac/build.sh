#!/bin/bash
# Builds and signs build/SharedWindowsAgent.app. A stable signing identity keeps the
# Screen Recording / Accessibility grants across rebuilds (ad-hoc signing would drop them).
set -euo pipefail
cd "$(dirname "$0")"
# Signing: SIGN_IDENTITY, else an "Apple Development" certificate (asked once if you have several, then remembered
# in .signing-identity), else ad-hoc ("-": works, but macOS asks for the permissions again after every rebuild)
IDENTITY="${SIGN_IDENTITY:-}"
if [ -z "$IDENTITY" ]; then
  CERTS=$(security find-identity -v -p codesigning | grep '"Apple Development' || true)
  SAVED=$(cat .signing-identity 2>/dev/null || true)
  if [ -n "$SAVED" ] && grep -q "$SAVED" <<<"$CERTS"; then
    IDENTITY=$SAVED
  elif [ "$(grep -c . <<<"$CERTS" || true)" -gt 1 ] && [ -t 0 ]; then
    echo "Which certificate should sign the app?"
    i=1
    while IFS= read -r line; do # name, plus the start of its fingerprint: names can repeat
      name=$(cut -d'"' -f2 <<<"$line")
      fp=$(awk '{print $2}' <<<"$line" | cut -c1-8)
      echo "  $i) $name  [$fp]"
      i=$((i + 1))
    done <<<"$CERTS"
    read -r -p "Number [1]: " n
    IDENTITY=$(sed -n "${n:-1}p" <<<"$CERTS" | awk '{print $2}')
    [ -n "$IDENTITY" ] || { echo "No certificate number ${n:-1}." >&2; exit 1; }
    echo "$IDENTITY" > .signing-identity
    echo "Remembered in mac/.signing-identity; delete it to choose again."
  else
    IDENTITY=$(head -n 1 <<<"$CERTS" | awk '{print $2}')
  fi
fi
IDENTITY="${IDENTITY:--}"
echo "signing with: $IDENTITY"
swift build -c release
.build/release/SharedWindowsAgent --selftest
APP=build/SharedWindowsAgent.app
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS"
cp .build/release/SharedWindowsAgent "$APP/Contents/MacOS/"
cp Info.plist "$APP/Contents/"
mkdir -p "$APP/Contents/Resources"
cp AppIcon.icns "$APP/Contents/Resources/" # made from ../assets/icon.svg (see assets/README.md)
codesign --force --sign "$IDENTITY" "$APP"
echo "built $APP"
if [ "${1:-}" = install ]; then # ./build.sh install: also (re)install it in /Applications/Utilities (asks for sudo)
  DEST=/Applications/Utilities/SharedWindows.app
  pkill -x SharedWindowsAgent || true
  sudo rm -rf "$DEST"
  sudo cp -R "$APP" "$DEST"
  open "$DEST"
  echo "installed $DEST"
fi
if [ "${1:-}" = dmg ]; then # ./build.sh dmg: a notarized build/SharedWindows-<version>.dmg, for a GitHub release
  # needs a "Developer ID Application" certificate (Apple Developer Program) and notarytool credentials saved once:
  #   xcrun notarytool store-credentials sharedwindows --apple-id <you> --team-id <team>
  DEVID="${DEVELOPER_ID:-$(security find-identity -v -p codesigning | grep -m1 '"Developer ID Application' | awk '{print $2}' || true)}"
  [ -n "$DEVID" ] || { echo "No Developer ID Application certificate in the keychain." >&2; exit 1; }
  VERSION=$(/usr/libexec/PlistBuddy -c "Print CFBundleShortVersionString" Info.plist)
  STAGE=build/dmg
  DMG=build/SharedWindows-$VERSION.dmg
  rm -rf "$STAGE" "$DMG"
  mkdir -p "$STAGE"
  cp -R "$APP" "$STAGE/SharedWindows.app"
  ln -s /Applications "$STAGE/Applications" # drag the app onto it to install
  # hardened runtime and a secure timestamp: both required for notarization
  codesign --force --options runtime --timestamp --sign "$DEVID" "$STAGE/SharedWindows.app"
  hdiutil create -quiet -volname SharedWindows -srcfolder "$STAGE" -format UDZO -ov "$DMG"
  codesign --timestamp --sign "$DEVID" "$DMG"
  xcrun notarytool submit "$DMG" --keychain-profile "${NOTARY_PROFILE:-sharedwindows}" --wait
  xcrun stapler staple "$DMG" # so it opens without a warning even offline
  spctl --assess --type open --context context:primary-signature -v "$DMG"
  echo "built $DMG"
fi
