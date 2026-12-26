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
Compare callers with the same comparator: the two count indels slightly
differently (see [Comparators](#comparators)).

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
- vcfeval skips variants with an allele longer than 1,000 bp. Confident ones
  appear as `SKIPPED` in `vcfeval-status.json` and are left out of recall.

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

[xy]: https://ftp-trace.ncbi.nlm.nih.gov/ReferenceSamples/giab/release/AshkenazimTrio/HG002_NA24385_son/chrXY_v1.0/GRCh38/SmallVariant/
[q100]: https://ftp-trace.ncbi.nlm.nih.gov/ReferenceSamples/giab/release/AshkenazimTrio/HG002_NA24385_son/v5.0q/
[manifest]: ../scripts/giab_qualification.toml
[longrun]: developer_setup.md#long-run-benchmark-drivers
