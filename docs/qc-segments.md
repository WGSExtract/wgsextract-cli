# Shared autosomal segments

`wgsextract qc segments` compares two single-sample VCFs at a **named local
SNP panel**, without network access. It independently implements the documented
comparison method of [Chromato](https://github.com/hprovyn/chromato), by Hunter
Provyn / YSEQ. No Chromato source, comments, constants tables or data files are
copied or bundled. See `NOTICE` for method credit.

```sh
wgsextract qc segments --input a.vcf.gz --input2 b.vcf.gz --sites panel.vcf.gz
```

Both inputs and the panel must declare chr1 of a known build, and panel contig
names and lengths must agree with both inputs. Different or unconfirmed builds
are refused; there is no automatic conversion. The panel is an ordinary VCF
with unique biallelic autosomal SNPs, contig lengths, and preferably INFO/AF
allele frequencies. Provide the same panel for reproducible comparisons; the
union of variants in the two people is not a fixed panel.

## Calls and segments

Called diploid SNP alleles are compared irrespective of phase or allele order.
Full matches share both alleles; half matches share one; mismatches share none
(opposite homozygotes on a biallelic panel). Missing, filtered, non-diploid and
unresolved calls stay unknown. Unknown sites contribute to neither matches nor
mismatches, and never supply a hard anchor or binomial evidence.

VCF preparation reuses `ancestry relate`'s whole-genome checks unchanged.
Absent records may be inferred homozygous reference only in a variants-only
whole-genome call set passing allele-frequency, autosomal coverage and record
density checks. Without those checks, including a panel without AF, absent
records stay unknown. Explicit no-calls are never inferred reference.

gVCFs are not supported: reference and no-call blocks need separate
qualification. This first version accepts VCF only, not microarray RAW,
dFASTA, BAM or CRAM. It makes no relationship estimate or cM claim. Genetic
maps are follow-up work in #2162. Original Chromato data and source-dependent
parity tests are left out while their attribution question (#2172) is open.
Real genome-versus-microarray qualification has not been completed.

Sites are grouped into physical blocks aligned to chromosome base 1. A hard
unshared block takes precedence over a hard shared block. Soft blocks between
hard anchors are assigned by the binomial likelihood of their opposite
homozygote counts, allowing one transition between anchors. At the chromosome
edges the outside state is unshared; without anchors all evidence stays
unshared. Equal likelihoods choose the earliest transition deterministically.
Unknown-only blocks stay unknown even when between anchors. Physical gaps
between jointly called sites longer than the maximum split the analysis before
anchor assignment. Runs of shared blocks form half-identical segments (full
matches count too), with block-aligned, 1-based inclusive endpoints clipped to
the chromosome length. Segment SNP counts include all jointly called SNPs,
including tolerated mismatches. Unknown blocks may lie inside a segment, but
cannot extend its endpoints or bypass the maximum called-site gap.

## Thresholds

These are explicit first-version physical thresholds, not a calibrated cM
conversion. Tuning options are listed by `qc segments --help-all`.

| Flag | Default | Reason |
| --- | --- | --- |
| `--min-snps` | 100 | Require callable evidence as well as length. |
| `--min-mb` | 6 | Conservative physical minimum; does not mean 6 cM. |
| `--block-size` | 100000 bases | Use the documented 100 kb comparison scale. |
| `--max-gap` | 500000 bases | Do not join long uncalled stretches. |
| `--hard-match-snps` | 100 | Documented minimum matching evidence for an anchor. |
| `--hard-mismatch-snps` | 2 | A single opposite homozygote cannot make a hard unshared block. |
| `--hard-mismatch-rate` | 0.03 | Documented hard-block mismatch fraction. |
| `--shared-mismatch-rate` | 0.01 | Documented shared-state binomial expectation. |
| `--unshared-mismatch-rate` | 0.12 | Documented unshared-state binomial expectation. |

## Outputs and totals

Results go to a separate `segments_*` run folder inside the chosen output
folder, or `WGSEv6/` beside the first input. Reruns do not overwrite lab inputs
or earlier comparisons. Standard `--json` and `--result-card` options apply.

- `segments.tsv`: chromosome, start, end, length_mb, full, half, mismatch.
- `blocks.tsv.gz`: block coordinates, full/half/mismatch/unknown counts,
  first/last jointly called site and assigned state. Empty panel blocks are not
  emitted. Unknown-only blocks remain visible.
- `summary.json`: the exact sum of segment rows in `segment_total_mb`, call
  totals over the panel, threshold settings and a separately labelled figure.
- The standard result manifest and optional Result Card are separate from
  `summary.json`.

The headline is always the segment-row total. The separate `chromato_style`
figure is labelled **physical-length analogue (not cM; not Chromato output)**.
For each chromosome it multiplies the declared chromosome length in Mb by
retained matching classified block span divided by all classified block span.
Unknown-only blocks are excluded from both spans. A chromosome with no
classified evidence has no analogue (`null`), not a zero match. This applies the
documented display normalization to physical lengths: it is not Chromato's cM
output and need not equal the segment sum. Partial panel coverage can inflate
this figure; it must not be used as a relationship estimate or a parity result.
