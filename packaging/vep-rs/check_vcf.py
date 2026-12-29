"""Fail unless vep-rs annotated (nearly) every record of its golden set."""

import sys

with open(sys.argv[1], encoding="utf-8") as f:
    annotated = sum(
        1
        for line in f
        if not line.startswith("#")
        and len(fields := line.rstrip("\n").split("\t")) >= 8
        and any(
            field.startswith("CSQ=") and field[4:] not in ("", ".")
            for field in fields[7].split(";")
        )
    )
print(annotated, "annotated records")
sys.exit(0 if annotated >= 990 else 1)
