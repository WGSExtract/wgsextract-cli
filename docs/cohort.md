# Local cohort summaries

`wgsextract cohort summarize` counts alleles across multiple local genomes for
research. It does not call variants, run QC, adjust for ancestry, test for
association, or contact a service. The Python equivalent is
`api.cohort.summarize(api.CohortSummarizeParams(...))`. Neither HTTP nor MCP
offers it: the cohort manifest itself names files outside the request schema.

## Bind each genome to its evidence

Create a JSON file with schema `wgsextract.cohort/1`. A cohort needs at least
two distinct participants. Give each an ID used only for the local join, the
sample name in the two VCF headers, an original variant VCF or BCF, and its
matching gVCF or all-sites VCF. Keep unsplit genotype records: a carried-only
variant table cannot recover the denominator. Choose artifacts from the same
calling run and participant. The command detects repeated artifact/sample
bindings and IDs; it cannot establish biological identity or consent.

```json
{
  "schema": "wgsextract.cohort/1",
  "assembly": "GRCh38",
  "caller": "deepvariant",
  "reference": {"path": "reference.fa", "sha256": "<64 hex digits>"},
  "reference_index": {"path": "reference.fa.fai", "sha256": "<64 hex digits>"},
  "participants": [
    {
      "id": "P01",
      "sample": "sample-a",
      "variants": {"path": "a.vcf.gz", "sha256": "<64 hex digits>"},
      "evidence": {"path": "a.g.vcf.gz", "sha256": "<64 hex digits>"}
    },
    {
      "id": "P02",
      "sample": "sample-b",
      "variants": {"path": "b.vcf.gz", "sha256": "<64 hex digits>"},
      "evidence": {"path": "b.g.vcf.gz", "sha256": "<64 hex digits>"},
      "ancestry": {"path": "b.ancestry.manifest.json", "sha256": "<64 hex digits>"}
    }
  ]
}
```

Paths are absolute or relative to the manifest's directory. Replace each
placeholder with the file's SHA-256 (for example, from `wgsextract sign create`).
Use a plain FASTA with its existing `samtools faidx` index. The assembly must
be recognized (GRCh37, GRCh38, CHM13v2, or a supported alias) and agree with
the VCF headers and contig dictionaries. All participants must use one
caller: `bcftools`, `deepvariant`, `gatk`, or `clair3`. Header evidence must
agree when it names the caller. The command verifies each file's SHA-256
and checks REF against the FASTA during normalization. It does not change
inputs, infer a liftover, or download missing data.

