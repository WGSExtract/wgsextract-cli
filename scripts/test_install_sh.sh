#!/bin/sh
# shellcheck disable=SC1007
# SC1007: `CDPATH= cd "$dir"` intentionally clears CDPATH for one command.
set -eu

repo_root="$(CDPATH= cd "$(dirname "$0")/.." && pwd)"
work_dir="${WGSEXTRACT_INSTALLER_TEST_DIR:-$repo_root/out/ci-installer}"
archive_prefix="wgsextract-cli-installer-test"
archive="$work_dir/wgsextract-cli-installer-test.tar.gz"
install_dir="$work_dir/install"
home_dir="$work_dir/home"
pixi_cache_dir="$work_dir/pixi-cache"
pixi_env_dir="$work_dir/pixi-envs"
fake_bin="$work_dir/fake-bin"
curl_log="$work_dir/curl.log"
open_log="$work_dir/open.log"
release_tag="v0.0.0"
source_asset="releases/download/$release_tag/wgsextract-cli-source.tar.gz"
pixi_path="$(command -v pixi)"
# Scenarios without their own PIXI must bootstrap it, whatever the caller exports.
unset PIXI
fake_pixi_source="$work_dir/fake-pixi-src"
fake_pixi_archive="$work_dir/fake-pixi.tar.gz"
test_installer="$work_dir/install-under-test.sh"

rm -rf "$work_dir"
mkdir -p "$home_dir" "$fake_bin" "$fake_pixi_source"
# The env dir is shared with another project; the installer creates the cache.
other_project_envs="$pixi_env_dir/other-project-1/envs/default"
mkdir -p "$other_project_envs"

cd "$repo_root"
# Stream the working tree straight into the test tarball instead of forking
# dirname/mkdir/cp once per tracked file (4k+ files was ~100s on macOS CI).
python_bin="$(command -v python3 || command -v python)"
"$python_bin" - "$archive" "$archive_prefix" <<'PY'
import os
import subprocess
import sys
import tarfile

archive_path, prefix = sys.argv[1], sys.argv[2]
files = subprocess.check_output(
    ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
).split(b"\0")
with open(archive_path, "wb") as out_file:
    gzip_proc = subprocess.Popen(
        ["gzip", "-1"], stdin=subprocess.PIPE, stdout=out_file
    )
    assert gzip_proc.stdin is not None
    try:
        with tarfile.open(fileobj=gzip_proc.stdin, mode="w|") as tar:
            for raw in files:
                if not raw:
                    continue
                rel = os.fsdecode(raw)
                # Mirror the working tree: skip tracked files deleted but not yet committed.
                if not (os.path.exists(rel) or os.path.islink(rel)):
                    continue
                tar.add(rel, arcname=f"{prefix}/{rel}", recursive=False)
    finally:
        gzip_proc.stdin.close()
    status = gzip_proc.wait()
    if status != 0:
        raise SystemExit(status)
PY

minimum_pixi="$(sed -n 's/^requires-pixi = ">=\([0-9][0-9.]*\)"$/\1/p' "$repo_root/pixi.toml")"
sed "s/FAKE_PIXI_VERSION/$minimum_pixi/" > "$fake_pixi_source/pixi" <<'SH'
#!/bin/sh
set -eu

