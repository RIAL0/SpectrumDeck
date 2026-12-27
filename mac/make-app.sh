#!/bin/bash
# Make SpectrumDeck.app on a Mac with Homebrew. Everything it needs is inside the app, apart from Homebrew's own programs.
# Usage: mac/make-app.sh             makes build/SpectrumDeck.app and installs nothing
#        mac/make-app.sh --install   also puts it in your own Applications folder, and adds the starter channel lists
set -euo pipefail
cd "$(dirname "$0")/.."
command -v brew >/dev/null || { echo "This needs Homebrew: https://brew.sh"; exit 1; }
brew="$(brew --prefix)"; need=()
for p in python@3.15 librtlsdr hackrf rtl_433 ffmpeg cmake pkgconf libsndfile cjson glib; do [ -d "$brew/opt/$p" ] || need+=("$p"); done
[ ${#need[@]} = 0 ] || { echo "Missing. Run this first: brew install ${need[*]}"; exit 1; }
py="$brew/opt/python@3.15/bin/python3.15"
[ -x build/tools/bin/dumpvdl2 ] || mac/build-decoders.sh build/tools
v="$(sed -n 's/^__version__ = "\(.*\)"/\1/p' spectrumdeck/__init__.py)"
work="$(mktemp -d)"; trap 'rm -rf "$work"' EXIT      # a Documents folder in iCloud adds marks that spoil the signature
app="$work/SpectrumDeck.app"; in="$app/Contents"; res="$in/Resources"
mkdir -p "$in/MacOS" "$res"
cp -R spectrumdeck channels build/tools LICENSE "$res/"
"$py" -m venv "$res/venv"
"$res/venv/bin/python3" -m pip install -q --disable-pip-version-check --only-binary=:all: numpy scipy PyQt6 sgp4 cryptography psutil pyserial \
  pyobjc-framework-CoreWLAN pyobjc-framework-CoreBluetooth pyobjc-framework-CoreLocation pyobjc-framework-libdispatch
"$res/venv/bin/python3" -m pip uninstall -q -y pip
# the decoders look for their library beside themselves
for x in acarsdec dumpvdl2; do
  l="$(otool -L "$res/tools/bin/$x" | awk '/libacars/ {print $1}')"
  [ -z "$l" ] || install_name_tool -change "$l" "@executable_path/../lib/$(basename "$l")" "$res/tools/bin/$x" 2>/dev/null
  codesign -f -s - "$res/tools/bin/$x" 2>/dev/null
done
rm -rf "$res/tools/include" "$res/tools/share"
clang -O2 -Wall mac/launcher.c -o "$in/MacOS/SpectrumDeck" $("$py-config" --includes) $("$py-config" --ldflags --embed)
# the icon, in every size macOS asks for
icons="$(mktemp -d)/SpectrumDeck.iconset"; mkdir "$icons"
QT_QPA_PLATFORM=offscreen "$res/venv/bin/python3" - "$icons" <<'P'
import sys
from PyQt6.QtCore import QRectF, Qt
from PyQt6.QtGui import QGuiApplication, QImage, QPainter
from PyQt6.QtSvg import QSvgRenderer
app, r = QGuiApplication([]), QSvgRenderer("spectrumdeck.svg")
for n in (16, 32, 128, 256, 512):
    for k in (1, 2):
        im = QImage(n * k, n * k, QImage.Format.Format_ARGB32)
        im.fill(Qt.GlobalColor.transparent)
        p, edge = QPainter(im), n * k * 0.09
        r.render(p, QRectF(edge, edge, n * k - 2 * edge, n * k - 2 * edge))
        p.end()
        im.save(f"{sys.argv[1]}/icon_{n}x{n}{'@2x' if k == 2 else ''}.png")
P
iconutil -c icns "$icons" -o "$res/SpectrumDeck.icns"; rm -rf "$(dirname "$icons")"
cat > "$in/Info.plist" <<P
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleName</key><string>SpectrumDeck</string>
<key>CFBundleDisplayName</key><string>SpectrumDeck</string>
<key>CFBundleIdentifier</key><string>io.github.rial0.spectrumdeck</string>
<key>CFBundleExecutable</key><string>SpectrumDeck</string>
<key>CFBundleIconFile</key><string>SpectrumDeck</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleShortVersionString</key><string>$v</string>
<key>CFBundleVersion</key><string>$v</string>
<key>NSHighResolutionCapable</key><true/>
<key>LSApplicationCategoryType</key><string>public.app-category.utilities</string>
<key>NSBluetoothAlwaysUsageDescription</key><string>The BT tab lists the Bluetooth devices around you. It only listens.</string>
<key>NSLocationWhenInUseUsageDescription</key><string>macOS shows the names of Wi-Fi networks only to apps with this permission. Your position is used only if you pick This Mac in the GPS tab.</string>
<key>NSLocationUsageDescription</key><string>macOS shows the names of Wi-Fi networks only to apps with this permission. Your position is used only if you pick This Mac in the GPS tab.</string>
<key>NSDocumentsFolderUsageDescription</key><string>Recordings, pictures and tables are saved in Documents, SpectrumDeck.</string>
</dict></plist>
P
"$res/venv/bin/python3" -m compileall -q "$res/spectrumdeck" "$res/venv/lib" >/dev/null || true
chflags -R nohidden "$app"
xattr -cr "$app"
codesign -f -s - "$app" && codesign --verify --deep "$app"
rm -rf build/SpectrumDeck.app; ditto "$app" build/SpectrumDeck.app
echo "Made build/SpectrumDeck.app ($(du -sh "$app" | cut -f1 | tr -d ' '))"
[ "${1:-}" = --install ] || exit 0
lists="$HOME/.config/spectrumdeck/channels"; seen="$lists/.starter-lists-added"
mkdir -p "$lists" "$HOME/Applications"; touch "$seen"
for f in channels/*.csv; do                                 # lists you deleted stay deleted, and yours are never changed
  n="$(basename "$f")"; grep -qxF "$n" "$seen" && continue
  [ -e "$lists/$n" ] || cp "$f" "$lists/"; echo "$n" >> "$seen"
done
rm -rf "$HOME/Applications/SpectrumDeck.app"; ditto "$app" "$HOME/Applications/SpectrumDeck.app"
echo "Installed in your Applications folder. To remove it, drag it to the Trash."
