# CHM13 microarray projection

The default alignment caller remains SNP-only. Supplied `--indel-manifest`
bindings enable a separate, conservative alignment-based I/D caller for the
bound vendor's exact GRCh37 template rows. Native VCF input remains
exclusion-only. Known I/D/non-SNV IDs remain no-calls when
their sequence context or coordinates cannot be verified. Valid GRCh37
positions and known non-SNV source alleles also prevent reference filling.
Vendor aliases are masked independently of the CombinedKit's first ID.
The packaged source-allele summary and per-run `asset_summary` report these
exclusions; marker-only vendor assets do not certify probe types.

The CHM13 path is separate from the existing GRCh37/38 implementation. It calls
native CHM13 positions and projects nucleotide genotypes to the existing
GRCh37/rCRS vendor templates and AADR panels. It does not infer a probe's strand
or convert a nucleotide call into a vendor insertion/deletion code.

## Reference requirements

CHM13v2.0 with its **original chrM** is supported in two forms: the analysis
set with masked chrY PARs (`chm13v2.0_maskedY.fa.gz`) and the official release
with unmasked chrY PARs (`chm13v2.0.fa.gz`, #2609). Their sequences differ only
in chrY's PARs. chrY PAR sites are never called on either; PAR genotypes come
from chrX. The unmasked release's chrY PARs are HG002's own Y sequence, not a
copy of chrX's, so each PAR read aligns to whichever copy its haplotype
matches. In a male the two alleles of a heterozygous PAR site split between
chrX and chrY, and chrX alone would call it homozygous: on one 30x sample a
fifth of chrX PAR calls disagreed with GRCh37. On the unmasked release chrX
PAR sites are therefore no-calls (reason `unmasked_chrY_PAR`); use the masked-Y
set for PAR genotypes.
The masked-Y/rCRS set (rCRS chrM) and earlier CHM13 builds with another chrY
are rejected. The packaged manifest records all 25 primary sequence lengths and
MD5s, both accepted chrY MD5s, the reference/index hashes, and the published PAR
intervals.

The FASTA must already be indexed. Equivalent FASTA encodings are checked through
their actual indexed sequences, not a filename or a stale sequence dictionary.
BAM/CRAM input must carry matching primary `@SQ` names, lengths and `M5`
signatures, with the same chrY as the FASTA; missing signatures cannot
establish which reference variant was used.
VCF input is normalized to the reference's chromosome names, checked against any
declared contig signatures, and every observed REF is checked against the actual
FASTA before projection.

Marker IDs for the site map's GRCh37 sites come from reference bootstrap v1's
GRCh37 all-sites target (`microarray/all_sites/All_SNPs_GRCh37_chr.tab.gz`)
and the AADR 1240K panel; no chain is read to name them. A map site neither
names is left out of the run. No tools, templates or chains are installed by
this path. Custom `--ref-vcf-tab` and `--ploidy-file` overrides are
not supported for CHM13.

## Calls and diagnostics

Existing `--region`, `--parallel`, quality and marker-identity options apply.
Region coordinates are **native CHM13 coordinates**. Male PAR/non-PAR ploidy uses
the CHM13 intervals, not GRCh38 defaults; chrM is haploid.

* Inverted mappings complement a genotype exactly once.
* Assembly REF differences are reported, not used to rewrite a genotype.
* Nonreciprocal, ambiguous and colliding mappings are no-calls.
* Unsupported indel records, overlapping deletions, conflicting duplicates and
  rejected quality/identity calls remain no-calls; later records or AADR export
  cannot restore them.
* Marker-only vendor IDs do not certify every probe as a SNP. Public dbSNP-only
  probe/type enrichment is a separate follow-up, not a claim of this path.
  The alignment route reuses the existing SNP-only caller (`mpileup -I`,
  `call -V indels`); it cannot discover every indel allele. Observed indel
  masking applies to supplied VCF records, not an indel-probe certification.
* Absent variant-only VCF sites are no-calls by default, with the same DP ≥10,
  GQ ≥20 and FILTER gates as GRCh37/38. Unsafe reference filling requires
  `--assume-hom-ref --min-dp 0 --min-gq 0`; depth/GQ gates never manufacture
  evidence at absent sites.

Each invocation retains its native VCF, target and canonical CombinedKit in a
private `CHM13_*` output subdirectory. `<sample>_CHM13_report.json` records reason
counts, reference diagnostics and the CombinedKit path. `--call-reasons` also
writes per-site reasons beside the CombinedKit. Vendor and AADR files retain
their normal names.

## Opt-in alignment I/D probes

Use the existing `--indel-manifest FORMAT=PATH` option with an applicable
manufacturer manifest, as described in [microarray-indels.md](microarray-indels.md).
No manifest or executable is installed automatically. Binding a generic array
manifest does not certify every customized vendor probe or revision.

Only exact marker-ID **and** GRCh37-coordinate matches in the bound template
are considered. NCBI36 templates remain exclusion-only. A reciprocal,
unambiguous catalogue mapping locates a search window; the full manifest DNA
sequence on **both** sides must match exactly one native reference haplotype,
in either orientation. No sequence, probe type or I/D code is inferred from an
rsID. `bcftools norm` verifies and left-aligns the alleles. Distinct overlapping
normalized definitions are quarantined together, even across bound formats.

A separate indel-enabled, known-allele `mpileup`/`call` stream uses the
validated CHM13 ploidy and the same sex determination as SNP calling. A native
record and matching DNA alleles are mandatory, including for a reference
homozygote: an absent variant never becomes a reference call. Depth must be
at least 4 and genotype quality at least 20; existing user thresholds may
tighten these floors. For forced reference records without GQ, the complete
biallelic PL vector supplies the difference between the called and next-best
genotype likelihoods. Missing/incomplete likelihoods cannot supply quality.
Existing FILTER and rsID-identity exclusions apply and cannot be restored.

The genotype additionally requires at least **two distinct read fragments per
called allele**, spanning every repeat-equivalent placement of the normalized
event and **15 exact reference bases beyond each end of that span**. The native
reference determines the rightmost equivalent placement, including motif
rotations for tandem-repeat insertions and deletions. Both outer anchors must
occur once in the fetched local reference window and complete alternate
haplotype. An unresolved shift of 4,096 bases, non-unique anchors, missing bases
or ambiguous reference sequence stays a no-call. Reads ending inside a repeat
provide neither REF nor ALT support, even when their alignment is gapless.
Mapping and every supporting base quality must be at
least 20. Secondary, supplementary, duplicate and QC-failed reads are excluded;
overlapping mates are counted once. Partial reads and flanking mismatches
provide no support. A conflicting fragment, other fully-flanked haplotype,
or a deletion/skip overlapping the event and removing a flank quarantines
the probe. Homozygous calls with opposing fully-flanked evidence are no-calls.
Extreme depth (1,000 fragment names per probe) is conservatively quarantined.
These deliberately strict rules can reduce call rate, especially in repeats,
near other variants or at low coverage.

Ploidy must be consistent across the full flanked interval. Female chrY,
masked male chrY PARs, intervals crossing PAR boundaries or the mitochondrial
origin, and missing reference flanks are no-calls. On the unmasked-Y release,
chrX PAR probes are no-calls too, as its chrX PAR SNPs are. Male non-PAR chrX/chrY and
chrM are haploid; male chrX PARs and female chrX are diploid. As in existing
SNP calling, unclassified sex defaults to female ploidy.

Only verified vendor I/D encodings are overlaid, retaining each original
template ID, coordinate and row order. SNP CombinedKit and AADR projections
stay separate and keep known indel exclusions. Without manifest bindings,
all existing CHM13 and GRCh37/38 calls and default exports are unchanged.
`CHM13_*/indels/` retains normalized definitions, native calling VCF,
`probe-calls.tsv` (including fragment counts) and a hashed-manifest
`summary.json`; the top-level CHM13 report links the summary. These
per-sample diagnostics contain genotypes and must remain private.

## Pinned mitochondrial bridge

Original CHM13 chrM has a different circular origin from rCRS. The bridge first
normalizes that origin with the unique first-40-base rCRS anchor, then computes a
global unit-cost alignment. Only reciprocal base pairs shared by **all optimal
alignments of the origin-normalized sequences** are used. Coordinates are then
converted back to the actual native CHM13 sequence. `N` costs one substitution
and never provides a called mapping. The manifest pins the rotation, scoring,
sequence checksums and alignment artifact.

The legacy GRCh38 mitochondrial target/export behavior is deliberately unchanged.

`lineage mt` reads the same alignment to classify chrM called on
CHM13 (#832): it calls every chrM site, rebuilds the sample's sequence along
the alignment, and hands Haplogrep its rCRS variants, indels left-aligned
against the rCRS. Only the sample's bases count where the two differ (the C
after rCRS 310, 10208, 3107N), which is why a variants-only VCF on CHM13 is
refused. On HG00096's chrM it gives H16a1, as the GRCh38 alignment does.

A CHM13 VCF must have one sample and reference-only records (ALT `.`,
`<*>` or `<NON_REF>`); a 0/0 on a real ALT, such as a DeepVariant RefCall,
doesn't prove the other sites were called. A mixed call at 10208 is refused
unless its level (FORMAT/AF, as Mutect2 writes) puts one allele above
Haplogrep's 0.9 heteroplasmy level, and `--contamination` refuses a mixture
there of CHM13's C and a third base. An alignment whose header and `--ref`
disagree on which chrM it is (rCRS or CHM13) is refused before calling.

## Regeneration

`scripts/build_microarray_chm13_map.py --help` documents the developer generator.
It requires the complete marker-only templates (reference bootstrap v1's, on
their native builds), the T2T direct and reciprocal chains, the Ensembl
`NCBI36_to_GRCh37` and `GRCh38_to_GRCh37` lifts and the Ensembl GRCh37↔GRCh38
cross-check chains (all in the `--chains` folder, as the bootstrap ships them),
indexed source/native references with sequence dictionaries (the masked-Y set,
plus the unmasked official release to record its chrY), and the published
CHM13 PAR BED.

The runtime asset is bounded delta-encoded arrays plus a JSON manifest and its
SHA256 sidecar. The independent GRCh38 eligibility
table is validation-only and is not shipped. Direct GRCh37↔CHM13 mappings remain
authoritative when the GRCh38 route disagrees.

The v2 map covers every CombinedKit v5 template (`CHM13_V2_FORMATS` in
`core/microarray/targets.py`), including the merged 23andMe v4 (v4a–c) and
FTDNA v2 (v2a–d) layouts, letter-named variants, FTDNA's GRCh38 Y files (lifted
with Ensembl `GRCh38_to_GRCh37`), tellmeGen, Genera, MTHFR Genetics, meuDNA and
SelfDecode (GRCh38, as SelfDecode delivers it, lifted the same way; its MT keeps
its rCRS positions). FTDNA v1 and 23andMe v2 are lifted from Build 36 with
Ensembl `NCBI36_to_GRCh37`. Its union contains 2,991,181 sites (2,531,149
template sites plus the pinned AADR union). Its compact payload is 7,017,278
compressed / 17,295,623 decoded bytes. The map was rebuilt for reference
bootstrap v1 (#2609), which replaced the UCSC lifts with Ensembl's and moved
23andMe v2 to Build 36: 73 more sites than before. The map
was rebuilt when SelfDecode's template moved from GRCh37 to GRCh38: 1,480
earlier SelfDecode-only sites left it, 940 of them MT positions the GRCh37
export had placed on hg19's Yoruba chrM rather than the rCRS.

| Map | Sites | Compressed | Decoded |
|---|---:|---:|---:|
| v1 (pre-v5 templates) | 2,862,500 | 6,802,944 | 16,621,310 |
| v2 (CombinedKit v5) | 2,991,108 | 7,016,828 | 17,295,163 |
| v2, bootstrap v1 (Ensembl lifts) | 2,991,181 | 7,017,278 | 17,295,623 |

Runtime limits are 7 MiB (7,340,032) compressed, 17 MiB (17,825,792) decoded
and 3,000,000 rows, so v2 has about 8,800 rows of headroom: the next template
that adds many new markers will need these budgets raised. Changing these
measured budgets requires an explicit asset update, not a writable cache or an
automatic download. A template added to `_FORMATS` after `CHM13_V2_FORMATS`
stays outside the map, and its markers are no-calls on CHM13 input, until the
map is rebuilt with it.

### Derived caches

Runs reuse decoded site-map columns under `microarray/chm13/` in the
configured reference library; marker IDs and native targets are read or
written per run.
The packaged assets are never modified: their SHA256 checks still run before
using cached columns. Derived files have checksums and are published under
builder locks; missing, truncated, or corrupt files are rebuilt.

Keys include the catalogue manifest/reference profile and builder version.
Changing these inputs invalidates the cache. These files are disposable; delete
`microarray/chm13/` to reclaim them or force a rebuild. Without a configured
reference library, setup remains uncached. An explicit `--ref` FASTA never
chooses the cache location. Unwritable caches also fall back to uncached setup
and targets in the output directory; existing valid read-only caches remain
usable.

Cache names use 20-hex-digit (80-bit) key prefixes, so no cached file lies more
than 84 characters below the library. Windows tools such as htslib cannot open
paths of 260 characters (UTF-16 code units) or more, whatever the
`LongPathsEnabled` setting says, so on Windows a reference library deeper than
175 characters runs uncached with a `cache_path_too_long` warning. Caches named
by full 64-digit SHA-256 keys, from earlier releases, are never read; delete
them to reclaim their space when no older release is running.

### Implementation layout

The internal `core/microarray/` package holds assembly-chain coordinate
projection (`coordinates.py`), verified CHM13 asset decoding (`site_map.py`),
and the disposable decoded-column cache (`site_map_cache.py`). The `chm13*.py`
modules alongside them handle CHM13 reference validation, calls, indel probes,
marker exclusions, and native-target caches. Command orchestration remains
in `commands/_microarray/chm13.py`; public
`wgsextract_cli.api.microarray` operations are unchanged.