case "${1:-}" in
    --version)
        printf 'pixi FAKE_PIXI_VERSION\n'
        ;;
    install)
        # Reproduce the empty global skeleton seen in the hosted Install Lab.
        if [ -f "$HOME/.create-pixi-scaffold" ]; then
            mkdir -p "$HOME/.pixi/bin" "$HOME/.pixi/envs"
        fi
        mkdir -p .pixi/envs/default/conda-meta
        printf '{}\n' > .pixi/envs/default/conda-meta/pixi
        exit 0
        ;;
    run)
        shift
        while [ "${1:-}" = "--no-install" ] || [ "${1:-}" = "--frozen" ]; do
            shift
        done
        [ "${1:-}" = "--environment" ] && [ "${2:-}" = default ] || { printf 'expected --environment default\n' >&2; exit 2; }
        shift 2
        if [ "${1:-}" = "--manifest-path" ]; then
            test -f "${2:-}" || { printf 'missing manifest: %s\n' "${2:-}" >&2; exit 3; }
            shift 2
        fi
        if [ "${1:-}" = "deps-check" ]; then
            exit 0
        fi
        if [ "${1:-}" = "wgsextract" ]; then
            shift
            case "${1:-}" in
                ""|--help|help|tools)
                    exit 0
                    ;;
            esac
        fi
        printf 'unexpected fake pixi command: %s\n' "$*" >&2
        exit 2
        ;;
    *)
        printf 'unexpected fake pixi command: %s\n' "$*" >&2
        exit 2
        ;;
esac
SH
chmod +x "$fake_pixi_source/pixi"
tar -czf "$fake_pixi_archive" -C "$fake_pixi_source" pixi
if command -v sha256sum >/dev/null 2>&1; then
    test_digest="$(sha256sum "$fake_pixi_archive" | awk '{print $1}')"
else
    test_digest="$(shasum -a 256 "$fake_pixi_archive" | awk '{print $1}')"
fi
# Substitute the locally trusted fixture digest in a disposable installer copy.
# Production has no checksum-bypass option.
sed "/\\.tar\\.gz) expected=/s/expected=\"[a-f0-9]*\"/expected=\"$test_digest\"/" \
    "$repo_root/install.sh" > "$test_installer"

cat > "$fake_bin/curl" <<'SH'
#!/bin/sh
set -eu

archive="${WGSEXTRACT_INSTALLER_TEST_ARCHIVE:?}"
pixi_archive="${WGSEXTRACT_INSTALLER_TEST_PIXI_ARCHIVE:?}"
tag="${WGSEXTRACT_INSTALLER_TEST_RELEASE_TAG:?}"
log_path="${WGSEXTRACT_INSTALLER_TEST_CURL_LOG:?}"
last_arg=""
output_path=""
write_effective=0

while [ "$#" -gt 0 ]; do
    case "$1" in
        -o)
            shift
            output_path="$1"
            ;;
        -w)
            shift
            if [ "$1" = "%{url_effective}" ]; then
                write_effective=1
            fi
            ;;
    esac
    last_arg="$1"
    shift
done

printf '%s\n' "$last_arg" >> "$log_path"
case "$last_arg" in
    */releases/latest)
        if [ "$write_effective" -ne 1 ]; then
            printf 'expected curl -w %%{url_effective} for latest release lookup\n' >&2
            exit 2
        fi
        printf 'https://github.com/WGSExtract/wgsextract-cli/releases/tag/%s' "$tag"
        ;;
    */releases/download/"$tag"/wgsextract-cli-source.tar.gz.sha256)
        if command -v sha256sum >/dev/null 2>&1; then
            sha256sum "$archive" | awk '{print $1}' > "$output_path"
        else
            shasum -a 256 "$archive" | awk '{print $1}' > "$output_path"
        fi
        ;;
    */releases/download/"$tag"/wgsextract-cli-source.tar.gz)
        if [ -z "$output_path" ]; then
            printf 'expected curl -o destination for archive download\n' >&2
            exit 2
        fi
        cp "$archive" "$output_path"
        ;;
    */pixi-*.tar.gz)
        if [ -z "$output_path" ]; then
            printf 'expected curl -o destination for pixi download\n' >&2
            exit 2
        fi
        cp "$pixi_archive" "$output_path"
        ;;
    *)
        printf 'unexpected curl URL in installer test: %s\n' "$last_arg" >&2
        exit 2
        ;;
esac
SH
chmod +x "$fake_bin/curl"

cat > "$fake_bin/open-install-dir" <<'SH'
#!/bin/sh
set -eu

printf '%s\n' "$1" >> "${WGSEXTRACT_INSTALLER_TEST_OPEN_LOG:?}"
SH
chmod +x "$fake_bin/open-install-dir"

