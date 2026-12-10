# Ancestral Roots regions v2 — build and validation report

Issue #2355. Branch `claude/ancestry-bigger-panel-97f522`. Published as release
`ancestry-regions-2`.

Artifact: `wgsextract-ancestry-regions-v2.npz`, **58 regions × 14,844 sites**,
1,511,295 bytes,
sha256 `b5ff4f846f072385e4a5001387fbcb930a5f3be7b406d5834d315cbb2967507e`.

## What changed and why

v1 has 37 regions over the base reference's 187,417 sites, all from HGDP and
the 1000 Genomes. It has no samples from the Balkans, Iran, the Caucasus,
Arabia, the Horn of Africa, Siberia, Tibet or most of Southeast Asia, so those
regions cannot exist in it at all.

v2 keeps all 37 with their published frequencies and adds 21 built from the
AADR Human Origins present-day samples, over 3,819 training individuals. The
two panels share 14,844 sites (7.9% of the base panel), so the file carries its
own row index into the base reference rather than matching it row for row.

The base reference is untouched, so `health/pgs.py`, which pins its hash, is
unaffected.

## Source rights

The decisive finding of the licence pass is that the AADR's CC0 label clears
nothing on its own. Beyond the 161 Jacobs et al. 2019 individuals the AADR
withdrew in `.p1`, v66.p1 still redistributes 103 Brielle et al. 2023
individuals whose own source record forbids posting the data publicly, and 7
SGDP individuals the SGDP sample table gates behind a signed letter. The panel
is therefore curated against a positive list, recorded with its evidence in
`ancestry-regions-sources.md`.

4,643 of 8,474 present-day individuals survive; restricted to one platform
(Human Origins array, which is what every genuinely new population is), 4,269
individuals across 151 labels with at least ten unrelated individuals.

## Measurement 1: does the smaller site set cost accuracy?

No, in which region wins. 151 held-out SGDP genomes fitted against v1's 37
regions, at the full site set and at the shared subset:

| site set | sites | own-region-top | own-continent | mean own-region share |
|---|---|---|---|---|
| SGDP-covered | 163,366 | 99.3% | 100% | 0.94 |
| shared with the array panel | 14,463 | **100.0%** | 100% | 0.92 |

The cost is in the interval, not the point estimate: the own-region 95%
interval widens from 0.034 to 0.086, a factor of **2.55**.

This measurement is the reason the shared-site approach was chosen, but note
what it does *not* establish — it used v1's 37 well-separated regions. It does
not generalise to regions packed closely against each other, and Measurement 5
is where that limit shows up.

## Measurement 2: is it safe to mix platforms in one matrix?

v2 puts v1's whole-genome frequencies and the array's in one P matrix, and a
mixture fit compares columns against each other, so a systematic offset
between platforms would bias every new region. Sixteen v1 regions are
populations the AADR also carries as array data, which makes the offset
directly measurable — same population, same sites, different platform and
pipeline:

| | value |
|---|---|
| median correlation | **0.9958** (min 0.9821, Northeast Caucasian) |
| **mean bias** | **+0.0001** |
| mean absolute difference | 0.0209 |

No systematic offset. The absolute difference is consistent with finite-sample
noise at n = 20–30 and partly reflects that the two panels hold overlapping
but not identical individuals. A positive correlation also confirms the allele
orientation convention; a wrong one would give r ≈ −1.

An alternative was to rebuild every region from the array panel, for one
platform throughout. Rejected because it loses coverage: 12 of v1's 37 regions
fall under ten individuals on array data, and Sierra Leonean, Gujarati, South
Indian, Bengali and Melanesian have no array equivalent at all.

## Measurement 3: what a consumer chip leaves

The regional panel is array-ascertained, so chips cover a higher fraction of it
than of the base panel (GRCh37 coordinates, shipped template marker lists):

| chip | markers | base panel | regional panel |
|---|---|---|---|
| 23andMe V4 | 587,194 | 24,972 (13.4%) | 5,807 (39.1%) |
| Ancestry V2cd | 699,468 | 37,434 (20.1%) | 7,675 (51.7%) |
| FTDNA V4 | 727,399 | 34,228 (18.4%) | 6,473 (43.6%) |
| MyHeritage V3 | 560,853 | 24,004 (12.9%) | 4,147 (27.9%) |

4,100–7,700 regional sites: above `MIN_SITES` (2,000), below `WARN_SITES`
(10,000). So a chip still gets the regional view, flagged as having wide
intervals. **The separate "serve the coarse view to microarray inputs"
mechanism the plan assumed is unnecessary** — the view degrades gracefully and
the existing warning already says what to do. A real export with no-calls
lands slightly lower than these template counts.

## Measurement 4: how many regions does the data support?

Far fewer than the panel can name, and finding out took three rounds. Each
round built a panel, measured it, and dropped what could not identify itself.

| round | new regions | total | own-region-largest, new regions |
|---|---|---|---|
| 1 | 41 | 78 | six regions unidentifiable, all historically admixed |
| 2 | 35 | 72 | 65.3% |
| 3 | 25 | 62 | 79.4% |
| **final** | **21** | **58** | **89.1%** |

Round 1 rejected Greek, Tajik, Central Asian Turkic (Kazakh, Karakalpak,
Uzbek, Kyrgyz), Volga Turkic (Bashkir, the Volga Tatars, Chuvash) and Turkic
North Caucasian (Nogai) — every one a historically admixed population, which
breaks the panel's own rule that a region must stand for one ancestry, the
same rule that already excludes Hazara, Uygur and the admixed American cohorts
from v1. The fit describes them as mixtures of the others, which is what they
are.

