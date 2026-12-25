#!/usr/bin/env bash
set -euo pipefail

log=$(mktemp "${TMPDIR:-/tmp}/pixi-install.XXXXXX")
trap 'rm -f "$log"' EXIT

transient_network_error() {
  # Permanent errors take precedence even when an earlier download also failed.
  local http_status='HTTP(/[0-9.]+)?[[:space:]]+(status([[:space:]]+code)?[[:space:]:=]*)?((client |server )?error[[:space:]:]*)?\(?'
  local permanent='(hash|checksum|sha-?256|digest).*mismatch|mismatch.*(hash|checksum|digest)|lock.*(out.of.date|not.up.to.date|does not match|needs.*updat)|unsatisfiable|no solution found|no space left|disk full'
  permanent="$permanent|${http_status}404([^0-9]|$)"
  local network='(refused|reset) stream|stream.*(refused|reset)|http/?2 error|connection (reset|closed|was closed)|timed out|(^|[^[:alnum:]])timeout([^[:alnum:]]|$)|dns.*(error|fail)|failed to lookup address|name or service not known|temporary failure in name resolution|could not resolve host'
  network="$network|${http_status}(408|429|500|502|503|504)([^0-9]|$)"
  ! grep -Eiq "$permanent" "$log" && grep -Eiq "$network" "$log"
}

locked_flag=
if [ "$LOCKED" = true ]; then locked_flag=--locked; fi
for environment in $ENVIRONMENTS; do
  attempt=1
  while :; do
    echo "::group::pixi install -e $environment $locked_flag (attempt $attempt/3)"
    # Merge the streams before tee, preserving output order without replaying it.
    set +e
    pixi install -e "$environment" ${locked_flag:+"$locked_flag"} 2>&1 | tee "$log"
    statuses=("${PIPESTATUS[@]}")
    set -e
    echo "::endgroup::"
    status=${statuses[0]}
    if [ "$status" -eq 0 ]; then
      # Do not publish a cache when log capture itself failed.
      if [ "${statuses[1]}" -ne 0 ]; then exit "${statuses[1]}"; fi
      break
    fi
    if [ "$attempt" -ge 3 ] || [ "${statuses[1]}" -ne 0 ] || ! transient_network_error; then
      exit "$status"
    fi
    delay=10
    if [ "$attempt" -eq 2 ]; then delay=30; fi
    echo "::warning::Retrying pixi install -e $environment after a transient network error (exit $status); attempt $((attempt + 1))/3 in ${delay}s."
    sleep "$delay"
    attempt=$((attempt + 1))
  done
done
