# shellcheck shell=bash
# shellcheck source-path=SCRIPTDIR
# shellcheck source=../env.sh
# The shared recipe is sourced through MSYS2's cygpath at build time.
# shellcheck disable=SC1091
source "$(cygpath -u "$RECIPE_DIR")/../env.sh"

root=$(cygpath -m "$SRC_DIR")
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
    -DWGSE_HTS_STATIC_DEPS="deflate;bz2;lzma;z;systre;tre;intl;iconv;$(cygpath -m "$COMPAT_OBJ");psapi;ws2_32" \
    -DZLIB_LIBRARY="$(cygpath -m /ucrt64/lib/libz.a)" \
    -DWGSE_ORT_ROOT="$root/ort" \
    -DWGSE_BUILD_JOBS="$JOBS"
cmake --build b --parallel "$JOBS"
cmake --install b --prefix "$root/stage"

"$(cygpath -u "$BUILD_PREFIX")/python.exe" "$COMPAT/../native_paths.py" \
    stage/bin/wgse-deepvariant.exe "$BIN/wgse-deepvariant.exe" \
    --result "$SRC_DIR/out/native-paths/wgse-deepvariant.json"

# Every DLL is Windows' own, in this package or in vc14_runtime, and nothing
# here can open a network connection.
imports=$(for image in "$BIN/wgse-deepvariant.exe" "$BIN/$runtime"; do
    objdump -p "$image" | sed -n 's/^\s*DLL Name: //p'
done | tr '[:upper:]' '[:lower:]' | sort -u)
system=$(cygpath -u "${SYSTEMROOT:-${SystemRoot:?Windows system root is not set}}")/System32
for dll in $imports; do
    case $dll in
        winhttp.dll | wininet.dll | libcurl*)
            echo "wgse-deepvariant must not use the network: $dll" >&2
            exit 1 ;;
        "$runtime" | msvcp140.dll | msvcp140_1.dll | vcruntime140.dll | vcruntime140_1.dll) ;;
        api-ms-win-*) ;;
        lib*) echo "wgse-deepvariant isn't self-contained: $dll" >&2; exit 1 ;;
        *) [ -f "$system/$dll" ] || { echo "Unknown DLL: $dll" >&2; exit 1; } ;;
    esac
done

licenses="$PREFIX_U/Library/share/licenses/wgse-deepvariant"
mkdir -p "$licenses"
cp stage/share/licenses/wgse-deepvariant/* "$licenses/"
cp htslib/LICENSE "$licenses/htslib-LICENSE"
cp htslib/htscodecs/LICENSE.md "$licenses/htscodecs-LICENSE.md"
cp ort/LICENSE "$licenses/onnxruntime-LICENSE"
cp ort/ThirdPartyNotices.txt "$licenses/onnxruntime-ThirdPartyNotices.txt"
# MSYS2's static libraries, and the compiler's runtime.
for package in bzip2 gcc-libs gettext libdeflate libiconv libsystre libtre-git winpthreads xz zlib; do
    [ -d "/ucrt64/share/licenses/$package" ] ||
        { echo "No licence folder for $package" >&2; exit 1; }
    mkdir -p "$licenses/$package"
    cp -r "/ucrt64/share/licenses/$package/." "$licenses/$package/"
done
