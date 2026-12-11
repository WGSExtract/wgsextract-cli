#!/usr/bin/env bash
# Shared by hosted macOS builds and exact-tag certification.
prepare_macos_sdk() {
  # Discover the full selected Xcode SDK even if SSH has a stale SDKROOT.
  SDKROOT=$(SDKROOT='' xcrun --sdk macosx --show-sdk-path)
  test -d "$SDKROOT"
  export SDKROOT
  xcrun --show-sdk-version
}

check_macos_binary() {
  local binary=$1 report=$2 links headers minos
  links=$(otool -L "$binary")
  printf '%s\n' "$links"
  if printf '%s\n' "$links" | tail -n +2 | grep -Ev '^[[:space:]]+(/usr/lib/|/System/Library/)'; then
    echo "$binary links a non-system library" >&2
    return 1
  fi
  headers=$(otool -l "$binary")
  minos=$(printf '%s\n' "$headers" | awk '$1 == "cmd" { bv = ($2 == "LC_BUILD_VERSION") } bv && $1 == "minos" { print $2 }')
  python3 - "$binary" "$minos" "$MACOSX_DEPLOYMENT_TARGET" <<'PY'
import re
import sys

binary, minos, target = sys.argv[1:]
if not re.fullmatch(r"[0-9]{1,2}\.[0-9]{1,2}(?:\.[0-9]{1,2})?", minos):
    sys.exit(f"{binary}: expected one LC_BUILD_VERSION minos, found {minos!r}")

def version(text):
    return tuple(map(int, text.split("."))) + (0,) * (2 - text.count("."))

if version(minos) > version(target):
    sys.exit(f"{binary}: minos {minos} exceeds {target}")
PY
  printf '%s minos: %s\n' "${binary##*/}" "$minos"
  printf '%s\n' "$minos" >> "$report"
}
