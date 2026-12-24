#!/usr/bin/env bash
set -euxo pipefail
# The published recipe builds stock with CUDA. The separate --compact
# package needs git and, on ARM, the pinned sse2neon source in $SRC_DIR/neon.
backend=(-DWGSE_CUDA=ON)
testing=OFF
if [[ ${1:-} == --compact ]]; then
    backend=(-DWGSE_MEM3_COMPACT_ONLY=ON -DWGSE_CUDA=OFF)
    testing=ON
    if [[ -d "$SRC_DIR/neon" ]]; then
        backend+=("-DFETCHCONTENT_SOURCE_DIR_MEM3_NEON=$SRC_DIR/neon")
    fi
fi
# CMAKE_ARGS (conda-build's toolchain settings) is a list of arguments.
# shellcheck disable=SC2086
cmake -S native -B build -G Ninja ${CMAKE_ARGS} \
    -DCMAKE_BUILD_TYPE=Release \
    -DBUILD_TESTING="$testing" \
    -DWGSE_BWA=OFF \
    -DWGSE_BWA_MEM3=ON \
    -DWGSE_MINIMAP2=OFF \
    "${backend[@]}" \
    -DFETCHCONTENT_SOURCE_DIR_MEM3="$SRC_DIR/mem3" \
    -DFETCHCONTENT_SOURCE_DIR_MEM3_LIBSAIS="$SRC_DIR/libsais" \
    -DFETCHCONTENT_SOURCE_DIR_MEM3_MIMALLOC="$SRC_DIR/mimalloc" \
    -DFETCHCONTENT_SOURCE_DIR_MEM3_ZLIBNG="$SRC_DIR/zlib-ng" \
    -DFETCHCONTENT_SOURCE_DIR_MEM3_LIBDEFLATE="$SRC_DIR/libdeflate" \
    -DWGSE_MEM3_HTSLIB_URL="$SRC_DIR/htslib-1.21.tar.bz2" \
    -DFETCHCONTENT_FULLY_DISCONNECTED=ON
cmake --build build --parallel "${CPU_COUNT:-2}"
if [[ "$testing" == ON ]]; then
    ctest --test-dir build --output-on-failure
fi
cmake --install build --prefix "$PREFIX"
