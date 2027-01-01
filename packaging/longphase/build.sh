#!/usr/bin/env bash
set -euo pipefail

# These two files have CRLF endings in the upstream archive.
sed -i 's/\r$//' Phasing.cpp Haplotag.cpp
patch --batch --forward -p1 < "$RECIPE_DIR/patches/0001-keep-getopt-return-values-as-int.patch"

export CPPFLAGS="${CPPFLAGS:-} -I$PREFIX/include"
export LDFLAGS="${LDFLAGS:-} -L$PREFIX/lib"
# The top-level Makefile replaces CPPFLAGS for its C++ targets.
export CPATH="$PREFIX/include${CPATH:+:$CPATH}"
printf '5.3.0-0-g0000000\n' > jemalloc/VERSION
autoreconf -if
configure_args=(--prefix="$PREFIX")
if [[ ${target_platform:?} == linux-aarch64 ]]; then
    configure_args+=(--with-lg-page=16)
fi
./configure "${configure_args[@]}"
if [[ $target_platform == linux-aarch64 ]]; then
    # This source always defines LG_HUGEPAGE (default 21 without detection).
    # Record the detected value rather than choosing a new huge-page default.
    awk '
        $1 == "#define" && $2 == "LG_PAGE" { page = $3; pages++ }
        $1 == "#define" && $2 == "LG_HUGEPAGE" { huge = $3; huge_pages++ }
        END {
            printf "jemalloc LG_PAGE=%s LG_HUGEPAGE=%s\n", page, huge
            if (pages != 1 || page !~ /^16$/ || huge_pages != 1 ||
                huge !~ /^[1-9][0-9]*$/ || huge + 0 < 16) {
                print "Invalid ARM64 jemalloc page configuration: require LG_PAGE=16 and numeric LG_HUGEPAGE>=16" > "/dev/stderr"
                exit 1
            }
        }
    ' jemalloc/include/jemalloc/internal/jemalloc_internal_defs.h
fi
rm -f jemalloc/version

# Leave the variable expansion to make.
# shellcheck disable=SC2016
sed -i 's|$(HTSLIB_LIB)|-L$(PREFIX)/lib $(HTSLIB_LIB)|' Makefile
make -j"$CPU_COUNT" CC="$CC" CXX="$CXX"
install -Dm755 longphase "$PREFIX/bin/longphase"
