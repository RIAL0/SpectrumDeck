#!/bin/bash
# Remove SpectrumDeck. Your channel lists and settings in ~/.config/spectrumdeck and downloaded maps are kept.
rm -rf "$HOME/.local/share/spectrumdeck"
rm -f "$HOME/.local/bin/spectrumdeck" "$HOME/.local/share/applications/spectrumdeck.desktop" \
      "$HOME/.local/share/icons/hicolor/scalable/apps/spectrumdeck.svg"
echo "SpectrumDeck removed. Lists kept in ~/.config/spectrumdeck, maps in ~/.local/share/spectrumdeck-maps"
