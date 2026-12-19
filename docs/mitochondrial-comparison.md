# mtDNA comparison foundation

`lineage mt --closest [N]` ranks the published mitogenomes in mitoLEAF
Table S4 against the sample (N defaults to 10). It needs `--contamination` on
a BAM or CRAM called on the rCRS, because the sample comes from mutserve's
calls and per-position read table, and the table installed with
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

This is **single-allele normalization**. Independently normalized alleles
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
`3273del`. Ranking handles this by dropping an indel run when any equivalent
placement of it lies entirely on excluded positions (see below), so an
excluded event can't return under another coordinate. No clinical
classification or new lineage filtering is enabled by this helper.

## Closest-mitogenome ranking rules

`core.mt_closest.rank_closest(sample, published, top=10)` follows the ranking
rules set for #2167 on 2026-12-19. These defaults can change later.

- **Whole haplotypes.** Each side's normalized events are applied to the
  bundled rCRS and the rebuilt sequences are aligned globally with an
  affine-gap aligner. Away from events both sequences are identical rCRS, so
  only merged windows around events, with 24 identical flanking bases, are
  aligned. The aligner starts in a diagonal band and widens it until the
  banded result is provably the full-matrix optimum. Its internal costs are
  100 for a substitution or a gap opening and 50 for each further gap base,
  and a deletion can't directly follow an insertion. So replacing a stretch
  with a deletion and an insertion never beats the substitutions it would
  hide. Excluded positions cost nothing when aligned, so they can't pull a
  gap onto callable positions, and a gap over them is 1 cheaper, so an
  equally good indel lands on the mask. A window whose alignment starts or
  ends in a gap is widened. These costs only choose the alignment; the
  reported distance still counts one per substitution and one per indel run.
  A seeded test (500 haplotype pairs, most with events in the 303–315,
  16184–16193 and 514–524 tracts, 5747–5752 and 9205–9206) checks that the
  windows give the same distance as one alignment over every event plus
  200 bp. Equivalent decompositions, such as `310C` versus deleting 310 and
  inserting a C after 315, or `5747del` versus `5752del`, give no difference.
  Positions map back to rCRS through each rebuilt base's origin; an inserted
  base reports its anchor position.
- **Distance.** One per substitution and one per indel run, whatever its length.
- **Excluded positions.** The Marshall 2020 mask, 3107 and every position the
  sample did not call are left out on both sides. An indel run is dropped only
  when an equivalent placement of it lies entirely inside excluded positions.
  This keeps the Marshall `9205–9206` deletion excluded although rCRS
  left-aligns it to 9204–9205.
- **Sample events.** Separate sample calls that normalize to the same or
  overlapping events, such as two one-base deletions in the 5747–5752 A run,
  stop `--closest` with an error naming both calls rather than losing one.
- **Mixed calls.** The sample comes from mutserve's calls and per-position
  read table. A position is callable with at least 100 reads
  (`mt_heteroplasmy.MIN_DEPTH`). A call at an ALT level of 0.95 or more
  (`HOMOPLASMIC_LEVEL`) is a difference; from 0.10 (`SUPPORTED_LEVEL`) up to
  0.95 it is a mixed site. Mixed sites are left out of the distance and listed
  separately with their allele fraction. These are the thresholds the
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
