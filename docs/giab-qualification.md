# HG002 small-variant qualification

Keep the existing GIAB v4.2.1 baseline for autosomal caller comparisons.
Use these additional cases to measure accuracy by reference, region and
expected HG002 ploidy:

| Case | Truth | Reference used to produce truth |
| --- | --- | --- |
| `xy-grch38` | [GIAB chrXY v1.0][xy] | GRCh38 no-alt analysis set |
| `q100-grch38` | [GIAB v5.0q][q100], based on the HG002 Q100 v1.1 assembly | GRCh38 GIABv3 masked no-alt analysis set with decoys |
| `q100-chm13` | GIAB v5.0q, based on the same HG002 assembly | T2T-CHM13v2.0 with the Y PAR masked |

`chrXY_v1.0` was published for GRCh38 only. The HG002 Q100 assembly is
the basis of the truth, not the reference to align reads to. Align and call
against the exact reference for each case; do not lift calls or BEDs from one
assembly to another. Treat v5.0q as a draft as specified by GIAB. Its structural
variant VCF and BED are separate inputs for Truvari with `--refine`; this
small-variant workflow does not score SVs.

## Prepare inputs

Use the locked Pixi environment for WGS Extract, bcftools and samtools.
Run the driver on Linux or macOS. Install hap.py with RTG Tools `vcfeval`
separately, record both versions, and disable RTG usage reporting. For
instance, hap.py 0.3.15 with RTG Tools 3.13 can run in an offline container.
The script accepts paths to the installed executables (or to a wrapper) via
`--happy` and `--rtg`.

