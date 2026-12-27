#!/usr/bin/env bash
set -euxo pipefail
# Rattler isolates the caller's environment. Opt in only when CI's shared
# action has prepared a cache; normal package builds remain cache-free.
cache_dir="$(cd "$RECIPE_DIR/../.." && pwd)/out/compiler-cache"
if [ -f "$cache_dir/ccache.conf" ]; then
    export CCACHE_DIR="$cache_dir"
    CMAKE_C_COMPILER_LAUNCHER=$(command -v ccache)
    export CMAKE_C_COMPILER_LAUNCHER
    export CMAKE_CXX_COMPILER_LAUNCHER="$CMAKE_C_COMPILER_LAUNCHER"
fi
prefix_path="$PREFIX"
if [[ ${1:-} == linux-aarch64 ]]; then
    bash ort-recipe/build.sh
    prefix_path="$PWD/ort-prefix;$PREFIX"
fi
# CMAKE_ARGS (conda-build's toolchain settings) is a list of arguments.
# shellcheck disable=SC2086
cmake -S native/deepvariant -B build -G Ninja ${CMAKE_ARGS} \
    -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_PREFIX_PATH="$prefix_path" \
    -DWGSE_BUILD_JOBS="${CPU_COUNT:-2}"
cmake --build build --parallel "${CPU_COUNT:-2}"
cmake --install build --prefix "$PREFIX"
if [[ ${1:-} == linux-aarch64 ]]; then
    # Keep the patched library private to this binary, even alongside conda's ORT.
    patchelf --replace-needed libonnxruntime.so.1 libwgse-deepvariant-ort.so.1 \
        "$PREFIX/bin/wgse-deepvariant"
    patchelf --print-needed "$PREFIX/bin/wgse-deepvariant" | grep -Fx libwgse-deepvariant-ort.so.1
fi
