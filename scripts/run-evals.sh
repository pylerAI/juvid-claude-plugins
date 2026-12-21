#!/usr/bin/env bash
# Run the juvid behaviour evals. The evals live in evals/juvid/, outside the plugin folder, so
# they are not shipped with the plugin; `claude plugin eval` only reads evals inside the plugin
# root, so copy both into a temporary folder and run there. Results land in evals/juvid/results/.
# Extra arguments go to `claude plugin eval`, e.g.: scripts/run-evals.sh --allow-tools Bash --no-publish
set -euo pipefail
repo="$(cd "$(dirname "$0")/.." && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
cp -R "$repo/plugins/juvid" "$tmp/juvid"
rsync -a --exclude results "$repo/evals/juvid/" "$tmp/juvid/evals/"
out="$repo/evals/juvid/results/$(date -u +%Y-%m-%dT%H-%M-%SZ)"
mkdir -p "$out"
claude plugin eval "$tmp/juvid" --output-dir "$out" --report "$out/report.html" "$@"
