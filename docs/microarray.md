# Consumer microarray exports

`microarray` simulates chip raw-data files from BAM/CRAM or VCF input.
Start with `wgsextract help microarray` for options and examples; use
`--help-all` for advanced controls. These are selected markers, not a complete
genome or a clinical test.

To use a microarray file with Erasmus MC's third-party eye, hair and skin
colour calculator, see the [HIrisPlex-S CSV export](hirisplex-s.md).

## Formats and chip identification

Supported vendors include 23andMe, AncestryDNA, FTDNA (including separate
GRCh38 Y files), Living DNA, MyHeritage, tellmeGen, Genera, MTHFR Genetics,
meuDNA, SelfDecode (GRCh38 only, as SelfDecode delivers it) and Nucleus. `--formats all` writes the combined
CombinedKit v5; vendor revisions use letters, for example `ancestry_v2cd`.
[AADR research panels](aadr.md) (`aadr_1240k`, `aadr_ho`, `aadr_1240k+ho`)
export PLINK and EIGENSTRAT instead.

```bash
wgsextract microarray make --input sample.cram --formats 23andme_v5
wgsextract microarray identify --input raw-data.zip
wgsextract microarray identify --input raw-data.zip --detailed
wgsextract microarray identify --list
```

`microarray identify` reads plain, gzip or ZIP raw data without changing or exporting it.
Headers identify vendor/chip; marker lists identify silent same-version
revisions. Identical markers give confidence 1; otherwise confidence is the
marker-ID Jaccard similarity to the closest
[catalogued revision](../src/wgsextract_cli/assets/microarray/revisions/README.md),
halved for tied revisions. It names the matching `--formats` template, or
the closest one and added/dropped markers. `--detailed` computes formatting and
coordinate-order integrity counters, per-chromosome call/no-call/zygosity/ploidy
stats, fully-reference / half-variant / fully-variant rates against packaged
offline GRCh37 and GRCh38 reference-base tables (falling back to a matching
indexed local FASTA via `--ref` or the reference library for uncatalogued sites
or other builds), and an allele distribution table (percentages at or above 1%,
exact probe counts below 1%); it saves `<stem>_raw_info.html` alongside the
result card (`--no-html` skips writing the standalone HTML file). `--list` lists
the catalogue and saves it as `known_chips.html` in the output folder (config
`output_directory`, else the folder holding `config.toml`; `--no-html` saves
nothing); `--json` puts detection, detailed summary, or catalogue in manifest
`details`.

## Coordinates and targets

Nuclear exports use hg19 coordinates. The existing hg38 vendor route retains
legacy Yoruba-to-hg19 mitochondrial chain shifts and gaps: those positions
are **not rCRS**. CHM13v2 with its original MT (chrY PARs masked or not) has
a separate pinned hg19/rCRS projection; read
[CHM13 reference requirements and limits](microarray-chm13.md).

hg38 input never chooses among multiple hg19 placements. Unmapped,
alternate-contig, multiply placed sites, and sites colliding with any other
site's placements are omitted from the projected calls and exported as
no-call (`--`). NCBI36 templates and the hg38 target also omit multiply
placed markers. Inverted blocks complement once. Manifest counts are
`liftover_lifted`, `liftover_unmapped`, `liftover_alt_contig`,
`liftover_ambiguous` and `liftover_collision`; ambiguity or collision raises
`liftover_ambiguous`. The bootstrap's pinned chains place each bundled chip
marker at most once.

All chips' markers are genotyped together against one genome-wide target list.
Reference bootstrap v1 ships these lists prebuilt, one per supported input
build (GRCh37, GRCh38, CHM13 v2.0) in both chromosome spellings, as
`microarray/all_sites/All_SNPs_<build>_<chr|num>.tab.gz`. Each places every
chip template's markers from its native build (Build 36 for FTDNA v1 and
23andMe v2, GRCh38 for SelfDecode and FTDNA's Y files, GRCh37 for the rest)
with the bootstrap's Ensembl and T2T (CC0) liftOver chains. Nothing is built
or downloaded at run time: `microarray` asks for `wgsextract data get bootstrap`
when the library lacks bootstrap v1. Other input builds must be realigned.
The input stays local; see [network permissions](privacy.md). Reads below MAPQ 10 are ignored: ambiguous
mapping becomes a no-call, not a guessed homozygote.

