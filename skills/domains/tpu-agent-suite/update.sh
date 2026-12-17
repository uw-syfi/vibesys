#!/usr/bin/env bash
# Re-vendor TPU kernel and roofline skills from google-pytorch/tpu-agent-suite (Apache-2.0).
# Usage: ./update.sh [git-ref]   (default: the pinned commit below)
#
# Upstream skills are templates for the suite's own compiler, so they are not
# copied verbatim: render.py resolves their {{...}} tokens and bundles the
# references and scripts each one reaches. See README.md.
set -euo pipefail

REPO="https://github.com/google-pytorch/tpu-agent-suite.git"
PINNED="768609768939f9585cd76e0966e7ac9f2c26523a"
REF="${1:-$PINNED}"
SKILLS=(write-tpu-kernels code-reference roofline-analysis)

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

git clone "$REPO" "$TMP/tas"
git -C "$TMP/tas" checkout "$REF"

rm -rf "$HERE/skills"
mkdir -p "$HERE/skills"
python3 "$HERE/render.py" "$TMP/tas/package" "$HERE/skills" "${SKILLS[@]}"

cp "$TMP/tas/LICENSE" "$HERE/LICENSE"

echo "Re-vendored ${#SKILLS[@]} TPU skills from $REPO @ $(git -C "$TMP/tas" rev-parse HEAD)"
echo "Remember to update the pinned commit in README.md and this script."
