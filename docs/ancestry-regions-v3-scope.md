# Ancestral Roots regions v3 — scope, pilot result and recommendation

Branch `claude/ancestry-v3-panel-scope-936ce4`. A scoping study, not a build.
Nothing in `scripts/ancestry_reference/`, the shipped pins or
`src/wgsextract_cli/core/ancestry_reference.py` is changed by it.

The v2 documents this one links to (`ancestry-regions-v2-validation.md` and
`ancestry-regions-sources.md`) and the `aadr.py` builder it quotes are on
branch `claude/ancestry-bigger-panel-97f522`, not yet on `main`, so those links
resolve once that work lands.

## The question

[v2](ancestry-regions-v2-validation.md) serves 58 regions over the **14,844
sites** the base reference and the AADR Human Origins array share — 7.9% of the
base panel. Fourteen candidate regions were dropped for failing leave-one-out,
and two of them, Baltic and Central European, were recorded as genuine losses
rather than duplicates or admixed populations. The hypothesis v3 would rest on
is that **the 14,844-site intersection, not the biology, is what makes them
unidentifiable**, so decoupling the regional panel's sites from the base
reference's would recover them.

The pilot below tests that hypothesis directly. It fails.

## Recommendation: do not build v3

The measured reason is in one table (§1): at 7x and 28x v2's site count, the
four target regions' own-region-largest score does not move. The constraint is
that these populations are not distinct from their neighbours, which is what
the earlier diagnostic work already indicated (a region's score correlates
+0.36 with its sample count and far more strongly with its distance from its
nearest neighbour).

Everything else measured here is consistent with stopping:

- The only path to v1's 37 region columns at sites outside the base panel runs
  through gnomAD's full HGDP+1KG callset, **1.1–3.3 TB** depending on format
  (§2). gnomAD publishes no intermediate: its only other HGDP+1KG genotype
  release is the same LD-pruned ~199k sites the base panel came from, and the
  base panel's 187,386 autosomal sites are a strict subset of it.
- There is one real, independently measured benefit — microarray inputs would
  go from 4,100–7,700 regional sites to **58,000–133,000** (§5) — but it buys
  precision, not regions, and it is gated behind that same terabyte-scale
  rebuild. An array-only panel that avoided the rebuild would drop five of v1's
  regions outright and thin twelve more, which is a regression, not a release.
- The asset grows from 1.5 MB to **46–62 MB** (§3), and nothing in the CLI
  deletes the superseded regional file when the pin moves (§6).

So the honest conclusion is that v2 is the right panel for this data, and that
Scandinavia, the Baltics, central Europe and the East Slavic area are a limit
of the populations themselves at this kind of reference, not of the file. That
belongs in the documentation as a statement, not as an open gap.

## 1. The pilot

### What it is

A Europe-only supervised panel of 14 regions over 562 AADR Human Origins
present-day individuals the licence register clears — every one array data, so
no gnomAD rebuild and no v1 columns were needed. Four of the regions are the
candidates v2 dropped; the rest are the AADR's own array copies of the v1
regions they lost their share to, plus their close European neighbours.

| region | AADR groups | n | in v2 |
|---|---|---|---|
| Baltic | Lithuanian, Estonian | 20 | dropped |
| Scandinavian and Icelandic | Norwegian, Icelandic | 23 | dropped |
| Central European | Czech, Hungarian | 30 | dropped |
| East Slavic | Belarusian, Ukrainian, Ukrainian_North | 31 | dropped |
| British and Irish | English, Orcadian, Scottish | 27 | v1 (whole genome) |
| Western European | French | 60 | v1 (whole genome) |
| Eastern European | Russian | 71 | v1 (whole genome) |
| Finnic | Finnish, Karelian, Veps | 31 | v1's Finnish |
| Italian | Italian_North, _Central, _South | 75 | v1 (whole genome) |
| Iberian | Spanish, Spanish_North | 58 | v1's Iberian |
| Sardinian | Sardinian | 27 | v1 (whole genome) |
| Basque | Basque | 29 | v1 (whole genome) |
| Volga Uralic | Mordovian | 32 | v2 |
| Balkan and Aegean | Bulgarian, Greek, Croatian, Croatian_Serb, Albanian | 48 | v2 |

