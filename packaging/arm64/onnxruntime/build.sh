#!/usr/bin/env bash
set -euo pipefail

if [[ $(uname -s) != Linux || $(uname -m) != aarch64 ]]; then
    echo "Build the ARM CPU package on Linux aarch64." >&2
    exit 1
fi

# Rattler verifies the archive SHA-256 before unpacking ort-src.
test "$(cat ort-src/VERSION_NUMBER)" = 1.31.0
for change in \
    0001-reuse-sme-convolution-filters.patch \
    0002-check-reuse-with-mlas-test-hooks.patch \
    0003-build-stateless-selector-with-gcc16.patch
do
    patch --directory=ort-src --batch --forward --fuzz=0 -p1 < "ort-recipe/patches/$change"
done

# Use ORT's own dependency hashes, not a mixture of system and bundled Abseil.
# shellcheck disable=SC2086
cmake -S ort-src/cmake -B ort-build -G Ninja ${CMAKE_ARGS:-} \
    -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_LIBDIR=lib \
    -DCMAKE_INSTALL_PREFIX="$PWD/ort-prefix" -DCMAKE_POLICY_VERSION_MINIMUM=3.5 \
    -DFETCHCONTENT_TRY_FIND_PACKAGE_MODE=NEVER \
    -Donnxruntime_BUILD_SHARED_LIB=ON -Donnxruntime_USE_KLEIDIAI=ON \
    -Donnxruntime_ENABLE_PYTHON=OFF -Donnxruntime_BUILD_UNIT_TESTS=OFF
grep -Fx 'onnxruntime_USE_KLEIDIAI:BOOL=ON' ort-build/CMakeCache.txt
cmake --build ort-build --target onnxruntime onnxruntime_providers_shared --parallel "${CPU_COUNT:-2}"
cmake --install ort-build

# The native port includes core/session/onnxruntime_cxx_api.h. Upstream's
# install flattens these headers; preserve conda's layout in the build prefix.
mkdir -p ort-prefix/include/onnxruntime/core/session
cp ort-prefix/include/onnxruntime/*.h ort-prefix/include/onnxruntime/core/session/
runtime=libwgse-deepvariant-ort.so.1
install -Dm755 ort-prefix/lib/libonnxruntime.so.1 "$PREFIX/lib/$runtime"
patchelf --set-soname "$runtime" "$PREFIX/lib/$runtime"
licenses="$PREFIX/share/licenses/wgse-deepvariant"
mkdir -p "$licenses"
cp ort-src/LICENSE "$licenses/onnxruntime-LICENSE"
cp ort-src/ThirdPartyNotices.txt "$licenses/onnxruntime-ThirdPartyNotices.txt"
cp ort-recipe/NOTICE.txt "$licenses/onnxruntime-NOTICE.txt"
cp ort-build/_deps/kleidiai-src/LICENSES/Apache-2.0.txt "$licenses/kleidiai-Apache-2.0.txt"
cp ort-build/_deps/kleidiai-src/LICENSES/BSD-3-Clause.txt "$licenses/kleidiai-BSD-3-Clause.txt"
