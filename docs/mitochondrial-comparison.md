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
  bundled rCRS and the two full rebuilt sequences are aligned globally with
  an exact gap-affine wavefront alignment (WFA; Marco-Sola et al. 2021,
  Bioinformatics 37:456). Its costs are a substitution 2 and a gap of L
  bases 1 + L, so a one-base gap costs the same as a substitution and each
  further gap base half as much; a gap can't directly follow a gap of the
  other kind. These costs only choose the alignment. WFA's work grows with
  the alignment cost, so the whole 16,569 bases are aligned without windows.
  Equivalent decompositions, such as `310C` versus deleting 310 and inserting
  a C after 315, or `5747del` versus `5752del`, give no difference.
  Positions map back to rCRS through each rebuilt base's origin; an inserted
  base reports its anchor, the reference position before it.
- **Speed, without changing the result.** Records with the same events
  after filtering are aligned once. They are taken in order of how many
  events differ from the sample, and a record is not aligned when a lower
  bound on its distance exceeds the current Nth distance, so it can't enter
  the result. The bound: U, the cost of applying the differing events one
  at a time, is at least the optimal cost. P is the longest stretch of rCRS
  matching itself, with at most one mismatch, at any shift up to 1,024
  bases (16 bases; a test recomputes it). Differing events closer than
  U + 2R + 1 bases, with R = P + 1, form one cluster, and its window reaches
  R bases beyond it, grown until no event crosses its edge. In a window
  where the two haplotypes differ, the optimal alignment must count a
  difference: staying on the diagonal at both edges would make the windows
  equal; leaving it needs a gap within R bases or more than P bases of rCRS
  aligned against a shifted copy, which must mismatch. One gap run can't
  serve two windows, because a run that long costs more than U. A record
  whose U exceeds 1,024 gets no bound and is always aligned. The bound is
  the number of such windows. Tests check that pruned and unpruned rankings
  are identical on 300 synthetic record sets and on 2,000 Table S4 records,
  and that the bound never exceeds the true distance. Ranking one sample
  against the 58,253 usable records takes 10–20 s.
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
