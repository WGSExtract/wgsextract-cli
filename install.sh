#!/bin/sh
# shellcheck disable=SC1007,SC2016
# SC1007: `CDPATH= cd "$dir"` intentionally clears CDPATH for one command.
# SC2016: launcher templates use literal $install_dir for runtime expansion.
set -eu

OFFICIAL_REPO_URL="https://github.com/WGSExtract/wgsextract-cli"
REPO_URL="${WGSEXTRACT_REPO_URL:-$OFFICIAL_REPO_URL}"
REPO_URL="${REPO_URL%/}"
REPO_URL="${REPO_URL%.git}"
REQUESTED_REF="${WGSEXTRACT_REF:-${WGSEXTRACT_RELEASE_TAG:-latest}}"

log() {
    printf '%s\n' "$*"
}

print_banner() {
    printf '%s\n' " __        ______ ____  _____      _                  _"
    printf '%s\n' " \ \      / / ___/ ___|| ____|_  _| |_ _ __ __ _  ___| |_"
    printf '%s\n' "  \ \ /\ / / |  _\___ \|  _| \ \/ / __| '__/ _\` |/ __| __|"
    printf '%s\n' "   \ V  V /| |_| |___) | |___ >  <| |_| | | (_| | (__| |_"
    printf '%s\n' "    \_/\_/  \____|____/|_____/_/\_\\\\__|_|  \__,_|\___|\__|"
    printf '%s\n' ""
}

fail() {
    printf 'Error: %s\n' "$*" >&2
    exit 1
}

toml_string() {
    # TOML basic string: escape backslashes and double quotes.
    printf '"%s"' "$(printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g')"
}

quote_sh() {
    printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
}

command_exists() {
    command -v "$1" >/dev/null 2>&1
}

is_truthy() {
    case "$1" in
        1|true|TRUE|yes|YES|on|ON)
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}

expand_home_path() {
    case "$1" in
        "~"|"~"/*)
            printf '%s\n' "$HOME${1#\~}"
            ;;
        *)
            printf '%s\n' "$1"
            ;;
    esac
}

download_with_retry() {
    download_url="$1"
    download_output="$2"
    download_url="$(expand_home_path "$download_url")"

    if [ -f "$download_url" ]; then
        cp "$download_url" "$download_output"
        return
    fi

    case "$download_url" in
        https://*) set -- --proto '=https' --proto-redir '=https' ;;
        *) set -- ;;
    esac
    set -- "$@" --connect-timeout 15 --speed-time 60 --speed-limit 1
    if [ -t 2 ]; then
        curl "$@" -fL --progress-bar --retry 5 --retry-delay 2 -o "$download_output" -- "$download_url"
    else
        curl "$@" -fL --silent --show-error --retry 5 --retry-delay 2 -o "$download_output" -- "$download_url"
    fi
}

github_codeload_url() {
    repo_url="$1"
    ref="$2"
    case "$repo_url" in
        https://github.com/*/*)
            repo_path="${repo_url#https://github.com/}"
            repo_path="${repo_path%.git}"
            owner="${repo_path%%/*}"
            repo_name="${repo_path#*/}"
            repo_name="${repo_name%%/*}"
            printf 'https://codeload.github.com/%s/%s/tar.gz/%s\n' "$owner" "$repo_name" "$ref"
            ;;
        *)
            return 1
            ;;
    esac
}

download_source_archive() {
    primary_url="$1"
    fallback_url="${2:-}"
    output="$3"

    if download_with_retry "$primary_url" "$output"; then
        return 0
    fi
    if [ -n "$fallback_url" ] && [ "$fallback_url" != "$primary_url" ]; then
        log "Primary source archive download failed; downloading from $fallback_url"
        if download_with_retry "$fallback_url" "$output"; then
            return 0
        fi
    fi
    fail "Could not download source archive from $primary_url"
}

pixi_asset_name() {
    platform="$(uname -s)"
    arch="${PIXI_ARCH:-$(uname -m)}"
    case "$platform" in
        Darwin)
            platform="apple-darwin"
            ;;
        Linux)
            if [ "$arch" = "riscv64" ]; then
                platform="unknown-linux-gnu"
            else
                platform="unknown-linux-musl"
            fi
            ;;
        *)
            fail "Unsupported Pixi install platform: $platform"
            ;;
    esac
    case "$arch" in
        arm64|aarch64)
            arch="aarch64"
            ;;
        riscv64)
            arch="riscv64gc"
            ;;
    esac
    printf 'pixi-%s-%s.tar.gz' "$arch" "$platform"
}

make_staging_directory() {
    staging_suffix="$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
    [ "${#staging_suffix}" = "32" ] || fail "Could not generate a staging directory name."
    staging_directory="$1/$2.$staging_suffix"
    (umask 077; mkdir "$staging_directory") || fail "Could not create private staging directory."
    printf '%s\n' "$staging_directory"
}

install_embedded_pixi() {
    pixi_version="$PIXI_VERSION"
    [ "${pixi_version#v}" = "0.82.0" ] || fail "No trusted Pixi checksums for $pixi_version; use v0.82.0."
    pixi_repo_url="${PIXI_REPOURL:-https://github.com/prefix-dev/pixi}"
    pixi_home="${WGSEXTRACT_PIXI_HOME:-$INSTALL_DIR/.pixi}"
    pixi_home="$(absolute_path "$pixi_home")"
    pixi_bin_dir="$(absolute_path "${WGSEXTRACT_PIXI_BIN_DIR:-$pixi_home/bin}")"
    if [ "$pixi_bin_dir" = "${HOME%/}/.pixi/bin" ] &&
        [ ! -e "${HOME%/}/.pixi" ] && [ ! -L "${HOME%/}/.pixi" ]; then
        CREATED_USER_PIXI_HOME="${HOME%/}/.pixi"
    fi
    pixi_asset="$(pixi_asset_name)"
    if [ "$pixi_version" = "latest" ]; then
        pixi_url="${PIXI_DOWNLOAD_URL:-${pixi_repo_url%/}/releases/latest/download/$pixi_asset}"
    else
        pixi_url="${PIXI_DOWNLOAD_URL:-${pixi_repo_url%/}/releases/download/v${pixi_version#v}/$pixi_asset}"
    fi

    log "Downloading Pixi from $pixi_url"
    mkdir -p "$INSTALL_DIR"
    pixi_work_dir="$(make_staging_directory "$INSTALL_DIR" ".pixi-download")"
    pixi_archive="$pixi_work_dir/$pixi_asset"
    pixi_extract_dir="$pixi_work_dir/pixi"
    mkdir -p "$pixi_extract_dir" "$pixi_bin_dir"
    if download_with_retry "$pixi_url" "$pixi_archive"; then
        if ! verify_pixi_download "$pixi_archive" "$pixi_asset"; then
            rm -rf "$pixi_work_dir"
            fail "Pixi archive SHA-256 verification failed."
        fi
        if ! tar -xzf "$pixi_archive" -C "$pixi_extract_dir"; then
            rm -rf "$pixi_work_dir"
            fail "Downloaded Pixi archive could not be extracted."
        fi
        pixi_binary="$(find "$pixi_extract_dir" -type f -name pixi | head -n 1)"
        if [ -z "$pixi_binary" ]; then
            rm -rf "$pixi_work_dir"
            fail "Downloaded Pixi archive did not contain a pixi binary."
        fi
        if ! chmod +x "$pixi_binary"; then
            rm -rf "$pixi_work_dir"
            fail "Could not make Pixi executable."
        fi
        if ! mv "$pixi_binary" "$pixi_bin_dir/pixi"; then
            rm -rf "$pixi_work_dir"
            fail "Could not install Pixi into $pixi_bin_dir."
        fi
    else
        pixi_binary_url="${pixi_url%.tar.gz}"
        log "Pixi archive download failed; downloading raw binary from $pixi_binary_url"
        pixi_binary="$pixi_work_dir/pixi"
        if ! download_with_retry "$pixi_binary_url" "$pixi_binary"; then
            rm -rf "$pixi_work_dir"
            fail "Could not download Pixi from $pixi_url or $pixi_binary_url"
        fi
        if ! verify_pixi_download "$pixi_binary" "${pixi_asset%.tar.gz}"; then
            rm -rf "$pixi_work_dir"
            fail "Pixi binary SHA-256 verification failed."
        fi
        if ! chmod +x "$pixi_binary"; then
            rm -rf "$pixi_work_dir"
            fail "Could not make Pixi executable."
        fi
        mv "$pixi_binary" "$pixi_bin_dir/pixi" || fail "Could not install verified Pixi."
    fi
    if ! chmod +x "$pixi_bin_dir/pixi"; then
        rm -rf "$pixi_work_dir"
        fail "Could not make Pixi executable at $pixi_bin_dir/pixi."
    fi
    rm -rf "$pixi_work_dir"
    PIXI="$pixi_bin_dir/pixi"
    PIXI_INSTALL_ROOT="$(CDPATH= cd "$pixi_bin_dir/.." && pwd)"
    PIXI_BIN_DIR="$(CDPATH= cd "$pixi_bin_dir" && pwd)"
}

