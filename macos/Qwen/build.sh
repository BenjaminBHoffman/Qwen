#!/bin/bash
# Builds Qwen.app (Q-APP1; phase Q7) with xcodebuild, wraps the executable in an app bundle, and signs it.
# Run it from the repository with its .venv active, so the app knows where the assistant command is:
#   source .venv/bin/activate && macos/Qwen/build.sh --test --install
# Options:
#   --test       run QwenKit's XCTests first (swift test)
#   --install    put the app in ~/Applications (quitting and replacing an older one), then open it
#   --sign NAME  sign with this identity (`security find-identity -p codesigning -v` lists yours); ad hoc by
#                default, which works, though macOS may ask for the microphone again after each rebuild
# QWEN_ASSISTANT, ASSISTANT_HOME, and QWEN_BUNDLE_ID override where the command and the home folder are, and the
# app's bundle identifier.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
build="$here/build"
identity="${QWEN_SIGN_IDENTITY:--}"
run_tests=0
install=0
while [ $# -gt 0 ]; do
  case "$1" in
    --test) run_tests=1 ;;
    --install) install=1 ;;
    --sign) shift; identity="${1:?--sign needs the name of an identity}" ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1 (see --help)." >&2; exit 2 ;;
  esac
  shift
done

if ! xcodebuild -version >/dev/null 2>&1; then
  echo "Building the app needs Xcode: install it from the App Store, open it once, then run" >&2
  echo "  sudo xcode-select -s /Applications/Xcode.app/Contents/Developer" >&2
  exit 1
fi

assistant="${QWEN_ASSISTANT:-}"
if [ -z "$assistant" ]; then
  if [ -n "${VIRTUAL_ENV:-}" ] && [ -x "$VIRTUAL_ENV/bin/assistant" ]; then
    assistant="$VIRTUAL_ENV/bin/assistant"
  elif [ -x "$repo/.venv/bin/assistant" ]; then
    assistant="$repo/.venv/bin/assistant"
  elif command -v assistant >/dev/null 2>&1; then
    assistant="$(command -v assistant)"
  fi
fi
if [ -z "$assistant" ] || [ ! -x "$assistant" ]; then
  echo "Couldn't find the assistant command: activate the repository's .venv first (source .venv/bin/activate)." >&2
  exit 1
fi
home_folder="${ASSISTANT_HOME:-$HOME/assistant-home}"

cd "$here"
if [ "$run_tests" = 1 ]; then
  swift test
fi

xcodebuild -quiet -scheme Qwen -configuration Release -destination "platform=macOS,arch=arm64" \
  -derivedDataPath "$build/DerivedData" build
binary="$(find "$build/DerivedData/Build/Products" -type f -name Qwen -perm -u+x | head -n 1)"
if [ -z "$binary" ]; then
  echo "xcodebuild didn't leave a Qwen executable under $build/DerivedData/Build/Products." >&2
  exit 1
fi

app="$build/Qwen.app"
plist="$app/Contents/Info.plist"
rm -rf "$app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
cp "$binary" "$app/Contents/MacOS/Qwen"
cp "$here/Info.plist" "$plist"
plutil -replace CFBundleVersion -string "$(date +%Y%m%d%H%M)" "$plist"
plutil -replace QwenAssistant -string "$assistant" "$plist"
plutil -replace QwenHome -string "$home_folder" "$plist"
if [ -n "${QWEN_BUNDLE_ID:-}" ]; then
  plutil -replace CFBundleIdentifier -string "$QWEN_BUNDLE_ID" "$plist"
fi
plutil -lint "$plist" >/dev/null

make_icon() {
  local icon="$repo/src/assistant/voice/icon.png" set="$build/AppIcon.iconset" size
  [ -f "$icon" ] || return 0
  rm -rf "$set"
  mkdir -p "$set"
  for size in 16 32 128 256 512; do
    sips -z "$size" "$size" "$icon" --out "$set/icon_${size}x${size}.png" >/dev/null
    sips -z "$((size * 2))" "$((size * 2))" "$icon" --out "$set/icon_${size}x${size}@2x.png" >/dev/null
  done
  iconutil -c icns "$set" -o "$app/Contents/Resources/AppIcon.icns"
}
make_icon || echo "(The icon couldn't be made; the app works without it.)"

codesign --force --sign "$identity" "$app"
codesign --verify "$app"
if [ "$identity" = "-" ]; then
  echo "Built $app (signed ad hoc)."
else
  echo "Built $app (signed as $identity)."
fi
echo "It runs the voice server with $assistant, for the home folder $home_folder."

if [ "$install" = 1 ]; then
  target="$HOME/Applications/Qwen.app"
  mkdir -p "$HOME/Applications"
  bundle_id="$(plutil -extract CFBundleIdentifier raw "$plist")"
  osascript -e "if application id \"$bundle_id\" is running then tell application id \"$bundle_id\" to quit" \
    >/dev/null 2>&1 || true
  sleep 2
  rm -rf "$target"
  cp -R "$app" "$target"
  open "$target"
  echo "Installed $target and opened it; its icon is in the menu bar."
fi