hg38 exports cache exact hg38-to-hg19 projections in the configured library's
`microarray/hg19-coordinates/`. Keys include chain content, ordered source
coordinates and format version; never IDs or genotypes. Changed inputs or
damaged caches rebuild. Deleting the directory is safe. Without a configured,
writable library, exports run uncached; an explicit FASTA does not choose
the cache directory. Valid read-only caches work. Windows library paths
deeper than 175 characters run uncached; see [derived-cache notes](microarray-chm13.md).

## Call evidence

Defaults require sample **DP ≥10**, **GQ ≥20**, and FILTER `PASS` or `.`.
Missing required fields produce no-calls. For internally called single-sample
BAM/CRAM reference calls only, bcftools' reference-call QUAL substitutes when
it omits GQ. Supplied VCFs never use that fallback. Multi-sample VCFs require
`--sample`. If sample selection encounters undeclared VCF contigs, it reads
the contig names from the records and repairs the header in the working stream.
The original VCF is not rewritten.

VCF input may be bgzipped (`.vcf.gz`), a `.bcf`, or a plain `.vcf`. Indexed
input is read in place, and an unindexed `.vcf.gz` is indexed beside itself
unless `--sample` is given. Any other input (a plain VCF, an unindexed BCF,
an unindexed `.vcf.gz` with `--sample`, or one that can't be indexed where it
is because it is unsorted or in a read-only folder) is compressed and indexed
as a working copy in the run's temporary work, never beside the input, so its
chromosome naming (`1` or `chr1`, `MT` or `chrM`) is matched to the targets'
and `--region` works as for indexed input. The copy keeps only the `--sample`
you chose, and keeps the input's record order: only unsorted input is sorted.

