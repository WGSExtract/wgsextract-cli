#!/usr/bin/env bash
set -euo pipefail
# shellcheck source=scripts/macos-build/common.sh
source "$(dirname "$0")/common.sh"
out=$1
jobs=$2
weights_dir=$3
export MACOSX_DEPLOYMENT_TARGET=14.0
prepare_macos_sdk

cmake -S native/deepvariant -B "$out/build" -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_OSX_DEPLOYMENT_TARGET="$MACOSX_DEPLOYMENT_TARGET" -DWGSE_BUILD_JOBS="$jobs"
cmake --build "$out/build" -j "$jobs"
cmake --install "$out/build" --prefix "$out/prefix"
binary="$out/prefix/bin/wgse-deepvariant"
: > "$out/minos.txt"
check_macos_binary "$binary" "$out/minos.txt"
native/deepvariant/tests/smoke.sh "$binary" "$weights_dir" "$out/smoke"
version=$("$binary" --version | sed -n '1s/^[^ ]* \([^ ]*\) .*/\1/p')
test -n "$version"
mkdir -p "$out/packages"
package="wgse-deepvariant-$version-macos-arm64"
mkdir -p "$out/stage/$package"
cp -R "$out/prefix/bin" "$out/prefix/share" "$out/stage/$package/"
tar -C "$out/stage" -czf "$out/packages/$package.tar.gz" "$package"
# Google distributes the models under DeepVariant's BSD-3-Clause licence.
weights=wgse-deepvariant-weights-1.10.0-wgs
mkdir -p "$out/stage/$weights"
cp -R "$weights_dir/." "$out/stage/$weights/"
cp "$out/prefix/share/licenses/wgse-deepvariant/DeepVariant-LICENSE" "$out/stage/$weights/LICENSE"
tar -C "$out/stage" -czf "$out/packages/$weights.tar.gz" "$weights"
