#!/bin/bash
# Install SpectrumDeck for the current user on the uConsole. Run from this folder: ./install.sh
# Safe to run again: existing channel lists and settings are kept.
set -euo pipefail
cd "$(dirname "$0")"
[ "$(id -u)" != 0 ] || { echo "Run as your normal user, not with sudo."; exit 1; }
python3 -c 'import numpy, scipy, PyQt6.QtWidgets, ctypes; ctypes.CDLL("librtlsdr.so.0"); ctypes.CDLL("libpulse-simple.so.0")' || {
  echo "Missing packages. Run: sudo apt install python3-numpy python3-scipy python3-pyqt6 qt6-svg-plugins librtlsdr0 libpulse0"; exit 1; }

APP="$HOME/.local/share/spectrumdeck"
LISTS="${XDG_CONFIG_HOME:-$HOME/.config}/spectrumdeck/channels"
mkdir -p "$APP" "$LISTS" "$HOME/.local/bin" "$HOME/.local/share/applications" \
         "$HOME/.local/share/icons/hicolor/scalable/apps"
rm -rf "$APP/spectrumdeck"
cp -r spectrumdeck "$APP/"
find "$APP" -name __pycache__ -prune -exec rm -rf {} +

touch "$LISTS/.starter-lists-added"                   # names of lists already offered, so ones you delete stay deleted
[ -s "$LISTS/.starter-lists-added" ] || for f in "$LISTS"/[01]*.csv; do
  [ -e "$f" ] && basename "$f" >> "$LISTS/.starter-lists-added"; done
for f in channels/*.csv; do
  n="$(basename "$f")"
  grep -qxF "$n" "$LISTS/.starter-lists-added" && continue
  [ -e "$LISTS/$n" ] || cp "$f" "$LISTS/"
  echo "$n" >> "$LISTS/.starter-lists-added"
done

cat > "$HOME/.local/bin/spectrumdeck" <<'L'
#!/bin/bash
export PYTHONPATH="$HOME/.local/share/spectrumdeck" OPENBLAS_NUM_THREADS=1
exec /usr/bin/python3 -m spectrumdeck "$@"
L
chmod 755 "$HOME/.local/bin/spectrumdeck"
install -m 644 spectrumdeck.svg "$HOME/.local/share/icons/hicolor/scalable/apps/spectrumdeck.svg"
cat > "$HOME/.local/share/applications/spectrumdeck.desktop" <<D
[Desktop Entry]
Type=Application
Name=SpectrumDeck
Comment=Listen to preset channels with an RTL-SDR or HackRF
Exec=$HOME/.local/bin/spectrumdeck
Icon=$HOME/.local/share/icons/hicolor/scalable/apps/spectrumdeck.svg
Terminal=false
Categories=HamRadio;AudioVideo;
Keywords=SDR;radio;scanner;waterfall;
D
echo "SpectrumDeck installed. Start it from the menu or with: spectrumdeck"
echo "Channel lists: $LISTS"