verify_pixi_download() {
    # v0.82.0 release asset SHA-256s. Update these together with PIXI_VERSION.
    case "$2" in
        pixi-aarch64-apple-darwin.tar.gz) expected="3b48bd27de4db31381dc1d5b3d069c98852c0e923aefa30dae0452a088c0810e" ;;
        pixi-x86_64-apple-darwin.tar.gz) expected="a0e5dc45a2ced8987a4df3c597d96528c87089ea3481ed4bb7c27404699540f1" ;;
        pixi-aarch64-unknown-linux-musl.tar.gz) expected="b18dadba196c0c77781533184ec3e7757422c0ae9bed0047ff7ca1c688c0f62b" ;;
        pixi-x86_64-unknown-linux-musl.tar.gz) expected="d305406a7630aab6484419833f9204b2fe9ea40632da8bb536496f123ca86e7f" ;;
        pixi-riscv64gc-unknown-linux-gnu.tar.gz) expected="03261cc2fa85e6167d99af219bf8d49a608306cb6c6a8ac30f7113b3d925a33b" ;;
        pixi-aarch64-apple-darwin) expected="92aa551c67a56ec0ba105fa20c3f48094b02586de523e24b96974ba1f092455b" ;;
        pixi-x86_64-apple-darwin) expected="db4bd6dc3a5f88f2d94cf2e1f8a377b53d3aaac95b45b058854fbf53919d6d36" ;;
        pixi-aarch64-unknown-linux-musl) expected="c6e3c4d98bb41560b5cfdebbe6cbf766f3547603a0fb96e1450a6ccff74b5e14" ;;
        pixi-x86_64-unknown-linux-musl) expected="1dff1db704884f078c44b4c7fb3c5bc6f946fc3d1fa679edf214ad79187a9c64" ;;
        pixi-riscv64gc-unknown-linux-gnu) expected="e34c641729f54bc32c67bc70c07ba2a3fbdc0fbb5651f0d175ea30b42096d74c" ;;
        *) log "No trusted checksum for Pixi asset $2"; return 1 ;;
    esac
    verify_sha256 "$1" "$expected"
}

verify_sha256() {
    if command_exists sha256sum; then
        actual="$(sha256sum < "$1" | awk '{print $1}')"
    elif command_exists shasum; then
        actual="$(shasum -a 256 < "$1" | awk '{print $1}')"
    else
        log "SHA-256 verification requires sha256sum or shasum."
        return 1
    fi
    [ "$actual" = "$2" ]
}

