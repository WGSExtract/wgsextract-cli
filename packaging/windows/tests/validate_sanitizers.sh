#!/usr/bin/env bash
# Linux/glibc + GCC. Uses a supplied archive; never downloads or installs.
set -euo pipefail
if (( $# < 2 || $# > 3 )); then
    echo "Usage: $0 HTSLIB_1.25_TARBALL NEW_OUT_DIRECTORY [JOBS]" >&2
    exit 2
fi
root=$(git -C "$(dirname "$0")" rev-parse --show-toplevel)
tests="$root/packaging/windows/tests"
archive=$(realpath "$1")
build=$(realpath -m "$2")
jobs=${3:-2}
[[ $jobs =~ ^[1-9][0-9]*$ ]]
case "$build" in "$root"/out/*|"$root"/tmp/*) ;; *) echo 'Output must be under repository out/ or tmp/' >&2; exit 2 ;; esac
for tool in gcc make tar patch sha256sum awk; do command -v "$tool" >/dev/null; done
printf '%s  %s\n' 158c271e4e2986bb2dd11283b640edc10c56695b293df77a109ce99480303730 "$archive" | sha256sum --check
# Require fresh sources: stale configuration can silently disable sanitizers.
[[ ! -e $build ]]
mkdir -p "$build"
exec > >(tee "$build/validation.log") 2>&1
tar -xjf "$archive" --strip-components=1 -C "$build"
recipe="$root/packaging/windows/recipes/htslib"
# Read the recipe's source.patches block in order. Refuse an unsupported
# format rather than quietly testing only some of the patches.
if ! patches=$(awk '
    /^source:[[:space:]]*$/ { source = 1; next }
    /^[^#[:space:]]/ { source = patches = 0 }
    source && /^  patches:[[:space:]]*$/ { patches = 1; next }
    patches && /^[[:space:]]*(#.*)?$/ { next }
    patches && /^  [^[:space:]]/ { patches = 0 }
    patches {
        if ($0 !~ /^    - [^[:space:]]+\.patch([[:space:]]+#.*|[[:space:]]*)$/)
            exit 2
        print $2
    }
' "$recipe/recipe.yaml") || [[ -z $patches ]]; then
    echo "Expected a block list of patch paths under source.patches in $recipe/recipe.yaml" >&2
    exit 2
fi
while IFS= read -r name; do
    printf 'Applying recipe patch %s\n' "$name"
    patch --batch --forward -p1 -d "$build" < "$recipe/$name"
done <<< "$patches"
cd "$build"
flags=(-O2 -g -DHTS_ALLOW_UNALIGNED=0 '-fsanitize=address,undefined' -fno-sanitize-recover=all -fno-omit-frame-pointer)
if [[ $(gcc -dumpmachine) == x86_64-* ]]; then flags+=(-march=x86-64-v2); fi
# Verify the macro selecting the glibc test path before the expensive build.
printf '#include <features.h>\n#if !defined(__GLIBC__) || !defined(__SANITIZE_ADDRESS__)\n#error Requires glibc and GCC ASan\n#endif\nint main(void){return 0;}\n' > capability.c
gcc "${flags[@]}" capability.c -o capability
./capability
./configure --disable-libcurl --disable-gcs --disable-s3 --disable-plugins \
    CFLAGS="${flags[*]}" LDFLAGS='-fsanitize=address,undefined'
make -j"$jobs" lib-static htslib_static.mk
cat > validation.mk <<'MAKEFILE'
include htslib_static.mk
.PHONY: validation
validation:
	$(CC) $(CFLAGS) -I. "$(TEST)" $(HTSLIB_static_LDFLAGS) libhts.a $(HTSLIB_static_LIBS) -o "$(OUTPUT)"
MAKEFILE
for test in cram_stop bam_seq cram_buffers; do
    make -f validation.mk validation CC=gcc CFLAGS="${flags[*]}" TEST="$tests/$test.c" OUTPUT="$test"
    "./$test"
done
make -f validation.mk validation CC=gcc CFLAGS="${flags[*]}" \
    TEST="$tests/cram_reference_paths.c" OUTPUT=cram_reference_paths
reference_dir="$build/reference-paths"
printf -v component 'segment-%080d' 0
while (( ${#reference_dir} <= 1100 )); do
    reference_dir+="/$component"
done
mkdir -p "$reference_dir"
(cd "$reference_dir" && "$build/cram_reference_paths")
"$tests/validate_cache.sh" "$build" "$build/cache-invariants"
for probe in uaf bounds; do
    status=0
    ./cram_buffers "--$probe-probe" > "$probe-probe.log" 2>&1 || status=$?
    [[ $status -ne 0 ]]
    # A crash without the intended ASan diagnostic does not pass.
    grep -q 'AddressSanitizer: use-after-poison' "$probe-probe.log"
done
echo 'All sanitizer tests and stale-pointer/logical-boundary negative probes passed'
