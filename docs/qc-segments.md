# Shared autosomal segments

`wgsextract qc segments` finds the stretches of the autosomes that two people
share, without network access. Each input is a single-sample VCF or a microarray
raw data file. It independently implements the documented comparison method of
[Chromato](https://github.com/hprovyn/chromato), by Hunter Provyn / YSEQ. No
Chromato source, comments, constants tables or data files are copied or bundled.
See `NOTICE` for method credit.

```sh
# Two microarray files: compared at the markers they share
wgsextract qc segments --input a_23andMe.txt --input2 b_AncestryDNA.zip

# A VCF on either side: compared at a named local SNP panel
wgsextract qc segments --input a.vcf.gz --input2 b.vcf.gz --sites panel.vcf.gz
wgsextract qc segments --input a_23andMe.txt --input2 b.vcf.gz --sites panel.vcf.gz
```

| Inputs | Compared at | `--sites` |
| --- | --- | --- |
| Two microarray files | Autosomal markers present in both files | Optional |
| One VCF, one microarray file | Panel sites that are also markers in the microarray file | Required |
| Two VCFs | Every panel site | Required |

To compare every pair in a set of VCFs, use
[`ancestry relate --segments`](relate.md#shared-segments-for-every-pair).

In the app, open **Tasks → Shared DNA segments**, or choose **Compare with a
relative's file** on a person's page. The result page shows the totals, a chart
of the autosomes and the segment table.

## Microarray files

Every vendor format that [`microarray compare`](microarray.md) reads is
accepted, plain, gzipped or zipped. The build must be stated in the header or
follow from an exact match to a known chip revision; it is never assumed. Two
files on different builds are refused: convert one with `microarray liftover`
first. Build 36 files need the same conversion. The file must establish
forward-strand genotypes, by vendor or by header.

A marker counts as unknown when its call is missing, is an insertion or
deletion code, has one allele, or disagrees with another marker at the same
position. Known vendor strand errors are corrected first. Where a strand error
could still explain the difference, the marker is unknown for both people:

- between two microarray files, when their calls involve more than two alleles,
  or only A and T, or only C and G;
- against a panel, when the call includes an allele the panel doesn't list, or
  the panel SNP is itself A/T or C/G.

`unresolved_allele_sites` reports how many markers this affected.

## Builds and panels

VCF inputs and the panel must declare chr1 of a known build, and panel contig
names and lengths at panel sites must agree with each VCF. A microarray file
must be on the panel's build; its chromosome names are matched for you. Unused header
contigs do not need to agree. Different or unconfirmed builds
are refused; there is no automatic conversion. The panel is an ordinary VCF
with unique biallelic autosomal SNPs, contig lengths, and preferably INFO/AF
allele frequencies. Panel REF must be the reference base, not the major allele.
A present input record whose REF disagrees with the panel makes that site
unknown for both people; `panel_ref_disagreement_sites` reports the count.
This does not check REF against a reference genome at sites absent in both
inputs. Provide the same panel for reproducible comparisons; the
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
density checks. A variants-only input that does not pass those checks is
refused: absent sites cannot be treated as reference. Use an all-sites VCF or
a variants-only VCF with an AF panel; AF alone is not enough to pass the
whole-genome checks. All-sites inputs may use a panel without AF, and their
absent records stay unknown. Explicit no-calls are never inferred reference.

gVCFs are not supported: reference and no-call blocks need separate
qualification. cFASTA, BAM and CRAM inputs are not supported yet. The command
makes no relationship estimate. Original Chromato data and source-dependent
parity tests are left out while their attribution question
([#2172, YSEQ licences and data](https://github.com/WGSExtract/wgsextract-cli/issues/2172))
is open.

Sites are grouped into physical blocks aligned to chromosome base 1. A hard
unshared block takes precedence over a hard shared block. Soft blocks between
hard anchors are assigned by the binomial likelihood of their opposite
homozygote counts, allowing one transition between anchors. At the chromosome
edges the outside state is unshared; without anchors all evidence stays
unshared. Equal likelihoods choose the earliest transition deterministically.
Unknown-only blocks stay unknown even when between anchors. Physical gaps
between jointly called sites longer than the maximum split the analysis before
anchor assignment. `--max-gap` must be at least `--block-size` so gap splits
cannot reuse a called block. Runs of shared blocks form half-identical segments (full
matches count too), with block-aligned, 1-based inclusive endpoints clipped to
the chromosome length. Segment SNP counts include all jointly called SNPs,
including tolerated mismatches. Unknown blocks may lie inside a segment, but
cannot extend its endpoints or bypass the maximum called-site gap.

## Lengths in cM

`length_cm` spreads each chromosome's sex-averaged genetic length evenly over
its bases (`cm_model` is `linear`). Real recombination is uneven, so a
segment's true length can differ noticeably, most of all near chromosome ends
and centromeres. Treat it as an estimate, and don't compare it closely with a
testing company's figure. Genetic maps are follow-up work in
[#2162, genetic-map cM](https://github.com/WGSExtract/wgsextract-cli/issues/2162).

Segments are kept by physical length unless you give `--min-cm`, which then
replaces the 6 Mb default. Give both to require both.

## Thresholds

These are explicit thresholds, not a calibrated conversion. Tuning options are
listed by `qc segments --help-all`.

| Flag | Default | Reason |
| --- | --- | --- |
| `--min-snps` | 100 | Chromato's described default; require jointly called SNPs as well as length. |
| `--min-mb` | 6; none with `--min-cm` | Added here as a physical minimum; does not mean Chromato's 6 cM. |
| `--min-cm` | none | Minimum linear cM estimate. |
| `--block-size` | 100000 bases; set from marker density with a microarray file | Chromato's described default comparison scale. |
| `--max-gap` | 500000 bases, or the block size if larger | Added here to avoid joining long uncalled stretches. |
| `--hard-match-snps` | 100; 30 that vary within the pair with a microarray file | Chromato's described default matching evidence for an anchor. |
| `--hard-mismatch-snps` | 2 | Added here so a single opposite homozygote cannot make a hard unshared block. |
| `--hard-mismatch-rate` | 0.03 | Chromato's described default hard-block mismatch fraction. |
| `--shared-mismatch-rate` | 0.01 | Chromato's described default shared-state binomial expectation. |
| `--unshared-mismatch-rate` | 0.12 | Chromato's described default unshared-state binomial expectation. |

Source: [Chromato's method description](https://github.com/hprovyn/chromato#readme).
These describe the method, not copied constants or a claim of output parity.

A shared anchor needs 100 matching SNPs in one block, which a 100 kb block
holds only at about one site per kb. For a sparse VCF panel, set `--block-size`
or `--hard-match-snps` yourself.

### With a microarray file

Many microarray markers are nearly the same in everyone, so two unrelated
people match at them anyway. When either input is a microarray file, a marker
where both people are homozygous for the same allele still counts as a full
match in the totals, but not as evidence of sharing (`uninformative_matches`).
A shared anchor then needs 30 matching SNPs that vary within the pair.

The block size is the smallest multiple of 100 kb at which a typical block
holds that many heterozygous calls per person, up to 2 Mb (or `--max-gap`, if
given). Files with too few shared markers for that are refused, because a
report of no segments would be misleading. Lowering `--hard-match-snps` or
setting `--block-size` accepts weaker evidence and produces more chance
matches. Inputs with no called SNP in common are refused at any block size.

These settings were tuned on public
[GIAB](https://www.nist.gov/programs-projects/genome-bottle) v4.2.1 GRCh37
genotypes, written out at the marker positions of 23andMe v4, 23andMe v5 and
AncestryDNA v2 files. They are not independent test results:

| Pair | Blocks | Segments kept |
| --- | --- | --- |
| Parent and child (HG002 with HG003, HG002 with HG004) | 0.6–1.8 Mb | 39–45, totalling 2,656–2,682 Mb of the 2,881 Mb of autosomes; gaps such as centromeres account for most of the rest |
| Unrelated (HG003 with HG004, HG006 with HG007, HG003 with HG006, HG004 with HG007) | 0.6–1.9 Mb | None, except for HG006 with HG007: about 10 Mb of chromosome 3 on every combination, and at most one other of 6 to 7 Mb |

Without the varying-marker rule, HG003 and HG004 appeared to share 92 Mb
(about 108 cM) on 23andMe v5 markers. Segments of 6 to 8 Mb can still be
chance matches, especially between files from different vendors. Raise
`--min-mb` or `--min-cm` for a stricter comparison.

### Precision

Segment ends are only as precise as the blocks: they fall on block edges,
usually within one or two blocks of the true end. `--min-snps`, `--min-mb` and
`--min-cm` separately filter finished segments.

## Outputs and totals

Results go to a separate `segments_*` run folder inside the chosen output
folder, or `WGSEv6/` beside the first input. Reruns do not overwrite lab inputs
or earlier comparisons. Standard `--json` and `--result-card` options apply.

- `segments.tsv`: chromosome, start, end, length_mb, full, half, mismatch,
  length_cm.
- `blocks.tsv.gz`: block coordinates, full/half/mismatch/unknown counts,
  first/last jointly called site, assigned state and uninformative matches.
  Empty panel blocks are not emitted. Unknown-only blocks remain visible.
- `summary.json`: the exact sums of segment rows in `segment_total_mb` and
  `segment_total_cm`, the `build` and autosome lengths in `chromosome_lengths`,
  call totals over the compared sites, each VCF's `filled`, `variants_only` and
  `ratio`, each microarray file's build and its evidence, uninformative match,
  panel REF disagreement and unresolved allele counts, the block size used,
  threshold settings and a separately labelled figure.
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
