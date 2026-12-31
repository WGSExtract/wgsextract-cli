#!/bin/sh
# Reports which Pixi the WGS Extract installer will use: an explicit $PIXI,
# then one on PATH or in ~/.pixi; with none, it embeds Pixi in the bundle
# runtime. An incompatible Pixi owned by WGS Extract is updated by setup; an
# external user Pixi is never updated without their consent.
set -eu

script_dir="$(CDPATH= cd "$(dirname "$0")" && pwd)"
minimum="$(cat "$script_dir/../pixi-minimum-version.txt")"
bundle_root="${WGSEXTRACT_GUI_BUNDLE_WORKSPACE:-$(CDPATH= cd "$script_dir/../.." && pwd)}"
legacy_runtime="$bundle_root/runtime/wgsextract-cli"
if [ -n "${WGSEXTRACT_INSTALL_DIR:-}" ]; then
  install_dir="$WGSEXTRACT_INSTALL_DIR"
elif [ -n "${WGSEXTRACT_GUI_APP_DATA:-}" ]; then
  install_dir="$WGSEXTRACT_GUI_APP_DATA/runtime/wgsextract-cli"
else
  install_dir="$legacy_runtime"
fi

trim_trailing_slashes() {
  trimmed="$1"
  while [ "$trimmed" != "/" ] && [ "${trimmed%/}" != "$trimmed" ]; do
    trimmed="${trimmed%/}"
  done
  printf '%s\n' "$trimmed"
}

canonical_dir_path() {
  dir_path="$1"
  case "$dir_path" in
    /*) ;;
    *) dir_path="$(pwd -P)/$dir_path" ;;
  esac
  if [ -d "$dir_path" ]; then
    dir_path="$(CDPATH= cd "$dir_path" 2>/dev/null && pwd -P)" || true
  fi
  trim_trailing_slashes "$dir_path"
}

canonical_file_path() {
  file_path="$1"
  case "$file_path" in
    /*) ;;
    *) file_path="$(pwd -P)/$file_path" ;;
  esac
  parent_dir="$(dirname "$file_path")"
  if [ -d "$parent_dir" ]; then
    parent_dir="$(CDPATH= cd "$parent_dir" 2>/dev/null && pwd -P)" || parent_dir="$(dirname "$file_path")"
  fi
  printf '%s/%s\n' "$(trim_trailing_slashes "$parent_dir")" "$(basename "$file_path")"
}

layout_created_user_pixi_home() {
  layout_file="$1/install-layout.txt"
  [ -f "$layout_file" ] && [ ! -L "$layout_file" ] || return 1
  target_home="$(trim_trailing_slashes "$2")"
  while IFS="$(printf '\t')" read -r key value; do
    if [ "$key" = "created_user_pixi_home" ] &&
      [ "$(trim_trailing_slashes "$value")" = "$target_home" ]; then
      return 0
    fi
  done < "$layout_file"
  return 1
}

matches_embedded_pixi() {
  runtime_root="$1"
  candidate_path="$2"
  [ -d "$runtime_root" ] || return 1
  [ ! -L "$runtime_root" ] && [ ! -L "$runtime_root/.pixi" ] &&
    [ ! -L "$runtime_root/.pixi/bin" ] && [ ! -L "$runtime_root/.pixi/bin/pixi" ] || return 1
  [ "$candidate_path" = "$(canonical_dir_path "$runtime_root")/.pixi/bin/pixi" ]
}

is_managed_pixi() {
  [ "$explicit_pixi" = "0" ] || return 1
  [ ! -L "$1" ] || return 1
  candidate="$(canonical_file_path "$1")"
  if matches_embedded_pixi "$install_dir" "$candidate" ||
    matches_embedded_pixi "$legacy_runtime" "$candidate"; then
    return 0
  fi
  user_pixi_home="${HOME%/}/.pixi"
  if [ ! -L "$user_pixi_home" ] && [ ! -L "$user_pixi_home/bin" ] &&
    [ ! -L "$user_pixi_home/bin/pixi" ] &&
    [ "$candidate" = "$(canonical_file_path "$user_pixi_home/bin/pixi")" ]; then
    if layout_created_user_pixi_home "$install_dir" "$user_pixi_home" ||
      layout_created_user_pixi_home "$legacy_runtime" "$user_pixi_home"; then
      return 0
    fi
  fi
  return 1
}

pixi=""
explicit_pixi=0
pixi_source=""
if [ -n "${PIXI:-}" ]; then
  if [ ! -x "$PIXI" ]; then
    printf 'Error: PIXI is set but is not executable: %s\n' "$PIXI" >&2
    exit 1
  fi
  pixi="$PIXI"
  explicit_pixi=1
  pixi_source="PIXI"
elif command -v pixi >/dev/null 2>&1; then
  pixi="$(command -v pixi)"
  pixi_source="PATH"
elif [ -x "$HOME/.pixi/bin/pixi" ]; then
  pixi="$HOME/.pixi/bin/pixi"
  pixi_source="HOME_PIXI"
else
  printf 'Pixi is not pre-installed; setup will install it for WGS Extract.\n'
fi
if [ -n "$pixi" ]; then
  if installed="$("$pixi" --version)"; then
    version_ok=0
    if printf '%s\n' "$installed" | awk -v minimum="$minimum" '
      /^pixi [0-9]+\.[0-9]+\.[0-9]+$/ {
        split($2, actual, ".")
        split(minimum, required, ".")
        for (i = 1; i <= 3; i++) {
          if (actual[i] + 0 > required[i] + 0) exit 0
          if (actual[i] + 0 < required[i] + 0) exit 1
        }
        exit 0
      }
      { exit 1 }
    '; then
      version_ok=1
    fi
  else
    installed=""
    version_ok=0
    if ! is_managed_pixi "$pixi"; then
      printf 'Error: Could not run Pixi at %s. Repair this installation and rerun setup.\n' "$pixi" >&2
      exit 1
    fi
  fi
  if [ "$version_ok" -eq 0 ]; then
    if is_managed_pixi "$pixi"; then
      printf 'Found WGS Extract-managed Pixi (%s at %s; requires >=%s). Setup will update it.\n' "${installed:-unknown version}" "$pixi" "$minimum"
      exit 0
    fi
    printf "Error: Pixi >=%s is required; found %s at %s. Update that Pixi installation (for example with '%s self-update'), then rerun setup. Your Pixi installation was not changed.\n" "$minimum" "$installed" "$pixi" "$pixi" >&2
    exit 1
  fi
  case "$pixi_source" in
    PIXI) printf 'Setup will use the Pixi set in PIXI: %s\n' "$pixi" ;;
    PATH) printf 'Setup will reuse the Pixi on PATH: %s\n' "$pixi" ;;
    *) printf 'Setup will reuse the Pixi in ~/.pixi: %s\n' "$pixi" ;;
  esac
fi
