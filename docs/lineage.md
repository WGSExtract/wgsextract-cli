# Y-DNA and mitochondrial workflows

```bash
wgsextract call mt --input sample.cram
# First use: explicitly allow missing public trees/tables to be downloaded
wgsextract lineage mt --input sample.cram --download
wgsextract lineage y --input sample.cram --download
wgsextract lineage y-str --input sample.cram --panel Y-37
```

`data get bootstrap` does not install these haplogroup trees/tables. `--download`
authorizes their public-data downloads; omit it once the needed resources
are cached in the reference library to run offline. No sample data is uploaded.

Maternal prediction uses Haplogrep 3, with optional haplocheck contamination
testing. `--tree` (or the `haplogrep_tree` setting) selects the trees,
PhyloTree 17 Forensic Update by default. Every run also calls the pinned
[YFull MTree](https://github.com/YFullTeam/MTree) 1.02.24222 (CC BY 4.0). The first
selected tree is the main result, in `haplogrep_results.txt` and the
`haplogroup` metric; PhyloTree 17 Forensic Update is always first when
selected. `details.tree_calls` in the result lists the haplogroup from every
tree. To make YFull the main result, use `--tree yfull-mtree-rcrs`.

A library set up before the YFull tree was added lacks it. Run `lineage mt`
once with `--download`, or install every tree with
`wgsextract data get haplogrep`.

### Microarray RAW files (mtDNA)

`lineage mt` also accepts consumer microarray RAW files (text, CSV, gzip or
ZIP) locally without requiring a reference genome FASTA, `samtools`, or
`bcftools`. The file must establish its genome build (or pass `--build`) and
forward-strand orientation; template coordinate corrections (including
23andMe V4/V5/V35 chrM Yoruba-to-rCRS offsets) are applied automatically.
Usable homozygous chrM calls are compared against the bundled rCRS sequence
and passed to Haplogrep 3 in native `.hsd` format with an explicit `Range`
covering only the probed positions, so unprobed sites are not penalised.

Microarray RAW result files contain far fewer Y-DNA and mtDNA markers than
whole-genome sequencing. Haplogroup calls from microarray files are broader and
less certain, and files with Y or mtDNA markers stripped cannot be called
(`mt_microarray_limited_data` / `y_microarray_limited_data`). `--contamination`
and `--closest` do not apply to microarray RAW files (which lack read-level
heteroplasmy and cover far less than the 95% of rCRS positions required for
closest-mitogenome ranking).

`lineage mt --tree-links` adds links to the YFull MTree
branch, HRAS (`hras.yseq.net`), and FTDNA's public mtDNA tree (use its branch
search); the corresponding Y command adds YFull YTree, HRAS, and FTDNA links.
Clicking a link sends only the sample's inferred haplogroup (the terminal
branch marker when available for Y-DNA) in the URL to the named site; nothing
is fetched in the background.

Y haplogroups, Y-STRs and private-Y variants require a Y chromosome. The CLI
checks the sample's declaration and available local evidence before running.
It samples indexed chromosome windows rather than scanning the whole genome
or creating an index for this check. When depth is too low for the quick
screen, the command samples more indexed windows. A variant-only VCF with no
chrY records doesn't establish the absence of a Y chromosome. A supported
female call stops the run (`no_y_chromosome`); an inconclusive call warns and
continues. For a multi-sample variant file, the gate ignores folder-wide
declarations. A declaration on the file itself still applies when `--sample`
selects a column. The screen does not infer a sex fact from mixed-sample data.
Use `--force` only if you have evidence of a Y chromosome that this screen
missed. It does not change the recorded sample fact.

### Mitochondrial reference coordinates

Haplogrep classifies rCRS coordinates. CHM13v2.0's original chrM has the
same 16,569-base length but is rotated by 576 bases and has three other
differences. Length alone does not identify rCRS: the sequence dictionary's
M5/MD5 tag, the matching reference FASTA, or VCF REF alleles identify it.
Reference metadata requires a known full-sequence MD5, from the header or
computed from the FASTA. A matching start anchor alone cannot rule out
coordinate-shifting indels; unknown digests or unavailable sequence evidence
leave mitochondrial identity unknown. Contig-name/length signatures identify
the assembly but do not establish mitochondrial identity.

For a CHM13 BAM or CRAM, supply its matching `--ref`. The command calls
all mitochondrial sites and maps them to rCRS through the bundled, pinned
microarray mitochondrial alignment before running Haplogrep. The result
records this conversion in `details.mt_reference`. A CHM13 VCF must include
reference-only calls (all-sites VCF or gVCF); a variants-only VCF is refused
with instructions to use the alignment or call all sites. Simply rotating
variant positions would lose sample alleles at reference-difference sites.

### mtDNA heteroplasmy evidence

On a BAM or CRAM, `--contamination` calls chrM with mutserve (bundled with
haplocheck; level 1%, mapping quality 30, base quality 20, deletions) and keeps
its output for `wgsextract report make`:

