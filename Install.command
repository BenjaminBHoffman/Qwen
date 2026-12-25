#!/bin/bash
# Qwen's installer. Double-click it in Finder (or run `bash Install.command` in Terminal).
#
# It installs everything Qwen needs, downloads its two model cores (about 60 GB), sets up NOCA's containment
# (a workbench VM and sandboxes), builds the Qwen app, and trains the wake phrase. It stops only for your
# password and for macOS's own permission prompts. Run it again any time: finished steps are skipped, interrupted
# downloads resume, and QWEN_REDO=1 redoes every step.

set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export QWEN_HOME="${QWEN_HOME:-$HOME/qwen-home}"
APP_DIR="$QWEN_HOME/app"
VENV="$QWEN_HOME/venv"
STATE="$QWEN_HOME/data/install"
LOG_DIR="$QWEN_HOME/data/logs"
LOG="$LOG_DIR/install.log"
mkdir -p "$STATE" "$LOG_DIR"
exec > >(tee -a "$LOG") 2>&1

BOLD="$(printf '\033[1m')"; DIM="$(printf '\033[2m')"; RESET="$(printf '\033[0m')"
step() { printf "\n%s==> %s%s\n" "$BOLD" "$1" "$RESET"; }
note() { printf "    %s\n" "$1"; }
done_step() { touch "$STATE/$1"; }
is_done() { [ -f "$STATE/$1" ] && [ -z "${QWEN_REDO:-}" ]; }
fail() {
  printf "\n%sThe install stopped:%s %s\n" "$BOLD" "$RESET" "$1"
  printf "Fix that, then run Install.command again; finished steps are skipped.\nThe full log is %s\n" "$LOG"
  exit 1
}
retry() { # retry <tries> <command...>
  local tries="$1"; shift
  local n=1
  until "$@"; do
    [ "$n" -ge "$tries" ] && return 1
    note "That didn't work; trying again in $((n * 10)) seconds ($n of $tries)."
    sleep $((n * 10)); n=$((n + 1))
  done
}

printf "%sQwen installer%s %s(log: %s)%s\n" "$BOLD" "$RESET" "$DIM" "$LOG" "$RESET"

# 1. This Mac -----------------------------------------------------------------------------------------------------
step "Checking this Mac"
[ "$(uname -s)" = "Darwin" ] || fail "Qwen runs on macOS only."
[ "$(uname -m)" = "arm64" ] || fail "Qwen needs a Mac with Apple silicon."
MACOS="$(sw_vers -productVersion)"
[ "${MACOS%%.*}" -ge 15 ] || fail "Qwen needs macOS 15 or later (this Mac has $MACOS)."
MEM_GB=$(( $(sysctl -n hw.memsize) / 1073741824 ))
FREE_GB=$(df -g "$HOME" | awk 'NR==2 {print $4}')
note "macOS $MACOS, ${MEM_GB} GB of memory, ${FREE_GB} GB free."
if [ "$MEM_GB" -lt 60 ]; then
  note "With ${MEM_GB} GB the three cores will swap often; Qwen will work, but slowly."
fi
if ! is_done models && [ "$FREE_GB" -lt 90 ]; then
  fail "Qwen needs about 90 GB free (the models are about 60 GB, the workbench VM and containers the rest)."
fi

# Your password, once, and only when a step needs it: installing Homebrew, and the Multipass and Tailscale
# installers. It's kept fresh until the installer ends.
if [ ! -x /opt/homebrew/bin/brew ] || ! is_done tools; then
  step "Your password, for Homebrew and Multipass"
  sudo -v || fail "The installer needs an administrator's password."
  ( while true; do sudo -n true 2>/dev/null; sleep 50; kill -0 "$$" 2>/dev/null || exit; done ) &
  KEEPALIVE=$!
  trap 'kill "$KEEPALIVE" 2>/dev/null' EXIT
fi

# The old assistant ------------------------------------------------------------------------------------------------
if ! is_done retire-old; then
  step "Turning off the old assistant's background services"
  note "Both would use the microphone, the same memory, and the name Qwen; the old project's files are untouched."
  for plist in "$HOME"/Library/LaunchAgents/com.assistant.*.plist; do
    [ -e "$plist" ] || continue
    launchctl bootout "gui/$(id -u)" "$plist" 2>/dev/null || true
    mv "$plist" "$plist.off"
    note "Turned off $(basename "$plist" .plist) (to undo: rename $(basename "$plist").off back and log in again)."
  done
  osascript -e 'if application id "local.qwen.app" is running then tell application id "local.qwen.app" to quit' \
    >/dev/null 2>&1 || true
  done_step retire-old
fi