HOME="$home_dir" \
PATH="$fake_bin:$PATH" \
PIXI="$pixi_path" \
WGSEXTRACT_INSTALLER_TEST_ARCHIVE="$archive" \
WGSEXTRACT_INSTALLER_TEST_PIXI_ARCHIVE="$fake_pixi_archive" \
WGSEXTRACT_INSTALLER_TEST_RELEASE_TAG="$release_tag" \
WGSEXTRACT_INSTALLER_TEST_CURL_LOG="$curl_log" \
WGSEXTRACT_INSTALL_DIR="$install_dir" \
WGSEXTRACT_PIXI_CACHE_DIR="$pixi_cache_dir" \
WGSEXTRACT_PIXI_ENV_DIR="$pixi_env_dir" \
WGSEXTRACT_NO_OPEN=1 \
sh "$test_installer"

grep -F "/releases/latest" "$curl_log" >/dev/null
grep -Fx "https://github.com/WGSExtract/wgsextract-cli/$source_asset.sha256" "$curl_log" >/dev/null
grep -Fx "https://github.com/WGSExtract/wgsextract-cli/$source_asset" "$curl_log" >/dev/null
test -x "$install_dir/wgsextract"
test -x "$install_dir/uninstall.sh"
test -f "$install_dir/install-manifest.json"
grep -F "\"wgsextractRef\": \"$release_tag\"" "$install_dir/install-manifest.json" >/dev/null
grep -F "# WGS Extract CLI installer launcher" "$install_dir/wgsextract" >/dev/null
# The launcher must keep the caller's working directory so relative paths work.
grep -F -- "--manifest-path" "$install_dir/wgsextract" >/dev/null
if grep -E '^cd ' "$install_dir/wgsextract" >/dev/null; then
    printf 'launcher changes directory; relative input paths would break\n' >&2
    exit 1
fi
sh -n "$install_dir/uninstall.sh"
"$install_dir/wgsextract" --help >/dev/null
test -d "$install_dir/app/src/wgsextract_cli"
# A custom env dir must really hold the environments (pixi reads it from config).
grep -F "detached-environments" "$install_dir/app/.pixi/config.toml" >/dev/null
find "$pixi_env_dir" -path "*/envs/default/bin/python*" | grep . >/dev/null
created_cache_record="$(printf 'created_pixi_cache_dir\t%s' "$pixi_cache_dir")"
grep -Fx "$created_cache_record" "$install_dir/install-layout.txt" >/dev/null
if grep -F created_pixi_env_dir "$install_dir/install-layout.txt" >/dev/null; then
    printf 'pre-existing Pixi env dir was recorded as created by the installer\n' >&2
    exit 1
fi
# Pixi may leave app/.pixi/envs as a symlink to the detached location, but the
# environment itself must not be installed inside app/.
if [ -e "$install_dir/app/.pixi/envs" ] && [ ! -L "$install_dir/app/.pixi/envs" ]; then
    echo "Pixi environment was installed inside app/ despite detached-environments" >&2
    exit 1
fi

# Updating must keep user data that lives inside app/.
mkdir -p "$install_dir/app/reference/genomes"
printf 'genome\n' > "$install_dir/app/reference/genomes/keep.fa"
HOME="$home_dir" \
PATH="$fake_bin:$PATH" \
PIXI="$pixi_path" \
WGSEXTRACT_INSTALLER_TEST_ARCHIVE="$archive" \
WGSEXTRACT_INSTALLER_TEST_PIXI_ARCHIVE="$fake_pixi_archive" \
WGSEXTRACT_INSTALLER_TEST_RELEASE_TAG="$release_tag" \
WGSEXTRACT_INSTALLER_TEST_CURL_LOG="$curl_log" \
WGSEXTRACT_INSTALL_DIR="$install_dir" \
WGSEXTRACT_PIXI_CACHE_DIR="$pixi_cache_dir" \
WGSEXTRACT_PIXI_ENV_DIR="$pixi_env_dir" \
WGSEXTRACT_NO_OPEN=1 \
sh "$test_installer"
test "$(cat "$install_dir/app/reference/genomes/keep.fa")" = "genome"
"$install_dir/wgsextract" --help >/dev/null
# An update keeps the record that the first install created the cache.
grep -Fx "$created_cache_record" "$install_dir/install-layout.txt" >/dev/null

