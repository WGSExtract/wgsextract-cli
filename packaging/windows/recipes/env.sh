# shellcheck shell=bash
# Sourced by each recipe's build.sh: the MSYS2 UCRT64 toolchain and the flags
# that make a static, self-contained Windows build of a Unix tool.
set -euo pipefail

# rattler-build runs this with MSYS2's bash; put UCRT64's GCC and static
# libraries first, whatever the caller's PATH.
export MSYSTEM=UCRT64
export PATH="/ucrt64/bin:/usr/bin:$PATH"

# CI opts in by creating this directory through the shared cache action.
# Masquerading wrappers also cover upstream Makefiles that hard-code gcc/g++.
cache_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)/out
if [ -f "$cache_root/compiler-cache/ccache.conf" ]; then
    CCACHE_DIR=$(cygpath -m "$cache_root/compiler-cache")
    export CCACHE_DIR
    export PATH="$cache_root/compiler-wrappers:$PATH"
fi

# rattler-build supplies the package prefix.
# shellcheck disable=SC2153
PREFIX_U=$(cygpath -u "$PREFIX")
BIN="$PREFIX_U/Library/bin"
mkdir -p "$BIN"

COMPAT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../compat" && pwd)
COMPAT_INC="$COMPAT/include"
mkdir -p "$SRC_DIR/.wgse"
COMPAT_OBJ=$(cygpath -u "$SRC_DIR")/.wgse/wgse_compat.o
gcc -O2 -Wall -D_FILE_OFFSET_BITS=64 -I"$COMPAT_INC" -c "$COMPAT/wgse_compat.c" -o "$COMPAT_OBJ"

# x86-64-v2 (SSE4.2/POPCNT; every x64 PC since ~2009) with generic tuning.
# Tools that need more pick it at run time (bwa-mem2 ships one binary per ISA).
OPT="-O3 -march=x86-64-v2 -mtune=generic"
# 64-bit off_t, and POSIX functions MinGW lacks.
# Other recipes use these flags after sourcing this file.
# shellcheck disable=SC2034
COMPAT_CPPFLAGS="-I$COMPAT_INC -include wgse_compat.h -D_FILE_OFFSET_BITS=64"
# Everything static (libgcc, libstdc++, winpthreads and the compression
# libraries), so the .exe needs only Windows' own DLLs.
STATIC_LDFLAGS="-static -s"
# Linked into every tool: besides the POSIX shims, its constructor makes all
# I/O binary, as on Unix (UCRT's binmode.o is empty).
COMPAT_LIBS="$COMPAT_OBJ -lpsapi"
JOBS=${CPU_COUNT:-4}

check_system_dlls() {
    local deps system_root
    # ldd reports MSYS2 paths even when SystemRoot is on another drive.
    system_root=$(cygpath -u "${SYSTEMROOT:-${SystemRoot:?Windows system root is not set}}") || return
    deps=$(ldd "$1") || return
    deps=$(grep -viF -- "${system_root%/}/" <<< "$deps" || true)
    if [ -n "$deps" ]; then
        printf '%s links non-system DLLs:\n%s\n' "$1" "$deps" >&2
        return 1
    fi
}

# install_exe NAME...: copy built executables into the package's bin and
# prove each runs and links only system DLLs.
install_exe() {
    local exe dest
    for exe in "$@"; do
        dest="$BIN/$(basename "${exe%.exe}").exe"
        install -m 755 "$exe" "$dest"
        check_system_dlls "$dest"
    done
}

# Default Windows tools opt into the path/record gate. Optional consumers of
# install_exe (GLIMPSE2) retain their separate qualification and release pipeline.
install_path_aware_exe() {
    local exe dest
    for exe in "$@"; do
        dest="$BIN/$(basename "${exe%.exe}").exe"
        "$(cygpath -u "$BUILD_PREFIX")/python.exe" "$COMPAT/../native_paths.py" \
            "$exe" "$dest" --result "$SRC_DIR/out/native-paths/$(basename "${exe%.exe}").json"
        check_system_dlls "$dest"
    done
}

# build_htslib DIR [CODEC_LINK_LIBS]: build static libhts and test its codecs
# with any additional allocator link libraries. Uses htslib's own
# MinGW support; regex from libsystre). Remote file access (libcurl, S3, GCS)
# and plugins are off: the CLI reads local files only.
HTS_LIBS="-lsystre -ltre -lintl -liconv $COMPAT_LIBS"
build_htslib() {
    local codec_libs="$HTS_LIBS ${2:-}"
    # Keep these measured flags scoped to HTS tools; other recipes retain OPT.
    OPT="$OPT -flto -minline-stringops-dynamically -minline-all-stringops"
    (
        cd "$1"
        ./configure --disable-libcurl --disable-gcs --disable-s3 --disable-plugins \
            CFLAGS="$OPT" LDFLAGS="$STATIC_LDFLAGS" LIBS="$HTS_LIBS"
        make -j"$JOBS" AR=gcc-ar lib-static htslib_static.mk
        cat > .wgse-cram-stop.mk <<'MAKEFILE'
include htslib_static.mk
.PHONY: codec-test
codec-test:
	$(CC) $(CFLAGS) -I. "$(CODEC_TEST)" $(HTSLIB_static_LDFLAGS) libhts.a $(HTSLIB_static_LIBS) $(CODEC_LIBS) -o .wgse-cram-stop.exe
	./.wgse-cram-stop.exe
	$(CC) $(CFLAGS) -I. "$(SEQ_TEST)" $(HTSLIB_static_LDFLAGS) libhts.a $(HTSLIB_static_LIBS) $(CODEC_LIBS) -o .wgse-bam-seq.exe
	./.wgse-bam-seq.exe
	$(CC) $(CFLAGS) -I. "$(BUFFER_TEST)" $(HTSLIB_static_LDFLAGS) libhts.a $(HTSLIB_static_LIBS) $(CODEC_LIBS) -o .wgse-cram-buffers.exe
	./.wgse-cram-buffers.exe
MAKEFILE
        make -f .wgse-cram-stop.mk codec-test CC=gcc CFLAGS="$OPT $STATIC_LDFLAGS" \
            CODEC_TEST="$COMPAT/../tests/cram_stop.c" \
            SEQ_TEST="$COMPAT/../tests/bam_seq.c" \
            BUFFER_TEST="$COMPAT/../tests/cram_buffers.c" CODEC_LIBS="$codec_libs"
    )
}