- `mutserve_heteroplasmies.vcf.gz` (role `heteroplasmy_calls`): each call with
  its heteroplasmy level (`FORMAT/AF`) and depth. A mixture is written as
  `0/1` or `1/0`; read it as a level, not a diploid genotype.
- `mutserve_heteroplasmies.raw.txt.gz` (role `heteroplasmy_site_evidence`):
  mutserve's per-position table (`--write-raw`), with the depth and each
  base's fraction on each strand, so the report can tell a covered site
  without the variant from one with too few reads.

Both are in the coordinates of the mtDNA reference the reads were called
against (CHM13v2.0 positions for a CHM13 alignment). `details.heteroplasmy`
records mutserve's version and settings and that reference (`origin` `rCRS`,
`CHM13v2.0's chrM`, or null when unconfirmed, with its contig and MD5); the
metrics add `mt_median_depth`, `mt_min_depth_fraction` (positions with 100 or
more reads), `mt_junction_median_depth`, `mt_homoplasmies` and
`mt_heteroplasmies`. If mutserve's read
table is missing or unreadable, lineage keeps the calls and their counts and
warns (`mt_evidence_missing`); the report does not assess the reviewed sites
without read evidence. A VCF input keeps nothing: its levels come from
another caller. See
[personal-report.md](personal-report.md#mitochondrial-dna-heteroplasmy-at-reviewed-variants)
for how the report reads them.

#### Heteroplasmy limits: NUMT floor and the circular junction

- **NUMT floor (10%):** mutserve records evidence down to 1% (`--level 0.01`).
  The personal report treats calls below **10%** as weak evidence; the floor
  does not remove them from the saved VCF and is not a guarantee that a
  higher-level call is free of NUMT interference. In gnomAD's mtDNA analysis
  (Laricchia et al., *Genome Res* 2022;32:569–582), nuclear copies of
  mitochondrial DNA (NUMTs) accounted for at least 43% of 1–5% calls and
  about 1% of 5–10% calls.
- **Positions near 1 and 16,569:** mitochondrial DNA is circular, while
  standard alignments map reads onto a linear `chrM` reference without a
  shifted-reference pass. Reads spanning the 16,569→1 junction can fail to
  align or drop in mapping quality, lowering depth and heteroplasmy
  sensitivity within ~300 bp of positions 1 and 16,569. When the median depth
  of the 300 bp at either end falls below half the median between them (with
  that median ≥100×), `lineage mt` emits an `mt_circular_junction_low_depth`
  warning that names the end. A dip at just a few positions can still go
  unflagged. Use the per-position depth in the raw table to check a site near
  either end. `mt_junction_median_depth` pools both ends. The personal report
  uses local depth: no call at a site with fewer than 100 reads is not
  evidence that the variant is absent.

### Closest published mitogenomes

`lineage mt --closest [N]` lists the closest published mitogenomes in mitoLEAF
Table S4 (10 records by default, including every tie at the last place). It
needs the table installed with `wgsextract data get mitoleaf`, or `--download`
to install it during the run, and one of these on the rCRS:

- a BAM or CRAM, with `--contamination`
- a gVCF, or a VCF called at all sites; a VCF with variants only can't show
  which positions match the reference
- a cFASTA, or an hFASTA from `consensus hfasta --target mt`

```bash
wgsextract lineage mt --input sample.cram --contamination --closest
wgsextract lineage mt --input sample.g.vcf.gz --closest 5
```

It keeps the HaploGrep result unchanged and writes:

- `closest_mitogenomes.tsv` (role `closest_mitogenomes`): accession,
  haplogroup, distance, compared positions and differences.
- `closest_mitogenomes_skipped.tsv` (role `closest_mitogenomes_skipped`):
  published records left out of ranking, with the reason for each.

When fewer than 95% of unmasked positions are callable, it warns with code
`mt_closest_insufficient_evidence` and reports no comparisons, before reading
or downloading the table. See [mitochondrial comparison](mitochondrial-comparison.md)
for the ranking rules and evidence requirements.

## Low-pass WGS

For kits sold as roughly 2× WGS, check each chromosome's depth. The
advertised depth usually describes the autosomes.

- **mtDNA:** You may have enough mitochondrial reads for a haplogroup even
  at 2× autosomal depth. Run `lineage mt` on the alignment and
  check mitochondrial coverage before trusting the call.
- **Y-DNA:** Use sparse Y reads to place a sample on the existing tree.
  Expect a broader branch or no call; use deeper Y data to look for new
  branches. Try `lineage y --input lowpass.cram --ancient` with
  a tree that has an ancient panel. The flag selects the panel; it leaves
  `--min-reads` at 10 unless you change it. If you lower that threshold
  to use sparse markers, treat the placement as tentative. With a distinct
  ancient panel available, `y_low_pass` flags a median below four reads at Y
  markers with measured depth. It ignores missing sites and gVCF reference
  blocks, so this is not a whole-chromosome depth estimate.
- **Autosomes:** At 2×, direct calls can miss one allele at heterozygous
  sites. Follow the [low-pass imputation workflow](imputation.md#low-pass-autosomal-workflow)
  for chip exports and reports.

## Y haplogroups and STRs

`lineage y` uses native code derived from
[Yleaf v4.1.9](https://github.com/genid/Yleaf), not an external installation.
Predictions, marker/QC tables and version provenance go to `<outdir>/yleaf/`;
the user's directory is never deleted. Missing build tables require explicit
`--download` consent for SHA-256-verified downloads from this repository's
`yleaf-data-v4.1.9` release into the configured reference library. Cached tables
work offline; see [network consent](privacy.md).
CRAM decoding and gVCF block expansion require a matching `--ref`;
use `--no-ref-inference` for targeted VCF panels. Align FASTQ first.
Absent VCF markers are unknown unless confirmed callable by a reference block
passing the caller's quality model and block-wide MIN_DP thresholds (bcftools
reference blocks are depth-only; GQ-based callers also require GQ); all-sites REF calls are accepted
at their recorded positions. Variant-only VCFs warn that results may be
incomplete and suggest gVCF/all-sites input. `--assume-reference` explicitly
opts into upstream Yleaf's unsafe missing-site reference assumption for parity
checks; it may bias predictions toward the reference genome's Y lineage.

Choose `--tree yfull|ftdna|isogg` (comma-separate several to call them in one run; note that the ISOGG tree has not been updated since 2020). Default `yfull` pins YFull YTree
14.06.0 by SHA-256 and records the version. Register custom trees in
`[y_trees.<id>]` in config.toml (local files or SHA-256-pinned URLs), or pass
`--tree-file` and `--pos-file` for one run. `y_tree` selects the default.
`--min-reads`, `--base-quality`, `--base-majority`, `--min-score`, `--ancient`
and `--pos-file` replace external-tool passthrough. See
[native Yleaf documentation and upstream sync](../src/wgsextract_cli/ydna/yleaf_native/README.md).

The [result manifest](result-manifest.md#y-haplogroup-evidence) reports
`path_derived_markers` and `path_ancestral_markers` for overall support
along the called lineage. `terminal_derived_markers` and
`terminal_ancestral_markers` cover only the called branch and are especially
useful when judging a basal or paragroup call, where a high QC score can
come from very few markers. The manifest also reports Yleaf's three component
scores and combined `qc_score`. In older manifests, missing evidence fields
mean unknown, not zero.

### Clade Finder-style scoring

```sh
# Microarray file: the default engine
wgsextract lineage y --input sample_23andMe.txt
# Sequencing data: instead of Yleaf, or as a check on it
wgsextract lineage y --input sample.cram --engine clade-finder
wgsextract lineage y --input sample.cram --cross-check
```

This is **Clade Finder-style scoring (independent implementation; formula
documented here; not a parity claim with YSEQ's tool)**. It follows the
method described for [Clade Finder](https://github.com/hprovyn/clade-finder)
by Hunter Provyn / YSEQ, with no copied Clade Finder or YSEQ code or data.
It uses exactly the selected native Yleaf tree, marker panel, evidence QC,
reference inference and sample selection. Sequencing data keeps `--engine yleaf`
as its default. No new download or sample upload is needed.

For each clade with at least one positive (derived) SNP call, walk from the
root to that clade and compute:

`score = positive SNP count - negative SNP count, both over the entire path`

Both counts include the clade itself. Version 0.18.0 counted positives at the
clade alone, which favoured the ancestor with the most known SNPs: it placed
HG002, a haplogroup J sample, at A0-T. The report's `formula` field
(`path_positives - path_negatives`, previously `terminal_positives -
path_negatives`) tells the two apart. Where a tree lists a clade under two
parents, as the FTDNA tree does for its major groups, the path covers both.
Missing calls count as zero, including absent sites under
`--assume-reference`; untested descendants are not candidates. As in Yleaf, approximate placements and recurrent positions are
left out. This engine is stricter about the second: it drops every position the
tree's marker panel gives to more than one clade, even when each clade has its
own derived allele and only one matches the sample. Scores can be zero
or negative; all maximum-scoring candidates are retained, sorted by name.
A tie is reported as a tie with no single haplogroup, not broken by tree depth;
`common_ancestor` names the deepest clade all candidates belong to.
`alternatives` lists the best-scoring clade on any other branch. Its score
includes the ancestors it shares with the result, so judge it by the gap: a
small one means the placement is uncertain.
No positive evidence produces an empty candidate list.

Unlike Yleaf's deepest-passing-node selection, this engine has no QC1/QC2/QC3
score and does not use `--min-score`. The shared marker evidence thresholds
still apply. Results go to `<outdir>/clade_finder/clade_finder.json`, with
per-tree candidates, scores, root-to-terminal positive/negative counts,
negative path conflicts, off-path positives and immediate child evidence.
The report records tree and primary panel SHA-256 identities. Each candidate
states whether the tree has no children, all immediate children tested
negative, no immediate children were tested, or child evidence is partial or
conflicting. These descriptions do not implement Clade Finder's separate
basal check and do not establish that all descendants were tested.

There is no reference-tool parity or accuracy claim.
Anything requiring YSEQ's actual code or data, including product-panel
recommendations, remains outside this implementation under
[#2172 (YSEQ-dependent work)](https://github.com/WGSExtract/wgsextract-cli/issues/2172).
See [NOTICE](../NOTICE) for method attribution.

#### Microarray files

`lineage y` reads chrY calls from a microarray file as the vendor exported it
(text, CSV, gzip or ZIP). It needs the Y tree data but no reference genome,
samtools or bcftools. Yleaf's checks expect far denser data, so `--engine yleaf`
and `--cross-check` are refused.

- **Build:** the file must establish it, by its header or by matching a known
  chip version's coordinates. Otherwise pass `--build` from the vendor's
  documentation. The build is never guessed. A header that names more than one
  build is refused, with or without `--build`, unless the coordinates match a
  known chip version exactly. Convert a Build 36 file first with
  `microarray liftover`.
- **Strand:** the file must report forward-strand genotypes. Any header
  statement of another strand refuses it, whatever the vendor and even beside a
  forward one. A/T and C/G markers are left out even then: a strand error there
  would swap positive and negative without a trace. Each tree leaves out only
  its own such markers (`strand_ambiguous_markers`).
- **Unknown calls:** no-calls, heterozygous Y genotypes, insertion/deletion
  codes, probes that disagree and probes whose position conflicts with the chip
  version count as neither positive nor negative. The `.fmf` table gives the
  reason for each. `details.microarray` counts them, along with the format and
  build evidence.
- **Read thresholds:** `--min-reads`, `--base-quality` and `--base-majority` do
  not apply, and the report records them as null.

Expect a broader branch than from sequencing: a chip can only confirm branches
its probes cover. In a check with HG002's sequenced genotypes at real probe
positions, 23andMe v4 probes gave J-P58 and AncestryDNA v2 probes J-L818. Both
are ancestors of J-C134621, HG002's call from sequencing. FTDNA's v4 Y probes
overlapped few tree markers and gave only F, from one positive. Files with few
chrY probes can give a very broad result or none; check the counts along the
path.

#### Cross-checking Yleaf

`--cross-check` scores the same tree and calls a second way, leaving out
recurrent positions as described above, and records whether the two engines
agree. Yleaf's result stays the main one. The second report is `yleaf/clade_finder.json`; `details.engine_agreement` has one
entry per tree, and `metrics.engine_agreement` the main tree's status:

| Status | Meaning |
| --- | --- |
| `agree` | Both give the same clade. |
| `compatible` | Every Clade Finder-style candidate is an ancestor or descendant of Yleaf's call. |
| `mixed` | Tied candidates, some on another branch. |
| `disagree` | Every candidate is on another branch. |
| `not_compared` | One of the engines made no call. |

Agreement shows that the call doesn't depend on the scoring rule. It is not
independent evidence, since both engines use the same calls and tree. It cannot
be combined with `--assume-reference`, which gives Yleaf calls that were never
measured.

Yleaf credits Arwin Ralf, Diego Montiel Gonzalez, Kaiyin Zhong, Manfred Kayser
and Bram van Wersch at Erasmus MC. Cite Ralf et al.,
*Molecular Biology and Evolution* 35(5):1291–1294 (2018),
[doi:10.1093/molbev/msy032](https://doi.org/10.1093/molbev/msy032).
Modified files retain GPL-3.0-or-later; see [NOTICE](../NOTICE).

`lineage y-str` reports FTDNA Y-12 through Y-111, PowerPlex Y23 and Yfiler Plus
repeat counts from hg19, hg38 or T2T BAM/CRAM. It needs only samtools, unlike
`health repeats` for disease expansions. `<outdir>/ystr/` holds per-marker TSV,
FTDNA-ordered CSV and `run.json`. Reads must span the repeat and both flanks:
long markers can be no-calls; DYS464, CDY, DYF387S1 and Y-GGAAT-1B07 are not
callable. Against 1000 Genomes PowerPlex Y23 typings of 562 men, 99.8% of 30x
calls match, with 9% no-calls. See [sources, licences and conventions](../src/wgsextract_cli/ydna/ystr/README.md).

### Comparing against an FTDNA Y-STR export

Pass `--compare FTDNA_CSV` to compare your WGS Y-STR calls locally against a
single-kit FamilyTreeDNA Y-STR CSV export (Y-12 through Y-111). Nothing is
uploaded.

```bash
wgsextract lineage y-str --input sample.cram --compare kit_ystr.csv
```

The parser reads standard horizontal UTF-8 FTDNA exports (with or without
leading metadata columns or a panel banner row) as well as two-column
`Marker,Value` tables, handles common header spellings (`DYS389i`/`DYS389-1`,
`YGATAH4`, `Y-GATA-H4`, separate or repeated multi-copy columns), normalizes
decimal commas in semicolon-delimited exports (such as `17,2` to `17.2`),
ignores blank cells, splits multi-copy cells such as `DYS385` = `11-14` (`-`,
`/`, `,`, `;`, or whitespace separators) in ascending order, and rejects
non-UTF-8 files or spreadsheet-mangled non-numeric multi-copy cells (such as
Excel dates like `14-Nov` or `11-Apr`).

Beside `<sample>.ystr.tsv` and `<sample>.ftdna.csv`, `--compare` writes:

- `<sample>.ystr.concordance.tsv` — one row per marker in FTDNA order with
  `lab_value`, `our_value`, `nist_value`, `call_status`, `spanning_reads`,
  `supporting_reads`, `concordance` (`match`, `off_by_N` for integer offsets
  up to 5 repeats, `mismatch`, `not_called`, or `not_in_lab_panel`), signed
  `offset`, `ftdna_minus_nist`, `value_verified`, and `consistent_offset`.
- `<sample>.ystr.concordance.json` — the same per-marker rows plus a summary
  with agreement over called lab markers, agreement over all lab markers, and
  `consistent_offset_markers` (markers whose clean integer offset or
  `ftdna_minus_nist` NIST match points at a counting-convention difference
  rather than a calling error).

The [result manifest](result-manifest.md#y-str-concordance) records the
comparison input, output files, headline metrics and `details.comparison`.

## Candidate private Y SNPs

`lineage y-private` lists Y SNPs that may be the family's own branch: called
chrY SNVs that no installed marker set lists. They are **candidates** to
confirm (for example by Sanger sequencing or a second test), not proven
private SNPs: sequencing and mapping errors pass the same filters.

```bash
# GRCh38: needs the YBrowse snapshot (see below) and, once, the YFull positions.
wgsextract data get ybrowse --ref /path/to/reference-library
wgsextract lineage y-private --input sample.cram --download
# T2T, or a single-sample VCF/BCF with FORMAT/AD (DeepVariant, GATK, bcftools).
wgsextract lineage y-private --input sample.vcf.gz --build t2t
```

- **Novel** means the call's alleles are in no installed marker set: on GRCh38
  (primary) the [YBrowse snapshot](#opt-in-ybrowse-y-snp-calling-grch38-and-grch37-lifted-locally)
  and the `yfull-ybrowse-positions` module of the pinned YFull YTree; on
  T2T-CHM13v2.0 only the YFull positions, since the YBrowse snapshot is GRCh38
  only (`known_markers_partial` warning). A call at a known site with other
  alleles is still a candidate, noted `known site, other allele`.
  GRCh37/hg19 and other Y assemblies are refused: realign first.
  The input must name one primary Y contig. With a contig length in the header,
  this can be `chrY`, `Y`, or the primary Y's RefSeq/GenBank accession.
- **Callable mask:** calls are made, or read from a VCF, only inside the
  bundled Poz regions (the CombBED/McDonald/Poznik union, ~11.65 Mb on GRCh38,
  ~11.5 Mb on T2T). It leaves out both PARs and the Yq12 heterochromatin, and
  most ampliconic, palindromic and other low-mappability sequence; per-site
  structural classes are not labelled.
- **Filters**, in order: FILTER PASS or missing, QUAL ≥ `--min-qual` (30),
  ALT reads ≥ `--min-alt-reads` (10), ALT fraction ≥ `--min-af` (0.9) of
  the reads of every allele in FORMAT/AD (a call missing any AD value
  fails). SNVs only. A BAM/CRAM is called haploid with bcftools, counting
  reads with MAPQ ≥ `--min-mapq` (20) and bases with quality ≥
  `--base-quality` (20); a VCF's mapping filters are its caller's.
  The marker sets are read from the `--ref` library (or the library holding
  its FASTA) when it has them, else from the configured library.
- **QC:** more than 50 candidates raises `y_private_excess`: suspect
  contamination, a mismatched reference, poor data or a marker set that misses
  the lineage. A female sample, or reads of several samples, are refused.

`<outdir>/y_private/` holds `<sample>.y_private.tsv` (candidates; its `#`
header states the marker sets, mask and filters) and `<sample>.y_private.vcf.gz`.
The result manifest's `details` records the `definition`, `marker_sets`,
`callable_mask`, `filters`, the `counts` at each step and the `candidates`.

## Y and mitochondrial extracts

`reads extract --region y --poz` writes indexed `_Y_poz.bam` from the original
WGS Extract CombBED/McDonald/Poznik union (~12 Mb), **not** all stable SNPs
or a BigY/exome capture. Exact GRCh37/hg19, GRCh38 or T2T-CHM13v2.0 Y lengths
are required, with `chrY` or `Y`, including Y-only inputs. The T2T regions are
the GRCh38 BED lifted with the T2T consortium's `grch38-chm13v2` chain
(~11.5 Mb). Original BED
mitochondrial regions are excluded; boundary-overlapping reads remain whole.
Unknown and inconsistent assemblies are rejected.
Bundled BED [provenance and licence](../src/wgsextract_cli/assets/reference/poz/NOTICE.txt) require
no download. Without `--poz`, whole-Y extraction is unchanged.

### Y-associated contigs (`--y-scope`)

`reads extract --region y`, `call y`, `reads extract --region ymt` and
`reads region --target y|ymt` read only the primary chrY (and chrM for Y+MT)
by default: `--y-scope primary`.
`--y-scope associated` adds the reference's Y-associated contigs, writing
an `_associated` suffix before the extension. Of GRCh37, GRCh38 and
T2T-CHM13v2.0 only GRCh38 assigns one: the 37,240 bp unlocalized scaffold
`chrY_KI270740v1_random`,
also named `KI270740.1`, `NT_187395.1` and `HSCHRY_RANDOM_CTG1` (NCBI assembly
report GCA_000001405.15). The alignment header's contig is read only when its
length, its `M5` (if recorded) and a GRCh38-length chrY all match; a
same-named contig that differs, or a Y-like name no supported assembly assigns
to Y, is listed and left out. On GRCh37 and T2T the associated scope reads
chrY alone. A header without @SQ lines or a chrY fails; so does calling, or a
CRAM, whose reference lacks the included contig or has no `.fai` or `.dict`
to show it. Nothing is downloaded.

For `call y` without `--ybrowse`, the VCF keeps the alignment's
read-group sample names. Without a sample name, it uses the input filename
without its extension, with whitespace replaced by underscores.

Records are taken by position, as for chrY: secondary, supplementary and
unmapped mates placed on a selected contig are kept, each record once, in
header order with a BAM index; a mate mapped elsewhere and unplaced unmapped
reads are not. The result's `details` list each considered contig with
`included`, `reason` and, for BAMs, `mapped_records` and
`placed_unmapped_records`; outputs record `y_scope` and `contigs`. `--poz`
and `--ybrowse` take primary chrY only.

For YFull BAM uploads from GRCh38, choose `--y-scope associated`. In the
desktop app, check **Include Y-associated contigs** and **BAM**, then choose
**Y-only** or **Y and MT**. This option is off by default and does not change
native `lineage y` results: the current Yleaf marker panels contain
only primary-Y positions.

**Differences from WGS Extract v4.** v44.2 always added
`chrY_KI270740v1_random` to chr-named build-38 Y and Y+MT BAMs
(`_chrY.bam`, `_chrYM.bam`), by name only, and never for `Y`/`KI270740.1`
naming. `--y-scope associated` keeps those reads under any of the names above.
On HG002 (GRCh38 no-alt, 35x) its Y and Y+MT BAMs hold exactly the records
of v44.2's commands (7,372,465 and 9,938,023; primary chrY alone 7,368,299).
v44.2 left its BAMs unindexed; these are indexed. It is opt-in so the default
outputs keep their meaning. It restores retained reads; no change in
haplogroup predictions was measured, and tools that read only chrY
coordinates ignore the contig.

`reads extract --region unmapped --fastq` adds `_unmapped_R1.fastq.gz`,
`_unmapped_R2.fastq.gz`, `_unmapped_SE.fastq.gz` (unpaired) and
`_unmapped_singletons.fastq.gz` (absent mates). Without it, only BAM is written.

## Opt-in yBrowse Y SNP calling (GRCh38, and GRCh37 lifted locally)

```bash
# --ref here names the reference library, not the FASTA.
wgsextract data get ybrowse --ref /path/to/reference-library
# Or choose a local, header-verified GRCh38 snapshot.
wgsextract data get ybrowse --snapshot /path/to/snps_hg38.vcf.gz --ref /path/to/reference-library
wgsextract call y --ybrowse --input sample.bam --ref /path/to/GRCh38.fa --outdir results
```

Set the library separately (`wgsextract config` shows its config path):

```toml
reference_library = "/path/to/reference-library"
```

The explicit download fetches the daily-updated `snps_hg38.vcf.gz` snapshot
from <https://ybrowse.org/gbrowse2/gff/snps_hg38.vcf.gz>.
Because upstream refreshes this file daily, downloads are validated by transfer
completeness (`Content-Length` and gzip stream integrity), GRCh38 Y length,
copyright, annotation headers, and sorted coordinates rather than a fixed
upstream hash; any truncated or invalid download fails without replacing
installed data. `--snapshot` selects a local VCF or VCF.gz instead of
downloading. In both cases the snapshot's SHA-256 and prepared file checksums
are recorded in `manifest.json`. Only SNP sites/annotations are installed, never
sample columns. No dataset is bundled or redistributed by these commands.
Since bootstrap v0.2.0, `data get bootstrap` includes no YBrowse files; old
`snps_*.vcf.gz` bootstrap files are unused and safe to delete.

Attribution: **CC-BY-SA Thomas Krahn YSEQ (2022)**. The exact statement/source
are retained in local manifests and VCF headers. No CC-BY-SA version is
specified: clarify before redistributing adaptations. This is local processing,
not a licensed-data mirror. The separate `yfull-ybrowse-positions` module
does redistribute positions with attribution and share-alike notice below.

Calling never downloads or refreshes. It validates samtools/bcftools/bgzip/tabix,
an indexed matching GRCh38 FASTA, and REF-allele agreement before calling.
Sites where the FASTA's chrY is N, such as the PARs masked in hs38 and the
GRCh38 no-alt analysis set, are skipped, not called; their count is in the
VCF header (`##ybrowse_excluded_reference_N_sites`) and the
`ybrowse_reference_n_sites_excluded` warning. Any other REF mismatch stops
the run.
`_Y_ybrowse.vcf.gz` has haploid genotypes at installed targets, aliases in ID
and allele-matched HG/ISOGG annotations. Duplicate aliases combine only for
the same REF/ALT. Multiallelic splitting never turns another ALT into reference;
uncovered sites stay missing, not ancestral. AA annotations are retained:
GRCh38 REF may be derived, so GT=1 need not mean derived.
HG is a marker annotation, **not a sample haplogroup prediction**.
Non-SNP/symbolic alleles are omitted and counted. `chrY`/`Y` is adapted;
T2T is unsupported. Without `--ybrowse`, extraction is unchanged.

### GRCh37

YBrowse's own `snps_hg19.vcf.gz` (last changed 2017) is not used: its
positions are GRCh38 positions under a GRCh37 header, and its REF column was
read from GRCh37 at those wrong positions. Instead, `--grch37` lifts the
installed GRCh38 snapshot to GRCh37 on your computer:

```bash
# Lifts with the reference bootstrap's copy of Ensembl's GRCh38->GRCh37 chain.
wgsextract data get ybrowse --grch37 --ref /path/to/reference-library
# Or lift with a chain you already have.
wgsextract data get ybrowse --grch37 --chain /path/to/GRCh38_to_GRCh37.chain.gz --ref /path/to/reference-library
wgsextract call y --ybrowse --input sample.b37.bam --ref /path/to/hs37d5.fa.gz --outdir results
```

- **Chain.** Ensembl's
  [`GRCh38_to_GRCh37.chain.gz`](https://ftp.ensembl.org/pub/assembly_mapping/homo_sapiens/GRCh38_to_GRCh37.chain.gz)
  (SHA-256 `6bee5bfd…92b1`), which reference bootstrap v1 ships (contigs
  renamed to `chrN`). Ensembl
  [places no restrictions](https://www.ensembl.org/info/about/legal/disclaimer.html)
  on its data. Without the bootstrap copy or `--chain`, the command stops and
  names it; nothing is fetched. `--chain` also takes another chain you have.
- **Reference check.** Each placed allele is checked against an indexed GRCh37
  FASTA: the one `--ref` names, else the one in the library's genomes folder
  (chrY/Y length 59,373,566). Both `Y` and `chrY` naming work, and so do
  hs37d5's N-masked PARs.
- **What is kept.** A site is kept only when the chain places it exactly once,
  on Y. A reverse-strand placement complements its alleles and AA. If GRCh37
  has the GRCh38 ALT, REF and ALT swap and AA stays. Sites placed more than
  once, two GRCh38 sites landing on one GRCh37 position, GRCh37 N bases and
  sites where neither allele matches are dropped, never guessed. The counts are
  in the resource's `manifest.json` and the VCF header
  (`##ybrowse_liftover_counts`), with the chain's name and SHA-256.
- **Staying current.** Re-installing the GRCh38 snapshot makes the GRCh37 sites
  stale: `extract` stops and asks you to rerun `--grch37`.

With the 2026-11-21 snapshot, the lift places 98.2% of the GRCh38 SNP alleles
on GRCh37 (3,002,196 of 3,056,218). On HG002, GRCh37 and GRCh38 targeted calls
agree at over 99.9% of the markers called in both builds. The output is a
marker-annotated VCF, not a haplogroup claim, and it is not meant to match the
v4 GRCh37 output, which came from YBrowse's GRCh37 file.

## Data licences

The program is GPL-3.0. Runtime reference data is separate, with its own
licences that do not apply to the program. Modules are pinned by SHA-256
and fetched into the library when explicitly requested/authorized, not bundled.

| Data module | Used by | Licence |
| --- | --- | --- |
| `yfull-tree` | `lineage y --tree yfull` (default) | CC-BY-4.0, YFull |
| `yfull-ybrowse-positions` | Same, unless `--pos-file` is given; `lineage y-private` | CC-BY-SA (version unspecified), Thomas Krahn YSEQ (2022) |
| Yleaf data `v4.1.9` | Y-haplogroup QC tables and other trees | GPL-3.0-or-later, Yleaf |
| YBrowse SNP VCF | `data get ybrowse`, `call y --ybrowse`, `lineage y-private` on GRCh38 | CC-BY-SA, Thomas Krahn YSEQ; downloaded on request, not redistributed or in bootstrap since v0.2.0 |
| Ensembl GRCh38->GRCh37 chain | `data get ybrowse --grch37` | Ensembl data, no restrictions on access or use; ships in reference bootstrap v1 (contigs renamed chrN) |

YFull modules print a licence notice on first download; see
[tree data](../src/wgsextract_cli/ydna/yleaf_native/README.md#trees).

### Extended Y-STR panel (47-locus subset)

`--panel extended` adds 47 named HipSTR loci to the bundled Y-111 and
Yfiler Plus markers. The first ten are DYS453, DYS579, DYS536, DYS554,
DYS478, DYS629, DYS488, DYS569, DYS545 and DYS480. The next 23 are DYS530,
DYS581, DYS621, DYS559, DYS583, DYS567, DYS595, DYS574, DYS491, DYS499,
DYS508, DYS476, DYS620, DYS539, DYS577, DYS538, DYS642, DYS489, DYS584,
DYS573, DYS618, DYS477 and DYS580. These additions use simple single-copy
cores; the second batch has pure tandem reference cores spanning 24–44 bases.
Nine more single-copy cores have substitution interruptions: DYS613, DYS616,
DYS615, DYS631, DYS473, DYS512, DYS475, DYS588 and DYS585. Each substituted
period-sized unit counts as one unit, matching the pinned HipSTR core count;
no interruption is trimmed. The call adds the spanning tract's length difference
from hg38 divided by the repeat period. These nine are labelled
`unverified: HipSTR interrupted core repeat count` in `value_convention`.
Their provenance records the motif, the 1-based position and sequence of each
substituted unit, and the counting rule. This is length-based counting, not a
check that a sample has the reference interruption pattern.
Four single-row cores made of motif blocks follow the same rule and label:
DYS502, DYS558, DYS633 and DYS637. For example, DYS558 is `[TTTG]3 [TTTA]9`
in hg38 and counts as 12. DYS526a, a pure `[CCTT]14` core, has the plain core
label. The builder accepts a locus only if it is single copy, has one repeat
period, an integer HipSTR count, a widened tract of at most 95 bases and
exactly one placement on hg38, hg19 and T2T. A locus without a unique
placement is dropped and listed with the reason under `dropped_loci` in the
bundled provenance. Split compound loci that need a sum of several blocks are
not included.
`--panel all` includes these additions too. The default remains Y-111; it does
not include or change these loci.

```sh
wgsextract lineage y-str --input sample.bam --panel extended
```

The extra values are **uncalibrated HipSTR core repeat counts**, not verified
FamilyTreeDNA, YFull or NIST alleles. They are marked `unverified` in the TSV's
`value_convention`; their `nist_value` cells are empty. They appear only in the
TSV, not the FTDNA-order CSV. This is neither the Big Y-700 nor the YFull product
panel. The FTDNA-order CSV retains the legacy Y-111 columns.

All three supported builds have placements for this subset. Each call still
needs reads spanning both 14-base flanks; expansions, poor mapping and low
coverage can prevent calls. The reference spans and per-locus MIT licence and
source are recorded in bundled provenance and in `run.json` for extended runs.
No extra download or external caller is needed.

This subset covers 47 rights-cleared loci from the research for
[#2186 (extended Y-STRs)](https://github.com/WGSExtract/wgsextract-cli/issues/2186).
The remaining compound and multicopy loci, population accuracy and
vendor-numbering calibration remain future work. YSEQ indel-analyzer and
YBrowse definitions remain excluded pending their licence review in
[#2172 (source licences)](https://github.com/WGSExtract/wgsextract-cli/issues/2172).
The legacy Y-111 source-rights gaps are unchanged.

## mitoLEAF published mitogenome reference

`wgsextract data get mitoleaf` explicitly downloads the 3.8 MB mitoLEAF
Table S4 spreadsheet into the configured reference library. Like other
`data get` operations, the command itself authorizes the public-data download;
no sample data is sent. No lineage command downloads or uses this table yet.
`data check mitoleaf` verifies the installed SHA-256 offline;
`data list` shows its installation status and `data remove mitoleaf` removes it.
Use `--ref /path/to/reference-library` to select another library.

Credit: Nicole Huber, Noah Hurmer, Arne Dür and Walther Parson (2025),
*mitoLEAF: mitochondrial DNA Lineage, Evolution, Annotation Framework*,
[NAR Genomics and Bioinformatics 7(2):lqaf079](https://doi.org/10.1093/nargab/lqaf079).
The unmodified table is [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
We pin the corrected 2026-04-28 version,
[DOI 10.5281/zenodo.19845072](https://doi.org/10.5281/zenodo.19845072)
([concept DOI 10.5281/zenodo.15124030](https://doi.org/10.5281/zenodo.15124030)).
It contains 61,295 published GenBank mitogenomes with accession, haplogroup
and a filtered, difference-coded haplotype relative to rCRS.

`lineage mt --closest` [ranks these records](#closest-published-mitogenomes)
against a sample. The table uses SAM2's phylogenetic indel placement and
removes a published list of pathogenic variants; the ranking reconciles both
with the sample's calls and leaves out positions without usable evidence.
