#!/bin/sh
# Stands in for ONT's Dorado, which users install themselves and which is
# gigabytes: it "downloads" a model where the CLI tells it to, as Dorado does.
# Only the CLI's handling of that folder is under test, not basecalling.
set -eu
if [ "$1" = "--version" ]; then
    echo "1.0.0"
    exit 0
fi
model="dna_r10.4.1_e8.2_400bps_fast@v5.0.0"
while [ "$#" -gt 0 ]; do
    if [ "$1" = "--models-directory" ]; then
        # The CLI learns from this line, which Dorado logs too, what is new.
        echo "[info]  - downloading $model with httplib" >&2
        mkdir -p "$2/$model"
        echo "weights" > "$2/$model/weights.tensor"
    fi
    shift
done
printf '@RG\tID:lab\tDS:basecall_model=%s\n' "$model"
printf 'read1\t4\t*\t0\t0\t*\t*\t0\t0\tACGT\t5555\tRG:Z:lab\n'
