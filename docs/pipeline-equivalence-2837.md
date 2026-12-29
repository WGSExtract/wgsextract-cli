# Pipeline comparisons for #2837

On 2026-12-23, revision `919a743fe190d9932a8b7ecffb43deb2a52c0ebf`
ran on macOS arm64 with the locked Pixi `dev` environment. The comparisons
used samtools, bcftools and bgzip 1.25 on both sides. They exercise the
current implementation against explicit reference operations, not two
installations of the CLI. The [audit](improvement-audit-2026-12.md) gives
the CLI item numbers.

These are measured matches for the stated inputs, not a guarantee of identical
call confidence after arbitrary alignment tie reordering. For re-sorts and
shard merges, see [call equivalence and overlap correction](call-equivalence.md).
Same-ordered-input VCF-body checks remain exact.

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

Since #2831, `reads sort` uses samtools to sort and index in one pass.
It still calls `run_sam_index` if a BAM index is missing.
The table tests the generated pipelines, not that fallback,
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

## Before and after #2815 on complete public files

On 2026-12-26, two source trees ran on the same macOS ARM64 machine and
public inputs: `e4312dc0a` (the parent of #2815, the CLI performance
changes) and `f780d6f25` (current `main`). Both used one locked Pixi
environment with samtools, bcftools and HTSlib 1.25, so only the CLI code
differed. Each full run followed a passing 1.2% slice and an exit-66
alert test through `scripts/longrun.py`, in a two-core lease. The machine
was busy with other work, so compare CPU time before wall time.

### HG002 VCF

The input was PacBio's public Revio
[HG002 replicate 1 small-variant VCF](https://downloads.pacbcloud.com/public/revio/2024Q4/WGS/GIAB_trio/HG002_rep1/analysis/v3.0.2/)
(2024Q4 release, analysis v3.0.2, SHA-256 `3b3046a9…a3c58`): 7,156,106
records on 25 contigs, unfiltered. The reference was hs38 (SHA-256
`3006daf6…e34d57`) and ClinVar was the complete GRCh38 file dated
2026-11-15 (4,620,758 records).

| Step | Records | Wall before / after | CPU before / after | Peak disk before / after |
| --- | ---: | ---: | ---: | ---: |
| `_normalize_query` | 7,271,814 | 223.8 / 100.8 s | 194.9 / 136.5 s | 3.77 / 0.68 GiB |
| `annotate clinvar` | 7,271,831 | 531.8 / 540.5 s | 539.1 / 508.3 s | 5.27 / 1.90 GiB |

Ordered `bcftools view -H` output was byte-identical for the normalized
query and for the annotated, pathogenic (103 records) and conflict (212
records) files. Headers matched after dropping bcftools and WGS Extract
command lines, and so did indexed retrieval over the slice windows.
Compressed sizes differed by less than 70 bytes.

### HG00096 whole-genome reads

The input was the 1000 Genomes low-coverage [HG00096
CRAM](https://ftp.1000genomes.ebi.ac.uk/vol1/ftp/data_collections/1000_genomes_project/data/GBR/HG00096/alignment/)
on GRCh38 with decoys and HLA contigs (4.42 GB, 154,183,879 records,
3,366 contigs). Its MD5 matched the project's index file, and every
contig MD5 matched the FASTA. `reads sort --region` ran three times,
each on a BED of complete contigs, because the shared machine could not
reserve the roughly 17 GB of disk a one-pass sort needs. Each CRAM sort
merged 10 spill files and two in-memory blocks.

| Complete contigs | Records | Wall before / after | CPU before / after |
| --- | ---: | ---: | ---: |
| chr1-chr5 | 53,683,525 | 309.9 / 287.2 s | 301.8 / 321.9 s |
| chr6-chr12 | 50,185,161 | 130.8 / 150.5 s | 235.7 / 270.6 s |
| chr13-chrY, chrM, all others | 50,184,175 | 184.7 / 191.9 s | 294.0 / 299.1 s |

BAM writing used each version's own `run_sort` commands on the same
CRAM: one-thread decoding, then a separate index pass before; threaded
decoding with an inline index after. This tests the generated pipelines,
not the `reads sort` wrapper with a BAM input. No spill count was
logged.

| Complete contigs | Records | Wall before / after | CPU before / after |
| --- | ---: | ---: | ---: |
| chr1-chr4 | 44,598,250 | 248.6 / 192.8 s | 399.1 / 340.7 s |
| chr5-chr9 | 38,905,892 | 145.8 / 140.8 s | 270.7 / 269.0 s |
| chr10-chr16 | 38,667,350 | 139.9 / 137.5 s | 263.0 / 259.0 s |
| chr17-chrY, chrM, all others | 31,881,369 | 121.4 / 120.8 s | 227.8 / 226.4 s |

For every CRAM and BAM group, the SAM text of all records was
byte-identical before and after, in order and with all tags. Headers
without `@PG` lines, `samtools checksum -a` and indexed retrieval also
matched, and `samtools quickcheck` passed. The groups for each format
plus 131,018 unplaced reads add up to the whole file. The unplaced reads
were not in the full sorts; an unrestricted `reads sort` of the slice
covered 1,578 of them and matched.

Against the input, `samtools checksum -a` matched in every column except
the mate fields of two read pairs (one near chr2:238,576,031 and one
near chr21:45,499,481). Their template length changed by one base (for
example, 13 to 14). A plain `samtools view -C` of the same reads makes
the same change, so it comes from writing CRAM with samtools 1.25, not
from the sort, and both CLI versions share it. BAM output kept the
original values.

Peak stage RSS was 2.7 GiB for CRAM and 2.1 GiB for BAM, and work-disk
use peaked at 4.7 and 5.8 GiB. At two threads on this busy machine, the
new version used 2% to 15% more CPU for CRAM and was not clearly faster.
Its BAM pipelines used no more CPU and were slightly faster.

## Remaining work

- **One-pass whole-genome sort:** a 30x BAM or CRAM, including unplaced
  reads, needs a host with at least 300 GB of free local SSD.
- **Complete gnomAD population table:** building it streams 877 GB, about
  17 hours at this machine's 14 MB/s.
- **Original HG002 VCF with extra scaffolds:** its complete comparison
  needs that file and the GIAB v3 reference. No public VCF checked for
  this run has records on those scaffolds.
