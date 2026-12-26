# Memory by step on a 16 GB computer

With 8–10 GB free, start with an aligned BAM or CRAM if you have one.
Sorting, bcftools calling, ClinVar annotation and reporting fit on the public
slice below. **Alignment is the main gap.** A small sort buffer leaves the
reference index and the duplicate table in memory. No run here establishes
that a complete 30× genome fits without swapping.

## Measurements on ARM Linux and Apple silicon

On 2026-12-23 we ran the CLI at `50b22ad38` with locked samtools and
bcftools 1.25. We used the public [DeepVariant case study](https://storage.googleapis.com/deepvariant/case-study-testdata/HG002.novaseq.pcr-free.35x.dedup.grch38_no_alt.chr20.bam)
HG002 NovaSeq PCR-free 35× BAM, extracting 521,904 records overlapping
`chr20:10000001-12000000` with `samtools view -b` and indexing the result.
We kept the full [hs38 FASTA](https://storage.googleapis.com/deepvariant/case-study-testdata/GCA_000001405.15_GRCh38_no_alt_analysis_set.fa.gz)
and its `.fai` and `.gzi` (195 sequences, 3,099,922,541 bases).

Both hosts declined 8 and 6 GiB leases. Linux enforced a **3 GiB** cgroup v2
limit (`memory.max = 3221225472`). On the 16 GB Mac mini, the scheduler
reserved 3 GiB but macOS did **not** enforce a cap. We kept the default memory
settings with `-t 4` to respect the CPU leases, then used `-t 1` and, for
sorting, `-m 1M`. These runs do not test unrestricted automatic core counts.

Each cell gives **peak process RSS / peak tree RSS in MiB, then wall seconds**,
first at four threads, then at one. `scripts/longrun.py` recorded `wait4`
maximum RSS and wall per CLI invocation. We sampled the sum of the CLI and
its children every 20 ms. This can miss short peaks and count shared pages
twice. Times include startup, exclude downloads and come from one run per
setting on shared machines. Preflight estimates are in GiB.

| Step and tool | ARM Linux | Mac | App estimate | With 8–10 GB free |
| --- | --- | --- | --- | --- |
| `reads convert --to fastq`, samtools collate and fastq, automatic memory | 51/77, 2.17 → 53/70, 2.25 | 60/81, 1.35 → 60/78, 1.54 | No standalone RAM row | Slice fits. See collation below for realignment. |
| Same extraction, `-t 1 -m 1M` | 51/90, 2.64 | 74/105, 1.82 | No standalone RAM row | No saving here. Changes pair order. |
| `reads sort`, samtools | 251/299, 1.24 → 79/131, 3.50 | 251/308, 1.36 → 60/102, 2.44 | Linux 1.19 → 0.25; Mac 3.28 → 0.25 | Fits. Smaller buffers cost time and scratch space. |
| `reads convert --to cram`, samtools | 246/293, 7.20 → 247/293, 7.75 | 367/424, 6.10 → 360/417, 6.50 | 0.56 → 0.38 | Fits. The one-thread Mac tree exceeded 384 MiB; the largest process did not. |
| `reads convert --to bam`, samtools | 180/225, 1.10 → 112/159, 2.51 | 222/286, 1.06 → 133/192, 2.02 | 0.56 → 0.38 | Fits. |
| `call small`, bcftools SNPs | 103/171, 3.71 → 103/169, 3.63 | 103/180, 3.30 → 103/180, 3.22 | 1.25 both | One stream fits. |
| `call small --variants indel`, bcftools | 105/187, 3.98 → 106/188, 4.24 | 117/205, 3.75 → 117/200, 3.51 | 1.25 both | One stream fits. |
| `annotate clinvar`, bcftools, first use | 685/738, 67.67 → 684/737, 74.64 | 691/757, 56.38 → 692/758, 55.97 | No RAM row | Fits including resource normalization. |
| `annotate clinvar`, bcftools, normalized resource cached | 57/77, 6.66 → 57/77, 6.54 | 73/89, 6.31 → 65/81, 6.21 | No RAM row | Slice fits. |
| `report make`, local manifests, same settings twice | 45/45, 0.49 → 46/47, 0.49 | 67/67, 0.43 → 65/65, 0.41 | No RAM row | Fits. No separate low-memory mode. |

`core/_resource_budget.py` divides a quarter of effective RAM among sort
threads. `core/alignment/samtools_commands.py` caps the total at half of
effective RAM and limits each buffer to what the input could fill.
Here Linux used 192M per thread and the Mac reduced 1G to 621M. For a
standalone sort the estimate is 1.25 times all buffers plus 256 MiB.
For a large input at four threads on an uncapped 16 GiB host that gives
5.25 GiB. A 1M buffer tests the minimum and causes spills; do not use that
timing to predict whole-genome throughput. The conversion allowance is
64 MiB × (threads + 1) plus 256 MiB. Windows CRAM encoding can add the
whole reference, another 2.89 GiB here.

For calling we supplied the same autosomal `--region` in both runs. There
are no X or Y reads for sex inference. An explicit region uses one stream.
On indexed whole genomes [bcftools](variants.md#bcftools-calling-and-consensus)
can run contigs in parallel. The table used a flat 1 GiB per worker; the
budget now [follows contig size](#bcftools-workers-and-contig-size), and
calling runs as many workers as fit the available RAM. The earlier [35× M1 run](apple-silicon-16gb.md)
peaked at 0.514 GiB for SNPs in 27.04 min and 0.305 GiB for indels in
31.16 min (largest process). We compared ordered records without headers
across settings and hosts: all 521,904 sorted alignments, 2,877 SNPs and
604 indels matched. The FASTQs with automatic memory and the BAMs decoded
from CRAM also matched their counterparts across the two settings. In
contrast, `-t 1 -m 1M` changed FASTQ collation from 64 to 200 buckets.
We found the same 259,084 read pairs in a different order on both hosts.
Do not apply the minimum sort budget to extraction if you need to reproduce
an alignment.

For annotation we used the SNP VCF and the [NCBI ClinVar GRCh38 release](https://ftp.ncbi.nlm.nih.gov/pub/clinvar/vcf_GRCh38/)
dated 2026-12-21 (4,628,437 records). We used a fresh normalization cache
at each thread count for the first-use comparison. Normalization excluded 51 resource
records on sequences missing from hs38 and no sample records. All 2,879
annotated VCF records matched across hosts and settings. We ran
`report make --input` on the slice with `--results` pointing at the run
folders. A report with more completed analyses can use more memory.

## Sort under memory pressure

On Linux ARM64, we ran `reads sort --threads 2 --memory auto` with locked
samtools 1.25 under a 1,536 MiB cgroup v2 cap with swap disabled. The input
was an already coordinate-sorted 210 MiB slice of the public
[HG002 NovaSeq 30× BAM](https://storage.googleapis.com/brain-genomics-public/research/sequencing/grch38/bam/novaseq/wgs_pcr_free/30x/HG002.novaseq.pcr-free.30x.dedup.grch38.bam):
`chr20:30000000-40000000`, excluding secondary and supplementary records
(`samtools view -b -F 0x900`). To simulate a busy machine, a second process
held 1,100 MiB of anonymous memory in the same cgroup.

| Budget | Memory held by second process | `-m` per thread | Sort RSS / tree RSS (MiB) | Result |
| --- | ---: | ---: | ---: | --- |
| Before ([`c01ce5d61`](https://github.com/WGSExtract/wgsextract-cli/commit/c01ce5d613fb6d1262a455fbe00f54c8b9cca22f)) | 1,100 MiB | 192M | ≥372 / ≥426 | Killed at the cap (exit 137) |
| Before | 0 MiB | 192M | 445 / 489 | 10.16 s |
| Available-RAM budget | 1,100 MiB | 34M | 167 / 213 | 11.19 s, no OOM events |

The RSS values sample the sort process and the command tree every 20 ms,
excluding the second process. The killed run reports the last observed
peaks. Both successful runs produced the same 2,987,055 ordered records and
headers, excluding the new `@PG` line that records the command and paths.
This tests sorting under memory pressure, not whole-genome throughput.

## bcftools workers and contig size

**With 8–10 GiB free:** eight workers budget 3.7 GiB on hs38. Calling starts
fewer workers when less is free, down to one stream. The calls are the same.

On 2026-12-26 we measured `bcftools mpileup | bcftools call` on ARM Linux
with bcftools 1.25 and the full hs38 FASTA. The input was a 1% slice of
the public [HG002 NovaSeq 30× BAM](https://storage.googleapis.com/brain-genomics-public/research/sequencing/grch38/bam/novaseq/wgs_pcr_free/30x/HG002.novaseq.pcr-free.30x.dedup.grch38.bam):
1.2 Mb of each autosome and chrX, 1 Mb of chrY, all of chrM, and four 100 kb
windows in satellite repeats. The chr16 window is in a reference gap and has
no reads. The slice has 11,278,690 records. We removed the
ALT contigs that hs38 lacks, and reads with mates on them. For ONT we called
1 Mb of the [chr20:10–15 Mb slice](data/ont_hg002_manifest.json) at about 54×.

`mpileup` keeps the whole sequence of its contig in RAM, one byte per base.
The rest of the pipeline adds little, even in the satellite windows. We
sampled the proportional set size (PSS) of the process tree every 50 ms,
which counts shared pages once but can miss short peaks.

| One pipeline | Sequence (MiB) | Peak PSS (MiB) | Beyond the sequence (MiB) |
| --- | ---: | ---: | ---: |
| chr1, SNPs or indels, with or without BAQ | 237 | 286–289 | 49–52 |
| chr2 | 231 | 280–281 | 49–50 |
| chr7 | 152 | 201–203 | 49–51 |
| chr20 | 61 | 111–113 | 50–52 |
| chr21 | 45 | 95–96 | 51 |
| chrM | <1 | 50–51 | 50–51 |
| chr1, chr2 and chr3 in one stream | 468 for the largest two | 519 | 51 |
| chr20, ONT, with or without BAQ | 61 | 196–199 | 135–138 |
| chr1, microarray markers | 237 | 292 | 55 |

One stream keeps the previous contig too. The budget is 256 MiB per worker
plus the sequences of the largest contigs that can run together (always at
least two), plus 256 MiB for the CLI. The margin covers mimalloc, which used
[up to 54 MiB more per process](hardware.md#bcftools-with-mimalloc), and other long reads.
Without a reference index the budget stays at 1 GiB per worker.

We then ran `call small` on the slice with `-t 8` under Linux memory caps:

| Version and cap | Workers | Budget (GiB) | Peak PSS (GiB) | SNP wall (s) | Indel wall (s) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Before, 2.4 GiB | 8 | 8.25, warned | 1.92 | 17.0 | 15.4 |
| Now, 4 GiB | 8 | 3.69 | 1.93 | 15.0 | 13.7 |
| Now, 2.4 GiB | 4 | 2.07 | 1.09 | 20.4 | 19.6 |
| Before, 1.2 GiB | 8 | 8.25, warned | Killed, out of memory | – | – |
| Now, 1.2 GiB | 1 | 0.96 | 0.55 | 57.1 | not run |

Peaks are for SNPs. All completed runs, and one-thread controls, wrote the
same 44,613 SNP or 8,676 indel records. The gVCF's 250,244 records also
matched between eight and four workers. These are single runs on a shared
computer. Memory follows contig size and not the number of reads, and the
earlier 35× whole-genome run (0.514 GiB in its largest process) agrees with
the one-stream row, but we have not repeated a whole genome with parallel
workers.

## CPU alignment in stages on ARM Linux

**With 8–10 GiB free:** the 50,000-pair test finished without swap at
8.5 GiB. Staging reduced peak tree RSS by only 27 MiB at eight threads
and took 14.56 s in total, compared with 12.49 s for direct alignment.
Any conclusion about whole-genome fit from these 50,000 pairs is an
extrapolation. The app estimates that neither CPU route fits at 30×.

On 2026-12-23 we used `28f49479c`, the full hs38 BWA index (195 sequences,
3,099,922,541 bases) and the first 50,000 HG002 pairs from the `full`
benchmark tier. We checked both 200,000-pair FASTQs and all five index
files against the [benchmark checksums](https://github.com/WGSExtract/wgsextract-cli/blob/7adf563abfbc013507e11f2ac6a777bd609b27fe/native/bench/data.tsv).
We kept the original pair order and `bwa mem -K 100000000` throughout.
These reads fill only part of one batch. They test the cost of keeping
the index in RAM, but do not fill a whole-genome duplicate table.

We ran one job at a time in Linux cgroups with an **8.5 GiB**
hard limit, `memory.high` at 90% and swap disabled. The scheduler
admitted 8.5 GiB for exclusive use but fell 238 MiB short of admitting
9 GiB. We called the CPU pipeline functions directly, using bwa 0.7.19,
samblaster 0.1.26 and samtools 1.25. For the staged comparison we
passed the same CPU command to the checkpoint worker that the app
normally selects only with Metal. This does not add a CPU staging
option to the CLI.

The first table gives **peak tree RSS / cgroup `memory.peak` in MiB,
then wall seconds**. Each run in this table had its own cgroup.
We sampled the process tree and workspace file sizes at 10 ms intervals
(1 ms for standalone marking, sorting and indexing). Samples can miss
short peaks and RSS can count shared pages more than once.
Cgroup memory includes the driver and file cache charged to that job.
Cache charges can vary between runs of the same command.
`scripts/longrun.py` timed one run per setting, including startup and
checkpoint checks. The estimates and chunk sizes use 150 bp for
comparison with the 30× model below. The reads averaged 151 bp.

`select_aligner` and `short_read_command` chose CPU bwa. The automatic
plan used eight threads. The 8.5 GiB limit allowed 272M per sort
thread, the FASTQ size reduced that to 79M and the BWA memory check
reduced it again to 64M. We kept the same plan for the direct comparison.
The minimum was one thread with `-m 1M`. A smaller sort buffer cannot
reduce the 5.05 GiB BWA index.

| Step | Eight threads, 64M | One thread, 1M | Estimate (GiB) | With 8–10 GiB free |
| --- | --- | --- | --- | --- |
| Direct: BWA, samblaster, sort and index together | 5,432 / 7,835, 12.49 s | 5,403 / 7,257, 36.85 s | 8.85 → 7.55 | Slice fits. No evidence of a whole-genome fit. |
| Staged: BWA to level-1 BAM | 5,405 / 6,316, 13.48 s | 5,394 / 5,992, 36.43 s | 8.53 → 7.87 | Slice fits. Mapping sets the staged peak. |

In the direct pipeline, sort writes the BAM index as it goes. Output
and temporary files together peaked at 11.39 MiB with eight threads
and 20.85 MiB with one. The unsorted checkpoint alone took 9.91 MiB.
The direct estimate includes 0.63 GiB for sorting at eight threads and
1.25 MiB at one. Using one thread and `-m 1M` saved just 29 MiB of
measured tree RSS on this input and nearly tripled the elapsed time.

We stopped after writing the unsorted BAM, resumed without rerunning
BWA, then stopped after sorting and resumed without marking or sorting
again. Checkpoints, scratch and output together peaked at 21.31 MiB at
both settings. The three stages took 14.56 s and 39.11 s respectively,
including restarts but excluding time between jobs.

The second table gives **peak tree RSS in MiB, then wall seconds**.
The steps after mapping shared one 8.5 GiB cgroup with the documentation
checks. Its peak was 626 MiB for the whole job. Only the first two rows
are part of staged alignment. The other rows measure tools separately
or use the `markdup` fallback. Do not add their timings to the staged run.

| Step | Default plan | One thread, 1M | Estimate (GiB) | With 8–10 GiB free |
| --- | --- | --- | --- | --- |
| Decode BAM, samblaster, sort chunks (`-@ 8 -m 64M`) | 176, 0.65 s | 102, 1.94 s | 1.38 → 0.75 | Slice fits. Duplicate signatures grow with the pair count. |
| Merge sorted parts, encode BAM and index | 129, 0.43 s | 115, 0.74 s | Included above | Slice fits, including an extra merge pass at 1M. |
| Decode BAM and run samblaster to SAM | 38, 0.064 s | 10, 0.081 s | 0.0009 for signatures | Slice fits. The table alone could reach 6.01 GiB at 30×. |
| `samtools sort` on marked SAM, using the app's BWA settings | 90, 0.14 s | 86, 0.76 s | 0.88 → 0.25 standalone | Fits. More spills at 1M. |
| `samtools index` on sorted BAM | 28, 0.024 s | 13, 0.051 s | No separate estimate | Fits. Both indexes returned 8,460 records on chr1. |
| `fixmate`, sort (`-@ 2 -m 79M`), markdup and index | 82, 0.32 s | 92, 0.83 s | No separate estimate | Fits. Different duplicate flags. |

With samtools' own sort defaults (one thread, 768M) the same sort took
0.43 s and peaked at 56 MiB tree RSS. The app budgets 1.25 times the
sort buffers plus 256 MiB for standalone sorting. For staged processing
it adds the duplicate table (19 bytes per pair) and 0.75 GiB to the
scaled buffers instead.

**Output check.** Direct and resumed staged BAMs matched at both settings,
as did all three standalone sorts. Decoded SAM in original output order,
excluding only `@PG`, had SHA-256
`842778bf7b6a3effbcc318af6f51100bdb3d9b10e177a9e5099a9cc1db9458c1`.
All 100,597 records, including tags and 4,288 duplicate flags, matched.
Samblaster marked 2,141 pairs. The `markdup` fallback matched across
thread counts but flagged 4,291 records, so it cannot replace samblaster
if identical results are required.

**Why peak RSS alone can mislead.** In an earlier run with a
**5,600 MiB** cap and no swap, the same eight-thread direct pipeline
finished below the hard limit (5,437 / 5,449 MiB) but took **6,575 s**
instead of 12.49 s. The kernel counted 1,507,843 `memory.high` events
above the 5,040 MiB threshold and recorded 2,721 s with all active
tasks stalled on memory. With a **5,800 MiB** cap, writing just the
unsorted BAM took 22.66 s at eight threads (5,407 / 5,423 MiB) and
76.50 s at one (5,392 / 5,406 MiB).

The app does not consider bwa-mem2 without a compatible index and room
for the pipeline. The upstream index alone needs about 15.88 GiB.
Even without `.0123`, the index estimate is 10.10 GiB for native
bwa-mem2 and stock bwa-mem3. We did not run them or the unshipped
compact prototype. For minimap2 we had no saved hs38 long-read index.
Even the smaller CLR build needs about 8.6 GiB. The 4G input chunks in
`core/chunked_alignment.py` do not split the reference.

**Recommendation.** Keep CPU selection and the estimates unchanged.
For 679,639,896 reads at 150 bp the [memory model](resource_estimates.md)
puts direct BWA at 17.36 → 16.07 GiB. Staging keeps the 6.01 GiB
samblaster table out of the mapping phase but leaves a mapping estimate
of 11.03 → 10.36 GiB, still above target. To establish whole-genome fit,
first pass a 1–2% sizing run with full BWA batches. Then complete a
30× genome under separate 8 and 10 GiB limits without swap. Measure
tree RSS, cgroup peak, memory pressure, disk and wall time through the
final index. Confirm that ordered records, tags and duplicate flags
match the direct control after a restart.

## Alignment and realignment

The next tables use **earlier runs**. Measured peaks and
wall times refer to the named input, whereas the app estimates below use
whole-genome workloads. GB means decimal GB; 8–10 GB is about 7.45–9.31 GiB.
Do not scale a small slice's RSS by read count.

For paired reads we used `estimate_mapping_memory` with hs38 lengths, no
local BWA index files, 679,639,896 individual 150 bp reads, samblaster and
four threads. The comparison uses 256M per sort thread unless noted, then
one thread and 1M. We used these fixed settings to separate mapper costs
from the automatic sort budget. For long reads we used a full batch, mean 20 kb and no
samblaster. The [memory model](resource_estimates.md) distinguishes a
warning about available memory from a refusal below a one-thread minimum
based on total capacity, including cgroup or VM limits where applicable.

| Step and tool | Default or lower-memory option | Earlier peak and wall | App estimate (GiB) | With 8–10 GB free |
| --- | --- | --- | --- | --- |
| Paired `reads align`, bwa | Auto usually picks bwa. With samtools ≥1.17, automatic CPU sort can drop to 64M. | [5M pairs, 16 threads](hardware.md): 6.6 GiB, 287–295 s on ARM | 17.32; 16.38 at 64M → 16.07 at one thread | The aligner alone may fit. The 30× pipeline exceeds budget even with 1M sort. |
| bwa-mem2 | Auto needs an installed tool, compatible index and room for the pipeline. Sort caps at 256M. | Same test: 18.7 GiB, 243–245 s | 28.14 → 26.89; native build without `.0123` 22.37 → 21.12 | No. The upstream index alone takes about 17 GB; building it needs 28 bytes/base. Choosing bwa can change records. |
| bwa-mem3 | Automatic replacement for bwa only when it fits; explicit `--fast` is separate. | Same test: 14.7 GiB, 51–52 s | 23.60 → 22.35 | No for stock. See compact below. |
| Paired `reads realign`, CPU bwa | Stream only if collation fits too; otherwise extract FASTQs first. | [35× M1, four threads, 256M](apple-silicon-16gb.md#whole-genome-validation-of-the-ram-adaptive-fallback): 7.60 GiB largest process, 817.65 min after extraction, 47.87 GiB swap-out | 19.22 for that run | Completion required swapping. Extraction does not shrink the mapping peak. |
| Paired `wgse-bwa` on Metal | Reduce concurrent sort to 256M, then try separate mapping and postprocessing if memory and disk allow. | [Staged M1, 35×](apple-silicon-16gb.md#defaults-for-16-gb): 6.44 h including verification, 0.073 GiB swap-out; no stage RSS in that table | About 11.9 at 30× with 256M sort | Best tested Mac option, still above target. Allow about 230 GiB scratch and output. |
| `ref index --aligner minimap2` | Build once, or copy a [matching verified pair](reference-genomes.md#save-a-minimap2-index-for-long-reads). | [Upstream hs38](resource_estimates.md#minimap2-long-reads): 11.17 GiB build; separate native build 15.74 GiB, 51.1 s | 12.48 to save an index; 11.90 ONT in-memory build floor including overhead | No. Fewer reads do not reduce this peak. |
| ONT `reads align` or `reads realign`, minimap2 `map-ont` | Reuse a saved index. Reduce threads and sort memory. | [93,328 reads, upstream, four threads](resource_estimates.md#linux-native-ont-qualification): mapper 10.80 GiB, 449.9 s; [chr20 pipeline](ont.md) 14.8 GB, 40 min at 512M | 17.53 → 12.80; one-thread essential floor 11.90 → 10.63 with saved index | No. Loading alone peaked at 8.92 GB private memory; mapping still needs batches, decoding and sorting. |
| PacBio minimap2 `map-pb` / `map-hifi` | Saved CLR index helps startup. HiFi loading exceeded a 9 GiB cap. | CLR load 6.81 GB private; no comparable pipeline timing | CLR 15.84 → 11.12; HiFi 15.97 → 11.90 | Neither full pipeline fits the estimate. These numbers do not apply to pbmm2. |

On a 16 GiB host, four threads with automatic 1G sort would put full-batch
ONT at 23.30 GiB. Paired CPU bwa can reduce its automatic 1G sort to 64M,
but even its one-thread essential estimate is 7.55 GiB before counting
samblaster, sorting or transient buffers. The CLI warns when these buffers
do not fit. An explicit bwa-mem2 request instead requires available RAM
for the selected pipeline.

`commands/alignment/selection.py` resolves platform and preset first. Eligible
PacBio FASTQ can use pbmm2. `short_reads.py` checks the BWA family against
the actual index files when present. The GPU budget uses physical memory
less 2 GiB; streaming realignment also checks available memory. Windows
CUDA selection also checks commit headroom for the host and device copies.
`commands/realignment/steps.py` adds the largest expected collate bucket
before deciding whether to stream. Keep the bucket plan: changing pair order
can change the alignments. Samblaster alone budgets 19 bytes per pair
(about 6 GiB here). The staged model takes the larger of mapping and
postprocessing rather than adding both peaks.

For indexed long-read BAM/CRAM, `core/chunked_alignment.py` splits the
**input** into 4G chunks by default, then sorts groups for final assembly.
It still needs the whole reference index. `core/alignment/minimap2_index.py`
checks 4.3 bytes/base plus 64 MiB of available RAM for a saved build and
5 bytes/base plus 64 MiB of Windows commit. A saved index does not change
the full-batch mapping estimates above.

## Compact bwa-mem3

The [optional CPU build](hardware.md#compact-bwa-mem3) reads the same
index. The CLI budgets half the `.bwt.2bit.64` size plus the whole `.pac`
and keeps the stock allowances for mapping, sorting and duplicate marking.
The duplicate table grows with the number of read pairs. For example,
given 300 million 151 bp pairs, hs38, two mapper and sort threads, and
256 MiB per sort thread, the CLI estimates 17.29 GiB for compact versus
21.98 GiB for stock. Both include 5.31 GiB for samblaster. Mapping first,
then marking duplicates and sorting, lowers the compact estimate to
11.67 GiB, set by mapping. The CLI does this when only that plan fits.
These are planning estimates, not measured peaks. A 30× genome therefore
needs about 12 GiB free; with 8–10 GiB free the CLI still doesn't choose
compact. The mapping estimate allows 2.7 GiB of extra memory that grows with
the read count, taken from a direct BWA run. Whether compact mapping needs it
hasn't been measured on a 30× genome.

We ran `reads align` this way on Linux ARM64 and compared it with stock
bwa-mem3 piped straight into samblaster and `samtools sort`. Each lease had
a hard memory cap and no swap. All ordered records, tags and duplicate flags
matched. Tree RSS is the peak for all processes together, sampled every 50 ms.

| Input, mapper threads | Memory cap | Compact in stages: tree RSS, wall | Stock direct: tree RSS, wall | Records |
| --- | --- | --- | --- | --- |
| chr1–3, 8 | 5.66 GiB | 2.49 GiB, 12.8 s | 3.79 GiB, 12.2 s | 1,000,963 |
| chr20, 4 | 5 GiB | 0.84 GiB, 5.4 s | 0.99 GiB, 3.6 s | 228,844 |

These are single runs on a shared host, so the times are only a rough guide.

These are **aligner-only** measurements from the prototype on hs38,
5M public HG002 pairs, `mem --compat=bwa-mem -K 100000000`. All completed
runs matched all 10,062,598 ordered SAM records, excluding only `@PG`.

| Platform and threads | Stock peak RSS, wall | Compact peak RSS, wall |
| --- | --- | --- |
| Linux x86-64 under WSL, 4 | 12.54 GiB, 159.89 s | 7.63 GiB, 221.54 s |
| Linux x86-64 under WSL, 12 | 13.19 GiB, 113.13 s | 8.14 GiB, 166.87 s |
| Linux ARM64, 4 | Stalled loading the index on the 1% slice | 7.51 GiB, 125.38 s |
| Linux ARM64, 8 | Not run | 7.52 GiB, 79.80 s |

The ARM runs had an 8.5 GiB memory cap and no swap. Stock was stopped
after about an hour. The x86 runs shared a busy host in different sessions;
they don't establish a speed penalty on an idle machine.

A later Linux x86-64 comparison used two interleaved pairs under a
single exclusive 14 GiB lease, with four threads and the same hs38
index, 5M read pairs and mapper options. All four runs matched the
same ordered SAM records. Median peak RSS fell from 12.18 to 7.20 GiB.
Median wall time rose from 200.7 to 230.9 s. Compact took 3% and 26%
longer in the two pairs. The lease excluded other scheduled jobs,
but the host still had background load and some swap activity.

On a 16 GiB Apple M6, we also ran three interleaved pairs with four
threads on chr20 (114,120 HG002 pairs). Median wall time was 1.613 s
for stock and 1.696 s for compact; median peak RSS was 946 and 846 MiB,
respectively. All six runs matched all 228,844 ordered SAM records,
excluding `@PG`. The host was shared and this test used a small index,
so those timings do not predict the cost on whole hs38.

### Compact pipeline through BAM and index

On Linux ARM64 we ran both the staged and direct alignment workers at
`e6d110003`, with compact bwa-mem3 0.16.0 in both paths. We used the public
[benchmark inputs](https://github.com/WGSExtract/wgsextract-cli/blob/e6d110003bd1c7388a5ed40271f5147393eeee57/native/bench/data.tsv),
four mapper and sort threads, `--compat=bwa-mem -K 100000000` and 64 MiB
per sort thread. We checked the compressed inputs and the four index files
against the published SHA-256 pins. All cgroups disabled swap. We invoked
the workers directly to measure the same pipelines independently of the
CLI's memory selection.

On full hs38, both paths finished on the first 50,000 pairs under exact
8 and 10 GiB cgroup limits, with no cap hits, OOM kills or swap. The host
also admitted a 200,000-pair run at 7 GiB. It did not admit the 200,000- or
5-million-pair inputs for the requested limits during this test.

Each cell gives peak RSS in MiB, then wall time in seconds. Tree RSS sums
the worker and its children every 50 ms. Tool spans report the first to
last sample and overlap during marking and sorting. Totals include checkpoint
checks and publishing the BAM and index, not decoding for comparison. These
are single runs on a shared host.

| Step | 50k pairs, 8 GiB | 50k pairs, 10 GiB | 200k pairs, 7 GiB |
| --- | ---: | ---: | ---: |
| Map and write raw BAM (tree) | 5,594 / 7.26 | 5,589 / 6.94 | 6,180 / 9.85 |
| Decode, mark duplicates and sort chunks (tree) | 152 / 0.54 | 152 / 0.56 | 148 / 1.62 |
| Samblaster (tool span) | 5.3 / 0.34 | 5.7 / 0.33 | 8.8 / 1.41 |
| Samtools chunk sort (tool span) | 46.2 / 0.23 | 45.8 / 0.28 | 46.2 / 1.30 |
| Merge chunks, encode BAM and write index (tree) | 126 / 0.34 | 122 / 0.31 | 135 / 0.82 |
| Staged total (tree) | 5,594 / 8.24 | 5,589 / 7.88 | 6,180 / 12.35 |
| Direct total (tree) | 5,641 / 7.69 | 5,627 / 7.41 | 6,345 / 11.35 |

Peak cgroup memory, including file cache, was 6,648 and 6,549 MiB across
the 8 and 10 GiB comparisons. The 7 GiB run reached its cap during mapping
but did not swap or hit OOM. Output and scratch space peaked at 21 MiB staged
and 12 MiB direct for 50k pairs, and at 79 and 39 MiB for 200k pairs.
Ordered decoded SAM checksums, excluding only `@PG`, matched the direct
path: all 100,597 records and 4,288 duplicate flags for 50k pairs, and
402,466 records and 20,606 duplicate flags for 200k pairs. In an earlier
4 GiB chr1–3 smoke test, a restart after saving the raw checkpoint skipped
mapping and matched all 1,000,963 records from the uninterrupted paths.

The CLI budgets 9.46 GiB staged for both slices and 9.46–9.47 GiB direct.
The staged estimate takes the higher of the mapping estimate and the
1.06–1.07 GiB mark-and-sort estimate. Mapping set the measured peak but did
not fill a 100-million-base batch. These tests do not justify lowering the
full-batch allowance or establish 30× fit.

## Other callers and annotation

These are also earlier measurements. Changing callers, engines or
annotation data can change results. Use a lower worker count or smaller
batch within the chosen engine when possible.

| Step | Default and lower-memory settings | Earlier peak and wall | App estimate | With 8–10 GB free |
| --- | --- | --- | --- | --- |
| [GATK HaplotypeCaller](hardware.md), CPU | Scatter only as far as available RAM allows. Use one worker. | HG00096, standalone GKL, one worker: 1,808 MiB sampled, 17.98 h | 6 GiB per worker, including 4 GiB Java heap | One worker fits the budget. |
| [Native DeepVariant](apple-silicon-16gb.md#native-deepvariant), WGS | Batch 512 on a 16 GiB Mac, 256 on supported Linux x64. Smaller positive `--batch-size` accepted. | M1 v0.1.1 chr20: 2.244 GB inference RSS, **6.557 GB footprint**, 172.30 s inference, 408.93 s total | Whole hs38, four threads: 8 GiB at 512, 6.05 GiB at 256 down to 1 | Tight. Postprocessing sets the lower bound here. Adding gVCF costs about 5 bytes per called base more. |
| [Docker DeepVariant](deepvariant-arm64.md#resident-memory-diagnosis-and-optional-mitigation), ARM64 | Batch 1024 → 256. Lower `-t` too. | chr20: 25.72 → 7.61 GiB inference RSS; 539.25 → 537.12 s pipeline, identical VCF body | Inference plus driver 33 → 10.5 GiB; allow 2 GiB per concurrent shard plus driver | Default does not fit. Batch 256 alone still exceeds the target estimate. |
| [Clair3](resource_estimates.md#clair3-on-the-gpu), ONT | CPU or Apple MPS, four threads → one. CUDA is separate. | 32 GiB M1 Pro, serial primary contigs with gVCF: CPU 8.47 GiB tree, 687 min; MPS 8.46 GiB, 501 min. CUDA whole genome: 15.2 GiB host, 2.5 h | 16 GiB warning on all paths, from CUDA | Marginal even per contig. No proof of fit for a single CPU or MPS invocation. CUDA exceeds target. |
| [VEP cache build](vep-engines.md#building-the-full-grch38-cache-with-8-gib-free), human GRCh38 | vep-rs with known variants, single pass → staged | 10 GiB cap: 9.12 → 4.92 GiB anonymous memory, 71.6 → 73.7 min | 12 GiB → 8 GiB when less than 12 GiB is available | The staged build passed an 8 GiB cap with no swap in 74.8 min. All cache files matched the single-pass build. |
| `annotate vep` | vep-rs → fewer forks; Ensembl is a different engine | HG002 5.3M calls, six threads: 7.5 GB, 8.8 min; Ensembl: 1.4 GB, 214 min | 8 GiB / 1.5 GiB | Little margin for vep-rs. Lowering forks does not unload earlier chromosomes. |

`core/_resource_callers.py` takes the largest DeepVariant stage plus 1 GiB,
including postprocessing. Docker inference on x64 budgets 14 instead of
30 GiB per 1,024 examples plus a 2 GiB base. The CLI can split partitions
and reduce postprocessing workers to fit available RAM and the Docker VM.
The admission check uses one thread and at most batch 256. The
[Parabricks](resource_estimates.md) GPU low-memory options do not solve
host RAM limits: the whole-genome allowances for mapping, DeepVariant and
HaplotypeCaller are 41, 25 and 18 GiB respectively.

For [low-depth imputation](imputation.md#resources), outside this 30×
workload, GLIMPSE2 schedules chunks against 80% of available RAM, with at
least one chunk running. On an earlier chr20 test, four concurrent chunks
used 5.8 GB in 277 s; one used 2.6 GB in 958 s with identical genotypes,
dosages and probabilities.

### DeepVariant batches on ARM64

**On Linux ARM64, batch 128 gave the same calls as the default 256 with about
40% less inference memory, on a quiet and on a busy computer.** This is the
experimental [native CPU package](../native/deepvariant/README.md#linux-arm64-cpu-package),
run directly. `call small` uses it when it is
[set up](deepvariant-arm64.md#native-build-without-docker), and the
DeepVariant image otherwise. We kept every default.

On 2026-12-26 we ran a source build of native DeepVariant 0.4.2 (WGS 1.10.0,
FP32, ONNX Runtime 1.31.0) on a 16 GB, 18-core Snapdragon laptop, with the
case-study BAM and hs38 reference used above. DeepVariant had four threads
on four fixed cores. For the busy runs, four other processes on those same
cores kept copying 1 GiB of memory, so DeepVariant got about half of each
core. Other work was running elsewhere on the laptop. DeepVariant and
the load shared a **4 GiB** cgroup limit without swap.

Chr20:10,000,001–11,000,000, median of three alternating runs:

| Batch | Inference peak RSS (MiB), quiet / busy | Pipeline wall time (s), quiet / busy | Busy cgroup peak (MiB) |
| ---: | ---: | ---: | ---: |
| 256 (default) | 1,366 / 1,363 | 7.3 / 19.7 | 2,553 |
| 128 | 828 / 829 | 7.2 / 21.8 | 2,025 |
| 64 | 503 / 509 | 7.4 / 20.8 | 1,705 |

All of chr20, busy, one run per batch. Both batches used the same
`make_examples` output, because the batch only changes inference:

| Stage | Batch 256: peak RSS (MiB), wall (s) | Batch 128: peak RSS (MiB), wall (s) |
| --- | ---: | ---: |
| `make_examples` (shared) | 191, 626 | 191, 626 |
| `call_variants` | 1,440, 1,736 | 806, 1,823 |
| `postprocess_variants` | 805, 15 | 801, 12 |
| Cgroup peak, load and file cache included | 2,747 | 2,223 |

We compared every VCF and gVCF record in order, all columns, excluding
headers. All 18 slice runs matched (2,457 VCF and 23,777 gVCF records), as
did both chr20 runs (210,390 and 1,743,980). They also match 0.4.1, which
gave identical chr20 records at 256, 128 and 64 in earlier quiet runs. A
copy with one changed QUAL failed the comparison, as it should.

On the slice, differences in wall time between batches were smaller than
those between repeats. For chr20, inference at batch 128 took 5% longer than
at 256 in this busy run, but 11% less in the earlier quiet one, so we
can't say which is faster. Going down to 64 saves little there:
`postprocess_variants` peaks as high as inference does at 128. The runs
finished under 4 GiB, so they also fit under 8 or 10 GiB. They don't cover
a whole genome, where postprocessing needs more memory.

On a 16 GiB Apple Silicon Mac, we ran native DeepVariant 0.4.1 (WGS
1.10.0, Metal FP32, three shards) on the same 1 Mb. All VCF and gVCF
records matched the default batch, in order, excluding headers.

| Batch | Peak process-tree RSS (KiB) | Pipeline wall time (s) |
| ---: | ---: | ---: |
| 512 (default) | 1,465,184 | 4.408 |
| 256 | 1,013,712 | 3.700 |
| 128 | 747,792 | 3.522 |

This slice produced only 478 inference examples, fewer than one full
default batch. Sampling RSS once a second can miss brief peaks and excludes
some Metal allocations. These single runs cannot establish whole-chromosome
memory use or speed on a Mac.

**The Linux ARM64 image** runs a different inference engine (TensorFlow) and
needs much more memory. At batch 128 the estimate is 6.75 GiB including the
driver, but four `make_examples` shards budget 9 GiB. With 8 GiB free, start
with `--batch-size 128 -t 3`. The image's calls have been compared at 1024
and 256 only, so check the calls at 128 before relying on them.

## What still needs testing

The 3 GiB jobs could not cover GATK's 6 GiB
worker budget, DeepVariant or Clair3. The
Linux account lacked Docker access, and `call small` couldn't select the
native Linux ARM64 DeepVariant build at the time.
ClinVar measurements do not predict VEP use. The later
[full vep-rs comparison](vep-engines.md#building-the-full-grch38-cache-with-8-gib-free)
used separate 8 and 10 GiB limits.

Follow-ups to [#2976 (16 GB qualification)](https://github.com/WGSExtract/wgsextract-cli/issues/2976):

- [#3042: qualify CPU staging](https://github.com/WGSExtract/wgsextract-cli/issues/3042) on a full genome at 8 and 10 GiB.
- [#3040: bound minimap2 mapping buffers with a saved index](https://github.com/WGSExtract/wgsextract-cli/issues/3040).
- [#3043: qualify a smaller ARM64 DeepVariant batch](https://github.com/WGSExtract/wgsextract-cli/issues/3043).

Repeat at 8 and 10 GiB with automatic thread selection, recording
whole-job memory, memory pressure and swap traffic. Compare decoded output
with the current defaults on a slice before a full 30× run.

## Saved ONT index on Windows x64

On 2026-12-23 we used minimap2 2.31-r1302 and a verified, single-part
`map-ont` hs38 index (7,264,754,105 bytes). We decoded 13,714 primary
reads from the [HG002 chr20:10–15 Mb slice](data/ont_hg002_manifest.json)
of Oxford Nanopore Technologies Open Data, GIAB HG002 PAO83395.
We measured decoding, mapping and sorting **separately**. Windows Job
Objects limited total committed memory on a larger computer. The table
shows the process tree's working set sampled every 20 ms. This can miss
short peaks and does not measure swap.

| Step | Job limit (GiB) | Peak working set (GiB) | Wall (s) |
| --- | ---: | ---: | ---: |
| Decode CRAM to tagged FASTQ | 8.5 | 0.10 | 1.84 |
| Load the index without reads | 8.5 | 7.69 | 8.43 |
| Default batch, four threads | 8.5 | 8.26 | 10.79, allocation failed |
| Default batch, four threads | 24 | 9.16 | 94.89 |
| `-K 10M`, four threads | 8.5 | 8.07 | 67.55 |
| `-K 10M`, one thread | 8.5 | 7.90 | 197.00 |
| Sort the one-thread SAM with `-m 1M` | 8.5 | 0.11 | 25.23 |

This slice did not fill a default batch. The default job peaked at
9.37 GiB committed with the higher limit. Both smaller-batch runs
matched the default byte for byte apart from `@PG`: 197 header lines
and 16,776 ordered records, all with MM and ML. No record was paired.
These single runs used different limits on a shared host. They do not
establish a speedup, a whole-genome fit or a fit with concurrent sorting.

For the cutoff we used the first 53,164 primary reads (1,050,008,901
bases) from the same release's `hg002_ont_r1041_chr20_part1.cram`.
At four threads under a 24 GiB job limit, upstream minimap2 mapped
25,270, 25,053 and 2,841 reads in successive batches. The default
reached 10.68 GiB working set and 10.91 GiB job commit in 257.37 s.
With `-K 10M` the working set peaked at 7.99 GiB in 231.90 s.
All 64,187 ordered records, including MM and ML, matched the default.
The SAM checksums excluded only `@PG`.

Adding 15% to the default committed peak and rounding up gives
**13 GiB**. Below that much available RAM or Windows commit headroom, `reads align` and
`reads realign` use `-K 10M` for single-end ONT reads with a verified
saved index and upstream minimap2. They now also pass `--cap-kalloc 100M`
([Linux ARM64 measurements](#saved-ont-index-on-linux-arm64-batches-and-thread-buffers)).
The realignment admission floor stays unchanged.

## Saved ONT index on Apple silicon: chr20 sizing slice

On 2026-12-24 the Mac mini ran minimap2 2.31-r1302 and samtools 1.25
on 1,348 primary reads (26.0 million bases) sampled from the pinned
HG002 `hg002_ont_r1041_chr20_part1.cram`. Both batch sizes used the same
saved, single-part `map-ont` index of **chr20 only**. We checked the
chr20 sequence length and MD5 against the CRAM header. The mapper ran
with two threads, soft clipping and tags copied from FASTQ comments.
Decoding and sorting ran separately. The coordinator reserved 2 GiB;
macOS did not enforce a memory cap.

| Step | Peak RSS (MiB) | Wall (s) |
|---|---:|---:|
| Decode the selected reads | 5 | 0.17 |
| Load the index without reads | 369 | 0.31–0.34 |
| Map, default 500M batch | 1,145–1,253 | 11.59–11.62 |
| Map, `-K 10M` | 1,802–1,804 | 11.74–11.80 |
| Sort each SAM with `-m 1M` | 85–94 | 1.98–2.02 |

The default mapped the reads in one batch; `-K 10M` used three and
peaked higher in both run orders. Mapper output and coordinate-sorted
BAMs decoded to the same ordered SAM records apart from `@PG`. All
2,300 records retained MM and ML. Global swap counters did not move
during any comparison.

With one mapper thread on the same input, default peaked at 925 MiB
in 21.57 s and `-K 10M` peaked at 1,010 MiB in 20.00 s. Both
unsorted and sorted records still matched the two-thread runs.

The slice did not fill a 500M batch or load the whole hs38 index.
Neither the Mac mini nor the Windows ARM64 host could admit the 8 or
10 GiB leases for the whole-reference trial. These results do not
establish that smaller batches save memory on ARM with whole hs38.
The batch cutoff and realignment admission floor remain unchanged.

## Saved ONT index on Linux ARM64: batches and thread buffers

On 2026-12-26 a shared 16 GB Linux ARM64 laptop ran minimap2 2.31-r1302
with saved, single-part `map-ont` indexes of **parts of hs38**: chr20
alone (64 million bases) and chr1–3 with chr20 (754 million). Each job had
a cgroup memory limit of 3–4.5 GiB and no swap. The table gives minimap2's
own peak RSS; decoding and sorting did not run at the same time.

We used three sets of public HG002 reads from the release above:

- **Slice:** the 13,714 reads (280 million bases) of chr20:10–15 Mb.
- **Full batches:** the 53,164 reads (1.05 billion bases) used for the
  cutoff.
- **Long tail:** the 3,000 longest of the 91,257 reads in
  `hg002_ont_r1041_chr20_part1.cram`: 61–733 kb, 242 million bases.

Peak RSS in MiB (a range covers repeated runs):

| Reads and index | Threads | Default | `--cap-kalloc 100M` | `-K 10M` | Both |
|---|---:|---:|---:|---:|---:|
| Index only, chr20 | 4 | 364 | – | – | – |
| Slice, chr20 | 4 | 2,310–2,379 | 1,607–1,622 | 1,157–1,171 | 1,128–1,167 |
| Slice, chr20 | 2 | 1,732–1,733 | – | 970–973 | – |
| Full batches, chr20 | 4 | 4,030 | 3,193 | 1,284 | 1,229 |
| Long tail, chr20 | 4 | – | 2,096 | 2,678–2,822 | 1,812–2,068 |
| Long tail, chr20 | 1 | – | – | 1,339 | 1,137 |
| Index only, chr1–3 and chr20 | 4 | 3,442 | – | – | – |
| Slice, chr1–3 and chr20 | 4 | – | – | 4,195 | 4,134 |
| Slice, chr1–3 and chr20 | 1 | – | – | – | 3,947 |

Every run on the same reads and index wrote the same SAM byte for byte
apart from `@PG`: 18,236 records for the slice, 68,977 for full batches and
16,856 for the long tail on chr20, and 17,626 for the slice on the larger
index. All records kept MM and ML. We did not run the default settings on
the long tail or the larger index.

- **Smaller batches save the most.** On full batches `-K 10M` cut the
  peak by 2.7 GiB. Both runs took 116 s. The higher peak seen on the Mac mini
  did not recur.
- **Very long reads need the second option.** minimap2 keeps up to
  500 MB of buffers per thread after a long read; `--cap-kalloc 100M`
  releases them sooner. On the long tail at four threads the median peak of
  five runs fell from 2,759 to 2,052 MiB. Wall times overlapped: 96–111 s
  without it and 97–110 s with it.
- **Mapping memory did not grow with the index.** Above the loaded index,
  the slice at `-K 10M` took 793 MiB on chr20 and 753 MiB on the larger index.
- **Index memory does not scale with reference length.** The larger index
  is 2.08 GB on disk but took 3.4 GiB to load, so these runs cannot replace
  a load measurement of whole hs38.

Adding the long tail's extra memory to the 7.69 GiB hs38 load on Windows
gives an **estimate** for the mapper alone:

| Threads | `-K 10M` | With `--cap-kalloc 100M` |
|---:|---:|---:|
| 4 | 10.0–10.1 GiB | 9.1–9.4 GiB |
| 1 | 8.6 GiB | 8.4 GiB |

By that estimate, reads this long do not fit whole hs38 in 8 GiB at any
tested setting: the index alone leaves about 0.3 GiB. A 10 GiB limit leaves
little room for decoding and sorting beside four mapper threads. Whole hs38
under 8 and 10 GiB limits on Linux ARM64 is still unmeasured, because the
laptop could not reserve 8 GiB beside its other work. The memory estimates
and admission floor stay unchanged.
