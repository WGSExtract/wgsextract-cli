# Chromosome painting and the 58-region view: options and recommendation

Issue #2353 (painting) and #2355 (regions v2). Written against #2488, where the
table and card show v2's 58 regions and `--paint` keeps v1's 37
(`PAINTING_REGIONS_*` in `core/ancestry_reference.py`). This page asks how
painting could use the 58-region view, and whether WGS Extract should ship
only v2 and drop v1. It is a recommendation, not an implementation.

## Answer in brief

1. **Painting at v2's 14,844 sites does not work.** On real held-out
   haplotypes, continental painting of whole genomes drops from 66–95% to
   52–76% of the genome right on cross-continent mixtures. The share of the
   painted length that is confident drops from 5–94% to 1–7%.
2. **Painting at region level does not work even with v1.** At v1's 182k
   sites, 37-region painting gets the right pair of regions on 9–56% of the
   genome, with essentially none of it confident (0–3%). The limit is how
   similar neighbouring regions are, not the number of sites: 216k denser
   sites give the same result. v2's 21 added regions are packed more tightly
   still. So no site set WGS Extract can ship paints the 58 regions, and the
   37 don't paint either.
3. **So painting needs continental frequencies at dense sites, not region
   columns.** Its useful view is the seven gnomAD continental groups. Those
   come from the same gnomAD HGDP+1KG training samples as v1. They can live in
   the painting file itself, at the base sites and the chip sites, so painting
   no longer needs v1's regions file.
4. **Drop v1's regions file: yes, once a new painting file replaces it.** It
   then has no job left: the table uses v2, and painting uses its own file.
   The base reference, `wgsextract-ancestry-hgdp1kg-v1.npz` (K=7, K=12, PCA,
   pinned by polygenic scores), is a different file and stays.
5. **Building a 58-region painting reference is possible but not worth it.**
   The AADR Human Origins sites cover 216,169 of the chip reference's 1.48M
   sites. A 58-column file at those sites can be built, but it would buy
   region-level painting that the measurements show doesn't resolve. It would
   also cut a chip's painting sites from 380k–534k to 51k–115k.

The `--paint regions` choice is the owner's decision; see "Decisions for the
owner" below.

## How the measurements were made

Synthetic admixed whole genomes were built from **real phased haplotypes of
held-out samples**: the seeded tenth of every 1000 Genomes population that
`build.split_samples` keeps out of all reference training. That is 202
non-admixed samples, from gnomAD's SHAPEIT5 phased HGDP+1KG release.

- Each chromosome copy is a mosaic of tracts. Tract lengths follow one pulse
  of admixture 8 generations ago (1.2 cM/Mb, as `core/painting.py` assumes).
  Each tract copies one haplotype of a random held-out sample from the
  tract's source population.
- The genotype at each site is the sum of the two copies. It goes in as hard
  calls (`ancestry.hard_call_likelihoods`), and the sample's prior shares come
  from `ancestry.project`, as in the product.
- Each genome was painted with the shipped `core/painting.paint` against each
  frequency set below. Tempering is 0.25 at chip-reference sites, as shipped,
  and 1 elsewhere.
- Nine scenarios × 2 replicates were painted. Accuracy is length-weighted:
  the share of the genome where the painted unordered pair of groups equals
  the true one. "Confident" is the share of painted length at posterior
  ≥ 0.9, the product's own measure.

Frequency sets compared (whole genome):

| set | sites | frequencies |
|---|---|---|
| v2 sites | 14,457 of v2's 14,844 (held-out data at the rest are missing) | v2's 58 regions, or v1's 37 at the same rows |
| v1 base sites | 182,652 of 187,417 | v1's 37 regions (today's whole-genome painting) |
| HO ∩ chip reference | 216,169 | v1's 37 regions from the chip reference; the sites a v2 painting reference could use |

"cont" rows paint the seven continental groups. Each group is the
sample-weighted mean of its regions, as `_painting.continental_groups` makes
it.

