#!/usr/bin/env bash
set -euxo pipefail
# The CUDA backend is built for x86-64 only (rattler-build sets target_platform).
cuda=OFF
[ "${target_platform:?}" != linux-64 ] || cuda=ON
# CMAKE_ARGS (conda-build's toolchain settings) is a list of arguments.
# shellcheck disable=SC2086
cmake -S native -B build -G Ninja ${CMAKE_ARGS} \
    -DCMAKE_BUILD_TYPE=Release \
    -DBUILD_TESTING=OFF \
    -DWGSE_CUDA="$cuda" \
    -DWGSE_BWA_MEM3=OFF \
    -DWGSE_MINIMAP2=OFF \
    -DFETCHCONTENT_SOURCE_DIR_BWA="$SRC_DIR/bwa" \
    -DFETCHCONTENT_SOURCE_DIR_MEM3="$SRC_DIR/mem3" \
    -DFETCHCONTENT_FULLY_DISCONNECTED=ON
cmake --build build --parallel "${CPU_COUNT:-2}"
cmake --install build --prefix "$PREFIX"
"$BUILD_PREFIX/bin/python" "$RECIPE_DIR/../windows/native_paths.py" "$PREFIX/bin/wgse-bwa" \
    --result out/native-paths/wgse-bwa.json
