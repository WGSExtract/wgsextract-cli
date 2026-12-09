#!/usr/bin/env bash
set -euo pipefail
out=$1
rm -f "$out/minos.txt"
rattler_build=(pixi exec --spec rattler-build==0.77.0 -- rattler-build)
"${rattler_build[@]}" build \
  --no-build-id -c conda-forge -c bioconda \
  --recipe-dir packaging/wgse-clair3 --target-platform osx-arm64 \
  --output-dir "$out/conda"
shopt -s nullglob
packages=("$out/conda/osx-arm64/"wgse-clair3-*.conda)
if [[ ${#packages[@]} != 1 ]]; then
  echo 'Expected exactly one wgse-clair3 Conda package' >&2
  exit 1
fi

# Check the artifact itself. Do not follow symlinks to dependencies.
extracted=$(mktemp -d "$out/clair3-check.XXXXXX")
trap 'rm -rf "$extracted"' EXIT
"${rattler_build[@]}" package extract --dest "$extracted" "${packages[0]}"
file_types=$(find "$extracted" -type f -exec file -b -E {} +)
if grep 'Mach-O' <<< "$file_types"; then
  echo 'wgse-clair3 package must not ship Mach-O files' >&2
  exit 1
fi
printf 'n/a\n' > "$out/minos.txt"