Scripts and raw results are kept outside the repository, under
`D:\DNA\ancestry-build\painting-v2-probe\`: `wgs2-*.json`, `chip3.json` and
`coverage.json`.

## Measurement 1: whole genomes, continental painting

Share of the genome painted with the right pair of continental groups:

| mixture | v2 sites (14.5k) | v1 base sites (182k) | HO ∩ chip ref (216k) |
|---|---|---|---|
| British + Nigerian (GBR+YRI) | 0.76 | **0.95** | 0.91 |
| Italian + Northern Han (TSI+CHB) | 0.67 | **0.86** | 0.84 |
| Iberian + Punjabi (IBS+PJL) | 0.52 | **0.66** | 0.66 |
| Western European + Nigerian + Northern Han | 0.60 | **0.92** | 0.87 |

Share of painted length at posterior ≥ 0.9:

| mixture | v2 sites | v1 base sites | HO ∩ chip ref |
|---|---|---|---|
| GBR+YRI | 0.07 | **0.94** | 0.80 |
| TSI+CHB | 0.01 | **0.61** | 0.28 |
| IBS+PJL | 0.02 | 0.05 | 0.01 |
| CEU+YRI+CHB | 0.02 | **0.87** | 0.54 |

At v2's sites the karyogram would be almost entirely faded, and wrong across
a quarter to a half of the genome. Painting at a set this sparse is weaker
than painting a consumer chip at the base sites. The #2356 validation measured
that case at 0.81–0.83 accuracy and 19–25% confident on 23–24k sites
(`D:\DNA\ancestry-build\validate\validation.json`).

European + Central/South Asian stays hard at every site set: 0.66, with
almost nothing confident. That matches #2356's chip validation, 0.65–0.77.
These are close continental groups, and that limits painting, not the
number of sites.

## Measurement 2: whole genomes, region-level painting

Share of the genome painted with the right pair of **regions**:

| mixture (true regions) | v2-58 at v2 sites | v1-37 at v2 sites | v1-37 at base sites | v1-37 at HO ∩ chip |
|---|---|---|---|---|
| GBR+YRI (British and Irish + Nigerian) | 0.28 | 0.29 | 0.37 | 0.42 |
| TSI+CHB (Italian + Northern Han) | 0.12 | 0.13 | 0.28 | 0.27 |
| IBS+PJL (Iberian + Punjabi and Sindhi) | 0.07 | 0.07 | 0.09 | 0.18 |
| CEU+YRI+CHB | 0.09 | 0.10 | 0.37 | 0.40 |
| GBR+TSI (British and Irish + Italian) | 0.01 | 0.01 | 0.09 | 0.07 |
| FIN+IBS (Finnish + Iberian) | 0.39 | 0.37 | 0.24 | 0.27 |
| CHB+JPT (Northern Han + Japanese) | 0.32 | 0.33 | 0.45 | 0.43 |
| YRI+LWK (Nigerian + East African Bantu-speaking) | 0.41 | 0.41 | 0.50 | 0.56 |
| GIH+BEB (Gujarati + Bengali) | 0.03 | 0.03 | 0.12 | 0.17 |

The confident share is 0.00–0.03 in every cell. The painter also breaks
within-continent mixtures into far too many segments: 1,000–1,800 painted
against about 280 true at the base sites. It flickers between neighbouring
regions.

What this means:

- **`--paint regions` in today's product is already unreliable**, at all 37
  regions and at every site set, including the 1.48M-site chip reference for
  chips (Measurement 3). This was true before v2 and isn't caused by it. #2356
  validated painting at the continental level only.
- **Region-level painting of v2's 58 regions isn't reachable** by building a
  better site set. More sites and LD-aware tempering (HO ∩ chip) don't move
  the region columns apart. This is the same collinearity
  `ancestry-regions-v2-validation.md` found for the Baltic and Central European
  candidates at 410k sites.
- The 21 AADR-derived regions can't be tested this way, because the AADR has
  no phased held-out haplotypes. They are at least as close to their
  neighbours as v1's regions are: leave-one-out scores of 0.52–1.00 on whole
  genomes, against v1's published 0.82 mean. So they would paint no better.
- Continental painting of a within-continent mixture is trivially right
  (1.00), because both copies belong to the same group. That is the honest
  output for, say, a British × Italian genome: "European" on both copies.

## Measurement 3: what a chip would get

Sites a v2 painting reference could offer each kit. Coverage is computed on
GRCh37 from the shipped chip templates and AADR v66.p1 HO `.snp`:

| kit | today's chip reference | HO ∩ chip reference | base sites | v2 sites |
|---|---|---|---|---|
| 23andMe V4 | 460,549 | 104,747 | 24,972 | 5,807 |
| Ancestry V2cd | 489,060 | 115,237 | 37,434 | 7,675 |
| FTDNA V4 | 534,113 | 95,320 | 34,228 | 6,473 |
| MyHeritage V3 | 379,687 | 51,108 | 24,004 | 4,147 |

The HO panel holds 579,720 autosomal sites. 216,169 of them are in the
chip reference, and 14,844 are in the base reference (v2's site set).

Continental painting of 23andMe V4 genotypes (the same held-out mosaics,
restricted to the kit's sites), share of the genome right / confident:

| mixture | today's chip reference (460,549) | HO ∩ chip reference (104,747) | base sites (24,271) |
|---|---|---|---|
| GBR+YRI | **0.95 / 0.91** | 0.87 / 0.62 | 0.83 / 0.19 |
| TSI+CHB | 0.77 / **0.20** | 0.79 / 0.09 | 0.67 / 0.03 |
| IBS+PJL | 0.61 / 0.00 | 0.67 / 0.00 | 0.60 / 0.00 |
| GBR+TSI (within Europe) | 0.92 / 0.38 | 0.98 / 0.61 | 1.00 / 0.26 |
| CHB+JPT (within East Asia) | 1.00 / 1.00 | 1.00 / 1.00 | 1.00 / 1.00 |

The same kit at 37-region level gets 0.11–0.49 of the genome right, with
0.00–0.05 confident, at every site set, including today's chip reference.

So a 58-column painting file at HO sites would make the clearest chip case
worse, 0.87 / 0.62 against 0.95 / 0.91 for European + African. It would buy
region columns that don't paint. It is no better on the hard cases. (Five
scenarios × 2 replicates; the within-Europe differences are noise around
"European on both copies".)

## Options

| | option | verdict |
|---|---|---|
| A | **Interim (#2488):** paint v1's 37, report v2's 58 | Works; two regions files (v1 10.8 MB + v2 1.5 MB); the karyogram's region names don't match the table's |
| B | Paint at v2's 14,844 sites | **Rejected:** Measurement 1 |
| C | New 58-region painting reference at HO sites. v1's 37 columns recomputed from gnomAD's phased haplotypes (`dense.py` with the HO site list); the 21 AADR columns from HO genotypes (`aadr.py`) | Buildable, but region painting doesn't resolve (Measurement 2), and chips regress (Measurement 3). The painting asset would also take on the AADR positive-list rights obligations. **Not recommended.** |
| C′ | As C, with the AADR columns imputed at non-HO chip sites (Beagle or IMPUTE5 against the gnomAD panel) | **Rejected:** the panel has none of the 21 new populations, so the imputed frequencies are pulled toward exactly the neighbours they must be told apart from |
| D | Hybrid: paint continents, then label each continental tract with a v2 region by fitting the 58 regions to the tract's own sites | **Rejected:** a 30 Mb tract holds about 1% of the sites. A whole-genome fit at v2's sites already has own-region 95% intervals of ±0.05 (validation report, Measurement 6). At 1% of the sites the interval is about 10× wider, so no tract can name a region. |
| **E** | **Continental painting from one painting file; drop v1's regions file** | **Recommended** |

## Recommendation (option E)

Painting shows what the data can support: the seven continental groups. The
58-region view stays where it is reliable, as genome-wide shares with
intervals in the table and on the card.

1. **New painting file, `wgsextract-ancestry-painting-hgdp1kg-v2.npz`, in a
   new release `ancestry-painting-2`.** It holds the seven continental groups'
   frequencies, each the sample-weighted mean of its v1 regions, as
   `continental_groups` computes today. The rows are the union of the base
   reference's 187,417 sites and the chip reference's 1.48M sites, flagged so
   each input paints from the same rows as today: base rows for whole genomes
   (untempered), chip rows for chip-density inputs (temper 0.25). It pins the
   base reference's SHA-256, not a regions file. Seven columns instead of 37
   should bring the file from 83 MB to roughly 20 MB (estimated, not
   measured), and whole-genome painting no longer needs a separate regions
   file.
   - Source: gnomAD HGDP+1KG phased haplotypes v2 and the v1 training split,
     both already used, so the rights entry is the existing
     `ancestry-painting-1` one, extended. No AADR data enters painting.
   - Build: `dense.py` gains the base sites in its site list and writes
     continental columns. Its cached per-region counts
     (`work/dense-counts.npz`) already cover the chip sites. The base sites
     need one more `bcftools` pass, which also gives
     `painting.info["base_sha256"]`.
2. **Painting reads only that file.** Remove `PAINTING_REGIONS_*`,
   `install_painting_regions` and `load_painting_regions`, and the
   painting-regions entries in `ref status`, `library_commands`, and the
   `managed_resources` size and verify lists. Then point `_painting.run` at the
   new file for both densities.
3. **Retire v1's regions file in the CLI.** Leave the release asset in
   `ancestry-regions-1` published, because older CLI versions download it by
   URL. `ref ancestry --install` and `--delete` should remove a leftover
   `wgsextract-ancestry-regions-hgdp1kg-v1.npz` and `…painting-hgdp1kg-v1.npz`
   from the library, so `ref status` and the library size stop counting them.
   Keep `ancestry-regions-1` in `rights.json`, since its entry is shared with
   `ancestry-ref-1`. Drop `ancestry-painting-1` from `rights.json` only once
   no supported version downloads it.

## What depends on v1 today (on #2488)

| place | what | change under E |
|---|---|---|
| `core/ancestry_reference.py` | `PAINTING_REGIONS_*`, `install_painting_regions`, `load_painting_regions`; `PAINTING_*` pinned to the v1 regions SHA-256 (`info["regions_sha256"]`) | replace with `PAINTING_*` v2 pinned to the base SHA-256 |
| `commands/ancestry/admixture.py` | loads painting regions; refuses `--paint` without them; records `ancestry_painting_regions_reference` | load the painting file only |
| `commands/ancestry/_painting.py` | `continental_groups(regions, …)` over 37 columns; `--paint regions` | read the 7 columns directly; the `regions` choice per the owner's decision |
| `commands/ref/library_commands.py`, `status.py`, `managed_resources.py` | install, status row, size and verify of the painting regions file | drop the row; add cleanup of the old files |
| `assets/resource_terms/rights.json` | `ancestry-regions-1` (shared entry with `ancestry-ref-1`), `ancestry-painting-1` | add `ancestry-painting-2` to the gnomAD phased-haplotypes entry |
| `docs/ancestry.md` | "Chromosome painting" section names the v1 file, and says the 21 new regions have "no frequencies at the chip sites" | rewrite for one file and continental painting. Also correct that claim: they have frequencies at the 216,169 chip sites the HO panel covers. The reason not to use them is Measurement 2, not missing data. The same claim, "no v2 chip reference can be built", is in `ancestry_reference`'s module docstring. |
| `gui/next/src/guided/ancestry-colours.ts` | region colours for all 58 regions; its comment still says `ancestry-regions-1` | no change needed for painting (the karyogram colours come from `_painting._COLOURS`); fix the comment |
| `gui/next/src/tools/choice-labels.ts` | `continental` and `regions` labels for the painting levels | follow the owner's decision on `--paint regions` |
| `tests/test_ancestry_painting.py`, `test_ancestry_regions.py`, `test_ref_status.py` | painting-regions fixtures | update with the code |
| `scripts/ancestry_reference/dense.py` | requires the v1 regions file to equal `regions.REGIONS` | keep that check (the 37 regions still define the continental groups), add base sites and continental output |

**What users lose.** Nothing they can use reliably. The 37-region painting
was never confident at region level. The 37 regions' genome-wide shares are
all still in v2's table, with the same frequencies. They lose the 37-region
fit at 187k sites, whose intervals are 2.55× narrower than at v2's sites
(validation report, Measurement 1); #2488 already gave that up for the table.

**Migration.** Libraries that have the v1 files keep working on older
versions. A new version simply stops reading them, and the cleanup step
removes them. A run with `--paint` and no painting file asks for
`ref ancestry --install` (or `--download`), as today.

## PR staging

1. **This doc** (draft PR, stacked on #2488).
2. **Build PR:** `dense.py` writes the continental, base ∪ chip file; publish
   `ancestry-painting-2`; validation numbers like Measurement 1 in the PR,
   for the new file against today's.
3. **CLI PR:** painting reads only the new file; remove the painting-regions
   code paths; cleanup of the old files; docs, rights and tests; release note.
   It can land any time after #2488 merges and the asset is published.
4. **Owner's choice on `--paint regions`**, in the CLI PR or a follow-up.

## Decisions for the owner

1. **`--paint regions`:** remove it, or keep it labelled experimental? By
   these measurements it is never confident at region level, and it would
   need the 37 columns in the painting file, which keeps it at about 83 MB.
   Recommendation: remove it, and paint continental only.
2. **An intermediate level** (for example north-west/south European,
   west/east African) could paint better than regions. That would need its
   own measurement with these scripts before it is offered. Recommendation:
   not now.
3. **Go-ahead for the rebuild and the new release asset.** It needs the
   gnomAD phased BCFs already under `D:\DNA\ancestry-build\phased\`, and one
   `bcftools` pass in WSL.