Measurement: v2's leave-one-out, unchanged. Each of up to 24 individuals a
region is left out, its region's column rebuilt from the rest, and the
individual fitted against the whole panel with
`wgsextract_cli.core.ancestry.project`. 331 fits per site set.

Site sets, all from the same dosage matrix so that nothing but the site count
differs:

| site set | sites |
|---|---|
| shared with the base reference (v2's own set) | 14,844 |
| the same, under the pilot's QC | 13,763 |
| HO autosomal, QC'd, random subsets | 30,000 / 100,000 / 300,000 |
| HO autosomal, QC'd, all | 410,442 |

QC is call rate ≥ 95% and MAF ≥ 1% over the pilot's own individuals: 410,442 of
579,720 autosomal array sites survive.

### Result

Own-region-largest, the measurement that governed v2's region list:

| region | 14,844 | 13,763 QC | 30k | 100k | 300k | 410k | v2's figure |
|---|---|---|---|---|---|---|---|
| **Baltic** | 0.00 | 0.05 | 0.00 | 0.00 | 0.00 | **0.00** | 0.10 |
| **Scandinavian and Icelandic** | 0.26 | 0.35 | 0.52 | 0.35 | 0.48 | **0.43** | 0.00 |
| **Central European** | 0.00 | 0.04 | 0.04 | 0.00 | 0.00 | **0.00** | 0.04 |
| **East Slavic** | 0.00 | 0.00 | 0.00 | 0.00 | 0.00 | **0.00** | 0.04 |
| British and Irish | 0.42 | 0.46 | 0.46 | 0.46 | 0.38 | 0.29 | — |
| Western European | 0.67 | 0.62 | 0.58 | 0.54 | 0.75 | 0.71 | — |
| Eastern European | 0.96 | 0.92 | 1.00 | 1.00 | 1.00 | 1.00 | — |
| Finnic | 0.92 | 0.92 | 0.96 | 0.96 | 0.96 | 0.96 | — |
| Italian | 0.96 | 0.88 | 0.96 | 1.00 | 1.00 | 1.00 | — |
| Iberian | 0.67 | 0.58 | 0.75 | 0.71 | 0.83 | 0.88 | — |
| Sardinian | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | — |
| Basque | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 | — |
| Volga Uralic | 0.12 | 0.29 | 0.38 | 0.42 | 0.42 | 0.38 | 0.86 |
| Balkan and Aegean | 0.42 | 0.38 | 0.33 | 0.29 | 0.21 | 0.33 | 0.52 |
| **overall** | 0.535 | 0.541 | 0.577 | 0.559 | 0.580 | **0.577** | 0.891 |

**Three of the four target regions sit at exactly 0.00 at every site count,
including 410,442.** Not low, not improving slowly — zero. Not one of their
samples takes its own region's largest share, with 28x the sites. Baltic,
Central European and East Slavic are not short of information; their columns
are not distinguishable from Finnic, Eastern European and Western European at
any site count this data can offer.

The fourth, Scandinavian and Icelandic, scores 0.26 / 0.35 / 0.52 / 0.35 /
0.48 / 0.43 across the six site sets. That is noise around ~0.40 on n = 23 —
the highest value is at 30,000 sites and the lowest at 14,844 — not a trend,
and it does not reach the 0.50 threshold v2's region list was decided on. It is
the one place where a decision could go either way on more samples, and site
count is not what would settle it.

The overall figure moves from 0.535 to 0.577, a gain of 0.04 over a 28-fold
increase in sites, and it is not monotone (0.580 at 300k, 0.577 at 410k). The
regions that already worked stay working: Sardinian and Basque hold 1.00
throughout, Eastern European and Italian firm up from 0.96 to 1.00, Iberian
drifts up from 0.67 to 0.88, British and Irish drifts *down* from 0.42 to 0.29.
That spread is what noise at n = 24 looks like, and it is the right scale
against which to read the target regions' flat zeros.

Two sanity checks that the measurement is sound rather than broken. First, the
14,844-site column reproduces v2's own figures for the candidates closely
(Baltic 0.00 against 0.10, Central European 0.00 against 0.04, East Slavic 0.00
against 0.04), which is what it should do, since that column *is* v2's site set
measured the same way. Second, the regions v2 kept score lower here than in v2
(Volga Uralic 0.12–0.42 against 0.86, Balkan and Aegean 0.21–0.42 against 0.52)
— the expected effect of a Europe-only panel, in which every column's nearest
competitors are all present and nothing non-European absorbs share. The pilot
is harsher than v2 in absolute terms and constant across its site sets, which
is exactly the shape a site-count comparison needs.

### What the pilot can and cannot show

It can show this: within one panel, on one platform, with the samples and the
regions held fixed, raising the site count from 14,844 to 410,442 leaves the
four target regions where they were. That is the hypothesis, and it is the
thing the pilot was built to isolate.

It cannot show four things, and none of them rescues the hypothesis:

- **It drops v1's whole-genome columns.** The real v3 would fit against v1's
  37 regions as rebuilt from gnomAD, not against the AADR's array copies of
  five of them. That is why the pilot is not a like-for-like substitute. But
  the direction of the difference favours the pilot: a single-platform panel
  removes the platform mismatch between a candidate's array frequencies and a
  v1 column's whole-genome frequencies, which was one of the two plausible
  explanations for the v2 failure. Removing it did not help either, which rules
  that explanation out as well.
- **It is Europe-only**, so all 14 columns compete against each other with no
  African, Asian or American region to absorb share. That is why the overall
  own-region-largest here (0.54–0.58) is far below v2's 0.89 over its new
  regions. It makes the measurement harsher in absolute terms, but it is
  constant across the site sets, which is what the comparison rests on.
- **Its QC is computed over its own 562 Europeans**, not over all 4,269
  cleared array individuals, so the surviving site count (410,442) is
  indicative rather than final.
- **It does not test interval width.** Fits ran with `bootstrap=0`. More sites
  certainly narrow intervals — v2's Measurement 1 already quantified that in
  the other direction (2.55x wider at 14,463 sites than at 163,366). Narrower
  intervals are a real benefit of more sites; recovering a region is not.

## 2. Can v1's 37 columns be re-derived at arbitrary sites?

Yes in principle, and the sample side is exactly reproducible, but the genotype
side costs terabytes. This is the main cost driver, so the numbers below are
measured against the live bucket rather than assumed.

### The sample side: reproducible exactly

`scripts/ancestry_reference/build.py` already derives the per-population
assignment from public files, all still present in
`gs://gcp-public-data--gnomad/release/3.1/secondary_analyses/hgdp_1kg/`:

| file | bytes | what it fixes |
|---|---|---|
| `metadata_and_qc/gnomad_meta_v1.tsv` | 5,902,492 | `hgdp_tgp_meta.Population` per sample |
| `pca/pca_outliers.txt` | small | the PCA outliers v1 excludes |
| `pca_preprocessing/related_sample_ids.ht/` | small | the relatedness exclusion |
| `f2_fst/hgdp_tgp.fam` | 76,584 | 3,378 post-QC samples, population in the FID field, 78 populations |
| `data_intersection/hgdp_1kg_sample_info.unrelateds.pca_outliers_removed.with_project.tsv` | 57,541 | the same list with project and super-population |

The train/hold-out split is a `numpy.random.default_rng(620)` draw of a tenth
of each 1000 Genomes population plus a forced `HG00096`, so it reproduces
bit-for-bit. Nothing about v1's sample assignment is lost.

### The genotype side: 1.1–3.3 TB, with no smaller release in between

Measured object counts and totals in the bucket:

| release | objects | size |
|---|---|---|
| `secondary_analyses/.../pca_preprocessing/ld_pruned.mt/` | 200,041 | **6.6 GiB** |
| `secondary_analyses/.../f2_fst/hgdp_tgp.{bed,bim,fam}` | 3 | 169 MB |
| `mt/genomes/gnomad.genomes.v3.1.hgdp_1kg_subset.mt/` | 462,705 | **1,092.6 GiB** |
| `mt/genomes/gnomad.genomes.v3.1.hgdp_1kg_subset_dense.mt/` | 466,732 | **2,455.3 GiB** |
| `vcf/genomes/gnomad.genomes.v3.1.hgdp_1kg_subset.chr{1..22}.vcf.bgz` | 22 | **3.30 TiB** |

The decisive measurement is that **both small releases hold the same sites the
base panel came from**. `f2_fst/hgdp_tgp.bim` has 198,949 autosomal variants,
and the base reference's 187,386 autosomal GRCh38 sites are a **strict subset**
of them (overlap 187,386 of 187,386). So the LD-pruned panel is not a sample of
a larger published genotype set that could be re-read at more sites; it is the
largest genotype set gnomAD publishes for this cohort. v1's "Hail export no
longer on hand" is reproducible from `ld_pruned.mt` in hours, but only at v1's
own sites, which is exactly what v3 needs to get past.

Anything larger therefore means reading the full callset. The realistic route
is Hail against `..._dense.mt` from GCS with an indexed row filter, aggregating
`call_stats` per population — the same tool `build.py`'s `export` step already
uses, in the Pixi environment at `scripts/ancestry_reference/pixi.toml`. Costs:

- **Egress is free**: `gcp-public-data--gnomad` is a Google Public Dataset and
  is not requester-pays, so there is no cloud bill, only bandwidth and time.
- **Bytes actually read: not measured, and the main open risk.** 580k of ~759M
  rows is 0.08%, but the dense MT's entry data is stored per partition and a
  genome-wide site list touches essentially every partition. Depending on how
  well Hail's index prunes within a partition this is somewhere between ~2%
  and ~20% of 2.4 TiB, i.e. **50–500 GB transferred**. On a 200 Mbit link that
  is 6–60 hours. A single partition-level measurement (read one partition's
  worth of loci and record the bytes) would collapse that range and should be
  the first step if this is ever revisited.
- **Compute**: ~10 GB RAM as `build.py` already documents, plus local scratch
  for Hail spill; the aggregation itself is trivial next to the read.
- **Platform**: Hail does not run on Windows. This step belongs in one of the
  WSL distros or on a Linux host.
- **Verification available**: re-derived columns can be checked against v1's
  published frequencies at the 14,844 shared sites. Any mismatch there means
  the sample QC was not reproduced, and that check is cheap.

## 3. What site set, and what it costs to ship

| candidate set | sites | measured how |
|---|---|---|
| base panel (GRCh37 rows) | 186,275 | the base npz |
| v2's regional set | 14,844 | base ∩ HO, position and alleles |
| HO autosomal, all | 579,720 | `v66.p1_HO.aadr.patch.PUB.snp` |
| HO autosomal, QC'd | 410,442 | call rate ≥ 95%, MAF ≥ 1% (pilot samples) |
| HO ∪ base panel | 751,151 | the union, GRCh37 |

Asset size, measured by writing real `np.savez_compressed` files whose P values
are drawn from v2's own matrix so the entropy is realistic:

| sites | 58 regions, with coordinates for 3 builds | base-row index only |
|---|---|---|
| 14,844 (v2) | 1.33 MB | 1.20 MB (shipped: 1.51 MB) |
| 150,000 | 12.70 MB | 11.40 MB |
| 300,000 | 24.50 MB | 21.90 MB |
| 579,720 | **45.85 MB** | 40.83 MB |
| 751,151 | **62.13 MB** | 55.63 MB |

A v3 whose sites are not a subset of the base panel cannot use a base-row
index, so the left column is the one that applies: **30x to 41x v2's download**
for the full HO set. At a 150k LD-pruned subset it is 12.7 MB, which would be
the sane choice — the HO set is not LD-pruned (median spacing ~5 kb), and the
projection treats sites as independent, so most of those 580k sites carry
little new information. Measuring the LD-pruned count properly needs plink2
over the HO genotypes and was not done here, since the pilot removed the reason
to care.

## 4. Code changes, and keeping the base reference byte-identical

The base reference stays byte-identical on every route considered, and
`src/wgsextract_cli/commands/health/pgs.py:360` keeps passing: it compares a
PGS reference's recorded `ancestry_reference_sha256` against
`ancestry_reference.SHA256`, and neither moves. **Nothing in v3 forces a base
reference change.** That is the one unambiguously good answer here.

What does have to change:

- **The genotyping contract.** `Genotypes.rows` indexes the base reference
  throughout `commands/ancestry/admixture.py`, and `RegionalReference.select`
  intersects the regional file's `rows` with it. A v3 site list that is not a
  subset of the base panel breaks that: the regional file must carry its own
  coordinates on GRCh38, GRCh37 and CHM13, as the base npz does, and the
  regional fit must get its own row index and likelihood vector.
- **Liftover already exists.** The HO `.snp` file is GRCh37; `build.py` already
  pulls `hg38ToHg19` and `hg38ToHs1` chains and checks alleles against three
  FASTAs, and `core/microarray/aadr.py` and `core/microarray/targets.py`
  already carry an hg19→hg38 chain and `pyliftover`. A GRCh37→GRCh38→CHM13 pass
  over 580k sites with FASTA allele checks is a day's work, not a new
  capability.
- **Alignment inputs get roughly 4x slower, and this is the user-visible
  cost.** `_alignment_genotypes` writes one `bcftools mpileup -R` target list
  per contig from `reference.sites(build)`. Two site lists means one pileup
  over their union: 751,151 positions against today's 186,275. At 30x the sites
  are already far enough apart (median ~16 kb today, ~4 kb at the union) that
  each one costs its own container seek, so the cost is close to linear in
  sites. `docs/ancestry.md` records about 20 minutes for a 30x CRAM with 2
  threads; the union would make that **roughly 80 minutes**. This is an
  estimate from the code's structure and the documented baseline, not a
  measurement — measuring it would mean running a pileup over somebody's real
  genome, which was out of scope here. If v3 were ever built, the regional
  view's extra sites should be behind an opt-in flag so the default run does
  not quadruple.
- **VCF and microarray inputs are nearly free.** `vcf_genotypes` passes a
  `bcftools query -T` list, and a VCF run is about 2 minutes today;
  `_microarray_genotypes` intersects the raw file's markers with the site list
  in memory.
- **Plumbing**: a new npz schema and `RegionalReference`, new `REGIONS_NAME` /
  `REGIONS_URL` / `REGIONS_SHA256`, a `resource_terms/rights.json` record,
  `ref ancestry` status and install, the server download lists in
  `server/analysis_downloads.py` and `server/reference_resources.py`, and
  tests.

## 5. Microarray inputs: the one real benefit, and why it is not enough

Measured from the shipped template marker lists on GRCh37 — which is the right
build here, since both the templates (`# Human reference assembly build 37`)
and the AADR HO `.snp` file are GRCh37, so this is a direct position
intersection with no liftover in the path.

| chip | autosomal markers | base panel | v2 regional (14,844) | HO autosomal (579,720) | HO ∪ base (751,151) |
|---|---|---|---|---|---|
| 23andMe V4 | 587,194 | 24,972 (13.4%) | 5,807 (39.1%) | **116,614** (20.1%) | 135,779 (18.1%) |
| Ancestry V2cd | 670,180 | 37,434 (20.1%) | 7,675 (51.7%) | **132,786** (22.9%) | 162,545 (21.6%) |
| FTDNA V4 | 727,399 | 34,228 (18.4%) | 6,473 (43.6%) | **107,020** (18.5%) | 134,775 (17.9%) |
| MyHeritage V3 | 560,853 | 24,004 (12.9%) | 4,147 (27.9%) | **57,592** (9.9%) | 77,449 (10.3%) |

This is a 14x–20x increase, and it clears the `WARN_SITES` threshold of 10,000
that every chip currently falls under, so a chip's regional view would stop
being flagged as wide-intervalled. It is the strongest argument in favour of a
larger site set, and it has nothing to do with the European regions.

It still does not justify the work:

- It buys **interval width, not regions**. The same 58 regions are reported,
  and v2 already reports them with a warning that says what to do.
- It is gated behind §2's terabyte rebuild, because v1's 37 columns do not
  exist at those sites. There is no cheap version of this benefit.
- The one route that avoids the rebuild — build every region from the AADR
  array at the HO site set — loses coverage v2 deliberately kept: v2's
  Measurement 2 records that 12 of v1's 37 regions fall under ten array
  individuals, and that Sierra Leonean, Gujarati, South Indian, Bengali and
  Melanesian have no array equivalent at all. Dropping or thinning seventeen
  established regions to narrow a chip's intervals is a bad trade.

## 6. Shipping, if it were ever built

The regional asset is versioned by filename
(`wgsextract-ancestry-regions-v2.npz`), and `regions_path()` is that filename,
so a v3 pin does not fail an installed v2 against its hash: `load_regions`
finds no file at the new name and downloads. A user on v2 therefore pays one
**46–62 MB** download on the next `ancestry admixture` or
`ref ancestry --install`, where v2 cost 1.5 MB.

Two things to fix at the same time, both already true of the v1→v2 bump:

- **Nothing deletes the superseded file.** `install_regions` writes the new
  name and no code path removes the old one, so a library that has seen v1 and
  v2 already holds 12.3 MB of dead weight; adding a 46 MB v3 would make that
  about 58 MB. `ref ancestry --delete` and
  `commands/ref/managed_resources.py` only know the current `REGIONS_NAME`.
- **Status under-reports.** `_ancestry_status` reports `regions.installed` for
  the current name only, so a user with v2 installed and v3 pinned is told the
  regional view is not installed, with no indication that a superseded copy is
  on disk.

Neither blocks a release; both should be handled in whichever release next
moves the pin.

## Effort estimate, if the decision were reversed

Dominated by §2, and the first number is the one with real variance.

| phase | work | elapsed |
|---|---|---|
| measure the Hail read cost on one partition | 0.5 day | hours |
| re-derive v1's 37 columns from the dense MT | 2–4 days | **1–5 days of transfer and compute, 50–500 GB** |
| verify them against v1's published values at the shared sites | 0.5 day | hours |
| liftover of the HO sites to GRCh38 and CHM13, allele checks | 1 day | hours |
| build v3 and choose the site set (LD pruning, QC) | 1–2 days | hours |
| code: second site list through three input paths, npz schema, plumbing, tests | 3–5 days | — |
| validation to v2's standard: leave-one-out, held-out SGDP, chips | 2 days | a day of compute |
| release asset, docs, PR | 1 day | — |

**Roughly 11–16 working days plus 1–5 days of unattended transfer**, with the
transfer the single point that could fail outright and need a different
approach. For a measured return of: the same 58 regions, narrower intervals,
and a 30x larger download.

## Licence position

Nothing here needs a new data source. The pilot used only the AADR Human
Origins individuals the existing positive list in
[ancestry-regions-sources.md](ancestry-regions-sources.md) clears, enforced by
`aadr.eligible`, with the SGDP per-individual access gate applied (the pilot
calls `aadr.sgdp_gate` through `eligible`, unmodified). The gnomAD HGDP+1KG
release is CC0 1.0 and already covered by v1's record. No study was added to
the positive list, and no new evidence was needed.

## Where the evidence is

Pilot code and logs are outside the repository, since they build nothing that
ships:

- `D:/DNA/ancestry-build/work/v3-pilot/pilot.json` — the panel, the QC, and
  every per-region figure in §1.
- `D:/DNA/ancestry-build/work/v3-pilot/chips.json` — §5.
- `D:/DNA/ancestry-build/work/v3-pilot/gnomad-f2/` — the bucket's `.bim`,
  `.fam` and sample-info files §2's subset check rests on.
