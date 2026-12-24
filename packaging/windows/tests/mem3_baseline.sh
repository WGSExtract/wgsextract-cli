#!/usr/bin/env bash
# Inspect all executable sections, including the CRT and static initializers.
set -euo pipefail
for launcher in "$@"; do
    objdump -d -w "$launcher" | awk '
        /^[[:space:]]*[0-9a-f]+:/ {
            n++
            if ($2 == "c4" || $2 == "c5" || $2 == "62") {
                if (!bad++) print "VEX/EVEX instruction in launcher:", $0 > "/dev/stderr"
            }
        }
        END { if (bad || !n) exit 1; print n, "baseline instructions checked" }'
    objdump -p "$launcher" | awk '
        /DLL Name:/ && /\.engine\.dll/ {print "Engine loaded before main:", $0; bad=1}
        END {exit bad}'
done