Rounds 2 and 3 dropped fourteen more on the leave-one-out measurement below:

| dropped | own-region-largest | lost its share to |
|---|---|---|
| Southeast African Bantu-speaking | 0.00 | v1's East and Southern African Bantu-speaking |
| Scandinavian and Icelandic | 0.00 | v1's British and Irish, Western European |
| Central European | 0.00 → 0.04 | v1's Western and Eastern European |
| Assyrian | 0.00 | v1's Levantine, the new Iranian |
| Burmese | 0.00 | the new Tibeto-Burman Southeast Asian |
| East Slavic | 0.04 | v1's Eastern European |
| Gansu and Qinghai | 0.06 | v1's Southwest Chinese highland |
| Egyptian | 0.08 | v1's Levantine, North African |
| Northwest African | 0.10 | v1's North African |
| Tai | 0.10 | the new Southern Chinese Tai-Kadai, v1's Dai |
| Baltic | 0.10 → 0.15 | v1's Finnish, Eastern European |
| Anatolian | 0.17 | v1's Levantine, the new South Caucasian |
| East African Nilotic | 0.25 | the new Horn of African |
| Ossetian | 0.25 | v1's North Caucasian |

Their samples are simply unused. v1's columns are reused exactly as published,
so they cannot absorb array samples, and merging a dropped region into a v1
one is not possible without rebuilding v1 from the Hail export it came from.

Two of these are worth stating plainly as losses, not just failures: Baltic and
Central European are not admixed and not duplicates. They are simply not
separable from their neighbours at 14,844 sites. Real SGDP genomes from them
*did* land on the right region when they had their own column, but on two and
three genomes respectively — too thin to overrule a leave-one-out with twenty
to twenty-four samples.

## Measurement 5: leave-one-out over the new regions

The governing test, and the one directly comparable to v1's published figures.
Each of the 670 array individuals in a new region is left out, its region's
column rebuilt from the rest, and the individual fitted against the whole
panel.

| | v1, published | v2 final, new regions |
|---|---|---|
| own-region-largest | 82% | **89.1%** |
| own-continent | 95% | **95.8%** |
| mean own-region share | — | 0.522 |

Every one of the 21 new regions takes its own samples' largest share in a
majority of trials. The weakest are Balkan and Aegean (0.52, n=60) and
Southern Chinese Tai-Kadai (0.71, n=48), both of which sit next to several
neighbours; ten regions score 1.00.

Two own-continent figures look alarming and are label artifacts rather than
misplacements: Iranian scores 0.17 and South Caucasian 0.86 because their
share goes to neighbours that gnomAD files under a different genetic region
(CSA and EUR against MID). The region each sample lands on is right; the
continent bucket it is filed under is the arbitrary part.

## Measurement 6: held-out whole genomes

190 SGDP genomes the licence register clears, none of them in the panel,
fitted against all 58 regions at the 14,463 sites SGDP also covers. This is the
real use case — a user's whole genome — and it is where interval widths come
from.

| | value |
|---|---|
| own-region-top, all regions | **96.8%** |
| own-continent | **100%** |
| own-region-top, v1's regions | 99.4% (153 of 154) |
| own-region-top, the new regions | 86.1% (9 regions scored) |
| mean own-region 95% interval | **0.106** (v1 regions 0.104, new 0.116) |

**The cost to existing users is one genome.** v1's regions alone at these sites
scored 100% over 151 genomes (Measurement 1); with 21 new columns competing,
one of 154 Levantine-and-other genomes now tops a different region. That is
the price of the wider panel, and it is small, but it is not zero — the earlier
claim in this report's round-2 draft that v1's regions kept 100% was true at 72
regions and is not true here.

Per-region figures here rest on one to seven genomes each, so they cannot
adjudicate an individual region — Northeast Caucasian scores 33% on three
genomes against 0.97 on thirty in leave-one-out, and the SGDP genomes are
Lezgin and Avar against the panel's Lak, Tabasaran and Ingushian. Treat this
measurement as confirming the panel as a whole and setting interval widths,
and Measurement 5 as deciding which regions belong.

## Open items

- Published as release `ancestry-regions-2`, with `REGIONS_NAME`, `REGIONS_URL`
  and `REGIONS_SHA256` bumped to it.
- Regions have no entries in the GUI colour map
  (`gui/next/src/guided/ancestry-colours.ts`), so every region renders with
  the fallback colour. That is pre-existing for v1, not introduced here;
  addressed separately on `claude/ancestry-region-colours-31d7c3`, not yet
  merged.
- Poland, Germany and the Andes are gaps for want of samples: the array panel
  has no Polish or German group with ten unrelated individuals (one Polish
  individual, no German), and no Quechua or Aymara.
- The Baltics, central Europe, the East Slavic area, Scandinavia, Egypt,
  Anatolia and the Maghreb are **not** gaps awaiting a bigger panel. They have
  samples, and `ancestry-regions-v3-scope.md` (on branch
  `claude/ancestry-v3-panel-scope-936ce4`) measured what a bigger site set
  does for them: at 410,442 sites, 28 times this file's 14,844, the Baltic,
  Central European and East Slavic candidates still score exactly 0.00
  own-region-largest, and Scandinavian only wobbles around 0.40 without
  reaching the 0.50 threshold. Collinearity is a property of the frequency
  vectors, so more sites cut variance without creating divergence: every
  added site is near-identical between two near-identical columns. These
  populations are not separable from their neighbours at this kind of
  reference, which is a statement about them, not an open item.
