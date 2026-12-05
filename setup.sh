#!/bin/bash
# One-time setup of the content studio on a Mac. Safe to re-run.
#   ./setup.sh                 install tools (Python env, ffmpeg, Whisper, renderer) and write local.env
#   ./setup.sh <pipeline>      …then also turn on that pipeline's background watcher
# Needs: macOS, git, Xcode command-line tools (xcode-select --install), Python 3.10+, Node 18+ (22 recommended),
# and Claude Code signed in (`claude` once) — the auto-editor uses it to write titles and flags.
set -eu
ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"
say() { printf '\n\033[1m%s\033[0m\n' "$*"; }

say "1/5 Python environment"
[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip imageio-ffmpeg osxphotos
mkdir -p tools/bin
ln -sf "$(.venv/bin/python -c 'import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())')" tools/bin/ffmpeg
tools/bin/ffmpeg -hide_banner -version | head -1

say "2/5 Whisper (speech-to-text, runs locally)"
W=tools/src/whisper.cpp
[ -d "$W" ] || git clone --depth 1 https://github.com/ggml-org/whisper.cpp "$W"
if [ ! -x "$W/build/bin/whisper-cli" ]; then
  cmake -S "$W" -B "$W/build" -DCMAKE_BUILD_TYPE=Release -DWHISPER_BUILD_TESTS=OFF >/dev/null
  cmake --build "$W/build" -j"$(sysctl -n hw.ncpu)" --config Release >/dev/null
fi
[ -f "$W/models/ggml-small.en.bin" ] || bash "$W/models/download-ggml-model.sh" small.en

say "3/5 Node for the renderer"
NODE_BIN=""
if command -v node >/dev/null && [ "$(node -p 'process.versions.node.split(".")[0]')" -ge 18 ] 2>/dev/null; then
  NODE_BIN="$(dirname "$(command -v node)")"
fi
if [ -z "$NODE_BIN" ] && [ -s "$HOME/.nvm/nvm.sh" ]; then
  . "$HOME/.nvm/nvm.sh"; nvm install 22 >/dev/null; NODE_BIN="$(dirname "$(nvm which 22)")"
fi
[ -n "$NODE_BIN" ] || { echo "Install Node 22 (https://nodejs.org or nvm) and re-run."; exit 1; }
echo "node: $NODE_BIN"

say "4/5 Renderer packages"
(cd render && PATH="$NODE_BIN:$PATH" npm ci --silent)

say "5/5 Machine settings (local.env)"
if [ ! -f local.env ]; then
  macos_major="$(sw_vers -productVersion | cut -d. -f1)"
  {
    echo "# This machine only — never committed."
    echo "NODE_BIN=$NODE_BIN"
    if [ "$macos_major" -lt 13 ]; then
      echo "# macOS $macos_major: render with installed Chrome (Remotion's own browser needs macOS 13+)"
      echo "RENDER_BROWSER=/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    fi
    echo "RENDER_CONCURRENCY=$([ "$(sysctl -n hw.ncpu)" -ge 8 ] && echo 2 || echo 1)"
  } > local.env
  echo "wrote local.env"
else
  echo "local.env exists; left as is"
fi
command -v claude >/dev/null || echo "NOTE: Claude Code not found — drafts will use plain first-sentence titles until it's installed and signed in."

if [ -n "${1:-}" ]; then
  P="pipelines/$1"
  [ -f "$P/pipeline.json" ] || { echo "No pipeline '$1'. Copy pipelines/example to pipelines/$1 and edit it first."; exit 1; }
  [ -f "$P/local.env" ] || { cp pipelines/example/local.env.example "$P/local.env"; echo "Created $P/local.env — set DRIVE_ROOT, then re-run ./setup.sh $1"; exit 0; }
  say "Watcher for '$1'"
  bash engine/install-watcher.sh "$1"
fi
say "Done."