# 2. Apple's command line tools ------------------------------------------------------------------------------------
if ! is_done clt; then
  step "Apple's command line tools (git, Swift)"
  if ! xcode-select -p >/dev/null 2>&1; then
    xcode-select --install >/dev/null 2>&1 || true
    note "A window asks to install the command line tools: click Install. Waiting for it to finish..."
    until xcode-select -p >/dev/null 2>&1; do sleep 15; done
  fi
  command -v swift >/dev/null || fail "Swift wasn't found after installing the command line tools."
  done_step clt
fi

# 3. Homebrew and the tools ----------------------------------------------------------------------------------------
if [ ! -x /opt/homebrew/bin/brew ]; then
  step "Installing Homebrew"
  NONINTERACTIVE=1 /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)" \
    || fail "Homebrew didn't install."
fi
eval "$(/opt/homebrew/bin/brew shellenv)"
export PATH="$HOME/.local/bin:$PATH"

if ! is_done tools; then
  step "Installing the tools Qwen uses"
  note "Python, llama.cpp (runs the models), ffmpeg, Colima and Docker (NOCA's sandboxes), Cosign, jq."
  retry 3 brew install python@3.12 llama.cpp ffmpeg colima docker cosign jq || fail "Homebrew couldn't install the tools."
  note "speech-swift (speech recognition, voices, and voiceprints on the Neural Engine, leaving the GPU to the models)."
  retry 3 brew install speech || note "speech-swift didn't install; speech will run on the GPU instead."
  MACOS_MAJOR="${MACOS%%.*}"; MACOS_MINOR="$(printf "%s" "$MACOS" | awk -F. '{print $2+0}')"
  CHIP="$(sysctl -n machdep.cpu.brand_string 2>/dev/null)"
  if { [ "$MACOS_MAJOR" -gt 26 ] || { [ "$MACOS_MAJOR" -eq 26 ] && [ "$MACOS_MINOR" -ge 4 ]; }; } \
     && ! printf "%s" "$CHIP" | grep -Eq 'M1|M2'; then
    note "Splash (runs Qwen4 and Glimmer 2 to 3.5 times faster than llama.cpp on this Mac)."
    retry 3 brew install incoai/tap/splash || note "Splash didn't install; llama.cpp will serve the models instead."
  else
    note "Splash needs an M3 or newer and macOS 26.4+ ($CHIP, macOS $MACOS); llama.cpp will serve the models."
  fi
  note "Multipass (the workbench VM) and Tailscale (for your phone and PC)."
  retry 3 brew install --cask multipass || fail "Multipass didn't install."
  brew list --cask tailscale >/dev/null 2>&1 || [ -d /Applications/Tailscale.app ] || \
    brew install --cask tailscale || note "Tailscale didn't install; the Devices tab will say how to add it later."
  done_step tools
fi

# 4. Qwen itself --------------------------------------------------------------------------------------------------
step "Installing Qwen"
# The copy below mirrors this folder with --delete, so a folder that lost files (say a Finder "Replace" swapped in a
# folder holding only a few changed files) would delete them from the installed copy too, and pip would then fail
# with "ModuleNotFoundError: qwenbot". Check first, and leave the installed copy alone if anything is missing.
missing=""
for item in pyproject.toml src/qwenbot/__init__.py src/qwenbot/cli.py src/qwenbot/agents/brain.py \
            src/qwenbot/models/server.py src/qwenbot/noca/setup.py src/qwenbot/server/core.py \
            src/qwenbot/voice/stream.py src/qwenbot/work/runner.py src/qwenbot/util/procs.py \
            macos/Qwen/Package.swift macos/Qwen/Info.plist macos/Qwen/build.sh \
            macos/Qwen/Sources/Qwen/QwenApp.swift macos/Qwen/Sources/QwenKit/Models.swift; do
  [ -e "$HERE/$item" ] || missing="$missing $item"
done
if [ -n "$missing" ]; then
  fail "This Qwen folder ($HERE) is missing files:$missing. Nothing was copied, so $APP_DIR is untouched. If you added
files by replacing a folder, put the whole project back (copy from $APP_DIR, or unzip the project again), add the
changed files with unzip -o or ditto so folders merge, then run Install.command again."
fi
mkdir -p "$APP_DIR"
rsync -a --delete --exclude .git --exclude '.venv' --exclude '__pycache__' --exclude '.build' "$HERE/" "$APP_DIR/" \
  || fail "Couldn't copy Qwen into $APP_DIR."
if [ ! -x "$VENV/bin/python" ]; then
  /opt/homebrew/bin/python3.12 -m venv "$VENV" || fail "Couldn't create Qwen's Python environment."
fi
"$VENV/bin/python" -m pip install --quiet --upgrade pip
retry 3 "$VENV/bin/python" -m pip install --quiet "$APP_DIR[speech,wakeword]" \
  || fail "Qwen's Python packages didn't install."