Absent VCF markers are **no-calls**, not reference genotypes: variant-only
VCFs do not establish coverage. Explicit `0/0` records and gVCF reference-block
interiors need the same gates as alternate calls. Block `MIN_DP`, when present,
replaces block-start DP conservatively; uncovered gaps remain missing.
See [bringing VCFs back](interop.md#bringing-vcfs-back) for block precedence
and build handling.

Unsafe legacy absence-as-reference behaviour requires
`--assume-hom-ref --min-dp 0 --min-gq 0`; `--no-exclude-filtered` additionally
accepts failing FILTER records. These can invent calls at unassessed sites or
retain weak evidence: use only with independently established callability.
Indel-only or MNP records do not support a SNP call (`unsupported_allele`),
even when the genotype is `0/0`. They do not make a chromosome count as
called. A mixed SNP/indel record can still support a SNP call if the genotype
uses only single-base alleles; a partially missing SNP genotype is a no-call
(`missing_gt`).
Imputed VCFs without DP/GQ also require explicit threshold overrides; their
imputation-confidence mask still applies.

Matching top-level [configuration](https://wgsextract.github.io/wgsextract-cli/configuration.html) keys are
`microarray_min_gq`, `microarray_min_dp`, `microarray_assume_hom_ref`,
`microarray_exclude_filtered` and `microarray_call_reasons`.
Explicit CLI values win, including `--min-gq 0`, `--assume-hom-ref`,
`--no-exclude-filtered` and `--no-call-reasons`.
Vendor haploid, allele-order, quoting and no-call conventions are unchanged.
Declaring a vendor's I/D encoding does not enable indel calling:
[`--indel-manifest FORMAT=PATH`](microarray-indels.md) is a separate opt-in
caller for verified sequence-defined GRCh37 manufacturer probes, leaving the
SNP CombinedKit unchanged. Repeat it for explicitly selected 23andMe,
Ancestry or MyHeritage layouts. CSV, gzip and ZIP are supported; full reference
contexts and DNA alleles must verify. Unsupported, absent or quality/identity-
rejected probes stay missing; proprietary definitions and Ancestry probe order
are not inferred.

Commands warn about mean depths below 15x autosomal or 3x Y/mtDNA.
After export, over 88% autosomal homozygosity or over 10% vendor no-calls also
warns, without changing output. Depth uses the detailed-info cache, CRAM
headers or BAM index. Configure `qc_*` thresholds or override depth for a run
with `--qc-min-depth` (0 disables). See [genotype QC](genotype-qc.md).

The kits match owners' real AncestryDNA/MyHeritage chips at about 99% of
markers. Weekly tests compare HG00096 with its Omni chip;
[microarray benchmarks](microarray-benchmarks.md) cover all layouts against
independent public chips, per-chromosome concordance/call rate and CPU,
wall time, memory and export-byte parity. With `--threads` above 1,
chromosomes run in parallel by default, as many at once as the available
RAM holds; sites deeper than 255 reads are
recalled in one stream for exact single-stream calls. `--no-parallel`
keeps one stream.

## Output files

Each vendor format is written as `<sample>_<format>.zip`, holding the one
`.txt` or `.csv` file that vendor exports (`sample_23andMe_V5.zip` holds
`sample_23andMe_V5.txt`).
The CombinedKit file, `<sample>_CombinedKit.txt`, stays plain text: every vendor
file is converted from it. `microarray identify`, `microarray compare`, `merge` and
`liftover` read the zipped files directly.

## Reuse and provenance

Each combined kit (`<sample>_CombinedKit.txt`), vendor kit
(`<sample>_<format>.zip`) and AADR panel has an `<output>.inputs.json`. It
records:

- BAM/CRAM/VCF and reference path, size and modification time;
- target list, ploidy file, liftover chain and CLI version;
- genotype-changing options resolved through config: `--min-gq`, `--min-dp`,
  `--strand-ambiguous`, `--resolve-rsids`, `--quirks`, `--assume-hom-ref`,
  `--exclude-filtered`, `--call-reasons`, `--region`, `--sample`,
  AADR sample label/sex, `--indel-manifest` and requested AADR panels
  (their sites join the combined kit).

Reuse requires matching recorded inputs and unchanged outputs; otherwise that
output and sidecar regenerate. Adding a vendor format converts from the kept
combined kit without recalling genotypes. Manifests mark kept outputs `reused`.
Delete a sidecar to force its output to rebuild. CHM13 always regenerates.

## Explaining no-calls

`--call-reasons` adds `<sample>_CombinedKit_reasons.tsv`, all targets with the
usual four fields plus `CALL_REASON`, in the input build.
GRCh37/38 manifests include `call_reason_<reason>` counts; CHM13 keeps counts
in its report. Reasons distinguish `no_reads` (no aligned base under standard
flag filters), `low_mapq` (evidence only below MAPQ 10), low/missing DP/GQ,
`filtered`, `missing_gt`, unsupported alleles, absent VCF markers/contigs,
and explicit `assumed_hom_ref`. CombinedKit/vendor schemas stay four-column.

For BAM/CRAM this adds two depth passes per requested interval, indexed with
`--region`; without a region it reads the whole alignment twice.
It is off by default.

## Identity and vendor strands

These are opt-in identity checks, not probe-orientation validation:

- `--strand-ambiguous no-call` masks known biallelic A/T or C/G input REF/ALT
  sites, including homozygotes. It cannot classify absent sites, reference-only
  records or multiallelics; it neither infers probe strands nor corrects
  mitochondrial complements. Default: `keep`;
  setting: `microarray_strand_ambiguous`.
- `--resolve-rsids` uses bundled [dbSNP build157 history](../src/wgsextract_cli/assets/microarray/rsid/README.md)
  for merged aliases in rsID vendor lookup; withdrawn, ambiguous or unresolved
  identities are excluded. IDs, coordinates and row order stay unchanged;
  alleles never flip. Conflicting aliases, including an explicit quality
  no-call versus a called allele, stay missing. Unlisted IDs are not certified
  active. This replaces neither NCBI36 liftover nor probe-allele validation.
  Default: `microarray_resolve_rsids = false`; `--no-resolve-rsids` overrides
  config. Call policies require one sample.
- Call reasons also include `strand_ambiguous`, `retired_rsid`,
  `ambiguous_rsid` and `unresolved_rsid` for native CombinedKit calls;
  additional vendor-projection conflicts are counted in the log.
- `--quirks vendor` reproduces reverse-strand reports confirmed by other
  public revisions; `--quirks corrected` (default, `microarray_quirks`)
  keeps every call on GRCh37's forward strand. The openSNP-derived
  [table](../src/wgsextract_cli/assets/microarray/revisions/README.md#strand-quirks-strandtsv)
  covers 32 markers across 23andMe V2/V3, AncestryDNA V1/V2 and FTDNA V2,
  and names later fixing revisions. It infers neither A/T or C/G markers,
  swapped probe alleles nor unconfirmed reports. `corrections.tsv` position
  fixes apply in both modes.

## Comparing two microarray RAW files

`wgsextract microarray compare --input FILE1 --input2 FILE2` compares two
consumer microarray RAW exports (plain text, `.gz`, or `.zip`; 4-column TSV/CSV
or 5-column AncestryDNA) and reports file statistics, overlap, exact/partial/
mismatch concordance, per-chromosome breakdown, identical genotype distribution,
and discordant SNPs.

- **XY PAR vs non-PAR X:** Vendors report pseudoautosomal (PAR1/PAR2) markers
  either under a separate chromosome (`25` in AncestryDNA, `XY` in FTDNA) or
  lumped into `X` (23andMe, MyHeritage, LivingDNA). Both representations are
  normalized into a dedicated `XY` (PAR) sequence evaluated strictly as
  **diploid**, while non-PAR `X` is evaluated as **haploid** when either file is
  male/haploid (treating single-letter `A` and doubled `AA` as equivalent) and
  diploid for female-vs-female comparisons. `Y` and `MT` are always haploid.
- **Outputs:** Always writes `<stem1>_vs_<stem2>_mismatches.tsv` and (unless
  `--no-html`) `<stem1>_vs_<stem2>_compare.html` alongside the Result Card.
  Mismatched SNPs are shown inline only when fewer than 100; with 100 or more
  mismatches, the report points to the TSV file.
- **Differing builds:** Same-build files are matched by normalized coordinate so
  vendor-specific marker IDs align; files on different builds emit a
  `raw_compare_build_mismatch` warning and fall back to marker-ID matching.

## Merging microarray RAW files

`wgsextract microarray merge FILE1 FILE2 [FILE3 ... FILE10]` merges 2 to 10
consumer microarray RAW exports (plain text, `.gz`, or `.zip`; 4-column TSV/CSV
or 5-column AncestryDNA) on the same reference build into a single 23andMe-style
4-column superkit (`<first_stem>_merged.txt` by default, or `--output NAME`).

- **Build & ploidy handling:** All input files must share the same reference
  genome build; mixed-build inputs are rejected so coordinates are never mixed.
  Explicit XY PAR probes (`25`/`XY`) and PAR probes lumped into `X` are merged
  together as **diploid** `XY` and written on chromosome `X` in the superkit.
  Male non-PAR `X`, `Y`, and `MT` are evaluated as **haploid** (`A` and `AA`
  agree) and canonicalized to 2-letter calls in the superkit so downstream
  vendor exports work uniformly. Known `strand.tsv` vendor reverse-strand
  quirks are normalized when they resolve a cross-file disagreement.
- **Conflict resolution (`--conflict`):**
  - `nocall` (default): conflicting genotypes across files are written as `--`.
  - `priority`: the earliest input file's call wins (input order sets priority).
  - `majority`: with 3+ called files at a site, a strict >50% majority wins;
    ties fall back to `--`.
- **Output vendor formats (`--formats`):** Pass any combination of the four
  common vendor file styles (`23andme`, `ancestry`, `ftdna`, `myheritage`) to
  write the complete merged superkit in each vendor's native layout (23andMe
  4-col TSV with single-letter male haploid calls, AncestryDNA 5-col split-allele
  TSV with chr `23`/`24`/`25`/`26` and `0\t0`, FamilyTreeDNA quoted CSV with
  `XY` PAR, or MyHeritage quoted CSV). Specific chip templates (such as
  `23andme_v4,ancestry_v2`) are also supported on the CLI.
- **Outputs:** Writes `<stem>.txt` (superkit), `<stem>_conflicts.tsv`, optional
  `<stem>_merge.html` (disable with `--no-html`), optional vendor exports, and
  the GUI Result Card. Conflicting SNPs appear inline only when fewer than 100.

## Changing the build of a RAW file

`wgsextract microarray liftover --input FILE --target BUILD` lifts one consumer
microarray RAW export (plain text, `.gz` or `.zip`) to Build 36 (`36`,
NCBI36), Build 37 (`37`, GRCh37), Build 38 (`38`, GRCh38) or T2T CHM13 v2.0
(`t2t`), and writes `<stem>_<build>.txt` (or `.csv`) in the usual output
folder beside the input. The input is never overwritten.

- **Source build:** detected as `microarray compare` and `merge` detect it
  (the chip revision, then the file header, else GRCh37). Pass
  `--source-build` when that is wrong.
- **Chains:** each step uses one pinned liftOver chain that reference
  bootstrap v1 ships: Ensembl's `NCBI36_to_GRCh37`, `GRCh37_to_NCBI36`,
  `GRCh37_to_GRCh38`, `GRCh38_to_GRCh37`, `NCBI36_to_GRCh38` and
  `GRCh38_to_NCBI36` (contigs renamed to `chrN`), and the T2T consortium's
  CHM13 v2.0 chains (`hg19-chm13v2`, `chm13v2-hg19`, `grch38-chm13v2`,
  `chm13v2-grch38`). A pair without a direct chain goes through GRCh37 or
  GRCh38 (Build 36 to or from T2T goes through GRCh37). Chains are never
  inverted: each direction has its own chain. A missing chain is named in the
  error with a pointer to `wgsextract data get bootstrap`; nothing is downloaded,
  and the genotypes never leave the computer. `--targets` lists the builds the installed chains
  reach from the input (`--targets --values` prints them for the desktop app).
- **Dropped markers:** a marker is kept only when every chain places it
  exactly once on the same primary chromosome and no other marker lands on, or
  might be at (a marker placed more than once), the same position. The others are left out and counted by reason (`unmapped`,
  `other_contig`, `ambiguous`, `collision`, `mitochondrial`) in the result
  manifest's `details` and metrics, with a `raw_liftover_dropped` warning.
  Mitochondrial markers keep their position between GRCh37 and GRCh38 (both
  rCRS) and are dropped to or from T2T, whose chrM is not the rCRS.
- **Strand:** calls in regions the chain inverts between the builds are
  complemented (`A`/`T`, `C`/`G`) so they stay on the plus strand; no-calls and
  `I`/`D` calls are unchanged.
- **Layout:** each line keeps the vendor's delimiter, quoting, chromosome names,
  column header and line endings; markers are re-sorted by their new position
  within each chromosome. Header comments naming the source build are rewritten
  to name the target (any other build named there too, so an overridden source
  build never survives), and a `# Reference build: ...` line is added after them,
  so the output reads back on its new build. A file without header comments
  (FTDNA's CSV) gains none; pass `--source-build` when reading it later.

## Export a microarray file to VCF

`microarray to-vcf` exports SNP calls from a downloaded microarray file without
imputation. It reads the same plain text, gzip and ZIP vendor exports as
`microarray identify` and works offline:

```sh
wgsextract microarray to-vcf --input genome.txt
wgsextract microarray to-vcf --input genome.txt --source-build 37 --ref GRCh37.fa
wgsextract microarray to-vcf --input genome.txt --target 38 --ref GRCh38.fa
```

The default keeps the source build. An unambiguous exact chip-coordinate
fingerprint takes precedence over a contradictory header, with a warning.
Otherwise the build must be declared in the file or supplied with `--source-build`;
assumed defaults and closest-revision guesses are not used. Conflicting explicit
builds are rejected. A confidently matched same-build local template checks SNP
coordinates only: I/D codes, no-calls and non-primary chromosomes do not test a
build. At least 1,000 shared SNP markers are required for template verification
or a whole-file refusal. Above 1% discordant coordinates, export is refused with
counts and example marker IDs. Otherwise discordant markers are masked as
`template_coordinate_conflict`, never moved. Independently, a chromosome with
at least 50 shared SNP markers and more than 10% discordance is masked in full
as `template_chrom_conflict`, including its untemplated sites. Masked sites are
counted and reported with a warning and template positions in the audit.

With less than 1,000 shared SNP markers, the build evidence remains declaration-only;
individual discordances and suspect chromosomes are still masked. Without a
matched template, a declared build is not independent coordinate verification;
check the original export's build. REF agreement alone never chooses a build.

REF comes from a matching indexed local FASTA (`--ref`) or the packaged build 37
or build 38 reference-base table. An explicit FASTA must have a recognizable
matching build and an existing `.fai`; missing or non-ACGT reference sites appear
only in the audit. Reference tables cover array sites, not every genome position.
No reference downloads are started. If samtools is missing, a packaged table is
used instead of a selected FASTA, with a warning for explicit `--ref`. Builds
without a packaged table require samtools to read the FASTA.
Opt-in `--target` uses local chains,
requiring a unique same-chromosome placement. Inversions complement calls once,
after source strand correction; destination REF is looked up again. Unmapped,
ambiguous and colliding placements remain in the audit, not the VCF.

Calls use the existing vendor or explicit forward-strand convention and matched
reverse-strand probe rules. A sample-only REF mismatch never triggers a strand
flip: a forward `GG` call at REF `A` is `ALT=G,GT=1/1`. ALT contains only observed
non-reference SNP bases; a hom-reference call may have `ALT=.`. There is no
sequence-defined indel export in this version. No-calls, partial calls (`N`,
`A-`), vendor I/D codes, unresolved strand and conflicting duplicate coordinates
have missing GTs. Identical calls at a coordinate are deduplicated. Marker IDs repeated across
different coordinates are omitted from VCF IDs but retained in the audit.

Without an independently matched probe rule, A/T and C/G heterozygotes and
homozygotes whose base complements REF are masked as `palindrome_unresolved`.
Other forward-strand homozygotes are retained. The full probe allele pair is
**unknown** unless a strand rule matches; it is not inferred from a homozygote
or from REF plus the observed allele. Input haploid calls are preserved outside PAR; single-allele
PAR calls are masked as `par_haploid`, never doubled into homozygotes. Inferred sex is advisory metadata, not used to invent
ploidy or reference calls.

Outputs go to `--outdir`, the configured output folder, or `WGSEv6/` beside the
input:

- `<stem>_microarray.vcf.gz` and `.csi`: sorted BGZF SNP VCF with GT and
  `WGSE_STRAND`, `WGSE_PAL`, `WGSE_STATUS`, `WGSE_INVERTED` annotations.
- `<stem>_microarray_sites.tsv`: marker IDs, source and destination positions,
  discordant template coordinates (`template_pos`, or `.` when not applicable),
  source orientation, chain inversion, known probe pair or `unknown`, and outcome
  for every deduplicated input site, including sites not written to VCF.
- The usual result card and manifest, with build evidence and outcome counts.

The VCF header records `##wgseSource=microarray`, vendor/revision confidence,
source and target builds, reference identity, chain names, input checksum, counts
and inferred sex (or `unknown`). This is **microarray data, not WGS**. Sites not
on the input array remain unknown: there are no reference-fill calls or gVCF
blocks. Do not treat absent sites as `0/0` downstream.
