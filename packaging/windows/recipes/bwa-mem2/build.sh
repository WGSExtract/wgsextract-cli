# shellcheck shell=bash
# shellcheck source-path=SCRIPTDIR
# shellcheck source=../env.sh
# The shared recipe is sourced through MSYS2's cygpath at build time.
source "$(cygpath -u "$RECIPE_DIR")/../env.sh"
INC=$(cygpath -u "$RECIPE_DIR")/include

# Baseline ISA, as for the dispatcher; do not install this build-only helper.
gcc -O2 -Wall -static -s "$(cygpath -u "$RECIPE_DIR")/cpu_probe.c" \
    -o "$(cygpath -u "$SRC_DIR")/.wgse/bwa-mem2-cpu-probe.exe"

# One build per instruction set, like upstream's `make multi`, without
# safestringlib (the UCRT has the functions; see include/).
for isa in sse41 sse42 avx avx2 avx512; do
    rm -f src/*.o libbwa.a
    exe=bwa-mem2.$isa
    [ "$isa" = avx512 ] && exe=bwa-mem2.avx512bw
    CXXFLAGS="-g0" make -j"$JOBS" arch=$isa EXE=$exe.exe CXX=g++ SAFE_STR_LIB= \
        CPPFLAGS="-DENABLE_PREFETCH -DV17=1 -DMATE_SORT=0 -DSAIS=1 $COMPAT_CPPFLAGS -include $INC/wgse_index_io.h" \
        INCLUDES="-Isrc -I$INC" \
        LIBS="-L. -lbwa -lpthread -lm -lz $COMPAT_LIBS $STATIC_LDFLAGS" \
        $exe.exe
    install_path_aware_exe $exe.exe
    if [ "$isa" = sse41 ]; then
        TEST_DIR=out/wgse-mem2-regression
        mkdir -p "$TEST_DIR"
        "$(cygpath -u "$BUILD_PREFIX")/python.exe" \
            "$(cygpath -u "$RECIPE_DIR")/../../../../native/tests/test_mem2_contig_start.py" \
            "./$exe.exe" "$TEST_DIR/contig-start"
        read -r -a compat_cppflags <<< "$COMPAT_CPPFLAGS"
        read -r -a compat_libs <<< "$COMPAT_LIBS"
        read -r -a static_ldflags <<< "$STATIC_LDFLAGS"
        g++ -O2 "${compat_cppflags[@]}" -include "$INC/wgse_index_io.h" \
            -Isrc -I"$INC" "$(cygpath -u "$RECIPE_DIR")/../../tests/mem2_io.cpp" \
            -L. -lbwa -lpthread -lm -lz "${compat_libs[@]}" "${static_ldflags[@]}" \
            -o "$TEST_DIR/mem2-io.exe"
        "$TEST_DIR/mem2-io.exe" "$TEST_DIR/seek.bin" "$TEST_DIR/mini.fa"
        (
            cd "$TEST_DIR" || exit
            ../../bwa-mem2.sse41.exe index mini.fa
            sha256sum --check "$(cygpath -u "$RECIPE_DIR")/tiny-index.sha256"
        )
    fi
done

# The launcher picks one at run time (see runsimd_win.c).
gcc -O2 -Wall -static -s "$(cygpath -u "$RECIPE_DIR")/runsimd_win.c" -o bwa-mem2.exe
install_path_aware_exe bwa-mem2.exe

# Preserve the original receipt outside rattler-build's temporary work folder.
# CI retains it with the packages, but it is not installed or released.
install -D -m 644 "$(cygpath -u "$SRC_DIR")/out/native-paths/bwa-mem2.avx512bw.json" \
    "$cache_root/native-paths/bwa-mem2.avx512bw.json"
