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
can run contigs in parallel: allow 1 GiB per active worker plus 256 MiB.
Four workers budget 4.25 GiB; eight already budget 8.25 GiB. Use
`--no-parallel` or `-t 1` if needed. The earlier [35× M1 run](apple-silicon-16gb.md)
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

## Alignment and realignment

The next tables use **earlier runs**, not new capped measurements. Neither
host could admit even the short-read mapping estimate. Measured peaks and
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
The duplicate table grows with the number of read pairs. A 5M-pair test
doesn't establish that a 30× genome fits.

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

## What still needs testing

The 3 GiB jobs could not cover whole-reference mapping, GATK's 6 GiB
worker budget, DeepVariant or Clair3. The
Linux account lacked Docker access, and the development build of native
ARM Linux DeepVariant is not a selectable engine at this revision.
ClinVar measurements do not predict VEP use. The later
[full vep-rs comparison](vep-engines.md#building-the-full-grch38-cache-with-8-gib-free)
used separate 8 and 10 GiB limits.

Follow-ups to [#2976 (16 GB qualification)](https://github.com/WGSExtract/wgsextract-cli/issues/2976):

- [#3042: stage CPU mapping, duplicate marking and sorting](https://github.com/WGSExtract/wgsextract-cli/issues/3042).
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
saved index and upstream minimap2. The realignment admission floor
stays unchanged.