# Uninstall without repeating the custom directories: install-layout.txt has them.
if HOME="$home_dir" PATH="$fake_bin:$PATH" "$install_dir/uninstall.sh" --yes >"$work_dir/uninstall-data.log" 2>&1; then
    printf 'uninstall should refuse to delete user data\n' >&2
    exit 1
fi
test "$(cat "$install_dir/app/reference/genomes/keep.fa")" = "genome"
rm "$install_dir/app/reference/genomes/keep.fa"
rmdir "$install_dir/app/reference/genomes"
HOME="$home_dir" PATH="$fake_bin:$PATH" "$install_dir/uninstall.sh" --yes >/dev/null
test ! -e "$install_dir"
test ! -e "$pixi_cache_dir"
# Only this install's environments leave the shared env dir.
test -d "$other_project_envs"
if find "$pixi_env_dir" -mindepth 1 -maxdepth 1 -name 'wgsextract-cli-*' | grep . >/dev/null; then
    printf 'uninstall left wgsextract-cli environments in %s\n' "$pixi_env_dir" >&2
    exit 1
fi

embedded_install_dir="$work_dir/embedded-install"
embedded_home_dir="$work_dir/embedded-home"
rm -f "$curl_log"
mkdir -p "$embedded_home_dir"
touch "$embedded_home_dir/.create-pixi-scaffold"

HOME="$embedded_home_dir" \
PATH="$fake_bin:/usr/bin:/bin" \
WGSEXTRACT_INSTALLER_TEST_ARCHIVE="$archive" \
WGSEXTRACT_INSTALLER_TEST_PIXI_ARCHIVE="$fake_pixi_archive" \
WGSEXTRACT_INSTALLER_TEST_RELEASE_TAG="$release_tag" \
WGSEXTRACT_INSTALLER_TEST_CURL_LOG="$curl_log" \
WGSEXTRACT_INSTALL_DIR="$embedded_install_dir" \
WGSEXTRACT_ARCHIVE_URL="$archive" \
WGSEXTRACT_PIXI_HOME="$embedded_install_dir/.pixi" \
WGSEXTRACT_PIXI_CACHE_DIR="$embedded_install_dir/.pixi/cache" \
WGSEXTRACT_PIXI_ENV_DIR="$embedded_install_dir/app/.pixi/envs" \
WGSEXTRACT_NO_OPEN=1 \
sh "$test_installer"

test -x "$embedded_install_dir/.pixi/bin/pixi"
test -x "$embedded_install_dir/wgsextract"
"$embedded_install_dir/wgsextract" --help >/dev/null
grep -F "/pixi-" "$curl_log" >/dev/null
grep -F "\"path\":\"$embedded_install_dir/.pixi\"" "$embedded_install_dir/install-manifest.json" >/dev/null
grep -F "\"type\":\"userPathEntry\"" "$embedded_install_dir/install-manifest.json" >/dev/null
test -d "$embedded_home_dir/.pixi/envs"
HOME="$embedded_home_dir" "$embedded_install_dir/uninstall.sh" --yes --remove-pixi >/dev/null
test ! -e "$embedded_home_dir/.pixi"