verify_xcode_command_line_tools() {
    [ "$OS_NAME" = "Darwin" ] || return 0

    if ! /usr/bin/xcode-select -p >/dev/null 2>&1; then
        cat >&2 <<'EOF'
Error: Xcode Command Line Tools are required on macOS.
Install them with `xcode-select --install`, then rerun this installer.
EOF
        exit 1
    fi

    developer_dir="$(/usr/bin/xcode-select -p)"
    # xcrun can initialize full Xcode (including CoreSimulator state) just to
    # locate clang. Check the selected CLT or Xcode toolchain without launching it.
    if [ ! -x "$developer_dir/usr/bin/clang" ] &&
       [ ! -x "$developer_dir/Toolchains/XcodeDefault.xctoolchain/usr/bin/clang" ]; then
        cat >&2 <<EOF
Error: Xcode Command Line Tools are selected but clang is not available.
Selected developer directory: ${developer_dir:-unknown}
Run \`sudo xcode-select --reset\` or reinstall with \`xcode-select --install\`, then rerun this installer.
EOF
        exit 1
    fi

    log "Xcode Command Line Tools are available: $developer_dir"
}

resolve_latest_release_tag() {
    latest_url="$REPO_URL/releases/latest"
    case "$latest_url" in
        https://*) set -- --proto '=https' --proto-redir '=https' ;;
        *) set -- ;;
    esac
    effective_url="$(curl "$@" -fsIL --connect-timeout 15 --max-time 60 -o /dev/null -w '%{url_effective}' -- "$latest_url")" || fail "Could not resolve latest release from $latest_url. To bypass latest-release resolution, set WGSEXTRACT_RELEASE_TAG=<tag>, WGSEXTRACT_REF=main, or WGSEXTRACT_ARCHIVE_URL=<url>."
    case "$effective_url" in
        "$REPO_URL"/releases/tag/*)
            latest_tag="${effective_url#"$REPO_URL/releases/tag/"}"
            if printf '%s\n' "$latest_tag" | LC_ALL=C grep -Exq 'v[0-9]+\.[0-9]+\.[0-9]+'; then
                printf '%s\n' "$latest_tag"
                return 0
            fi
            ;;
    esac
    # Data releases can occupy GitHub's Latest slot. Inspect the recent releases
    # by publication date rather than assuming that the first entry is the CLI.
    case "$REPO_URL" in
        https://github.com/*/*)
            releases_url="https://api.github.com/repos/${REPO_URL#https://github.com/}/releases?per_page=100"
            if releases_json="$(curl --proto '=https' --proto-redir '=https' -fsSL \
                --max-redirs 0 --retry 2 --retry-delay 1 --retry-max-time 120 \
                --connect-timeout 15 --max-time 60 \
                -H 'Accept: application/vnd.github+json' -- "$releases_url")"; then
                latest_tag="$(printf '%s\n' "$releases_json" | select_latest_cli_release)"
                if [ -n "$latest_tag" ]; then
                    printf '%s\n' "$latest_tag"
                    return 0
                fi
            fi
            ;;
    esac
    fail "Could not determine latest release tag from $effective_url. To bypass latest-release resolution, set WGSEXTRACT_RELEASE_TAG=<tag>, WGSEXTRACT_REF=main, or WGSEXTRACT_ARCHIVE_URL=<url>."
}

select_latest_cli_release() {
    # Tokenize strings before inspecting fields: bodies and nested assets may
    # contain braces or identically named fields. Use only release-level fields.
    LC_ALL=C awk '
        function value(token, quoted) {
            if (depth != 2 || !key) return
            if (key == "tag_name" && quoted) tag = token
            if (key == "draft" && !quoted) draft = token
            if (key == "prerelease" && !quoted) prerelease = token
            if (key == "published_at" && quoted) published = token
            key = ""
        }
        {
            for (i = 1; i <= length($0); i++) {
                c = substr($0, i, 1)
                if (string) {
                    if (escaped) { token = token "\\" c; escaped = 0 }
                    else if (c == "\\") escaped = 1
                    else if (c == "\"") {
                        string = 0
                        last = token
                        value(token, 1)
                        token = ""
                    } else token = token c
                    continue
                }
                if (completed && c !~ /[[:space:]]/) { invalid = 1; continue }
                if (c == "\"") { string = 1; token = ""; continue }
                if (c ~ /[[:space:]]/) {
                    if (token != "") primitive_ended = 1
                    continue
                }
                if (primitive_ended && c != "," && c != "}" && c != "]") invalid = 1
                primitive_ended = 0
                if (c == ":") { if (depth == 2) key = last; continue }
                if (c == "{" || c == "[") {
                    depth++
                    if (depth == 1 && c != "[") invalid = 1
                    if (depth == 2) tag = draft = prerelease = published = key = ""
                } else if (c == "," || c == "}" || c == "]") {
                    if (token != "") { value(token, 0); token = "" }
                    if (c == "}" && depth == 2 &&
                        tag ~ /^v[0-9]+\.[0-9]+\.[0-9]+$/ &&
                        draft == "false" && prerelease == "false" &&
                        published ~ /^[0-9]+-[0-9]+-[0-9]+T[0-9:]+Z$/ &&
                        published > newest) { newest = published; selected = tag }
                    if (c == "]" && depth == 1) completed = 1
                    if (c != ",") depth--
                    if (depth < 0) invalid = 1
                } else token = token c
            }
            if (token != "" && !string) primitive_ended = 1
            if (string) invalid = 1
        }
        END { if (!invalid && !depth && !string) print selected }
    '
}

is_release_tag() {
    case "$1" in
        *[!A-Za-z0-9.-]*) return 1 ;;
    esac
    printf '%s\n' "$1" | LC_ALL=C grep -Exq 'v[0-9]+\.[0-9]+\.[0-9]+([.-][A-Za-z0-9.-]+)?'
}

legacy_archive_sha256() {
    # Published tags before source assets were attached to releases. These
    # digests are for the canonical codeload URLs, not git archive output.
    case "$1" in
        v0.3.5) echo 6329edee83c70f1932e06aea9b60d4d66864b4b85e11dd6a2f9310140b1b8503 ;;
        v0.3.7) echo 7afa4cdc461825f95643440e63149ff4b06d4c7a271fb91a1f27a059c06e2540 ;;
        v0.3.8) echo 2fd46dd896f7f2ab75465810d6a10371d693da3e53132473170d237b9062a354 ;;
        v0.3.9) echo cdc7758690b0dfea26ab5ab607cf093c553522fc1896d1647182d282e6d37972 ;;
        v0.3.10) echo 00844ff1df2f0db85b3b8ef53506297394edd06d90a54c504e7bbb82bfcbdf07 ;;
        v0.3.11) echo 62b81fe4ee9f0add43a4bb90084ace2b852ac8045a7e4685f9784f5bfaf4e9e8 ;;
        v0.3.12) echo bd414e464ee2dd9d56b0cecd21d39a7af984a63102208497d60c6bb4f3d4cdbc ;;
        v0.3.13) echo 6a24c66f943a50c579da260a5a507959ed9a617df571b70428865f1373d0c9df ;;
        v0.4.0) echo 625ad53ff1cbec487385742061f6347677b7354d191d2af0986cfcba084bc6e6 ;;
        v0.4.1) echo 82299c5675bd3fb0ebb7eda271286ee33439eadf621e45ab8d5b14e467b5377a ;;
        v0.4.2) echo 5ef012fea7383dc8b2b5d10de785f1a743fe88d5a2313d3c571d5dd7bd90f177 ;;
        v0.4.3) echo f9a57aea685bf62fdbe4148bdb9ab26052c55992f9d9e3b899ede596c3f123de ;;
        v0.5.0) echo 4b8e236b5c54af27b8ce82eb03563897a84324991a21f1ba44d27c8b210cdf1a ;;
        v0.6.0) echo eff30e072bfd54b74c36966cad93b6234273b9a786317a1bb104050818fc5b2d ;;
        v0.6.1) echo 978fabd0573c01ba28286ba568f75887a8218e57d102f593d0cb70f3d8497a7b ;;
        v0.6.2) echo cf418f86a152010bd76bc34aa19e1eb58dcd19ef0a7aeb8eab913024491f4210 ;;
        v0.6.3) echo 2b92f66b213656045740e12ed5b500e61a3778d58c53df5407af43a86f734d8f ;;
        v0.6.4) echo b26f8b231427f1a3c2b7634cd1b02ae5681a5cef0ebd086b60d226ee239aee12 ;;
        v0.6.5) echo b04bad060b1924f8ca4c208356bac6fb55f1eda53ad3f7bf9dc5e57fd76d3c60 ;;
        v0.6.6) echo 4ed95836e0b48886552e0ab3086a8d7715fd656a8de6ba42025d0da072ee1c2d ;;
        v0.8.5) echo 33bed70cd1437bf918819d80e36b28cc96fcef00ee0db9772b609b5e76202cbf ;;
        v0.8.6) echo 1e75d07d59359cd500ff2d6223b900a00f8169289b7af3c5356ce44780fd7fff ;;
        v0.8.7) echo f33543d0e4fb3b0bd08eab346088c63f424f29dee88146c372dc4c58707b7fdb ;;
        v0.8.8) echo aeb995aff438b176d25f7f0a661abf2be2804c79bde1cb2bc747e329afc56a89 ;;
        v0.8.9) echo c0412789b4c84aef056fa46b9ee1b4def76cdcc0c24a5fbf0eb17a104ffce426 ;;
        v0.8.10) echo fbf6e0997f03c6947f0c577633c0f089e9e29ae9068835c532599b3485247e3d ;;
        v0.9.0) echo cec5d0192bc86b97a7d1244cf6279a731c196cb328ea65d797673d75774da40a ;;
    esac
}

download_release_digest() {
    digest_url="$1"
    digest_path="$2"
    log "Downloading trusted source archive SHA-256 from $digest_url"
    case "$digest_url" in
        https://*) set -- --proto '=https' --proto-redir '=https' ;;
        *) set -- ;;
    esac
    curl "$@" -fsSL --retry 3 --connect-timeout 15 --max-time 60 --max-filesize 128 \
        -o "$digest_path" -- "$digest_url" || fail "Could not download the release source SHA-256. For an older release without a published digest, set WGSEXTRACT_ARCHIVE_URL and pass --archive-sha256 with a trusted digest."
    ARCHIVE_SHA256="$(cat "$digest_path")"
    case "$ARCHIVE_SHA256" in
        *[!0-9a-fA-F]*) fail "Invalid release source SHA-256." ;;
    esac
    [ "${#ARCHIVE_SHA256}" -eq 64 ] || fail "Invalid release source SHA-256."
    ARCHIVE_SHA256="$(printf '%s' "$ARCHIVE_SHA256" | tr '[:upper:]' '[:lower:]')"
}

absolute_path() {
    expanded_path="$(expand_home_path "$1")"
    case "$expanded_path" in
        /*)
            printf '%s\n' "$expanded_path"
            ;;
        *)
            printf '%s/%s\n' "$(pwd -P)" "$expanded_path"
            ;;
    esac
}

default_install_parent() {
    script_path="${0:-}"
    script_name="$(basename "$script_path")"

    case "$script_name" in
        sh|bash|dash|zsh|ksh|-*)
            pwd -P
            return
            ;;
    esac

    if [ -n "$script_path" ] && [ -f "$script_path" ]; then
        script_dir="$(dirname "$script_path")"
        (CDPATH= cd "$script_dir" && pwd -P) || pwd -P
        return
    fi

    pwd -P
}

ARCHIVE_SHA256=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --archive-sha256)
            [ "$#" -gt 1 ] || fail "--archive-sha256 requires a trusted SHA-256 digest."
            ARCHIVE_SHA256="$(printf '%s' "$2" | tr '[:upper:]' '[:lower:]')"
            case "$ARCHIVE_SHA256" in
                *[!0-9a-f]*) fail "--archive-sha256 requires a 64-digit hexadecimal SHA-256 digest." ;;
            esac
            [ "${#ARCHIVE_SHA256}" -eq 64 ] || fail "--archive-sha256 requires a 64-digit hexadecimal SHA-256 digest."
            shift
            ;;
        --help|-h)
            log "Usage: install.sh [--archive-sha256 TRUSTED_SHA256]"
            exit 0
            ;;
        *) fail "Unknown option: $1. Run install.sh --help for usage." ;;
    esac
    shift
done

DEFAULT_INSTALL_PARENT="$(default_install_parent)"
INSTALL_DIR="$(absolute_path "${WGSEXTRACT_INSTALL_DIR:-$DEFAULT_INSTALL_PARENT/wgsextract-cli}")"
APP_DIR="$INSTALL_DIR/app"
TMP_DIR="$APP_DIR/tmp"
DEFAULT_BIN_DIR="$INSTALL_DIR"
DEFAULT_PIXI_CACHE_DIR="$INSTALL_DIR/.pixi/cache"
# Pixi keeps project environments in <project>/.pixi/envs unless told otherwise.
DEFAULT_PIXI_ENV_DIR="$APP_DIR/.pixi/envs"
BIN_DIR="$(absolute_path "${WGSEXTRACT_BIN_DIR:-$DEFAULT_BIN_DIR}")"
LAUNCHER="$BIN_DIR/wgsextract"
PIXI_CACHE_DIR="$(absolute_path "${WGSEXTRACT_PIXI_CACHE_DIR:-$DEFAULT_PIXI_CACHE_DIR}")"
# The Pixi version this release is tested with (CI pins the same one); a user's
# own PIXI_VERSION is accepted only when trusted checksums are available.
PIXI_VERSION="${PIXI_VERSION:-v0.82.0}"
# Pixi writes its own markers (e.g. the telemetry notice) under the Rattler cache,
# ~/.cache/rattler by default; keep them inside the install so uninstall is clean.
RATTLER_CACHE_DIR="$PIXI_CACHE_DIR/rattler"
export PIXI_VERSION RATTLER_CACHE_DIR
PIXI_ENV_DIR="$(absolute_path "${WGSEXTRACT_PIXI_ENV_DIR:-$DEFAULT_PIXI_ENV_DIR}")"

trim_trailing_slashes() {
    trimmed_path="$1"
    while [ "$trimmed_path" != "/" ] && [ "${trimmed_path%/}" != "$trimmed_path" ]; do
        trimmed_path="${trimmed_path%/}"
    done
    printf '%s\n' "$trimmed_path"
}
# uninstall.sh removes a Pixi folder outside the install only if this install
# (or an earlier one, per its install-layout.txt) created it: others may share it.
created_by_install() {
    [ ! -e "$2" ] && [ ! -L "$2" ] && return 0
    [ -f "$INSTALL_DIR/install-layout.txt" ] || return 1
    created_path="$(trim_trailing_slashes "$2")"
    while IFS="$(printf '\t')" read -r created_key created_record; do
        if [ "$created_key" = "$1" ] &&
            [ "$(trim_trailing_slashes "$created_record")" = "$created_path" ]; then
            return 0
        fi
    done < "$INSTALL_DIR/install-layout.txt"
    return 1
}
PIXI_CACHE_DIR_CREATED=0
PIXI_ENV_DIR_CREATED=0
created_by_install created_pixi_cache_dir "$PIXI_CACHE_DIR" && PIXI_CACHE_DIR_CREATED=1
created_by_install created_pixi_env_dir "$PIXI_ENV_DIR" && PIXI_ENV_DIR_CREATED=1
UNINSTALL_SH="$INSTALL_DIR/uninstall.sh"
ARCHIVE_URL="${WGSEXTRACT_ARCHIVE_URL:-}"
NO_OPEN="${WGSEXTRACT_NO_OPEN:-0}"

uses_default_pixi_layout() {
    [ "$PIXI_CACHE_DIR" = "$DEFAULT_PIXI_CACHE_DIR" ] && [ "$PIXI_ENV_DIR" = "$DEFAULT_PIXI_ENV_DIR" ]
}

write_pixi_exports() {
    if uses_default_pixi_layout; then
        printf 'export PIXI_CACHE_DIR="$install_dir/.pixi/cache"\n'
        printf 'export RATTLER_CACHE_DIR="$install_dir/.pixi/cache/rattler"\n'
    else
        printf 'export PIXI_CACHE_DIR=%s\n' "$(quote_sh "$PIXI_CACHE_DIR")"
        printf 'export RATTLER_CACHE_DIR=%s\n' "$(quote_sh "$PIXI_CACHE_DIR/rattler")"
    fi
}

write_cli_environment_check() {
    cat <<'SH'
if [ ! -f "$install_dir/app/.pixi/envs/default/conda-meta/pixi" ]; then
    printf 'Error: WGS Extract CLI setup is incomplete. Run the installer again.\n' >&2
    exit 127
fi
SH
}

write_cli_launcher() {
    if [ "$BIN_DIR" = "$DEFAULT_BIN_DIR" ]; then
        {
            printf '#!/bin/sh\n'
            printf '# WGS Extract CLI installer launcher\n'
            printf 'set -eu\n'
            printf 'script_dir=$(CDPATH= cd "$(dirname "$0")" && pwd)\n'
            printf 'install_dir="$script_dir"\n'
            write_pixi_exports
            write_cli_environment_check
            printf 'exec %s run --no-install --frozen --environment default --manifest-path "$install_dir/app/pixi.toml" wgsextract "$@"\n' "$(quote_sh "$PIXI")"
        } > "$1"
    else
        {
            printf '#!/bin/sh\n'
            printf '# WGS Extract CLI installer launcher\n'
            printf 'set -eu\n'
            printf 'install_dir=%s\n' "$(quote_sh "$INSTALL_DIR")"
            write_pixi_exports
            write_cli_environment_check
            printf 'exec %s run --no-install --frozen --environment default --manifest-path %s wgsextract "$@"\n' "$(quote_sh "$PIXI")" "$(quote_sh "$APP_DIR/pixi.toml")"
        } > "$1"
    fi
    chmod +x "$1"
}

write_uninstaller() {
    if [ ! -f "$APP_DIR/uninstall.sh" ]; then
        fail "Installer payload is missing uninstall.sh."
    fi
    cp "$APP_DIR/uninstall.sh" "$1"
    [ -s "$1" ] || fail "Copied uninstaller is empty: $1"
    sh -n "$1" || fail "Copied uninstaller failed shell syntax validation: $1"
    chmod +x "$1"
}

json_escape() {
    printf '%s' "$1" | awk '
        BEGIN { ORS = "" }
        NR > 1 { printf "\\n" }
        {
            gsub(/\\/, "\\\\")
            gsub(/"/, "\\\"")
            gsub(/\t/, "\\t")
            gsub(/\r/, "\\r")
            printf "%s", $0
        }
    '
}

open_install_dir() {
    if [ -n "${WGSEXTRACT_OPEN_COMMAND:-}" ]; then
        "$WGSEXTRACT_OPEN_COMMAND" "$INSTALL_DIR"
    else
        open "$INSTALL_DIR"
    fi
}

append_manifest_item() {
    if [ -n "$manifest_items" ]; then
        manifest_items="$manifest_items,"
    fi
    manifest_items="$manifest_items$1"
}

write_install_manifest() {
    manifest_path="$1"
    manifest_items=""
    if [ "$PIXI_INSTALLED_BY_SETUP" = "1" ]; then
        if [ -n "$PIXI_INSTALL_ROOT" ]; then
            append_manifest_item "{\"type\":\"directory\",\"path\":\"$(json_escape "$PIXI_INSTALL_ROOT")\",\"ownedBy\":\"install.sh\"}"
        fi
        if [ -n "$PIXI_BIN_DIR" ]; then
            append_manifest_item "{\"type\":\"userPathEntry\",\"path\":\"$(json_escape "$PIXI_BIN_DIR")\",\"ownedBy\":\"install.sh\"}"
        fi
    fi
    created_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    printf '{\n  "format": 1,\n  "createdAt": "%s",\n  "wgsextractRef": "%s",\n  "items": [%s]\n}\n' \
        "$created_at" "$(json_escape "${REF:-$REQUESTED_REF}")" "$manifest_items" > "$manifest_path"
}

remove_legacy_bin_launcher() {
    legacy_launcher="$INSTALL_DIR/bin/wgsextract"
    if [ "$LAUNCHER" != "$legacy_launcher" ]; then
        rm -f "$legacy_launcher"
        rmdir "$INSTALL_DIR/bin" 2>/dev/null || true
    fi
}

remove_legacy_gui_launchers() {
    rm -f \
        "$INSTALL_DIR/start-wgsextract-gui.sh" \
        "$INSTALL_DIR/WGS Extract GUI.command" \
        "$INSTALL_DIR/start-wgsextract-web-gui.sh" \
        "$INSTALL_DIR/WGS Extract Web GUI.command"
}

OS_NAME="$(uname -s)"
case "$OS_NAME" in
    Darwin|Linux)
        ;;
    *)
        fail "This Pixi installer supports macOS and Linux."
        ;;
esac

command_exists curl || fail "curl is required to download the installer payload."
command_exists tar || fail "tar is required to extract the installer payload."
command_exists gzip || fail "gzip is required to extract the installer payload."
verify_xcode_command_line_tools

ARCHIVE_FALLBACK_URL=""
ARCHIVE_DIGEST_URL=""
if [ -z "$ARCHIVE_URL" ]; then
    case "$REQUESTED_REF" in
        ""|latest)
            REF="$(resolve_latest_release_tag)"
            ;;
        *)
            REF="$REQUESTED_REF"
            ;;
    esac
    LEGACY_ARCHIVE_SHA256=""
    if [ "$REPO_URL" = "$OFFICIAL_REPO_URL" ]; then
        LEGACY_ARCHIVE_SHA256="$(legacy_archive_sha256 "$REF")"
    fi
    if [ -n "$LEGACY_ARCHIVE_SHA256" ]; then
        ARCHIVE_URL="https://codeload.github.com/WGSExtract/wgsextract-cli/tar.gz/refs/tags/$REF"
        ARCHIVE_SHA256="${ARCHIVE_SHA256:-$LEGACY_ARCHIVE_SHA256}"
    elif is_release_tag "$REF"; then
        ARCHIVE_URL="$REPO_URL/releases/download/$REF/wgsextract-cli-source.tar.gz"
        if [ -z "$ARCHIVE_SHA256" ]; then
            ARCHIVE_DIGEST_URL="$ARCHIVE_URL.sha256"
        fi
    else
        ARCHIVE_URL="$REPO_URL/archive/$REF.tar.gz"
        ARCHIVE_FALLBACK_URL="$(github_codeload_url "$REPO_URL" "$REF" || true)"
    fi
else
    REF="${REQUESTED_REF:-custom}"
fi

print_banner
log "This installer will:"
log "  1. Download WGS Extract CLI from:"
log "     $ARCHIVE_URL"
log "  2. Use Pixi if it is already installed, or install Pixi if it is missing."
log "  3. Install or update the app in:"
log "     $INSTALL_DIR"
log "  4. Create the CLI launcher:"
log "     $LAUNCHER"
case "$OS_NAME" in
    Darwin)
        log "  5. Create the uninstaller:"
        log "     $UNINSTALL_SH"
        log "  6. Verify the app starts and required dependencies are visible."
        if ! is_truthy "$NO_OPEN"; then
            log "  7. Open the install folder in Finder when finished."
        fi
        ;;
    Linux)
        log "  5. Create the uninstaller:"
        log "     $UNINSTALL_SH"
        log "  6. Verify the app starts and required dependencies are visible."
        ;;
esac
log ""

PIXI="${PIXI:-}"
PIXI_EXPLICIT=0
if [ -n "$PIXI" ]; then
    PIXI_EXPLICIT=1
fi
PIXI_INSTALLED_BY_SETUP=0
PIXI_INSTALL_ROOT=""
PIXI_BIN_DIR=""
CREATED_USER_PIXI_HOME=""
CREATED_EMPTY_USER_PIXI_HOME=""
if created_by_install created_empty_user_pixi_home "${HOME%/}/.pixi"; then
    CREATED_EMPTY_USER_PIXI_HOME="${HOME%/}/.pixi"
fi
if created_by_install created_user_pixi_home "${HOME%/}/.pixi" &&
    [ -d "${HOME%/}/.pixi" ]; then
    CREATED_USER_PIXI_HOME="${HOME%/}/.pixi"
fi
CREATED_PROFILES=""
WORK_DIR=""
pixi_work_dir=""
INSTALL_DIR_CREATED=0
APP_COMMITTED=0
APP_LOCK="$INSTALL_DIR/.app-install-lock"
APP_LOCK_HELD=0
DETACHED_BACKUP=""
DETACHED_ENVS=""
METADATA_DIR=""
LAUNCHER_STAGE=""

publish_install_file() {
    publish_target="$1"
    publish_file="$2"
    [ -f "$publish_file" ] || return 0
    if [ -e "$publish_target" ] || [ -L "$publish_target" ]; then
        if [ ! -f "$publish_target" ] && [ ! -L "$publish_target" ]; then
            fail "Cannot replace $publish_target: not a file."
        fi
        mv -- "$publish_target" "$publish_file.previous"
    fi
    touch "$publish_file.publishing"
    mv -- "$publish_file" "$publish_target"
}

restore_install_file() {
    restore_target="$1"
    restore_file="$2"
    if [ -f "$restore_file.publishing" ] && [ ! -e "$restore_file" ]; then
        mv -- "$restore_target" "$restore_file" || return 1
    fi
    if [ -e "$restore_file.previous" ] || [ -L "$restore_file.previous" ]; then
        if [ -e "$restore_target" ] || [ -L "$restore_target" ]; then
            return 1
        fi
        mv -- "$restore_file.previous" "$restore_target"
    fi
}

install_records="created-dirs.txt created-profiles.txt install-layout.txt uninstall.sh install-manifest.json"

carry_install_path() {
    path="$1"
    if { [ -e "$WORK_DIR/previous-app/$path" ] || [ -L "$WORK_DIR/previous-app/$path" ]; } &&
        [ ! -e "$APP_DIR/$path" ] && [ ! -L "$APP_DIR/$path" ]; then
        mkdir -p "$(dirname "$APP_DIR/$path")" "$(dirname "$WORK_DIR/carried/$path")"
        touch "$WORK_DIR/carried/$path"
        mv -- "$WORK_DIR/previous-app/$path" "$APP_DIR/$path"
    fi
}

restore_detached_environment() {
    if [ -n "$DETACHED_BACKUP" ] && [ -d "$DETACHED_BACKUP/default" ]; then
        if [ -e "$DETACHED_ENVS/default" ] || [ -L "$DETACHED_ENVS/default" ]; then
            mv -- "$DETACHED_ENVS/default" "$DETACHED_BACKUP/failed-default" || return 1
        fi
        mv -- "$DETACHED_BACKUP/default" "$DETACHED_ENVS/default"
    fi
}

restore_app() {
    # A missing source means the installer moved it to the live path.
    if [ -n "$SOURCE_DIR" ] && [ ! -e "$SOURCE_DIR" ]; then
        for marker in "$WORK_DIR"/carried/* "$WORK_DIR"/carried/.pixi/envs/*; do
            path="${marker#"$WORK_DIR/carried/"}"
            if [ -f "$marker" ] && [ ! -e "$WORK_DIR/previous-app/$path" ] &&
                [ ! -L "$WORK_DIR/previous-app/$path" ]; then
                mv -- "$APP_DIR/$path" "$WORK_DIR/previous-app/$path" || return 1
            fi
        done
        mv -- "$APP_DIR" "$SOURCE_DIR" || return 1
    fi
    if [ -e "$WORK_DIR/previous-app" ] || [ -L "$WORK_DIR/previous-app" ]; then
        if [ -e "$APP_DIR" ] || [ -L "$APP_DIR" ]; then
            return 1
        fi
        mv -- "$WORK_DIR/previous-app" "$APP_DIR" || return 1
    fi
}

SOURCE_DIR=""
cleanup() {
    set +e
    if [ "$APP_COMMITTED" -eq 0 ]; then
        keep_work_dir=0
        if [ -n "$LAUNCHER_STAGE" ] &&
            ! restore_install_file "$LAUNCHER" "$LAUNCHER_STAGE/wgsextract"; then
            printf 'Could not restore the previous launcher; backup kept at %s\n' "$LAUNCHER_STAGE" >&2
            LAUNCHER_STAGE=""
        fi
        if [ -n "$LAUNCHER_STAGE" ]; then
            rm -rf "$LAUNCHER_STAGE" || log "Could not remove $LAUNCHER_STAGE."
            LAUNCHER_STAGE=""
        fi
        if [ -n "$METADATA_DIR" ]; then
            for record in $install_records; do
                if ! restore_install_file "$INSTALL_DIR/$record" "$METADATA_DIR/$record"; then
                    printf 'Could not restore %s; backup kept at %s\n' "$record" "$METADATA_DIR" >&2
                    keep_work_dir=1
                fi
            done
        fi
        if ! restore_detached_environment; then
            printf 'Could not restore the previous Pixi environment; backup kept at %s\n' "$DETACHED_BACKUP" >&2
            DETACHED_BACKUP=""
        fi
        if [ -n "$WORK_DIR" ] && ! restore_app; then
            printf 'Could not restore the previous app; staging directory kept at %s\n' "$WORK_DIR" >&2
            keep_work_dir=1
        fi
        [ "$keep_work_dir" -eq 0 ] || WORK_DIR=""
    fi
    [ -z "$LAUNCHER_STAGE" ] || rm -rf "$LAUNCHER_STAGE"
    [ -z "$WORK_DIR" ] || rm -rf "$WORK_DIR"
    [ -z "$DETACHED_BACKUP" ] || rm -rf "$DETACHED_BACKUP"
    [ -z "$pixi_work_dir" ] || rm -rf "$pixi_work_dir"
    if [ "$APP_LOCK_HELD" -eq 1 ]; then
        rmdir "$APP_LOCK"
    fi
    if [ "$INSTALL_DIR_CREATED" -eq 1 ]; then
        rmdir "$INSTALL_DIR" 2>/dev/null || true
    fi
}
trap cleanup EXIT
trap 'exit 1' INT HUP TERM
if [ -n "$PIXI" ]; then
    [ -x "$PIXI" ] || fail "PIXI is set but is not executable: $PIXI"
    PIXI="$(absolute_path "$PIXI")"
fi

if [ ! -d "$INSTALL_DIR" ]; then
    mkdir -p "$INSTALL_DIR"
    INSTALL_DIR_CREATED=1
fi
if ! (umask 077; mkdir "$APP_LOCK"); then
    fail "Could not lock $INSTALL_DIR. If another installer is running, wait for it to finish. If an interrupted installer left $APP_LOCK, check for a saved app before removing the lock."
fi
APP_LOCK_HELD=1
WORK_DIR="$(make_staging_directory "$INSTALL_DIR" ".source-download")"

ARCHIVE="$WORK_DIR/wgsextract-cli.tar.gz"
EXTRACT_DIR="$WORK_DIR/source"
mkdir -p "$EXTRACT_DIR"

if [ -n "$ARCHIVE_DIGEST_URL" ]; then
    download_release_digest "$ARCHIVE_DIGEST_URL" "$WORK_DIR/source.sha256"
fi
log "Downloading WGS Extract CLI from $ARCHIVE_URL"
download_source_archive "$ARCHIVE_URL" "$ARCHIVE_FALLBACK_URL" "$ARCHIVE"
if [ -n "$ARCHIVE_SHA256" ] && ! verify_sha256 "$ARCHIVE" "$ARCHIVE_SHA256"; then
    fail "WGS Extract CLI source archive SHA-256 verification failed."
fi
tar -xzf "$ARCHIVE" -C "$EXTRACT_DIR"

SOURCE_DIR="$(find "$EXTRACT_DIR" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
if [ -z "$SOURCE_DIR" ]; then
    fail "Downloaded archive did not contain a source directory."
fi
[ -f "$SOURCE_DIR/pixi.toml" ] || fail "Installer payload is missing pixi.toml."

case "$OS_NAME:$(uname -m)" in
    Linux:aarch64|Linux:arm64)
        # Inspect the workspace declaration, not a feature's platforms or a comment.
        if ! awk '
            {
                sub(/#.*/, "")
                if (!collecting && /^[[:space:]]*\[/)
                    workspace = /^[[:space:]]*\[(workspace|project)\][[:space:]]*$/
                if (!collecting && workspace && /^[[:space:]]*platforms[[:space:]]*=/)
                    collecting = 1
                if (collecting) {
                    platforms = platforms " " $0
                    if (index($0, "]")) {
                        print platforms
                        exit
                    }
                }
            }
        ' "$SOURCE_DIR/pixi.toml" 2>/dev/null |
            grep -Eq "^[[:space:]]*platforms[[:space:]]*=[[:space:]]*\\[([^]#]*,)?[[:space:]]*(\"linux-aarch64\"|'linux-aarch64')[[:space:]]*(,|\\])"; then
            fail "Downloaded ref '$REF' does not support native Linux ARM64 (linux-aarch64). No dependencies were installed and the existing app was not changed. Use WGSEXTRACT_REF=main or a release that includes this change."
        fi
        ;;
esac

if [ -z "$PIXI" ]; then
    if command_exists pixi; then
        PIXI="$(command -v pixi)"
    elif [ -x "$HOME/.pixi/bin/pixi" ]; then
        PIXI="$HOME/.pixi/bin/pixi"
    else
        log "Installing Pixi..."
        install_embedded_pixi
        PIXI_INSTALLED_BY_SETUP=1
        shell_name="${SHELL:-}"
        case "${shell_name##*/}" in
            fish)
                log "For fish, add Pixi to PATH with: fish_add_path $(quote_sh "$PIXI_BIN_DIR")"
                ;;
            *)
                log "To use Pixi directly, add this to your shell profile: export PATH=$(quote_sh "$PIXI_BIN_DIR"):\"\$PATH\""
                ;;
        esac
    fi
fi

canonical_dir_path() {
    dir_path="$(absolute_path "$1")"
    if [ -d "$dir_path" ]; then
        dir_path="$(CDPATH= cd "$dir_path" 2>/dev/null && pwd -P)" || dir_path="$(absolute_path "$1")"
    fi
    trim_trailing_slashes "$dir_path"
}

canonical_file_path() {
    file_path="$(absolute_path "$1")"
    parent_dir="$(dirname "$file_path")"
    if [ -d "$parent_dir" ]; then
        parent_dir="$(CDPATH= cd "$parent_dir" 2>/dev/null && pwd -P)" || parent_dir="$(dirname "$file_path")"
    fi
    printf '%s/%s\n' "$(trim_trailing_slashes "$parent_dir")" "$(basename "$file_path")"
}

is_owned_pixi() {
    [ "$PIXI_EXPLICIT" = "0" ] || return 1
    [ ! -L "$1" ] || return 1
    candidate_pixi="$(canonical_file_path "$1")"

    # Embedded Pixi inside this installation: reject symlinks along the
    # embedded path so a symlinked $INSTALL_DIR/.pixi cannot redirect into
    # an external user Pixi home.
    if [ ! -L "$INSTALL_DIR" ] && [ ! -L "$INSTALL_DIR/.pixi" ] &&
        [ ! -L "$INSTALL_DIR/.pixi/bin" ] && [ ! -L "$INSTALL_DIR/.pixi/bin/pixi" ]; then
        embedded_root="$(canonical_dir_path "$INSTALL_DIR")"
        if [ "$candidate_pixi" = "$embedded_root/.pixi/bin/pixi" ]; then
            return 0
        fi
    fi

    # External Pixi destinations (such as ~/.pixi or overridden WGSEXTRACT_PIXI_HOME)
    # require an explicit ownership record from an earlier install.
    if [ -n "$CREATED_USER_PIXI_HOME" ] &&
        [ ! -L "$CREATED_USER_PIXI_HOME" ] &&
        [ ! -L "$CREATED_USER_PIXI_HOME/bin" ] &&
        [ ! -L "$CREATED_USER_PIXI_HOME/bin/pixi" ] &&
        [ "$candidate_pixi" = "$(canonical_file_path "$CREATED_USER_PIXI_HOME/bin/pixi")" ]; then
        return 0
    fi
    return 1
}

pixi_meets_minimum() {
    printf '%s\n' "$1" | awk -v minimum="$2" '
        /^pixi [0-9]+\.[0-9]+\.[0-9]+([-+][[:alnum:].+-]+)?$/ {
            release = $2
            sub(/[-+].*$/, "", release)
            split(release, actual, ".")
            split(minimum, required, ".")
            for (i = 1; i <= 3; i++) {
                if (actual[i] + 0 > required[i] + 0) exit 0
                if (actual[i] + 0 < required[i] + 0) exit 1
            }
            exit ($2 ~ /^[^-+]+-/)
        }
        { exit 1 }
    '
}

if grep -Eq '^[[:space:]]*requires-pixi([[:space:]]|=)' "$SOURCE_DIR/pixi.toml"; then
    # Pixi enforces the full version range when it loads the manifest.
    minimum_pixi="$(sed -n 's/^[[:space:]]*requires-pixi[[:space:]]*=[[:space:]]*"[[:space:]]*>=[[:space:]]*\([0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*\)[[:space:]]*[,"][^#]*\(#.*\)\{0,1\}$/\1/p' "$SOURCE_DIR/pixi.toml")"
    [ -n "$minimum_pixi" ] || fail "Cannot read the minimum Pixi version from pixi.toml."
    if installed_pixi="$("$PIXI" --version)"; then
        version_ok=0
        if pixi_meets_minimum "$installed_pixi" "$minimum_pixi"; then
            version_ok=1
        fi
    else
        installed_pixi=""
        version_ok=0
        if ! is_owned_pixi "$PIXI"; then
            fail "Could not run Pixi at $PIXI. Repair this installation and rerun setup."
        fi
    fi
    if [ "$version_ok" -eq 0 ]; then
        if is_owned_pixi "$PIXI"; then
            log "Pixi at $PIXI is older than >=$minimum_pixi (${installed_pixi:-unknown version}); updating WGS Extract's Pixi..."
            WGSEXTRACT_PIXI_BIN_DIR="$(dirname "$PIXI")"
            install_embedded_pixi
            PIXI_INSTALLED_BY_SETUP=1
            installed_pixi="$("$PIXI" --version)" || fail "Could not run updated Pixi at $PIXI. Repair this installation and rerun setup."
            if ! pixi_meets_minimum "$installed_pixi" "$minimum_pixi"; then
                fail "Pixi >=$minimum_pixi is required; updated Pixi at $PIXI reported $installed_pixi."
            fi
        else
            fail "Pixi >=$minimum_pixi is required; found $installed_pixi at $PIXI. Update that Pixi installation (for example with '$PIXI self-update'), then rerun setup. Your Pixi installation was not changed."
        fi
    fi
fi

[ -s "$SOURCE_DIR/uninstall.sh" ] || fail "Installer payload is missing or has an empty uninstall.sh."
sh -n "$SOURCE_DIR/uninstall.sh" || fail "Installer payload has an invalid uninstall.sh."

optional_env_move_error="Cannot move existing optional Pixi environments to a detached location. Rerun with the previous Pixi environment location."
if [ "$PIXI_ENV_DIR" != "$DEFAULT_PIXI_ENV_DIR" ] && [ ! -L "$APP_DIR/.pixi/envs" ]; then
    for environment in "$APP_DIR/.pixi/envs"/*; do
        if [ -d "$environment" ] && [ "${environment##*/}" != default ]; then
            fail "$optional_env_move_error"
        fi
    done
fi

# Pixi prefixes can contain absolute paths. Install at the final path, keeping
# the previous tree and (when detached) its default environment for rollback.
if [ -L "$APP_DIR/.pixi/envs" ] && [ -d "$APP_DIR/.pixi/envs/default" ]; then
    DETACHED_ENVS="$(CDPATH= cd -P "$APP_DIR/.pixi/envs" && pwd -P)"
    case "$DETACHED_ENVS" in
        "$(CDPATH= cd -P "$APP_DIR" && pwd -P)"/*) ;;
        *)
            DETACHED_BACKUP="$(make_staging_directory "$DETACHED_ENVS" ".wgse-upgrade")"
            mv -- "$DETACHED_ENVS/default" "$DETACHED_BACKUP/default"
            ;;
    esac
fi
if [ -e "$APP_DIR" ] || [ -L "$APP_DIR" ]; then
    mv -- "$APP_DIR" "$WORK_DIR/previous-app"
fi
mv -- "$SOURCE_DIR" "$APP_DIR"
mkdir -p "$TMP_DIR" "$PIXI_CACHE_DIR"
: > "$TMP_DIR/.managed-help-cache"

if [ "$PIXI_ENV_DIR" != "$DEFAULT_PIXI_ENV_DIR" ]; then
    # Pixi reads the environment location from project config, not from env vars.
    mkdir -p "$APP_DIR/.pixi"
    printf 'detached-environments = %s\n' "$(toml_string "$PIXI_ENV_DIR")" > "$APP_DIR/.pixi/config.toml"
fi

log "Installing Pixi environment..."
cd "$APP_DIR"
export PIXI_CACHE_DIR
# --locked installs exactly the versions the release was tested with.
"$PIXI" install --locked

log "Checking installation..."
"$PIXI" run --environment default --manifest-path "$APP_DIR/pixi.toml" wgsextract --help >/dev/null
"$PIXI" run --environment default --manifest-path "$APP_DIR/pixi.toml" wgsextract help --all --json >/dev/null
"$PIXI" run --environment default --manifest-path "$APP_DIR/pixi.toml" deps-check >/dev/null

if [ -n "$DETACHED_BACKUP" ]; then
    current_envs="$(CDPATH= cd -P "$APP_DIR/.pixi/envs" && pwd -P)"
    if [ "$current_envs" != "$DETACHED_ENVS" ]; then
        restore_detached_environment || fail "Could not restore the previous detached Pixi environment."
    fi
fi
for preserved in reference genomes jartools; do
    carry_install_path "$preserved"
done

# Keep local optional environments not replaced by the default install.
old_envs="$WORK_DIR/previous-app/.pixi/envs"
if [ -d "$old_envs" ] && [ ! -L "$old_envs" ]; then
    for environment in "$old_envs"/*; do
        [ -d "$environment" ] && [ "${environment##*/}" != default ] || continue
        if [ -L "$APP_DIR/.pixi/envs" ]; then
            fail "$optional_env_move_error"
        fi
        carry_install_path ".pixi/envs/${environment##*/}"
    done
fi

METADATA_DIR="$WORK_DIR/metadata"
mkdir "$METADATA_DIR"
mkdir -p "$BIN_DIR"
LAUNCHER_STAGE="$(make_staging_directory "$BIN_DIR" ".wgse-launcher")"

# The CLI creates its config directory on first save. Remember config parents
# that don't exist yet, so `uninstall.sh --remove-config` can remove them again.
case "$OS_NAME" in
    Linux)
        config_parent="${XDG_CONFIG_HOME:-$HOME/.config}"
        if [ ! -e "$config_parent" ] && [ ! -e "$INSTALL_DIR/created-dirs.txt" ]; then
            printf '%s\n' "$config_parent" > "$METADATA_DIR/created-dirs.txt"
        fi
        ;;
esac

if [ -n "$CREATED_PROFILES" ]; then
    printf '%s\n' "$CREATED_PROFILES" > "$METADATA_DIR/created-profiles.txt"
fi
# Where this install put things, so uninstall.sh finds them without being told.
printf 'bin_dir\t%s\npixi_cache_dir\t%s\npixi_env_dir\t%s\n' \
    "$BIN_DIR" "$PIXI_CACHE_DIR" "$PIXI_ENV_DIR" > "$METADATA_DIR/install-layout.txt"
if [ "$PIXI_CACHE_DIR_CREATED" -eq 1 ]; then
    printf 'created_pixi_cache_dir\t%s\n' "$PIXI_CACHE_DIR" >> "$METADATA_DIR/install-layout.txt"
fi
if [ "$PIXI_ENV_DIR_CREATED" -eq 1 ]; then
    printf 'created_pixi_env_dir\t%s\n' "$PIXI_ENV_DIR" >> "$METADATA_DIR/install-layout.txt"
fi
if [ -n "$CREATED_USER_PIXI_HOME" ]; then
    printf 'created_user_pixi_home\t%s\n' "$CREATED_USER_PIXI_HOME" >> "$METADATA_DIR/install-layout.txt"
fi
if [ -n "$CREATED_EMPTY_USER_PIXI_HOME" ] && [ -d "$CREATED_EMPTY_USER_PIXI_HOME" ] &&
    [ ! -L "$CREATED_EMPTY_USER_PIXI_HOME" ]; then
    printf 'created_empty_user_pixi_home\t%s\n' "$CREATED_EMPTY_USER_PIXI_HOME" >> "$METADATA_DIR/install-layout.txt"
fi

log "Writing launchers..."
write_cli_launcher "$LAUNCHER_STAGE/wgsextract"
write_uninstaller "$METADATA_DIR/uninstall.sh"
write_install_manifest "$METADATA_DIR/install-manifest.json"
publish_install_file "$LAUNCHER" "$LAUNCHER_STAGE/wgsextract"
for record in $install_records; do
    publish_install_file "$INSTALL_DIR/$record" "$METADATA_DIR/$record"
done
APP_COMMITTED=1

remove_legacy_gui_launchers || log "Could not remove legacy GUI launchers."
remove_legacy_bin_launcher || log "Could not remove the legacy CLI launcher."
if uses_default_pixi_layout; then
    rm -rf "$INSTALL_DIR/pixi-cache" "$INSTALL_DIR/pixi-envs" || log "Could not remove legacy Pixi directories."
fi
rm -rf "$INSTALL_DIR/tmp" || log "Could not remove the legacy temporary directory."

case "$OS_NAME" in
    Darwin)
        if ! is_truthy "$NO_OPEN"; then
            log "Opening install directory in Finder..."
            open_install_dir || log "Could not open the install directory in Finder."
        fi
        ;;
esac

log ""
log "WGS Extract CLI is installed."
log "Install directory: $INSTALL_DIR"
log "Launcher: $LAUNCHER"
log "Uninstaller: $UNINSTALL_SH"
case ":$PATH:" in
    *":$BIN_DIR:"*)
        log "Run: wgsextract --help"
        ;;
    *)
        log "Add this to your shell profile to use wgsextract from any directory:"
        log "  export PATH=$(quote_sh "$BIN_DIR"):\$PATH"
        log "Or run directly:"
        log "  $LAUNCHER --help"
        ;;
esac
