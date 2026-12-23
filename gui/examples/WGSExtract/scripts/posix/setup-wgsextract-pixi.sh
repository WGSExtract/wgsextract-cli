#!/bin/sh
set -eu

REPO_URL="${WGSEXTRACT_REPO_URL:-https://github.com/WGSExtract/wgsextract-cli}"
script_dir="$(CDPATH= cd "$(dirname "$0")" && pwd)"
release_tag_file="${WGSEXTRACT_RELEASE_TAG_FILE:-$script_dir/../wgsextract-release-tag.txt}"
DEFAULT_RELEASE_TAG="${WGSEXTRACT_DEFAULT_RELEASE_TAG:-}"
if [ -z "$DEFAULT_RELEASE_TAG" ] && [ -f "$release_tag_file" ]; then
  DEFAULT_RELEASE_TAG="$(sed -n '1s/[[:space:]]*$//p' "$release_tag_file")"
fi
DEFAULT_RELEASE_TAG="${DEFAULT_RELEASE_TAG:-latest}"
REQUESTED_REF="${WGSEXTRACT_REF:-${WGSEXTRACT_RELEASE_TAG:-$DEFAULT_RELEASE_TAG}}"

bundle_root="${WGSEXTRACT_GUI_BUNDLE_WORKSPACE:-$(CDPATH= cd "$script_dir/../.." && pwd)}"
# The runtime goes in the app's data folder, apart from the user's files in the
# workspace. Apps up to 0.8.6 installed it in the workspace (legacy_runtime).
legacy_runtime="$bundle_root/runtime/wgsextract-cli"
if [ -n "${WGSEXTRACT_GUI_APP_DATA:-}" ]; then
  INSTALL_DIR="${WGSEXTRACT_INSTALL_DIR:-$WGSEXTRACT_GUI_APP_DATA/runtime/wgsextract-cli}"
else
  INSTALL_DIR="${WGSEXTRACT_INSTALL_DIR:-$legacy_runtime}"
fi
APP_DIR="$INSTALL_DIR/app"
BIN_DIR="$INSTALL_DIR/bin"

log() { printf '%s\n' "$*"; }
fail() { printf 'Error: %s\n' "$*" >&2; exit 1; }

command_exists() {
  command -v "$1" >/dev/null 2>&1
}

download_with_retry() {
  url="$1"
  output="$2"

  if [ -f "$url" ]; then
    cp "$url" "$output"
    return
  fi

  curl -fsSL --retry 5 --retry-delay 2 -o "$output" "$url"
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
    return
  fi
  if [ -n "$fallback_url" ] && [ "$fallback_url" != "$primary_url" ]; then
    log "Primary source archive download failed; downloading from $fallback_url"
    download_with_retry "$fallback_url" "$output"
    return
  fi
  return 1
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

resolve_archive_urls() {
  if [ "${WGSEXTRACT_ARCHIVE_URL:-}" ]; then
    if [ "${WGSEXTRACT_REF:-${WGSEXTRACT_RELEASE_TAG:-}}" ]; then
      REF="$REQUESTED_REF"
    else
      REF="custom"
    fi
    ARCHIVE_URL="$WGSEXTRACT_ARCHIVE_URL"
    ARCHIVE_FALLBACK_URL=""
    return
  fi

  [ -n "$REPO_URL" ] || fail "Set WGSEXTRACT_REPO_URL or WGSEXTRACT_ARCHIVE_URL before running setup."
  case "$REQUESTED_REF" in
    ""|latest)
      REF="$(resolve_latest_release_tag)"
      ;;
    *)
      REF="$REQUESTED_REF"
      ;;
  esac
  ARCHIVE_URL="$REPO_URL/archive/$REF.tar.gz"
  ARCHIVE_FALLBACK_URL="$(github_codeload_url "$REPO_URL" "$REF" || true)"
}

command_exists curl || fail "curl is required."
command_exists tar || fail "tar is required."
command_exists gzip || fail "gzip is required."

resolve_archive_urls

mkdir -p "$INSTALL_DIR/tmp"
work_dir="$(mktemp -d "$INSTALL_DIR/tmp/bootstrap.XXXXXX")"
trap 'rm -rf "$work_dir"' EXIT INT HUP TERM

