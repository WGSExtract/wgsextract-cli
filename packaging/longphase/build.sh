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
./configure --prefix="$PREFIX"
rm -f jemalloc/version

# Leave the variable expansion to make.
# shellcheck disable=SC2016
sed -i 's|$(HTSLIB_LIB)|-L$(PREFIX)/lib $(HTSLIB_LIB)|' Makefile
make -j"$CPU_COUNT" CC="$CC" CXX="$CXX"
install -Dm755 longphase "$PREFIX/bin/longphase"
