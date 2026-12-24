# Pipeline comparisons for #2837

On 2026-12-23, revision `919a743fe190d9932a8b7ecffb43deb2a52c0ebf`
ran on macOS arm64 with the locked Pixi `dev` environment. The comparisons
used samtools, bcftools and bgzip 1.25 on both sides. They exercise the
current implementation against explicit reference operations, not two
installations of the CLI. The [audit](improvement-audit-2026-12.md) gives
the CLI item numbers.

## Public mini genome

The HG00096 hg19 mini archive had SHA-256
`ad0f8070dc5ca35c4a6de540493a81df082d160417f747ae68d9c098c110a9f6`.
The run checked the archive and its internal checksums before testing.
Times below include both paths and validation. Peak RSS is the stage
high-water mark from `scripts/longrun.py`, not the sum across processes.
Each lease reserved two cores and 2 GiB.

| Check | Matching output | Seconds | Peak MiB |
| --- | --- | ---: | ---: |
| CLI-6 interrupted gzip conversion and restart | FASTA, FAI, dictionary sequence identities and indexed contigs | 1.50 | 77.7 |
| CLI-7 streamed query vs materialized split, normalize and sort | 34,501 records | 2.03 | 131.9 |
| CLI-7 streamed vs materialized biallelic table | 33,580 records | 0.63 | 67.8 |
| CLI-7 chained vs forced fresh annotation | 34,501 records | 1.94 | 118.2 |
| CLI-11 BAM sort | 333,633 records | 5.35 | 1,021.0 |
| CLI-11 CRAM sort | 333,633 records | 4.84 | 979.7 |
| BAM / CRAM sort restricted to contig 20 | 49,239 each | 1.50 / 1.40 | 271.0 / 251.4 |
| CRAM to BAM / BAM to CRAM 3.0 | 333,633 each | 3.34 / 4.22 | 1,044.0 / 1,043.3 |

For CLI-7, compare ordered `bcftools view -H` lines, including INFO and
sample fields. The query and table checks also compared indexed retrieval.
The table used biallelic keys from the real query with a constant SCORE of
7 to test propagation, not real population frequencies. The second
annotation reused normalization (zero calls, 0.351 s); forcing one fresh
normalization took 0.514 s. Both output record streams had SHA-256
`9580ef11e0d1477c734a102386dc2b56829b27b6719f3de0c898ec7c9875c7fb`
when joined with LF and no final newline.

For CLI-8, each executable came directly from the active environment.
One version probe per tool served cold, memory and persisted-cache
lookups. Cold / memory / persisted times in milliseconds were
122.10 / 0.11 / 0.21 for samtools, 6.02 / 0.09 / 0.16 for bcftools
and 3.06 / 0.07 / 0.13 for bgzip. The stage took 0.26 s and 39.5 MiB.

For CLI-11 the sort command builder used `samtools view -@ 1` and
`sort --write-index` against a single-threaded decoder, `sort -@ 1`
and a separate `samtools index`. The conversion checks compared
`view --write-index` to a separate index pass. `quickcheck` and indexed
retrieval of contig 20 passed on each pair. The comparison retained
record order, all 11 mandatory SAM fields and all auxiliary values,
sorting only the auxiliary fields within each record. SAM tag order has
no meaning. Container bytes and program headers can vary with compression
and command paths; these were record comparisons, not file identity tests.
The BAM outputs were 30,317,957 vs 30,317,960 bytes and the CRAM outputs
19,810,885 vs 19,810,861 bytes.

