#!/usr/bin/env bash
# Rebuilds the README's terminal pictures (assets/demo-*.gif and bench-*.png) from the tapes next to this file.
# Needs vhs and the JetBrains Mono font:  brew install vhs && brew install --cask font-jetbrains-mono
# and the project environment:            uv sync --all-extras
# The CLI recording runs real agents, so export a key first:  export ANTHROPIC_API_KEY=...
# (set ANTHROPIC_BASE_URL too if you use a gateway). The key is read from the environment and never shown.
# Run from anywhere:                      assets/src/render.sh [cli|bench]
set -euo pipefail
cd "$(dirname "$0")/../.."
work="$(mktemp -d)"
only="${1:-all}"

# vhs reads one tape, so the theme, the window size, the shared settings and the scene are joined into one file.
# Set commands must come before the first command, which is why the size is written before common.tape.
build() { # name theme output height scene
  local tape="$work/$1-$2.tape"
  cat "assets/src/theme-$2.tape" > "$tape"
  printf 'Output "%s"\nSet Height %s\n' "$3" "$4" >> "$tape"
  cat assets/src/common.tape >> "$tape"
  sed "s|\$VHS_OUT|assets/bench-$2.png|" "assets/src/$5.tape" >> "$tape"
  vhs "$tape"
}

for theme in dark light; do
  [ "$only" = bench ] || build cli "$theme" "assets/demo-$theme.gif" 600 cli
  [ "$only" = cli ] || build bench "$theme" "$work/bench-$theme.gif" 520 bench
done
rm -rf "$work"