An optional `ancestry` binding points to the result manifest from [`ancestry
admixture`](ancestry.md) for that variant input. Its input fingerprint,
assembly, panel version and fingerprint, and PC1–10 and site overlap must
be verifiable. Mixed panels fail. Missing ancestry remains not assessed; it
is not a QC pass. No ancestry or QC threshold excludes participants.
For contamination, give both `alignment` (the original BAM/CRAM) and
`contamination` (the `qc contamination` result manifest) in the participant's
entry. For relatedness and sex, give a top-level `relatedness` object with
`result`, `samples`, and `pairs` artifact bindings from the same `ancestry relate`
run; use its TSV outputs. Match input paths and sample names to the
participants. An identified same-person pair fails; other flags and
uncertainty are preserved privately, not used as exclusion criteria. See
[cohort disclosure defaults](privacy.md#cohort-disclosure-defaults) for the
warning on related participants and what missing relatedness data means.

## Run and interpret

```bash
wgsextract cohort summarize cohort.json --region chr22 --outdir summary
wgsextract cohort summarize cohort.json --bed targets.bed --format parquet --outdir summary
wgsextract cohort summarize cohort.json --export --outdir summary
```

Without a scope all autosomes are included. `--region` takes 1-based
inclusive intervals; `--bed` takes 0-based half-open intervals. Both accept
`chr1` and `1` for the same autosome. Output coordinates follow FASTA names
and order. The supported alleles are autosomal SNVs, not indels, MNVs, or
sex/PAR variants. A multi-allelic record retains its GT and ALT mapping.
An uncarried indel ALT cannot hide a padded SNV; a genotype carrying an
unsupported allele remains uncallable for overlapping SNVs. Separately
represented conflicting calls cannot be reconciled. The summary does not
copy file-specific annotation or provenance strings into the allele table.
It stages normalized BCFs and one chromosome of text records per input in
the temporary workload directory. It reads those records in small buffers
without running a process per participant during the merge.

The table (`cohort.variants.tsv` or `.parquet`) has one row per normalized
`chrom,pos,ref,alt` with an observed ALT genotype, even if that genotype did
not pass the call checks.

| Column | Meaning |
| --- | --- |
| `ac`, `an`, `af` | Copies of this ALT, total eligible called chromosomes at the site, and `ac/an` (blank/null when `an=0`). |
| `n_het`, `n_hom_alt`, `n_hemi` | Diploid one-copy, diploid two-copy, and explicitly haploid ALT calls. |
| `callable_samples` | Participants contributing alleles to `an`. |
| `reference_called_samples` | Callable participants whose entire genotype is reference. |
| `not_assessed_samples` | Participants without a record or a gVCF scope declaration covering the site. |
| `uncallable_samples` | Other participants that did not contribute alleles, such as covered no-calls, low-quality records, or gaps inside the assessed interval. |
| `below_disclosure_threshold` | `true` if the cohort, callable participants, ALT copies, carriers or callable non-carriers did not meet the active disclosure minimums. The exact counts remain in this private table. |

A `1/2` genotype contributes one copy to each ALT with two called
chromosomes. Calls carrying only another ALT count toward `an`, not `ac` or
`reference_called_samples`. Do not sum `an` across ALT rows. An explicit
call needs complete GT, passing or unset FILTER and FORMAT/FT, FORMAT/DP
of at least `--min-depth` (default 10, halved for explicit haploid GT), and
FORMAT/GQ of at least `--min-gq` (default 20) when the evidence model uses GQ.
An absent VCF call counts as two reference alleles only with passing,
diploid hom-ref evidence over the SNV. Blocks use MIN_DP rather than
average depth. The caller's [reference evidence classifier](reference-evidence.md)
accounts for assessed intervals, exclusions and overlapping records. A
rejected explicit call never falls back to a reference fill.

## Keep the results private

The [result manifest](result-manifest.md), table and Parquet metadata omit
participant IDs, sample names, source paths and fingerprints. For a private
per-person join, add `--include-identifiers` to write
`cohort.participants.private.json`; this exposes source file paths, names
and, when available, PCs. A later run without that option does not remove an
earlier private file. Choose an output directory without sensitive names and
keep inputs, temporary work and outputs on a local, access-controlled disk,
outside cloud sync and network mounts. Even without identifiers, rare
alleles and exact counts can reveal membership: these data are not anonymous
or approved for sharing.

Add `--export` to also write a separate local `cohort.variants.export.tsv`
or `.parquet`. It contains only `chrom`, `pos`, `ref`, `alt` and `carriers`,
and omits flagged rows entirely. Exact callable and non-carrier counts
stay private so missingness cannot be calculated directly. A run with no eligible
rows writes an empty table with the same schema. The exact summary,
result manifest, and any per-person join stay private, including when an
export is requested. Use a fresh output directory when preparing a new
export: runs without `--export` do not remove prior exports. Keep even the
reduced file private unless its intended disclosure has been reviewed.

## Export a local Beacon v2 snapshot

```bash
wgsextract cohort export-beacon cohort.json --outdir beacon
```

`cohort.beacon.json` is a static
[GA4GH Beacon v2.2.0 resultsets response](https://github.com/ga4gh/beacon/blob/c6558bf2e6494df3905f7b2df66e903dfe509500/framework/json/responses/beaconResultsetsResponse.json)
with [genomic variation records](https://github.com/ga4gh/beacon/blob/c6558bf2e6494df3905f7b2df66e903dfe509500/models/json/beacon-v2-default-model/genomicVariations/defaultSchema.json).
It is for offline JSON tools such as `jq`, not a live Beacon or an import
format for a Beacon server. For example, inspect the released counts with:

```bash
jq '.response.resultSets[].results[] | [.variantInternalId, .info.alleleCount, .info.alleleNumber, .frequencyInPopulations[0].frequencies[0].alleleFrequency]' beacon/cohort.beacon.json
```

Each record represents one autosomal SNV ALT. Its interval is zero-based
and half-open, and `sequence_id` is the GA4GH digest of the reference
contig's sequence. `info.referenceName` is the FASTA's autosome name.
The Beacon `frequencyInPopulations` field reports `AC/AN` for one
undivided cohort. The `info` extension holds called ALT copies (`alleleCount`)
and the eligible called chromosomes (`alleleNumber`). Neither an omitted
variant nor `responseSummary.exists` describes biological absence. Beacon
result counts count records, not chromosomes.

The command uses the same [configurable disclosure minimums](privacy.md#cohort-disclosure-defaults)
and optional `--region` or local `--bed` scope as `cohort summarize`. It
refuses to write a file if the cohort is too small or no rows pass, and
omits low-count rows entirely in a successful export. A disclosure refusal
leaves any previous file untouched; use a fresh directory for each snapshot.
The snapshot contains no participant IDs, per-person genotypes, QC
covariates, source paths or suppressed allele details. Unlike the reduced
table from `summarize --export`, it reveals an exact allele denominator.
Thresholds are k-style minimum cell checks, not a guarantee of
k-anonymity or permission to share. Keep both the export and its separate
result manifest private. No requests are sent, including for schema
resolution. The Python equivalent is `api.cohort.export_beacon` with
`api.CohortExportBeaconParams`; HTTP and MCP do not offer it.

## Prepare a private burden-test handoff for REGENIE

```bash
wgsextract cohort export-burden cohort.json \
  --masks masks.json --private-handoff --outdir burden
```

The handoff contains **participant IDs, genotypes and ancestry covariates**.
It is for local research on an access-controlled disk. The Beacon disclosure
minimums do not apply to these private inputs. The command does not test
association, submit data, download annotations, or run PLINK or REGENIE.
The Python equivalent is `api.cohort.export_burden` with
`api.CohortExportBurdenParams`; it is unavailable in HTTP and MCP.

### Specify your analysis sets

Supply a local JSON manifest with normalized, 1-based autosomal SNVs on the
cohort assembly. Use an annotation release and transcript-selection rule
chosen for your study; record both in `annotation_version`. Each
variant/gene pair has one category, but a variant can belong to multiple
genes. A gene must stay on one chromosome. Names and categories use
letters, digits, dot, underscore or hyphen without spaces or commas.

```json
{
  "schema": "wgsextract.burden_masks/1",
  "assembly": "GRCh38",
  "annotation_version": "Example annotation v1; canonical transcripts",
  "masks": {"LoF": ["LoF"], "Coding": ["LoF", "Missense"]},
  "variants": [
    {"chrom": "1", "pos": 1001, "ref": "A", "alt": "C", "gene": "GENE1", "category": "LoF"},
    {"chrom": "chr1", "pos": 1025, "ref": "G", "alt": "A", "gene": "GENE1", "category": "Missense"}
  ]
}
```

The export uses the cohort callability rules above. It omits unobserved
variants, sites outside `--region` or `--bed`, and variants without complete
diploid calls in **every** participant. Missing, low-quality, haploid or
unsupported calls are never filled with reference to keep a variant. A
truly absent call is reference only when supported by the matched callability
evidence. An exported row encodes target-ALT dosage, so a valid original
`1/2` is `0/1` for either target ALT. Monomorphic rows are omitted. The
recoded VCF is not suitable for haplotype or phased compound-heterozygote
analysis. The private manifest reports unmatched/out-of-scope and ineligible variant
counts. Review exclusions: requiring complete calls can change how well
a gene is covered and favor variants with better callability. Mask definitions
omit categories that have no retained variants, and masks left with no
categories are left out. A result warning records how many were omitted.

Each participant needs a fingerprint-verified `ancestry admixture` result with
PC1–10 from the same reference panel and at least 50% PCA site overlap by
default (`--min-pca-overlap`). That floor is a quality screen, not proof of
adequate adjustment. The optional categorical `ANCESTRY` column is the
matched `ancestry relate` superpopulation label, or `NA` if unavailable. It is
not inferred from a haplogroup or from the largest admixture component.
`PCA_OVERLAP` is included for review; do not treat it or the ancestry label
as an adjustment covariate by default.

### Use the files locally

| Output | Recipient |
| --- | --- |
| `cohort.burden.vcf` | [PLINK 2 VCF import](https://www.cog-genomics.org/plink/2.0/input#vcf); biallelic IDs are `chrom:pos:ref:alt`. |
| `cohort.burden.sets.tsv` | [REGENIE `--set-list`](https://rgcgithub.github.io/regenie/options/#set-list-file); sets are positioned at their first retained variant. |
| `cohort.burden.annotations.tsv` | [REGENIE `--anno-file`](https://rgcgithub.github.io/regenie/options/#annotation-input-files); variant, set and category. |
| `cohort.burden.masks.tsv` | [REGENIE `--mask-def`](https://rgcgithub.github.io/regenie/options/#mask-definitions); mask name and comma-separated categories. |
| `cohort.burden.covariates.tsv` | [REGENIE `--covarFile`](https://rgcgithub.github.io/regenie/options/#covariate-file-format); `FID IID`, PCs, the optional category, and overlap. |

Use the local cohort `id` for both FID and IID in study files. IDs must
be PLINK-compatible tokens (letters, digits, dot, underscore or hyphen,
not `0` or `.`). Convert the VCF before REGENIE step 2:

```bash
plink2 --vcf burden/cohort.burden.vcf --double-id --make-pgen --out burden/cohort
```

For example, after preparing private phenotypes and fitting [REGENIE
step 1](https://rgcgithub.github.io/regenie/options/) on suitable genome-wide
markers, add these inputs to your local step 2 analysis:

```bash
regenie --step 2 --pgen burden/cohort \
  --phenoFile phenotypes.tsv --pred step1_pred.list \
  --covarFile burden/cohort.burden.covariates.tsv --covarColList PC1,PC2,PC3,PC4 \
  --set-list burden/cohort.burden.sets.tsv --anno-file burden/cohort.burden.annotations.tsv \
  --mask-def burden/cohort.burden.masks.tsv --aaf-bins 0.01 --bsize 200 \
  --out burden/step2
```

The four-PC and 1% examples are not universally suitable. Use the same
covariates in both steps, select PCs appropriate to your cohort, and check
ancestry and batch overlap, relatedness, differential missingness, sparse
carriers and multiple testing before interpreting results. Use the study's
own authorized phenotypes; neither allele aggregates nor external
population frequencies are controls. Keep the converted genotypes,
phenotypes, predictions, results and all logs private too.