After #2831, `commands/reads/files.py:run_sort` passes
`prefer_sambamba=False`. It still calls `run_sam_index` if a BAM index
is missing. The table tests the generated pipelines, not that fallback,
the publication wrapper or a sambamba sort. The earlier small-run
[issue evidence](https://github.com/WGSExtract/wgsextract-cli/issues/2837)
covers fallback and wrapper tests at a different revision.

## CLI-6: full hs38 recovery

The compressed hs38 reference matched its catalog SHA-256
`3006daf69d79db2ec6796937975015986f2114d1da145e5a838304945fe34d57`.
Its decompressed bytes matched the shared plain FASTA. Before the full
run, the driver exercised an exit-66 alert and compared the first 1.2%
of each contig (37,198,968 bases). That slice took 2.40 s and 266.0 MiB.
`LongRun.require_slice` checked its pass marker before the full stage.

For each run, extract the sequences with `samtools faidx -r` in FAI order
and gzip the result at level 1. Use the resulting SHA-256 as the local
source pin. Cancel `download_and_process_genome` at the dictionary
callback, after BGZF conversion. Restart with the same pin and downloads
disabled. Check the BGZF hash before and after restart, run
`samtools dict` and `samtools faidx --fai-idx fresh.fai --gzi-idx fresh.gzi`
against that same BGZF, then retrieve every contig through the resumed
indexes. Using the same file preserves dictionary URIs and compressed
offsets. This baseline measures fresh indexing, not downloading.

All 195 contigs (3,099,922,541 bases) matched. The resumed FAI, GZI and
dictionary were byte-identical to fresh outputs. The SHA-256 of the
complete indexed FASTA retrieval matched the original extraction:
`1f9044e207a4891e4002c102ae1615faea452bcee25497a87852fd3a5deddb0a`.
No download occurred and the BGZF digest stayed unchanged.

| Interrupted install | Resume | Fresh indexing | Entire stage | Peak RSS | Final allocated space |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 136.23 s | 50.80 s | 20.79 s | 251.15 s | 480.9 MiB | 6.62 GiB |

The full stage included preparation and validation. The lease reserved
11 GiB of disk; final space is not a peak measurement.

## HG002 primary-genome normalization and ClinVar annotation

Revision `b4b5a003a8c46a3d9cf023424dde579deab8f0b4` ran on macOS ARM64
with bcftools and HTSlib 1.25. An exit-66 smoke and a passing 1.2% slice
preceded the full run through `scripts/longrun.py`. The slice covered
37,059,396 bases over all primary chromosomes.

The original phased HG002 VCF had 9,236,416 records. Both normalization
paths reject scaffolds missing from hs38; the first failure was
`MAP2K3_chr17_22578583_22605165:151`. The comparison retained all
9,165,435 records on the 25 hs38 primary chromosomes. It excluded 70,981
records on 23 reference-incompatible scaffolds and did not change the
product's handling of those scaffolds.

| Comparison | Before | After | Matching records |
| --- | ---: | ---: | ---: |
| Materialized vs streamed query normalization | 112.14 s | 47.50 s | 9,316,282 |

Full ordered `bcftools view -H` records matched, including INFO and
sample fields. Indexed retrieval of 158,665 records over the slice
windows also matched. Compressed bytes and command metadata were not
compared.

The second ClinVar pass used the complete 2026-10-19 GRCh38 resource
(4,599,326 input records). Forced fresh normalization and reuse each
produced 9,316,299 records. The strict comparison failed: the only
differences were 17 `WGSE_ORIGINAL` tags that fresh normalization added
to already-composed MNVs. The reused path left those tags absent, as
they were after the first pass. All calls, sample fields and other
annotations matched, as did the non-provenance VCF headers and indexed
slice retrieval. Because original-record metadata is displayed in
reports and variant tables, this is not complete output equivalence.

The full comparison, including validation, took 623.29 s before the
strict assertion failed. Peak stage RSS was 713.9 MiB and sampled
allocated work-disk use peaked at 3.40 GiB.

The pre-streaming normalizer also added the tag on a tiny composed MNV
without changing its position or alleles. The fix (`e5f3b83e7`) preserves
component provenance without adding an original-call tag to a composed
record. After a new passing slice, the full comparison matched all
9,316,299 ordered records, the non-provenance VCF headers, and 158,665
indexed records. None of the 17 previously differing MNVs acquired an
original-call tag. The second pass took 134.33 s with fresh normalization
and 110.75 s with reuse.

## Native Windows 1.24 check

The same revision ran with the existing native Windows ARM64 Pixi
environment (samtools, bcftools and HTSlib 1.24). The three native
executables were resolved directly. Each was probed once across cold,
in-memory and persisted version lookups.

On a 1.2% genomic-span HG002 slice, bcftools 1.24 used the uppercase
stage after normalization and indexed during sort without `--threads`.
All 158,665 decoded VCF records and indexed retrieval matched the
macOS ARM64 bcftools 1.25 result.

On the public HG002 35× case-study chr20 BAM, a 773,330-base slice
passed before sorting the complete chromosome file. The separate sort
and index took 75.95 s; `run_sort` with threaded decode and inline
indexing took 45.67 s. The two paths matched all 19,467,155 ordered SAM
records, 197 non-program header lines, and 213,482 records read through
the new indexes. The comparator ignored only per-record auxiliary tag
order. This is a chromosome comparison, not a whole-genome read sort.

## Remaining work

The whole-genome BAM/CRAM pipelines and the complete gnomAD population
table still need comparisons. Comparing the complete unfiltered HG002
input needs the reference with its additional scaffolds.
