#!/usr/bin/env bash
# Compare ordered SAM, including tags, for stock and legacy stride-8 indexes.
set -euo pipefail
stock=$(realpath "$1")
compact=$(realpath "$2")
scalar=$(realpath "$3")
mkdir -p "$4"
cd "$4"
shrink() {
    python3 -c 'import os, sys; os.truncate(sys.argv[1], os.path.getsize(sys.argv[1]) + int(sys.argv[2]))' "$index" "$1"
}
awk 'BEGIN {
    srand(31415)
    for (c=1; c<=2; c++) {
        # Cross the two-reader threshold (16 MiB of checkpoints) and
        # leave an odd final block. The flanking contigs carry the reads.
        if (c == 2) {
            block="ACGT"
            for (j=0; j<10; j++) block=block block
            print ">pad" > "ref.fa"
            for (j=0; j<2048; j++) print block > "ref.fa"
        }
        s=""
        for (i=1; i<=2051+c; i++) s=s substr("ACGT",1+int(rand()*4),1)
        s=substr(s,1,1024) "NNN" substr(s,1028)
        print ">ctg" c "\n" s > "ref.fa"
        for (k=63; k<=151; k+=22) {
            print ">start" c "_" k "\n" substr(s,1,k) > "reads.fa"
            print ">end" c "_" k "\n" substr(s,length(s)-k+1) > "reads.fa"
            print ">amb" c "_" k "\n" substr(s,1000,k) > "reads.fa"
        }
    }
    print ">unknown\nNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNNN" > "reads.fa"
}'
"$stock" index -t 2 ref.fa
index=ref.fa.bwt.2bit.64
run() {
    "$1" mem --compat=bwa-mem -t 2 -K 100000000 ref.fa reads.fa | grep -v '^@PG'
}
run "$stock" > expected.sam
BWA3_LOAD_THREADS=1 run "$compact" > serial.sam
cmp expected.sam serial.sam
awk '$1=="start1_63" && $3=="ctg1" && $4==1 {a=1}
     $1=="end2_151" && $3=="ctg2" && $4==1903 {b=1}
     $1=="unknown" && $3=="*" {u=1}
     END {exit !(a && b && u)}' expected.sam
for binary in "$compact" "$scalar"; do
    run "$binary" > actual.sam
    cmp expected.sam actual.sam
done
# v0.16 appends an int64 shift. Removing it reproduces the older layout.
shrink -8
for binary in "$stock" "$compact" "$scalar"; do
    run "$binary" > legacy.sam
    cmp expected.sam legacy.sam
done
printf '\004\000\000\000\000\000\000\000' >> "$index"
for size in 0 -9; do
    if [[ $size != 0 ]]; then shrink "$size"; fi
    if "$compact" mem --compat=bwa-mem -t 2 ref.fa reads.fa > invalid.sam 2> invalid.err; then
        echo "Accepted invalid index" >&2
        exit 1
    fi
    grep -q 'unsupported .bwt.2bit.64 index' invalid.err
    test ! -s invalid.sam
done
