#!/bin/bash
# Install SpectrumDeck for the current user, on a uConsole, a Raspberry Pi or another computer with Debian's or Arch's packages. Run from this folder: ./install.sh
# Safe to run again: existing channel lists and settings are kept.
set -euo pipefail
cd "$(dirname "$0")"
[ "$(id -u)" != 0 ] || { echo "Run as your normal user, not with sudo."; exit 1; }
# --- the programs it uses: each is tried, not looked up, because some systems (DragonOS) bring their own builds
py()  { /usr/bin/python3 -c "$1" >/dev/null 2>&1; }
lib() { py "import ctypes; ctypes.CDLL('$1')"; }
cmd() { command -v "$1" >/dev/null 2>&1; }
debian=(python3-numpy python3-scipy python3-pyqt6 librtlsdr0 libpulse0 qt6-svg-plugins python3-dbus python3-sgp4 multimon-ng rtl-433 hackrf ffmpeg python3-cryptography python3-lgpio)
arch=(python-numpy python-scipy python-pyqt6 rtl-sdr libpulse qt6-svg python-dbus python-sgp4 multimon-ng rtl_433 hackrf ffmpeg python-cryptography python-lgpio)
names() {                               # Debian's names in, this system's names out
  local n i
  for n in "$@"; do
    cmd pacman && for i in "${!debian[@]}"; do [ "${debian[$i]}" != "$n" ] || { n="${arch[$i]}"; break; }; done
    echo "$n"
  done
}
look() {
  need=() ; extra=()
  py 'import numpy'                     || need+=(python3-numpy)
  py 'import scipy.signal'              || need+=(python3-scipy)
  py 'import PyQt6.QtWidgets'           || need+=(python3-pyqt6)
  lib librtlsdr.so.0 || lib librtlsdr.so.2 || need+=(librtlsdr0)
  lib libpulse-simple.so.0              || need+=(libpulse0)
  py 'from PyQt6.QtGui import QImageReader; assert b"svg" in [bytes(x) for x in QImageReader.supportedImageFormats()]' || extra+=(qt6-svg-plugins)
  py 'import dbus'                      || extra+=(python3-dbus)
  py 'import sgp4'                      || extra+=(python3-sgp4)
  cmd multimon-ng                       || extra+=(multimon-ng)
  cmd rtl_433                           || extra+=(rtl-433)
  cmd hackrf_sweep                      || extra+=(hackrf)
  cmd ffmpeg                            || extra+=(ffmpeg)
  if cmd aiov2_ctl; then                # the LoRa tab, only with the AIO v2 board
    py 'import cryptography'            || extra+=(python3-cryptography)
    py 'import lgpio'                   || extra+=(python3-lgpio)
  fi
  need=($(names "${need[@]}")) ; extra=($(names "${extra[@]}"))
}
look
if [ $(( ${#need[@]} + ${#extra[@]} )) -gt 0 ]; then
  [ ${#need[@]} = 0 ]  || echo "Missing, and SpectrumDeck can't start without: ${need[*]}"
  [ ${#extra[@]} = 0 ] || echo "Missing, for some of the tabs: ${extra[*]}"
  if cmd pacman; then                   # some live only in the AUR, which people build from: those are named, never fetched
    have=() ; aur=()
    for n in "${need[@]}" "${extra[@]}"; do pacman -Si "$n" >/dev/null 2>&1 && have+=("$n") || aur+=("$n"); done
    [ ${#aur[@]} = 0 ] || echo "Not in Arch's own packages, so look for them in the AUR: ${aur[*]}"
    get="sudo pacman -S --needed ${have[*]}" ; fresh="sudo pacman -Syu"
  else
    have=("${need[@]}" "${extra[@]}")
    get="sudo apt-get install --no-remove ${have[*]}" ; fresh="sudo apt-get update"
  fi
  if [ ${#have[@]} = 0 ]; then
    :
  elif { cmd apt-get || cmd pacman; } && [ -t 0 ]; then
    read -r -p "Install them now? It adds these and what they need, and removes nothing. [Y/n] " a
    case "$a" in
      [Nn]*) ;;
      *) $get || echo "That didn't work. The list of packages may be old. Run this first, then ./install.sh again: $fresh" ;;
    esac
    look
  else
    echo "To add them, run: $get"
  fi
  [ ${#need[@]} = 0 ]  || { echo "Not installed: SpectrumDeck needs ${need[*]}"; exit 1; }
  [ ${#extra[@]} = 0 ] || echo "Going on without: ${extra[*]}. The tabs that need them say so."
fi
cmd nmcli || echo "Note: the Wi-Fi tab needs NetworkManager, which this computer doesn't use. It is left alone, because it would change how you are connected."
cmd aiov2_ctl || id -nG | grep -qwE "dialout|uucp" || { cmd pacman && g=uucp || g=dialout; echo "Note: to use a USB GPS, run this once and log in again: sudo usermod -aG $g $USER"; }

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
