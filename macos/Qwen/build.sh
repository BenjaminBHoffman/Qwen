#!/bin/bash
# Builds Qwen.app with `swift build` (Apple's command line tools are enough), wraps the executable in an app bundle,
# and signs it. The installer runs it for you:  macos/Qwen/build.sh --install
# Options:
#   --install    put the app in ~/Applications (quitting and replacing an older one)
#   --test       run QwenKit's tests first (needs the full Xcode)
#   --sign NAME  sign with this identity instead of ad hoc (ad hoc works; macOS may ask for the microphone again
#                after each rebuild)
# QWEN_HOME and QWEN_COMMAND say where the home folder and the `qwenbot` command are.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
build="$here/build"
identity="${QWEN_SIGN_IDENTITY:--}"
install=0
run_tests=0
while [ $# -gt 0 ]; do
  case "$1" in
    --install) install=1 ;;
    --test) run_tests=1 ;;
    --sign) shift; identity="${1:?--sign needs the name of an identity}" ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1 (see --help)." >&2; exit 2 ;;
  esac
  shift
done

home_folder="${QWEN_HOME:-$HOME/qwen-home}"
command_path="${QWEN_COMMAND:-$home_folder/venv/bin/qwenbot}"
[ -x "$command_path" ] || echo "Note: $command_path isn't there yet; the app will say so until the installer finishes."

cd "$here"
if [ "$run_tests" = 1 ]; then
  swift test
fi
# The app uses no SwiftUI macros: with the macOS 27 SDK, @State and the other SwiftUI macros need a plugin that only
# Xcode has (see PersonaForm in Sources/Qwen/PersonasView.swift). If one slips back in, say so plainly.
build_log="$(mktemp "${TMPDIR:-/tmp}/qwen-build.XXXXXX")"
# The command line tools' linker warns about two search paths that only Xcode has; harmless, so not shown.
harmless="/search path '\/Library\/Developer\/CommandLineTools\/Developer.*' not found/d"
if ! swift build -c release --arch arm64 2>&1 | sed "$harmless" | tee "$build_log"; then
  if grep -q "plugin for module 'SwiftUIMacros' not found" "$build_log"; then
    echo "" >&2
    echo "The errors above come from a SwiftUI macro (such as @State) that needs Xcode's SwiftUIMacros plugin, which" >&2
    echo "Apple's command line tools don't include. Keep that state in an ObservableObject held by @StateObject" >&2
    echo "instead (see PersonaForm in Sources/Qwen/PersonasView.swift), or install Xcode." >&2
  fi
  rm -f "$build_log"
  exit 1
fi
rm -f "$build_log"
binary="$(swift build -c release --arch arm64 --show-bin-path)/Qwen"
[ -x "$binary" ] || { echo "swift build didn't leave a Qwen executable at $binary." >&2; exit 1; }

app="$build/Qwen.app"
plist="$app/Contents/Info.plist"
rm -rf "$app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
cp "$binary" "$app/Contents/MacOS/Qwen"
cp "$here/Info.plist" "$plist"
plutil -replace CFBundleVersion -string "$(date +%Y%m%d%H%M)" "$plist"
plutil -replace QwenHome -string "$home_folder" "$plist"
plutil -replace QwenCommand -string "$command_path" "$plist"

# The icon: one still frame of the living orb, drawn by its own painter (Icon.swift), made into AppIcon.icns. Before
# signing, so the signature covers it; a failure leaves the default icon and the build goes on.
scratch="$(mktemp -d)"
if perl -e 'alarm 30; exec @ARGV' "$app/Contents/MacOS/Qwen" --render-icon "$scratch/icon.png" 2>/dev/null \
    && [ -s "$scratch/icon.png" ]; then
  iconset="$scratch/AppIcon.iconset"
  mkdir -p "$iconset"
  for size in 16 32 128 256 512; do
    sips -z "$size" "$size" "$scratch/icon.png" --out "$iconset/icon_${size}x${size}.png" >/dev/null
    sips -z "$((size * 2))" "$((size * 2))" "$scratch/icon.png" --out "$iconset/icon_${size}x${size}@2x.png" >/dev/null
  done
  if iconutil -c icns "$iconset" -o "$app/Contents/Resources/AppIcon.icns"; then
    plutil -replace CFBundleIconFile -string AppIcon "$plist"
    echo "Drew the icon: the living orb."
  fi
else
  echo "The icon couldn't be drawn; the app keeps the default icon." >&2
fi
rm -rf "$scratch"
plutil -lint "$plist" >/dev/null
codesign --force --sign "$identity" "$app"
codesign --verify "$app"
echo "Built $app ($([ "$identity" = "-" ] && echo "signed ad hoc" || echo "signed as $identity"))."

if [ "$install" = 1 ]; then
  target="$HOME/Applications/Qwen.app"
  mkdir -p "$HOME/Applications"
  bundle_id="$(plutil -extract CFBundleIdentifier raw "$plist")"
  if [ -d "$target" ]; then
    # Another app called Qwen (the old assistant's, local.qwen.app) is moved aside, never deleted.
    existing="$(plutil -extract CFBundleIdentifier raw "$target/Contents/Info.plist" 2>/dev/null || true)"
    if [ -n "$existing" ] && [ "$existing" != "$bundle_id" ]; then
      osascript -e "if application id \"$existing\" is running then tell application id \"$existing\" to quit" \
        >/dev/null 2>&1 || true
      sleep 2
      aside="$HOME/Applications/Qwen (old).app"
      [ -e "$aside" ] && aside="$HOME/Applications/Qwen (old $(date +%Y%m%d%H%M%S)).app"
      mv "$target" "$aside"
      echo "Moved the other app called Qwen ($existing) to $aside."
    fi
  fi
  osascript -e "if application id \"$bundle_id\" is running then tell application id \"$bundle_id\" to quit" \
    >/dev/null 2>&1 || true
  sleep 2
  rm -rf "$target"
  cp -R "$app" "$target"
  echo "Installed $target."
fi