ln -sf "$VENV/bin/qwenbot" /opt/homebrew/bin/qwenbot
QWEN="$VENV/bin/qwenbot"
note "The \`qwenbot\` command is ready."

# 4b. qwen.yaml and the persona files with this version's settings: new ones added with their defaults, old ones
# dropped, your values kept (the old file stays as .bak). The core does the same each time it starts.
step "Bringing qwen.yaml up to date"
"$QWEN" settings sync | sed 's/^/    /' || note "qwen.yaml couldn't be brought up to date; the line above says why."

# 5. The model cores -----------------------------------------------------------------------------------------------
if ! is_done models; then
  step "Downloading the model cores (about 60 GB; this takes a while)"
  note "Brain: Qwen4-35B-A3B. Orchestrator and coder: Muse Glimmer 1.5. Plus Smart Turn (11 MB)."
  note "If this is interrupted, run the installer again: downloads resume where they stopped."
  retry 3 "$QWEN" models download all || fail "A model didn't finish downloading."
  done_step models
fi

# 6. Colima (Docker for NOCA) --------------------------------------------------------------------------------------
step "Starting Colima, the Linux VM that runs NOCA's sandboxes"
if ! colima status >/dev/null 2>&1; then
  colima start --cpu 2 --memory 3 --disk 40 || fail "Colima didn't start."
fi
note "Qwen starts Colima itself whenever NOCA needs it, after a restart too."
export DOCKER_HOST="unix://$HOME/.colima/default/docker.sock"
docker info >/dev/null 2>&1 || fail "Docker isn't answering on Colima's socket."

# 7. NOCA -----------------------------------------------------------------------------------------------------------
if ! is_done noca-cli; then
  step "Installing NVIDIA's NOCA (the containment)"
  NOCA_TAG="${NOCA_TAG:-$(curl -fsSL https://api.github.com/repos/NVIDIA/NOCA/releases/latest | jq -r '.tag_name // empty')}"
  [ -n "$NOCA_TAG" ] || fail "Couldn't find NOCA's latest release on GitHub; set NOCA_TAG=vX.Y.Z and run again."
  note "NOCA $NOCA_TAG (pinned for this install)."
  curl -fsSL "https://github.com/NVIDIA/NOCA/releases/download/$NOCA_TAG/install.sh" \
    | NOCA_INSTALL_VERSION="$NOCA_TAG" sh || fail "NOCA's installer failed (see docs/HANDOFF.md for building it)."
  command -v noca >/dev/null || fail "The noca command wasn't installed where expected (~/.local/bin)."
  printf "%s" "$NOCA_TAG" > "$STATE/noca-tag"
  done_step noca-cli
fi
NOCA_TAG="$(cat "$STATE/noca-tag")"

# 8. Local web search (SearXNG) ------------------------------------------------------------------------------------
if ! is_done searxng; then
  step "Starting local web search (SearXNG), for looking up documentation"
  mkdir -p "$QWEN_HOME/searxng"
  if [ ! -f "$QWEN_HOME/searxng/settings.yml" ]; then
    cat > "$QWEN_HOME/searxng/settings.yml" <<EOF_SEARX
# SearXNG settings written by Qwen's installer.
use_default_settings: true
server:
  secret_key: "$(openssl rand -hex 32)"
  limiter: false
search:
  formats:
    - html
    - json
EOF_SEARX
  fi
  docker rm -f qwen-searxng >/dev/null 2>&1 || true
  retry 3 docker run -d --name qwen-searxng --restart unless-stopped -p 127.0.0.1:47630:8080 \
    -v "$QWEN_HOME/searxng:/etc/searxng" searxng/searxng >/dev/null \
    || note "SearXNG didn't start; Qwen works without it, but can't look things up while designing."
  done_step searxng
fi

# 9. What you made with the old assistant ---------------------------------------------------------------------------
step "Bringing over your personas and wake phrase from the old assistant"
"$QWEN" import-old "$HOME/assistant-home"

# 10. NOCA's workbench and sandboxes --------------------------------------------------------------------------------
if ! is_done noca-setup; then
  step "Setting up the workbench VM and NOCA's sandboxes (10 to 30 minutes the first time)"
  "$QWEN" noca setup --tag "$NOCA_TAG" || fail "NOCA's setup didn't finish; the lines above say which step."
  done_step noca-setup
fi

# 10a. The workbench's coding tools: once per version of the list (the core checks again before each project). Node,
# Go, and Rust come from their makers, checked against their published checksums (Ubuntu's are too old).
if is_done noca-setup && ! is_done toolchain-2; then
  step "Giving the workbench its coding tools: Python, Node LTS, Go, Rust, Java, Docker, gh (once; a few minutes)"
  "$QWEN" noca equip && done_step toolchain-2 \
    || note "The coding tools didn't install; Qwen tries again before its next project."
fi

