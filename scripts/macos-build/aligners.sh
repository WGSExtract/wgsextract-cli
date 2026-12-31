#!/usr/bin/env bash
set -euo pipefail
# shellcheck source=scripts/macos-build/common.sh
source "$(dirname "$0")/common.sh"
out=$1
jobs=$2
export MACOSX_DEPLOYMENT_TARGET=13.0
prepare_macos_sdk

cmake_args=(-DCMAKE_BUILD_TYPE=Release -DCMAKE_OSX_DEPLOYMENT_TARGET="$MACOSX_DEPLOYMENT_TARGET" -DFETCHCONTENT_BASE_DIR="$out/deps")
cmake -S native -B "$out/build-test" "${cmake_args[@]}"
cmake --build "$out/build-test" -j "$jobs"
ctest --test-dir "$out/build-test" --output-on-failure

cmake -S native -B "$out/build" "${cmake_args[@]}" -DBUILD_TESTING=OFF
cmake --build "$out/build" -j "$jobs"
cmake --install "$out/build" --prefix "$out/prefix"
mkdir -p "$out/packages"
: > "$out/minos.txt"
for tool in wgse-bwa wgse-bwa-mem2 wgse-bwa-mem3 wgse-minimap2; do
  binary="$out/prefix/bin/$tool"
  version=$("$binary" --version | sed -n 's/^[^ ]* \([^;]*\);.*/\1/p')
  test -n "$version"
  check_macos_binary "$binary" "$out/minos.txt"
  case "$tool" in
    wgse-minimap2) native/minimap2/tests/smoke.sh "$binary" "$out/smoke-$tool" ;;
    *) native/tests/smoke.sh "$binary" "$out/smoke-$tool" metal ;;
  esac
  if [[ "$tool" == wgse-bwa || "$tool" == wgse-bwa-mem2 ]]; then
    pixi exec --spec "python 3.13.*" -- python packaging/windows/native_paths.py "$binary" \
      --result "$out/native-paths/$tool.json"
  fi
  package="$tool-$version-macos-arm64"
  stage="$out/stage/$package"
  mkdir -p "$stage/bin" "$stage/share/licenses"
  cp "$binary" "$stage/bin/"
  cp -R "$out/prefix/share/licenses/$tool" "$stage/share/licenses/"
  tar -C "$out/stage" -czf "$out/packages/$package.tar.gz" "$package"

  # wgse-bwa-mem2 changes which records auto writes. Keep it standalone.
  if [[ "$tool" == wgse-bwa-mem2 ]]; then continue; fi
  WGSE_TOOL="$tool" WGSE_TOOL_VERSION="$version" WGSE_STAGE="$stage" \
    pixi exec --spec rattler-build==0.77.0 -- rattler-build build \
      --recipe-dir packaging/macos-aligners --target-platform osx-arm64 \
      --output-dir "$out/conda" --no-build-id
  artifacts=("$out/conda/osx-arm64/$tool-$version-"*.conda)
  if [[ ${#artifacts[@]} != 1 || ! -f "${artifacts[0]}" ]]; then
    echo "Expected one conda package for $tool $version" >&2
    exit 1
  fi
  cp "${artifacts[0]}" "$out/packages/"
done
