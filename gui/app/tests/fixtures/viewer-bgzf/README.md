# Synthetic BGZF viewer fixtures

These are synthetic sequences, not sample data. `single.fa.gz` has one data
block (`chr1` is 1,200 bases of repeating ACGT). `single.cram` contains one
100-base read named `fixture-read` at `chr1:101` and depends on that reference.

`multi.fa.gz` contains 64,000 A bases, 64,000 C bases, and 32,000 GT pairs.
Both references were wrapped at 80 bases, compressed with `bgzip`, and indexed
with `samtools faidx`. The final data block of `multi.fa.gz` starts at
uncompressed byte 130,416, the base at zero-based position 128,800.

The CRAM was created with `samtools view -C -T single.fa --no-PG`, had the
local reference path removed from its header with `samtools reheader -P`,
and was indexed with `samtools index`.

The GUI's `npm test` builds the shipped IGV asset and discovers
`viewer-bgzf.test.mjs`. Linux GUI CI provisions Chromium before running it.
To run just this test after building, use
`node --test tests/viewer-bgzf.test.mjs` from `gui/app`.
