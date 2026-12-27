#!/bin/bash
# Build the decoders that Homebrew doesn't have, for this Mac: multimon-ng (APRS), acarsdec (ACARS) and dumpvdl2 (VDL2).
# Usage: mac/build-decoders.sh FOLDER   They end up in FOLDER/bin. Nothing outside FOLDER is changed.
# Needs, from Homebrew: cmake pkgconf libsndfile cjson glib
set -euo pipefail
to="$(mkdir -p "$1" && cd "$1" && pwd)"; work="$(mktemp -d)"; trap 'rm -rf "$work"' EXIT
brew="$(brew --prefix)"
export PKG_CONFIG_PATH="$to/lib/pkgconfig" CMAKE_PREFIX_PATH="$to:$brew" CMAKE_POLICY_VERSION_MINIMUM=3.5
mkdir -p "$to/bin"
get()  { git clone -q "https://github.com/$1" "$work/$2" && git -C "$work/$2" checkout -q "$3"; }     # one fixed version of each
make_() { cmake -S "$work/$1" -B "$work/$1/b" -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX="$to" -DCMAKE_INSTALL_NAME_DIR="$to/lib" "${@:2}" >"$work/log" 2>&1 \
          && cmake --build "$work/$1/b" -j 4 >>"$work/log" 2>&1 || { tail -30 "$work/log"; echo "$1 could not be built"; return 1; }; }
get EliasOenal/multimon-ng multimon 1.6.2
get szpajder/libacars libacars 8840284
get f00b4r0/acarsdec acarsdec 5226ab9
get szpajder/dumpvdl2 dumpvdl2 686e87f
# without its own sound input: by itself it would listen to the microphone, and SpectrumDeck hands it the radio's sound
perl -0pi -e 's/elseif\( APPLE \)(\s*# macOS: Use Core Audio)/elseif( FALSE )$1/' "$work/multimon/CMakeLists.txt"
make_ multimon -DSDL3_SCOPE=OFF -DBUILD_GEN_NG=OFF -DBUILD_TESTING=OFF && cp "$work/multimon/b/multimon-ng" "$to/bin/"
make_ libacars && cmake --install "$work/libacars/b" >/dev/null
make_ acarsdec -DRTLSDR=OFF -DAIRSPY=OFF -DSDRPLAY=OFF -DSOAPYSDR=OFF -DALSA=OFF -DMQTT=OFF -DCMAKE_C_FLAGS="-I$brew/include" && cp "$(find "$work/acarsdec/b" -name acarsdec -type f -perm +111)" "$to/bin/"
make_ dumpvdl2 -DRTLSDR=OFF -DMIRISDR=OFF -DSDRPLAY=OFF -DSDRPLAY3=OFF -DSOAPYSDR=OFF -DZMQ=OFF -DETSY_STATSD=OFF -DSQLITE=OFF -DRAW_BINARY_FORMAT=OFF && cp "$(find "$work/dumpvdl2/b" -name dumpvdl2 -type f -perm +111)" "$to/bin/"
for x in acarsdec dumpvdl2; do install_name_tool -add_rpath "$to/lib" "$to/bin/$x" 2>/dev/null || true; codesign -f -s - "$to/bin/$x" 2>/dev/null; done
rm -f "$to/bin/"{adsc_get_position,cpdlc_get_position,decode_acars_apps}      # come along with libacars, not used
! nm -u "$to/bin/multimon-ng" | grep -q _Audio || { echo "multimon-ng can still record sound"; rm "$to/bin/multimon-ng"; exit 1; }
ls "$to/bin"