archive="$work_dir/wgsextract-cli.tar.gz"
extract_dir="$work_dir/source"
mkdir -p "$extract_dir"

log "Downloading WGS Extract CLI from $ARCHIVE_URL"
download_source_archive "$ARCHIVE_URL" "$ARCHIVE_FALLBACK_URL" "$archive"
tar -xzf "$archive" -C "$extract_dir"
source_dir="$(find "$extract_dir" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
[ -n "$source_dir" ] || fail "Downloaded archive did not contain a source directory."

installer="$source_dir/install.sh"
[ -f "$installer" ] || fail "Downloaded archive did not contain install.sh."
sh -n "$installer" || fail "Downloaded install.sh failed shell syntax validation."

export WGSEXTRACT_INSTALL_DIR="$INSTALL_DIR"
export WGSEXTRACT_BIN_DIR="$BIN_DIR"
export WGSEXTRACT_PIXI_HOME="${WGSEXTRACT_PIXI_HOME:-$INSTALL_DIR/.pixi}"
export WGSEXTRACT_PIXI_CACHE_DIR="${WGSEXTRACT_PIXI_CACHE_DIR:-$INSTALL_DIR/.pixi/cache}"
export WGSEXTRACT_PIXI_ENV_DIR="${WGSEXTRACT_PIXI_ENV_DIR:-$APP_DIR/.pixi/envs}"
# Without a Pixi of the user's, install.sh embeds one in the runtime; its own
# state stays there too (Pixi creates ~/.pixi/bin and ~/.pixi/envs whenever it
# runs), so uninstalling the runtime leaves nothing in ~/.pixi.
if ! command -v pixi >/dev/null 2>&1 && [ ! -x "$HOME/.pixi/bin/pixi" ]; then
  export PIXI_HOME="$WGSEXTRACT_PIXI_HOME"
fi
# Upstream install.sh accepts WGSEXTRACT_ARCHIVE_URL as a local archive path.
export WGSEXTRACT_ARCHIVE_URL="$archive"
export WGSEXTRACT_REF="$REF"
export WGSEXTRACT_NO_OPEN=1

log "Delegating WGS Extract CLI install to upstream install.sh..."
# Trust model: this bootstrapper executes install.sh from the pinned upstream
# archive after shell syntax validation. The release tag file controls that pin.
mkdir -p "$BIN_DIR"
sh "$installer"
installed_ref="$REF"
if [ "$REF" = custom ]; then
  # Install Lab and other local archives can supply a source without a ref.
  installed_ref="$(awk -F '"' '
    /^\[/ { workspace = $0 ~ /^\[(workspace|project)\]$/ }
    workspace && /^version[[:space:]]*=/ { print "v" $2; exit }
  ' "$APP_DIR/pixi.toml")"
fi
printf '%s\n' "${installed_ref:-$REF}" > "$APP_DIR/.wgsextract-release-tag"

# Save activation once for desktop calls. An older or externally managed
# runtime can still run through the existing offline Pixi path.
WGSEXTRACT_APP_DIR="$APP_DIR" sh "$script_dir/run-wgsextract-env.sh" \
  --cache-activation || {
  if [ -f "$APP_DIR/.pixi/wgsextract-activation.json" ]; then
    log "Could not replace the saved environment. Run Setup again to repair it."
  else
    log "Could not cache CLI activation; commands will continue to run through Pixi."
  fi
}

# Once the runtime is installed in the app's data folder, the one an earlier
# version installed in the workspace is unused: remove it. Its Pixi, cache and
# environments are all inside it.
if [ -d "$legacy_runtime" ] && [ "$(CDPATH= cd "$legacy_runtime" && pwd -P)" != "$(CDPATH= cd "$INSTALL_DIR" && pwd -P)" ]; then
  log "Removing the runtime an earlier version installed in the workspace: $legacy_runtime"
  if command -v pkill >/dev/null 2>&1; then
    pkill -f "$legacy_runtime/" 2>/dev/null || true
  fi
  if rm -rf "$legacy_runtime"; then
    rmdir "$bundle_root/runtime" 2>/dev/null || true
  else
    log "Could not remove all of $legacy_runtime; it is no longer used and can be deleted."
  fi
fi
