# shellcheck shell=bash
# shellcheck source-path=SCRIPTDIR
# shellcheck source=../env.sh
# shellcheck disable=SC1091
source "$(cygpath -u "$RECIPE_DIR")/../env.sh"

# Build T1K's three FASTQ/genotyping C++ binaries (no samtools-0.1.19 or Perl).
for src_target in \
    "FastqExtractor.cpp:fastq-extractor.exe" \
    "Genotyper.cpp:genotyper.exe" \
    "Analyzer.cpp:analyzer.exe"; do
    src="${src_target%%:*}"
    exe="${src_target##*:}"
    # shellcheck disable=SC2086
    g++ $OPT -g0 $COMPAT_CPPFLAGS -c "$src" -o "${src%.cpp}.o"
    # shellcheck disable=SC2086
    g++ $STATIC_LDFLAGS -o "$exe" "${src%.cpp}.o" -lz -lpthread $COMPAT_LIBS
done

install_path_aware_exe fastq-extractor.exe genotyper.exe analyzer.exe
