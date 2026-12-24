# shellcheck shell=bash
# shellcheck source-path=SCRIPTDIR
set -euo pipefail
export PATH="/usr/bin:$PATH"
# shellcheck source=../env.sh
source "$(cygpath -u "$RECIPE_DIR")/../env.sh"
recipe=$(cygpath -u "$RECIPE_DIR")
(
    cd hts || exit
    ./configure --disable-libcurl --disable-gcs --disable-s3 --disable-plugins \
        --disable-bz2 --disable-lzma --with-libdeflate CFLAGS="-O2" \
        LDFLAGS="-static" LIBS="-lsystre -ltre -lintl -liconv -lpsapi"
    make -j"$JOBS" lib-static
)
cmake -S "$recipe" -B out/build -G Ninja -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_C_COMPILER=gcc -DCMAKE_CXX_COMPILER=g++ "-DWGSE_SOURCE=$(pwd -W)"
cmake --build out/build --parallel "$JOBS"
bash "$recipe/../../tests/mem3_baseline.sh" out/build/wgse-bwa-mem3{,-compact}.exe
"$(cygpath -u "$BUILD_PREFIX")/python.exe" "$recipe/qualify.py" \
    out/build "$BIN" out/gates x64
check_system_dlls "$BIN/wgse-bwa-mem3.exe"
check_system_dlls "$BIN/wgse-bwa-mem3-compact.exe"
check_system_dlls "$BIN/wgse-bwa-mem3.engine.dll"
check_system_dlls "$BIN/wgse-bwa-mem3-compact.engine.dll"
