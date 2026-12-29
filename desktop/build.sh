#!/usr/bin/env bash
# Build the macOS app: ./desktop/build.sh [--install] [--open]
#   --install  copy it to ~/Applications
#   --open     launch it when built
# Installs what is missing: rustup (through Homebrew), an up-to-date stable Rust, the Tauri CLI.
set -euo pipefail

install=0 open_app=0
for a in "$@"; do
  case "$a" in
    --install) install=1 ;;
    --open) open_app=1 ;;
    *) echo "usage: $0 [--install] [--open]" >&2; exit 2 ;;
  esac
done

cd "$(dirname "$0")"
[ "$(uname)" = Darwin ] || { echo "The desktop app builds on macOS only." >&2; exit 1; }
xcode-select -p >/dev/null 2>&1 || {
  echo "Needs Xcode or its command line tools: run  xcode-select --install  and try again." >&2
  exit 1
}

# Homebrew's rustup is keg-only, so it is not on PATH by default.
export PATH="$HOME/.cargo/bin:/opt/homebrew/opt/rustup/bin:/usr/local/opt/rustup/bin:$PATH"
if ! command -v rustup >/dev/null; then
  if command -v brew >/dev/null; then
    brew install rustup
  else
    echo "Needs Rust: install it from https://rustup.rs (or Homebrew, then brew install rustup)." >&2
    exit 1
  fi
fi

# An older stable cannot install the current tauri-cli, so always update.
rustup update stable --no-self-update
export RUSTUP_TOOLCHAIN=stable          # even when another toolchain is the default or a directory override
command -v cargo-tauri >/dev/null || cargo install tauri-cli --version "^2.12" --locked

cargo tauri build --bundles app
app="src-tauri/target/release/bundle/macos/Worklog.app"

if [ "$install" = 1 ]; then
  rm -rf "$HOME/Applications/Worklog.app"
  mkdir -p "$HOME/Applications"
  cp -R "$app" "$HOME/Applications/"
  app="$HOME/Applications/Worklog.app"
fi
echo "Built: $app"
[ "$open_app" = 1 ] && open "$app"
exit 0
