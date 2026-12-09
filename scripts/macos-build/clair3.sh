#!/usr/bin/env bash
set -euo pipefail
out=$1
pixi exec --spec rattler-build==0.77.0 -- rattler-build build \
  --no-build-id -c conda-forge -c bioconda \
  --recipe-dir packaging/wgse-clair3 --target-platform osx-arm64 \
  --output-dir "$out/conda"
compgen -G "$out/conda/osx-arm64/wgse-clair3-*.conda"
# The recipe tests that the package ships no Mach-O to read with otool.
mkdir -p "$out"
printf 'n/a\n' > "$out/minos.txt"
