#!/usr/bin/env bash
# Clones the AGPL-3.0 Sellbird engine at a pinned commit into services/sellbird-engine (kept as a separate checkout, not vendored).
set -euo pipefail
cd "$(dirname "$0")/.."
PIN=6b118c61ce5a855268708a26264b0288fe2ee258
[ -d services/sellbird-engine/.git ] || git clone https://github.com/ethanplusai/sellbird.git services/sellbird-engine
git -C services/sellbird-engine fetch -q && git -C services/sellbird-engine checkout -q "$PIN"
echo "Sellbird engine pinned at $PIN"