# A corrupted payload must fail before an executable reaches the install prefix.
cp "$fake_pixi_archive" "$work_dir/trusted-pixi.tar.gz"
printf 'corrupt archive' > "$fake_pixi_archive"
rejected_install_dir="$work_dir/rejected-install"
if HOME="$embedded_home_dir" \
    PATH="$fake_bin:/usr/bin:/bin" \
    WGSEXTRACT_INSTALLER_TEST_ARCHIVE="$archive" \
    WGSEXTRACT_ARCHIVE_URL="$archive" \
    WGSEXTRACT_INSTALLER_TEST_RELEASE_TAG="$release_tag" \
    WGSEXTRACT_INSTALLER_TEST_PIXI_ARCHIVE="$fake_pixi_archive" \
    WGSEXTRACT_INSTALLER_TEST_CURL_LOG="$curl_log" \
    WGSEXTRACT_INSTALL_DIR="$rejected_install_dir" \
    WGSEXTRACT_PIXI_HOME="$rejected_install_dir/.pixi" \
    sh "$test_installer" > "$work_dir/rejected.log" 2>&1; then
    printf 'corrupt Pixi archive was accepted\n' >&2
    exit 1
fi
grep -F "Pixi archive SHA-256 verification failed" "$work_dir/rejected.log" >/dev/null
test ! -e "$rejected_install_dir/.pixi/bin/pixi"
cp "$work_dir/trusted-pixi.tar.gz" "$fake_pixi_archive"

fish_home_dir="$work_dir/fish-home"
mkdir -p "$fish_home_dir"
printf '# Existing user configuration\n' > "$fish_home_dir/.bashrc"
cp "$fish_home_dir/.bashrc" "$work_dir/bashrc-before"
HOME="$fish_home_dir" \
SHELL="/usr/bin/fish" \
PATH="$fake_bin:/usr/bin:/bin" \
WGSEXTRACT_INSTALLER_TEST_ARCHIVE="$archive" \
WGSEXTRACT_INSTALLER_TEST_PIXI_ARCHIVE="$fake_pixi_archive" \
WGSEXTRACT_INSTALLER_TEST_RELEASE_TAG="$release_tag" \
WGSEXTRACT_INSTALLER_TEST_CURL_LOG="$curl_log" \
WGSEXTRACT_INSTALL_DIR="$work_dir/fish-install" \
WGSEXTRACT_ARCHIVE_URL="$archive" \
WGSEXTRACT_NO_OPEN=1 \
sh "$test_installer" > "$work_dir/fish.log" 2>&1
grep -F "fish_add_path" "$work_dir/fish.log" >/dev/null
test -x "$work_dir/fish-install/.pixi/bin/pixi"
test ! -e "$fish_home_dir/.pixi"
cmp "$fish_home_dir/.bashrc" "$work_dir/bashrc-before"
test ! -e "$fish_home_dir/.zshrc"

if [ "$(uname -s)" = "Darwin" ]; then
    interactive_install_dir="$work_dir/interactive-install"
    interactive_home_dir="$work_dir/interactive-home"
    rm -f "$curl_log" "$open_log"
    mkdir -p "$interactive_home_dir"

    HOME="$interactive_home_dir" \
    PATH="$fake_bin:/usr/bin:/bin" \
    WGSEXTRACT_INSTALLER_TEST_ARCHIVE="$archive" \
    WGSEXTRACT_INSTALLER_TEST_PIXI_ARCHIVE="$fake_pixi_archive" \
    WGSEXTRACT_INSTALLER_TEST_RELEASE_TAG="$release_tag" \
    WGSEXTRACT_INSTALLER_TEST_CURL_LOG="$curl_log" \
    WGSEXTRACT_INSTALLER_TEST_OPEN_LOG="$open_log" \
    WGSEXTRACT_INSTALL_DIR="$interactive_install_dir" \
    WGSEXTRACT_ARCHIVE_URL="$archive" \
    WGSEXTRACT_PIXI_HOME="$interactive_install_dir/.pixi" \
    WGSEXTRACT_PIXI_CACHE_DIR="$interactive_install_dir/.pixi/cache" \
    WGSEXTRACT_PIXI_ENV_DIR="$interactive_install_dir/app/.pixi/envs" \
    WGSEXTRACT_OPEN_COMMAND="$fake_bin/open-install-dir" \
    sh "$test_installer"

    test -x "$interactive_install_dir/wgsextract"
    grep -Fx "$interactive_install_dir" "$open_log" >/dev/null
fi
