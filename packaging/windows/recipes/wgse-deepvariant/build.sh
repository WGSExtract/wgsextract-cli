# shellcheck shell=bash
# shellcheck source-path=SCRIPTDIR
# shellcheck source=../env.sh
# The shared recipe is sourced through MSYS2's cygpath at build time.
# shellcheck disable=SC1091
set -euo pipefail
# rattler-build starts bash without a login shell, so cygpath isn't on PATH yet.
export PATH="/usr/bin:$PATH"
source "$(cygpath -u "$RECIPE_DIR")/../env.sh"

root=$(cygpath -m "$SRC_DIR")
licenses="$PREFIX_U/Library/share/licenses/wgse-deepvariant"
mkdir -p "$licenses"
# The licences of MSYS2's static libraries and of the compiler's runtime.
for package in bzip2 gcc gettext-runtime libdeflate libiconv libsystre libtre winpthreads xz zlib; do
    cp -r "/ucrt64/share/licenses/$package" "$licenses/"
done

build_htslib htslib

# Give ONNX Runtime a name of its own: Windows has an older onnxruntime.dll in
# System32, and conda's package puts one beside this program.
runtime=wgse-deepvariant-ort.dll
printf 'LIBRARY %s\nEXPORTS\n    OrtGetApiBase\n' "$runtime" > ort/lib/ort.def
dlltool -d ort/lib/ort.def -l ort/lib/onnxruntime.lib
install -m755 ort/lib/onnxruntime.dll "$BIN/$runtime"

# Short build paths: the generated protobuf headers nest deeply.
cmake -S native/deepvariant -B b -G Ninja \
    -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_C_COMPILER=gcc -DCMAKE_CXX_COMPILER=g++ \
    -DWGSE_HTSLIB_ROOT="$root/htslib" \
    -DWGSE_HTS_STATIC_DEPS="deflate;bz2;lzma;z;systre;tre;intl;iconv;$(cygpath -m "$COMPAT_OBJ");psapi" \
    -DZLIB_LIBRARY="$(cygpath -m /ucrt64/lib/libz.a)" \
    -DWGSE_ORT_ROOT="$root/ort" \
    -DWGSE_BUILD_JOBS="$JOBS"
cmake --build b --parallel "$JOBS"
cmake --install b --prefix "$root/stage"
strip stage/bin/wgse-deepvariant.exe

"$(cygpath -u "$BUILD_PREFIX")/python.exe" "$COMPAT/../native_paths.py" \
    stage/bin/wgse-deepvariant.exe "$BIN/wgse-deepvariant.exe" \
    --result "$SRC_DIR/out/native-paths/wgse-deepvariant.json"

# Every DLL is Windows' own, in this package or in vc14_runtime, and none of
# them opens network connections.
"$(cygpath -u "$BUILD_PREFIX")/python.exe" "$COMPAT/../check_imports.py" \
    "$BIN/wgse-deepvariant.exe" "$BIN/$runtime" --bundled "$runtime" \
    --bundled msvcp140.dll --bundled msvcp140_1.dll \
    --bundled vcruntime140.dll --bundled vcruntime140_1.dll

cp stage/share/licenses/wgse-deepvariant/* "$licenses/"
cp htslib/LICENSE "$licenses/htslib-LICENSE"
cp htslib/htscodecs/LICENSE.md "$licenses/htscodecs-LICENSE.md"
cp ort/LICENSE "$licenses/onnxruntime-LICENSE"
cp ort/ThirdPartyNotices.txt "$licenses/onnxruntime-ThirdPartyNotices.txt"