hap.py has no Linux ARM64 or Apple silicon build. On those hosts, add
`--comparator vcfeval` to run RTG Tools directly; only RTG Tools (Java) needs
installing. RTG reads its memory limit from `RTG_MEM`, for example `RTG_MEM=3G`.
Compare callers with the same comparator: indel F1 in diploid regions differed
by about 0.01 between the two (see [Comparators](#comparators)).

Choose a shared writable cache outside worktrees. `fetch` is the only
qualification step that downloads files; it verifies the checksum of each
download before use. The [qualification manifest][manifest] pins exact URLs
and checksums for references, truth, indexes and selected GIAB v3.6 BEDs.
Scoring verifies the unpacked FASTA and its index against pinned checksums.
If the unpacked FASTA no longer matches, remove it from the cache and run
`fetch` again to extract and index a clean copy. Allow disk for the compressed
archives and unpacked, indexed FASTAs.

```sh
cache="$HOME/scratch/giab"
case_id=xy-grch38  # Or q100-grch38 or q100-chm13.
pixi run python -m scripts.giab_qualification fetch "$case_id" --cache "$cache"
```

Use local, indexed HG002 BAM/CRAM data and record its platform, source and
reference. For a first XY slice, include confident bases inside chrX PAR1,
an interval across the PAR1 boundary, and a non-PAR chrY interval. For Q100,
start with a chr20 slice. Call slightly beyond the scoring slice so that
interval edges do not also become caller edges.

For the default small-variant caller, run both bcftools passes and join them
into one indexed query. Here `ref` is the unpacked FASTA from the selected
manifest entry, `bam` is the local HG002 alignment, `caller_args` is a Bash
array holding the explicit caller region and ploidy arguments, and the sample
workspace records HG002 as male. Use `--ploidy GRCh38` on GRCh38; on CHM13 use
a library ploidy file or `--ploidy-file` with the CHM13v2.0 boundaries (see
[caller ploidy](caller-ploidy.md)).

```bash
mkdir -p out/giab/query
stem=$(basename "$bam")
stem=${stem%.*}
for type in snp indel; do
  pixi run wgsextract call small --caller bcftools --variants "$type" --reference-evidence none \
    --input "$bam" --ref "$ref" --outdir out/giab/query "${caller_args[@]}"
done
pixi run bcftools concat -a -Oz -o out/giab/query/HG002.vcf.gz \
  "out/giab/query/${stem}_snp.vcf.gz" "out/giab/query/${stem}_indel.vcf.gz"
pixi run bcftools index -t out/giab/query/HG002.vcf.gz
```

For DeepVariant, Clair3 or another small-variant caller, use its own
single-sample, indexed variant VCF and label the caller and model. Do not feed
reference-confidence gVCFs to this comparison.

## Score and record results

```sh
pixi run python -m scripts.giab_qualification run xy-grch38 --cache "$cache" \
  --query out/giab/query/HG002.vcf.gz --caller 'bcftools 1.25' \
  --region chrX:265001-365000 --region chrX:2755001-2845000 \
  --region chrY:2805001-2895000 \
  --output out/giab/xy-slice --notify "$agent"
```

The scorer checks query contig lengths and VCF REF alleles, clips the
assessment BED, and calls hap.py with `vcfeval`, male sex, and PASS scoring.
`slice/happy.metrics.tsv` reports SNP and indel precision, recall and F1,
counts and assessed bases for each nonempty region. The HG002 ploidy strata
are diploid autosomes (Q100 only), diploid chrX PAR, haploid non-PAR chrX
and haploid non-PAR chrY. The Y PAR is not counted a second time. Each
ploidy row also has difficult and not-difficult subsets where covered by
the matching GIAB v3.6 tracks. The rows overlap: do not sum them to obtain
an overall result. Blank metrics are undefined rather than zero.
The v5.0q CHM13 benchmark has no confident bases in the X PAR, so
`q100-chm13` reports no diploid chrX row; use the GRCh38 cases to check the PAR.

`query-ploidy.json` separately counts PASS non-reference GTs by expected
ploidy in the assessed regions. Homozygous diploid encodings such as `1/1`
in a haploid region get their own count; heterozygous non-PAR calls are
unexpected. Use this audit alongside the allele comparison: hap.py can expand
haploid X genotypes during preprocessing.

### Comparators

`--comparator vcfeval` writes `slice/vcfeval.metrics.tsv` with the same columns
and rows as the hap.py table, and `vcfeval-status.json` with the raw counts.
Read it with these differences in mind:

- It counts VCF records as each caller wrote them; hap.py first splits and
  left-aligns them. A record is an indel when a called allele changes length,
  so MNPs count as SNPs.
- Each record belongs to the region holding its POS. `QUERY.UNK` in a region
  row counts calls outside the confident bases; hap.py's region rows cover
  confident bases only. Neither affects precision, recall or F1.
- `FP.gt` counts false positives that share an allele with the truth but have
  the wrong genotype, such as `0/1` in a haploid region. `1` and `1/1` match.
- vcfeval leaves out variants with an allele longer than 1,000 bp and those in
  regions too complex to compare. `vcfeval-status.json` counts the confident
  ones as `SKIPPED` and `HARD`; they are in no total, so check both are small.

For a full run, first record a passing, representative sizing slice
with the same benchmark, caller and comparator. Give the `run` command
the genome-wide VCF in a new output directory, replace `--region` with
`--slice-from out/giab/xy-slice`, and use the [long-run procedure][longrun]
to reserve compute and disk. The driver records the query hash, benchmark
version and comparison command; `metrics.json` records its wall time and
peak RSS. If the comparator runs in Docker, measure its memory separately:
the driver's RSS does not account for processes started by the Docker daemon.
Record caller time and peak RSS separately. Publish per-region
counts, precision, recall and F1, noting the alignment platform, tool
versions and whether the measurement was a slice or a full run.

## Results

**Measured** on 2026-12-26 on Linux ARM64 with RTG Tools 3.13 (`--comparator
vcfeval`). Reads: Google's public HG002 NovaSeq PCR-free 35x BAM, aligned with
bwa mem to the GRCh38 no-alt analysis set. Callers: bcftools 1.25 with
`call small` defaults and `--ploidy GRCh38`, and native DeepVariant 1.10.0 (WGS
model). The DeepVariant calls reuse one set of make_examples and call_variants
output; "haploid" adds `--haploid_contigs` and the PAR BED at
postprocess_variants, as `call small` does for a male sample, and "diploid"
leaves them out.

### GIAB chrXY v1.0, full chrX and chrY

| Region (ploidy) | Type | Truth variants | Caller | Precision | Recall | F1 |
| --- | --- | ---: | --- | ---: | ---: | ---: |
| chrX PAR (2) | SNP | 4,904 | bcftools | 0.9076 | 0.9590 | 0.9326 |
| | | | DeepVariant | 0.9956 | 0.9847 | 0.9901 |
| | indel | 1,467 | bcftools | 0.8731 | 0.8555 | 0.8642 |
| | | | DeepVariant | 0.9780 | 0.9380 | 0.9576 |
| chrX non-PAR (1) | SNP | 80,840 | bcftools | 0.9756 | 0.9831 | 0.9793 |
| | | | DeepVariant, haploid | 0.9990 | 0.9774 | 0.9881 |
| | | | DeepVariant, diploid | 0.9864 | 0.9701 | 0.9782 |
| | indel | 21,917 | bcftools | 0.9665 | 0.9471 | 0.9567 |
| | | | DeepVariant, haploid | 0.9959 | 0.9552 | 0.9751 |
| | | | DeepVariant, diploid | 0.9629 | 0.9301 | 0.9462 |
| chrY non-PAR (1) | SNP | 1,698 | bcftools | 0.7993 | 0.8316 | 0.8151 |
| | | | DeepVariant, haploid | 0.9180 | 0.8074 | 0.8591 |
| | | | DeepVariant, diploid | 0.4961 | 0.7986 | 0.6120 |
| | indel | 889 | bcftools | 0.8947 | 0.8673 | 0.8808 |
| | | | DeepVariant, haploid | 0.9832 | 0.8515 | 0.9126 |
| | | | DeepVariant, diploid | 0.8380 | 0.8110 | 0.8243 |

Haploid handling cut DeepVariant's chrY SNP false positives from 1,371 to 122.
The ploidy audit found no heterozygous non-PAR calls from bcftools or haploid
DeepVariant, against 3,148 without haploid handling. In the not-difficult part
of non-PAR chrX, SNP F1 was 0.9961 for bcftools and 0.9993 for haploid
DeepVariant. Each full comparison took under 50 s and 2.7 GiB; the bcftools
calls took 7.5 minutes on 3 cores.

hap.py 0.3.15, run on the same bcftools and haploid DeepVariant calls, gave the
same non-PAR precision, recall and F1 to four decimals. In the PAR its indel F1
was higher (0.8710 for bcftools and 0.9677 for DeepVariant).

### GIAB v5.0q (Q100) GRCh38, chr20 only

| Type | Truth variants | Caller | Precision | Recall | F1 |
| --- | ---: | --- | ---: | ---: | ---: |
| SNP | 75,944 | bcftools | 0.9436 | 0.9850 | 0.9638 |
| | | DeepVariant | 0.9963 | 0.9892 | 0.9927 |
| indel | 18,252 | bcftools | 0.8751 | 0.8534 | 0.8641 |
| | | DeepVariant | 0.9711 | 0.9427 | 0.9567 |

This is a slice, not a qualification: the reads were aligned to the no-alt set
rather than the masked reference with decoys. chr20 itself is identical in both
(same sequence MD5). vcfeval left out 52 truth records in complex regions.
hap.py gave DeepVariant F1 of 0.9941 for SNPs and 0.9663 for indels. Full Q100
runs still need reads aligned to each benchmark's own reference.

[xy]: https://ftp-trace.ncbi.nlm.nih.gov/ReferenceSamples/giab/release/AshkenazimTrio/HG002_NA24385_son/chrXY_v1.0/GRCh38/SmallVariant/
[q100]: https://ftp-trace.ncbi.nlm.nih.gov/ReferenceSamples/giab/release/AshkenazimTrio/HG002_NA24385_son/v5.0q/
[manifest]: ../scripts/giab_qualification.toml
[longrun]: developer_setup.md#long-run-benchmark-drivers
