#!/usr/bin/env bash
set -eu

check() {
    local expected_status=$1 expected_output=$2 output status=0
    shift 2
    output=$(timeout --kill-after=2s 5s longphase "$@" 2>&1) || status=$?
    if [[ $status != "$expected_status" || $output != *"$expected_output"* ]]; then
        printf 'FAIL: longphase %s: expected exit %s and %s; got exit %s\n%s\n' \
            "$*" "$expected_status" "$expected_output" "$status" "$output" >&2
        return 1
    fi
    printf 'PASS: longphase %s\n' "$*"
}

failed=0
check 0 'Usage: longphase' --help || failed=1
# Deliberately omit required inputs so the commands must finish parsing
# and reach validation without reading genomic data.
check 1 'invalid threads. value: 0' phase --ont -t 0 || failed=1
check 1 'invalid threads. value: 0' haplotag --threads 0 || failed=1
check 1 'File missing-smoke-reference.fa not exist.' \
    modcall --reference missing-smoke-reference.fa || failed=1
exit "$failed"