# 10b. Reading the web: Obscura renders pages drawn by JavaScript (decision 30), and gh publishes projects.
if [ ! -x "$HOME/.local/bin/obscura" ]; then
  step "Getting Obscura, a headless browser engine for web pages drawn by JavaScript"
  scratch="$(mktemp -d)"
  if curl -fsSL -o "$scratch/obscura.tar.gz" \
      https://github.com/h4ckf0r0day/obscura/releases/latest/download/obscura-aarch64-macos.tar.gz \
      && tar -xzf "$scratch/obscura.tar.gz" -C "$scratch"; then
    mkdir -p "$HOME/.local/bin"
    for program in obscura obscura-worker; do
      found="$(find "$scratch" -type f -name "$program" | head -1)"
      [ -n "$found" ] && install -m 755 "$found" "$HOME/.local/bin/$program"
    done
  fi
  rm -rf "$scratch"
  if [ -x "$HOME/.local/bin/obscura" ]; then
    note "Obscura is in ~/.local/bin."
  else
    note "Obscura didn't download; Qwen still reads ordinary pages, just not ones drawn by JavaScript."
  fi
fi
if ! command -v gh >/dev/null 2>&1; then
  step "Getting GitHub's command, for publishing finished projects"
  brew install gh && note "To let Qwen publish to GitHub (it asks you every time), run \`gh auth login\` once." \
    || note "gh didn't install; publishing to GitHub can wait."
fi

# 10c. First start of each engine ----------------------------------------------------------------------------------
if ! is_done prepare; then
  step "Starting each model and voice once (Splash and speech-swift download their small extras now)"
  "$QWEN" prepare && done_step prepare || note "Some engines didn't start; \`qwenbot doctor\` says which."
fi

# 11. The app -------------------------------------------------------------------------------------------------------
step "Building the Qwen app"
QWEN_HOME="$QWEN_HOME" QWEN_COMMAND="$QWEN" "$APP_DIR/macos/Qwen/build.sh" --install \
  || fail "The app didn't build; paste the error lines above into the chat."

# 11b. A launcher on the Desktop: a link to the app, so Qwen starts (or its orb comes back) with a double-click. It
# shows the app's icon, the living orb as build.sh drew it. Something else already called Qwen there is left alone.
if [ -d "$HOME/Desktop" ] && [ -d "$HOME/Applications/Qwen.app" ]; then
  if [ ! -e "$HOME/Desktop/Qwen" ] || [ -L "$HOME/Desktop/Qwen" ]; then
    ln -sfn "$HOME/Applications/Qwen.app" "$HOME/Desktop/Qwen"
    touch "$HOME/Applications/Qwen.app"  # so Finder shows the new icon
    note "Qwen is on your Desktop: double-click it to start Qwen, or to bring the orb back."
  else
    note "Something called Qwen is already on your Desktop, so no launcher was added there."
  fi
fi

# 12. The wake phrase -----------------------------------------------------------------------------------------------
if ! is_done wakeword; then
  step "Teaching Qwen its wake phrase, \"Qwen wake up\" (a few minutes, unless you trained it before)"
  "$QWEN" wakeword train --if-missing && done_step wakeword \
    || note "The wake phrase isn't trained yet; tap the orb to talk, and run \`qwenbot wakeword train\` later."
fi

# 13. Open and check -----------------------------------------------------------------------------------------------
# The app runs Qwen's core, so it opens first and the check waits for the core: otherwise the check always reported
# the core as not running.
step "Opening Qwen"
open "$HOME/Applications/Qwen.app" || note "Open Qwen from ~/Applications."
core_up=""
for _ in $(seq 1 45); do
  port="$(cat "$QWEN_HOME/data/port" 2>/dev/null || true)"
  if [ -n "$port" ] && curl -fsS -m 2 "http://127.0.0.1:$port/api/health" >/dev/null 2>&1; then
    core_up=1
    break
  fi
  sleep 2
done
[ -n "$core_up" ] && note "Qwen's core is running." || note "Qwen's core hasn't answered yet; it may still be starting."

step "Checking everything"
"$QWEN" doctor || true

printf "\n%sQwen is installed and open.%s\n" "$BOLD" "$RESET"
cat <<'EOF_NOTES'

  - macOS will ask to let Qwen use the microphone: allow it, so you can talk to it.
  - It may ask to send notifications: allow it, so you hear about approvals and finished work.
  - Qwen builds projects in the workbench VM. It touches your Mac only with your approval.
  - To talk from your phone: open Tailscale on the Mac and sign in, then use the Devices tab.
  - Start what you say to Qwen with its name ("Qwen, what's on today?"); after it answers, carry on without it
    for a few seconds. It ignores everything else in the room.
  - To check every part end to end: `qwenbot selftest`. Problems? `qwenbot doctor`, and ~/qwen-home/app/docs/HANDOFF.md.
EOF_NOTES
