# mtDNA comparison foundation

`lineage mt --closest [N]` ranks the published mitogenomes in mitoLEAF
Table S4 against the sample (N defaults to 10). It reads the sample from a BAM
or CRAM with `--contamination`, or from an all-sites VCF, gVCF, cFASTA or
hFASTA without it (see [Sample input](#sample-input)), always on the rCRS, and
needs the table installed with
`wgsextract data get mitoleaf` (or download permission). It writes
`closest_mitogenomes.tsv` (accession, haplogroup, distance, compared
positions, and differences as `position:sample/published`),
`closest_mitogenomes_skipped.tsv` (accession and reason) and
`details.closest_mitogenomes` in the result. When fewer than 95% of unmasked
positions are callable it warns with the counts and the percentage rounded
down, before resolving or downloading the table, and reports no comparisons.
In the desktop app, the download plan for `lineage mt` includes Table S4
when `closest` is set. The HaploGrep result is unchanged. The owner-approved first step for
#2167 was shared indel normalization, not a SNP-only comparison.

## Indel representation

`core.mt_variant_normalization.normalize_variant(position, ref, alt)` accepts
an explicit biallelic VCF-style allele against the bundled, checksum-verified
rCRS. It trims redundant sequence and left-aligns indels in repeat tracts by
extending both alleles with the preceding reference base. It retains a VCF
anchor, including a right anchor for a deletion at position 1. It does not
wrap around the linear reference origin or shift across rCRS's unknown base
at 3107. Edits whose changed REF footprint is only that placeholder (including
`3107del`, `3106 CN C` and `3107 N C`) are not comparable on either side.
They raise `MtPlaceholderVariantError`, a subclass of `ValueError`, so callers
can skip the event rather than fail the sample. Other edits changing real
bases across the placeholder remain invalid. An unchanged N anchor is allowed:
`3108del`, `3109del` and `3107 NT N` all become the same right-anchored event,
`(3108, TT, T)`, without moving across 3107.

`normalize_notation(tokens)` accepts SAM2/HaploGrep-style rCRS difference
notation: substitutions, deletions, deletion ranges and indexed insertions.
It joins adjacent deletion positions and contiguous insertion indexes before
normalizing. Unknown and mixed alleles, symbolic VCF alleles, reference calls,
REF mismatches and unsupported annotations are rejected, not treated as
reference evidence.

The [mitoLEAF paper](https://doi.org/10.1093/nargab/lqaf079) gives `5747del`
and `5752del` as alternative placements. Both become `(5746, GA, G)` against
rCRS. Tests also cover the separate C runs on either side of 310 and 16189,
multi-base deletions and the 514–523 dinucleotide repeat. A regression compares
real `bcftools norm -f` output against these helpers and checks that the
original and normalized alleles reconstruct the same sequence.

This is **single-allele normalization**, not whole-haplotype alignment.
Neighboring substitutions can alter repeat tracts, and different decompositions
of a complex haplotype are not guaranteed to converge through normalization
alone. Independently normalized alleles
can overlap; `normalize_notation` rejects duplicate or overlapping normalized
reference spans with a "requires haplotype alignment" error rather than
collapsing events. Closest-mitogenome ranking (below) does not rely on event
lists matching: it rebuilds and aligns whole haplotypes.

## Marshall 2020 positional mask

`core.mt_comparison_filters.MARSHALL_2020_POSITIONS` is the complete union of
92 unique rCRS coding-region positions in **both columns of Table 1** of
[Marshall et al. (2020), Genes 11:1140](https://doi.org/10.3390/genes11101140).
It is not the smaller set observed in mitoLEAF's collection. The
[primary table](https://pmc.ncbi.nlm.nih.gov/articles/PMC7599696/#genes-11-01140-t001)
is independently transcribed in the regression test. Supplement Table S1,
[`genes-11-01140-s001.xlsx`](https://mdpi-res.com/d_attachment/genes/genes-11-01140/article_deploy/genes-11-01140-s001.xlsx),
corroborates the positional union. Both positions of the 9205–9206 deletion
and all five changed positions of the 3902–3908 inversion are included.
Multiple alternate alleles at a position collapse into one exclusion.

`comparison_positions(sample_callable, published_callable)` intersects two
explicit rCRS callable masks and removes
`MT_COMPARISON_EXCLUDED_POSITIONS`: the Marshall positions plus the 3107
placeholder, which HaploGrep and EMPOP do not report. The filter is
allele-independent and applies to both sides. It neither infers
callability from a variants-only file nor chooses a coverage threshold.
Additional verified exclusions can be passed as a union with
`MT_COMPARISON_EXCLUDED_POSITIONS`; HaploGrep hotspot exclusions have not yet
been verified here.

The 92-position list is complete as published. Supplement S1 notes
MitoMap's 5′ versus EMPOP's 3′ indel placement, including `3271del` versus
`3273del`. Ranking drops any indel touching an excluded position under any
equivalent placement (see below), so an excluded event can't return under
another coordinate. No clinical classification or new lineage filtering is
enabled by this helper.

## Sample input

A position counts as callable only when the input says what the sample has
there. A position that is merely missing from a file is unknown, not the
reference.

| Input | Callable position | Mixed site |
| --- | --- | --- |
| BAM or CRAM with `--contamination` | 100 or more reads in mutserve's table | mutserve level from 0.10 up to 0.95 |
| All-sites VCF or gVCF | A record that passes its filters and has a full genotype, with 100 or more reads where it gives a depth | Allele fraction from 0.10 up to 0.95, or a heterozygous genotype without fractions |
| cFASTA, hFASTA | Any character but `N` | A mixed-base code (cFASTA only; hFASTA has `N` there by default) |

`core.mt_closest_vcf.sample_from_vcf` reads the VCF rows, and consensus FASTA
as the gVCF it converts to:

- **Depth** is `FORMAT/MIN_DP`, then `INFO/MinDP`, `FORMAT/DP` or `INFO/DP`. A
  reference block covers its positions up to `END`; a reference call without
  `END` covers its first base only.
- **Allele fraction** is `FORMAT/AF` or `VAF`, then `FORMAT/AD`, then
  bcftools' `INFO/DP4`. Several fractions follow the ALT order, except in
  mutserve's own VCFs (a `##Mutserve=` header line and an `AF` declared
  `Number=1`), which list them in genotype order. The fraction outranks the
  genotype, so a homoplasmy that Mutect2 writes as `0/1` is a difference and a
  mixture that a haploid caller writes as `1` is a mixed site. When the genotype
  and the reads disagree on the only allele, the position is uncalled.
- **Multi-sample VCFs** use the `--sample` column alone. INFO depths cover the
  whole cohort, so they are ignored.
- **Unnamed alleles** (`<NON_REF>`, `<*>`, `<DEL>`, `*`) with 10% or more of the
  reads, or called, make the position uncalled.
- **Missing evidence.** Consensus FASTA stores no depths or fractions, and some
  VCFs have none. The genotypes are then used as they are, with a warning
  (`mt_closest_unchecked_calls`) and counts in
  `details.closest_mitogenomes.evidence`.
- **The 303–315 C tract.** Callers disagree on its length, and a consensus has no
  fractions that would mark the site mixed. On HG002 the hFASTA has an indel
  there that adds 1 to nearly every distance; the closest records stay the same.

A VCF with variants only has almost no callable positions, so `--closest`
declines to rank it (`mt_closest_insufficient_evidence`); `lineage mt` still
reports the haplogroup. `bcftools call -m` without `-v` writes every site; give
`bcftools mpileup` an indel depth limit above the sample's mtDNA depth
(`-L 100000`), and `-a AD,DP` for allele fractions. A
plain FASTA, such as `consensus mt` writes, has the reference's bases where the
sample has no call, so it isn't accepted; `consensus hfasta --target mt` marks
those positions `N`. Input whose chrM is CHM13v2.0's, or can't be confirmed as
the rCRS, is refused.

## Closest-mitogenome ranking rules

`core.mt_closest.rank_closest(sample, published, top=10)` follows the ranking
rules set for #2167 on 2026-12-19. These defaults can change later.

- **Whole haplotypes.** Each side's normalized events are applied to the
  bundled rCRS and the two full rebuilt sequences are aligned globally with
  an exact gap-affine wavefront alignment (WFA; Marco-Sola et al. 2021,
  Bioinformatics 37:456). Its costs are a substitution 2 and a gap of L
  bases 1 + L, so a one-base gap costs the same as a substitution and each
  further gap base half as much; a gap can't directly follow a gap of the
  other kind. These costs only choose the alignment. WFA's work grows with
  the alignment cost, so the whole 16,569 bases are aligned without windows.
  Equivalent decompositions, such as `310C` versus deleting 310 and inserting
  a C after 315, or `5747del` versus `5752del`, give no difference.
  Positions map back to rCRS through each rebuilt base's origin. A gap run
  is reported after the aligned column before it, with its bases as
  aligned, so inserting those bases after that position rebuilds the side
  that has them. When that column is itself an inserted base, the label
  names it, such as `4.1:A/-` after the first base inserted after 4. An
  insertion before the first base is reported at 0 and its callability is
  tested at position 1. Ranking checks for a stop or cancel request between
  groups and stops the worker processes when one arrives; on Windows the
  pool has at most 61 processes.
- **Speed.** Records whose filtered events are the same rebuild the same
  sequence, so each such group is aligned once. Groups are aligned on a
  process pool sized by `--threads` or the resource policy. Every group gets
  the exact alignment; nothing is skipped.
- **Distance.** One per substitution and one per indel run, whatever its length.
- **Excluded positions.** The Marshall 2020 mask, 3107, every position the
  sample did not call, its mixed sites and the record's own uncalled
  positions are excluded. Before rebuilding either haplotype, every
  substitution at an excluded position, and every indel touching an excluded
  position under any equivalent placement (deleted positions, or insertion
  anchors, as the indel slides through a repeat), is dropped from both
  sides. Excluded evidence therefore can't change a distance. The Marshall
  `9205–9206` deletion is dropped even though rCRS left-aligns it to
  9204–9205.
- **Indels the sample's caller skips.** If the calls can't show an insertion or
  a deletion, its absence isn't evidence, so indels of that kind are dropped
  from both sides and listed in
  `details.closest_mitogenomes.indels_not_compared`. On a BAM or CRAM that means
  insertions (`315.1C`, for example): mutserve runs without its beta insertion
  caller. A VCF or consensus FASTA without a single indel is read as one whose
  caller skipped them all, as `bcftools mpileup` does at sites deeper than its
  `-L` limit (250 reads by default, far below usual mtDNA depth). A caller that
  looks for indels finds at least one in nearly every sample, at 3107 or in the
  303–315 C tract.
- **Sample events.** Separate sample calls that normalize to the same or
  overlapping events, such as two one-base deletions in the 5747–5752 A run,
  stop `--closest` with an error naming both calls rather than losing one.
- **Mixed calls.** On a BAM or CRAM the sample comes from mutserve's calls and
  per-position read table. A position is callable with at least 100 reads
  (`mt_heteroplasmy.MIN_DEPTH`). A call at an ALT level of 0.95 or more
  (`HOMOPLASMIC_LEVEL`) is a difference; from 0.10 (`SUPPORTED_LEVEL`) up to
  0.95 it is a mixed site. Mixed sites are left out of the distance and listed
  separately with their allele fraction, if known. These are the thresholds the
  heteroplasmy report already uses. Calls that fail mutserve's filter or have
  no level make their position uncalled.
- **Published records.** `core.mitoleaf.read_records` reads Table S4. `N`
  and IUPAC codes such as `16189Y` make that position uncalled for the
  record, and unknown inserted bases such as `309.2N` make the anchor
  uncalled; either is then excluded on both sides for that record, so the
  compared-position count can differ between records. Records with
  overlapping notation are skipped and listed with the reason. Of the 61,295
  records, 58,253 are usable and 3,042 are skipped.
- **Minimum evidence.** At least 95% of the rCRS positions outside the mask
  must be callable. Otherwise ranking is refused with the measured percentage.
- **Output.** The top N records by distance, each with its compared-position
  count and listed differences. Every record tied at the Nth distance is kept,
  and ties are ordered by accession.

This is an independent implementation, not YSEQ's mt Clade Finder. Similarity
does not establish kinship.
