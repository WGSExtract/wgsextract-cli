# Ancestral Roots, an admixture calculator (`ancestry admixture`)

`wgsextract ancestry admixture` estimates what share of a genome is best matched by
each of a set of reference components, the way ADMIXTURE does. There are three
views:

- **Continental (K=7):** Sub-Saharan African, European, Middle Eastern,
  Central and South Asian, East Asian, Oceanian and Indigenous American.
- **Sub-continental (K=12):** the continental components split into, for
  example, West African (Senegambia) and West-Central and East African, or
  Northern European and Middle Eastern and Mediterranean.
- **Regions (37):** named groups of the reference populations, such as
  Nigerian, British and Irish, Finnish, Sardinian, Levantine, South Indian,
  Kalash, Japanese, Southern Han Chinese or Indigenous Amazonian. This view
  comes from a second, optional reference file (see [Reference](#reference)).

K=7 and K=12 are unsupervised: ADMIXTURE finds the components, and they are
named afterwards from the populations that carry them most. The regions are
supervised: each is defined in advance as a group of reference populations,
and its allele frequencies are its samples'. Neighbouring regions, such as
British and Irish and Western European, or Northern and Southern Han Chinese,
share most of their ancestry, and a share often spreads over them, so read a
group of neighbouring regions together. The intervals show only the
uncertainty from the sample's own sites. They leave out that each region's
frequencies come from a small reference group (6 to 136 samples), so the
true uncertainty is larger, and even a sample of one region's ancestry often
gets only part of its share there.

In the desktop app this is **Ancestral Roots**, a task page of its
own and the first button of **BAM / CRAM: Analyze & Report: Haplogroup
Analysis**. Genetic genealogists know this kind of tool as an admixture
calculator, like GEDmatch's; those use other references, so their numbers
differ. The app shows the result as a card with a bar for each component;
the guided page switches between **Continental** (K=7), **Sub-continental**
(K=12) and, with the regional view, **Regions**.

```sh
wgsextract ancestry admixture --input me.cram
wgsextract ancestry admixture --input me.vcf.gz
wgsextract ancestry admixture --input 23andme_raw.txt
```

**These are mixture shares of reference populations, not an ethnicity.** A
component is a set of allele frequencies learned from the reference samples.
It is named after the reference groups that carry it most, but many
present-day populations carry it. For example, the reference Europeans carry
on average about a quarter "Middle Eastern" component, which reflects shared
ancient ancestry, not recent migration. Groups missing from the reference
(see below) are described as mixtures of the components that are there.

## Reference

The components were learned with
[ADAMIXTURE](https://github.com/AI-sandbox/adamixture) 1.9.3 (BSD-3) from
3,129 unrelated samples of the HGDP and 1000 Genomes in gnomAD v3.1
([Koenig et al. 2024](https://doi.org/10.1101/gr.278378.123)). The samples
come from 80 populations in Africa, Europe, the Middle East, Central and South
Asia, East Asia, Oceania and the Americas, including admixed American
populations. gnomAD's LD-pruned set of 187,417 common SNPs is used. gnomAD
releases these data under CC0 1.0.

The reference is one file (about 16 MB). It holds the sites, the component
allele frequencies for K=7 and K=12, and a PCA of the reference samples, which
[polygenic scores](pgs.md) use for their ancestry-adjusted percentiles. It is downloaded from this project's GitHub
release `ancestry-ref-1` into `<library>/ancestry/` only with `--download`, or with
`wgsextract data get ancestry`. Its SHA-256 is pinned and checked before
every use. `data remove ancestry` removes it. It covers GRCh38, GRCh37
(186,306 of the sites lift over) and T2T-CHM13 (140,020).
`scripts/ancestry_reference/` rebuilds it from gnomAD. For the maintainer-only
`package` step, pass `--config /path/to/config.toml` with the local assemblies:

```toml
[ancestry_reference.fasta]
GRCh38 = "/path/to/GRCh38.fa"
GRCh37 = "/path/to/GRCh37.fa"
CHM13 = "/path/to/CHM13.fa"
```

Index each FASTA with `samtools faidx` first. Relative paths are resolved from
the configuration file's directory.

### The regional view

The regions come from a second file, `wgsextract-ancestry-regions-v2.npz`
(about 1.5 MB), in release `ancestry-regions-2`. It holds each region's allele
frequencies over the 14,844 sites it shares with the first file, names those
sites in its own row index, and pins the first file's SHA-256. A run fits the
regions on whichever of those sites your data covers, so an input that reaches
fewer of them gets wider intervals, and below 2,000 the regional view is left
out rather than reported badly.
`data get ancestry` installs both, and `--download` fetches both.
Without it the run gives K=7 and K=12 only, and the log says how to add it.
If it can't be downloaded, the run goes on without it. If it is installed but
fails its own pin, the run stops, as for the first file.

Each region is a group of the training populations (sample counts in
parentheses on the result card). A region's frequency at a site is
(alt alleles + 0.5) / (called alleles + 1) over its samples, so an allele
absent from a small region isn't impossible there. Admixed populations aren't
sources: the African Caribbean (ACB), African American (ASW), Colombian (CLM
and HGDP's), Mexican (MXL), Peruvian (PEL) and Puerto Rican (PUR) samples, and
HGDP's Hazara and Uygur. The regions describe them as mixtures. The populations
of each region are in `scripts/ancestry_reference/regions.py`, and
`build.py regions --base <the first file>` rebuilds the file from the same
training samples. Where a region draws on a present-day population outside the
base reference, [the regional panel's source rights](ancestry-regions-sources.md)
records which contributing study it may use and why.

The reference has no samples from many places, for example Scandinavia,
Germany, Poland, the Balkans, Turkey, Iran, the Caucasus south of the Adygei,
the Arabian Peninsula, the Horn of Africa, the Andes and much of Southeast
Asia. People from there get shares of the nearest regions that are present.

### The painting reference

A third file, `wgsextract-ancestry-painting-hgdp1kg-v3.npz` (about 80 MB), in
release `ancestry-painting-3`, is used by `--paint` on chip-density inputs
(microarrays and sparse VCFs/alignments). Whole genomes paint directly from the
base reference's 187,417 LD-pruned sites (`P7` and `P12`). Because a consumer
chip tests only 20,000–37,000 of those LD-pruned sites, the painting reference
holds K=7 (`P7`) and K=12 (`P12`) ADMIXTURE allele frequencies at **1,745,599
sites that chips test**—the union of WGSE's chip templates
(`All_SNPs_GRCh38_chr.tab.gz`, 2.43M autosomal sites) restricted to biallelic
SNVs with MAF >= 1% over the training samples—covering GRCh38, GRCh37
(1,740,935 sites) and T2T-CHM13 (1,234,343). Their frequencies are estimated by
fixed-Q ADMIXTURE EM from gnomAD's SHAPEIT5-phased HGDP+1KG genotypes
(CC0 1.0) over the 3,125 in-panel training samples, matching the base
reference's K=7 and K=12 components column for column.

The file pins the first file's SHA-256.

`data get ancestry` installs it with the other two files. It also removes
earlier painting files (`wgsextract-ancestry-regions-hgdp1kg-v1.npz`,
`wgsextract-ancestry-painting-hgdp1kg-v1.npz`, and
`wgsextract-ancestry-painting-hgdp1kg-v2.npz`). A chip-density painting run
downloads it when downloads are allowed, and otherwise stops and says how to
add it. `build.py painting-admixture` rebuilds it from the phased BCFs and
training `Q` matrices (see `painting_admixture.py`).

Without a verified local reference, the default command errors without a
connection attempt and asks for `--download`. See [privacy](privacy.md) for
hosts, request data and the `allow_reference_downloads` config setting.

## Inputs

| Input | Genotypes | Notes |
| :--- | :--- | :--- |
| BAM/CRAM | read counts at the sites (`bcftools mpileup`, MAPQ and base quality 20), as genotype likelihoods at a read error rate fitted to the sample | Low coverage gives wider intervals and little bias (see [Accuracy](#accuracy)); the smallest shares can drop to zero. Needs its index, and the reference FASTA for a CRAM. |
| VCF | the sample's calls (REF and the site's ALT; site- or sample-filtered (`FORMAT/FT`) and other-allele calls are unknown) | `--sample` picks one sample of a multi-sample VCF. A gVCF is read through its reference evidence (below). |
| Consensus FASTA (`.cfa.gz`) | the base at each site, as `consensus cfasta` wrote it: a concrete base is homozygous, an IUPAC two-base code heterozygous, `N` or a deletion is missing | Needs its `.fai` (and `.gzi`). Made from a gVCF (as `ancestry admixture` does for a BAM/CRAM), it tells hom-ref from unread at every site, unlike a variants-only VCF; one made from a variants-only VCF reads every uncalled site as hom-ref. See [consensus-fasta.md](consensus-fasta.md). |
| Microarray raw data | the genotypes at the chip's markers that are reference sites | 23andMe, AncestryDNA, FTDNA, MyHeritage and similar layouts (`.txt`, `.csv`, `.zip`, `.gz`). Uses an exact chip coordinate match, `--build`, the declared build, or GRCh37/GRCh38 position matches, in that order. |

Known reverse-strand probes are corrected for detected chip revisions.
A/T and C/G sites are skipped because their strand cannot be established
from the alleles. Keeping only their heterozygous calls would bias the
estimate. Calls containing `N` stay missing.

A variants-only VCF omits hom-ref sites. For a whole-genome call set, a
missing site is hom-ref, and it is filled in as `ancestry relate` does (see
[relate.md](relate.md)). A variants-only VCF of part of the genome (one
chromosome, an exome, a panel) is refused: from its variants alone the
mixture estimates would be biased. An all-sites VCF's missing sites stay unknown.

With reference evidence (a gVCF given as the input, or one the VCF's caller
published beside it, found through its result manifest; see
[reference-evidence.md](reference-evidence.md)) a site the VCF doesn't list
is hom-ref only where the gVCF calls it `callable_reference`; elsewhere
(uncovered, low quality, filtered, no-call, not assessed) it stays missing,
whether or not the VCF is a whole genome. The manifest counts the missing
sites in each state as `ancestry_missing_sites_<state>`.
An indexed `--ref` supplies contig lengths omitted from the gVCF header.
Reference fills must also match the panel's REF: an indexed `--ref` verifies
bases inside blocks; without it, only bases explicitly spelled in a gVCF
record's REF can be filled. Incompatible or unverifiable bases stay unknown.
With gVCF evidence, observed variants and reference fills use the same
minimum depth and, for GQ-based evidence, genotype-quality thresholds.
These rules also apply to the ancestry PCs used by `health pgs`.

`--build` gives the input's build when its header doesn't tell it.

## Outputs

| File | Contents |
| :--- | :--- |
| `<stem>.ancestry.tsv` | For K=7, K=12 and the regions (`k` is `regions`), one row per component: name, region, mixture share, 95% interval and the reference populations that carry it most (for a region, its source populations) |
| `<stem>.ancestry.painting.tsv` | With `--paint`: one row per painted segment (see [Chromosome painting](#chromosome-painting---paint)) |
| `<stem>.ancestry.manifest.json` | The [result manifest](result-manifest.md). Metrics: `ancestry_k7_<component>`, `ancestry_k12_<component>` and, with the regional view, `ancestry_regions_<region>`, each with `_lower`/`_upper`; `ancestry_regions_version` (empty without the regional view); `ancestry_sites`, `ancestry_sites_available`, `ancestry_build`, `ancestry_confidence`; for a BAM/CRAM, `ancestry_depth` (mean reads over the sites with reads), `ancestry_panel_depth` (over all the sites, so comparable between depths) and `ancestry_read_error` (the fitted error rate); for a VCF or microarray file, also the sample's projection onto the reference PCA, `ancestry_pc1`…`ancestry_pc10`, and the share of the sites it used, `ancestry_pca_sites_fraction` (a site without data counts at the reference mean, pulling the PCs toward the centre) |

The 95% intervals come from a block bootstrap over the sites
(`--bootstrap N` replicates, default 100; 0 skips them). Blocks of 500
neighbouring sites are resampled, so linkage between nearby sites widens the
intervals as it should.

`ancestry_confidence` is `low` below 10,000 sites or with a K=7 interval wider
than 20 points, `medium` with one wider than 10 points or a panel depth below
1x, and otherwise `high`. It describes the precision of the fit, not how well
the reference represents the person. A share of zero is where the fit ends
(shares can't be negative), not a reporting threshold.

The K=7 mixture shares of at least 0.5% are recorded in the
[sample workspace](sample-workspace.md) as the `ancestry` fact, and the
[personal report](personal-report.md) shows each view, the regions largest
first. `wgsextract data status` lists the regional file, and
`wgsextract data check ancestry` checks it against its pin when it is installed.

## Accuracy

Measured on 249 held-out 1000 Genomes samples (a tenth of each population,
never used in training) in #620:

- **Against the labels:** the largest K=7 component is the sample's own
  continent for every African, European, East Asian and South Asian sample
  (216 of 216). Admixed American samples (MXL, PUR, CLM, PEL) are mixtures by
  design.
- **Against ADAMIXTURE's own fit** with these samples included: the
  projected K=7 shares differ by 0.008 RMSE (0.056 at most); K=12 by 0.024
  RMSE.
- **Low coverage, real reads** (#2257): the reads of four 1000 Genomes 30x
  genomes (HG00096, British; NA20502, Tuscan; HG00731, Puerto Rican; NA20845,
  Gujarati) at the sites, thinned at random with three seeds per depth and
  compared with the same genome's full-depth shares. The table gives the range
  over the four genomes of the RMSE over all components, in percentage points:

  | Panel depth | K=7 | K=7, error fixed at 1% (to v0.16.0) | K=12 | K=12, error fixed at 1% |
  | ---: | ---: | ---: | ---: | ---: |
  | 8x | 0.06–0.10 | 0.29–0.52 | 0.04–0.11 | 0.28–0.49 |
  | 4x | 0.17–0.25 | 0.60–1.06 | 0.09–0.20 | 0.61–1.03 |
  | 2x | 0.28–0.37 | 0.99–1.47 | 0.19–0.34 | 0.88–1.48 |
  | 1x | 0.29–0.80 | 1.28–1.70 | 0.24–0.59 | 1.02–1.68 |
  | 0.5x | 0.52–0.89 | 1.48–1.86 | 0.49–0.73 | 1.09–1.99 |

  The largest error of any share at 2x was 1.1 points, against 4.7 before.
  These reads show the wrong allele about 0.01% of the time. Assuming 1%
  discounted real rare alleles at low depth, which raised the largest or the
  European share by 2–4 points at 2x.
- **Low coverage, Ultima reads** (#2257): four MyHeritage CRAMs of three people,
  1.3–3.1x at the panel sites, against each person's 33–36x genome. The RMSE is
  0.16–1.24 points at K=7 (0.95–2.49 before) and 0.24–0.95 at K=12 (0.74–2.22
  before), and the 95% intervals held 74 of 76 shares. The largest error, 2.5
  points, was at 1.3x. The fitted error rate was 0.08–0.15%. These reads also
  slightly favour the reference allele, which the fit doesn't model.
- **Why not genotype calls or a depth cutoff:** calls from few reads miss
  alleles, so they are biased at low depth. Keeping only deeper sites discards
  most of the data instead: at 2x, 5% of the sites have five reads or more.
- **Microarrays:** real 1000 Genomes Omni 2.5M array genotypes (about 76,000
  sites) give K=7 shares within 0.005 RMSE of the 30x ones. The positions of
  current consumer chips cover 23,000 (23andMe v5), 24,000 (MyHeritage GSA)
  and 33,000 (AncestryDNA v2) sites, with about 0.01 RMSE.
- **Fewer sites:** 2,000 random sites give 0.024 RMSE (0.11 at most) and
  10,000 sites 0.013.
- **Runtime:** a 30x CRAM takes about 20 minutes with 2 threads (reading the
  sites), and under 350 MB of RAM. A VCF takes about 2 minutes, and a
  microarray file seconds.

### Regions

Measured with `build.py validate-regions`. Up to 12 training samples of each
source population were each fitted against regions whose frequencies leave
that sample out (758 fits), and the 249 held-out 1000 Genomes samples against
the full regions:

- **Continent:** on average 95% of a sample's ancestry falls in regions of
  its own continent (its gnomAD genetic region).
- **Own region:** the sample's own region is its largest share for 82% of
  samples, with on average 54% of its ancestry. Groups with a long separate
  history are told apart best: Pima 99%, Surui 95%, Papuan 94%, Mbuti 92%,
  Esan 89%, Karitiana 86%, Japanese 85%, Yoruba 82%, Kalash 75%, Finnish 73%.
- **Neighbours share their ancestry:** British (GBR) samples get about 35%
  British and Irish and 41% Western European; Han Chinese split between
  Northern and Southern Han; Bengali, Punjabi and Sindhi samples spread along
  the South Asian regions; Russians spread over Finnish, Western and Eastern
  European. The Tujia, Miao, Tu, Naxi and Yi get more Han Chinese than
  Southwest Chinese highland or Mongolic and Tungusic. The Adygei and the
  Pashtuns get their own region for under a fifth of samples.
- **Admixed samples:** Peruvians (PEL) get about 51% Indigenous North and
  Central American and 18% Indigenous Amazonian, because there is no Andean
  region. Mexican Americans (MXL) get 46% Indigenous North and Central
  American, and African Caribbean (ACB) and African American (ASW) samples
  are mostly Nigerian.
- **A group missing from the reference:** HG002, an Ashkenazi Jewish
  genome (Genome in a Bottle 30x BAM), gets Italian 28%, Levantine 21%,
  Western European 14%, Iberian 13%, Arabian 7% and Sardinian 6%.
- **Runtime:** the regional fit adds under a minute.

## Chromosome painting (`--paint`)

`--paint continental` (K=7) and `--paint subcontinental` (K=12) also paint each
autosome: they estimate which ADMIXTURE component each stretch of each
chromosome copy comes from, and draw a karyogram on the card. Both views use
the same K=7 and K=12 ADMIXTURE components as the genome-wide tables above:
whole genomes paint at the base reference's 187,417 sites, and microarrays or
sparse inputs paint at the 1.75M chip sites in the
[painting reference](#the-painting-reference) (tempered at 0.25 for linkage
disequilibrium). Discrete local-ancestry tracts can still differ slightly from
genome-wide averages on anciently blended ancestry.

Painting doesn't paint the 58 fine-scale regions. On mosaics of real held-out
haplotypes, region-level painting put the right pair of regions on only 9–56%
of a whole genome, and almost none of it confidently, at every site set tested.
That held for the 37 HGDP+1KG regions at 182,000 sites and at 216,000 denser
sites, and for a chip at 460,000. Neighbouring regions' frequencies are too
alike to tell apart over one stretch of a chromosome, and the 58-region view
packs its regions more tightly still. The regions are reported as genome-wide
shares, with intervals, in the table and on the card.
[The painting options report](ancestry-painting-v2-options.md) has the
measurements.

```sh
wgsextract ancestry admixture --input me.cfa.gz --paint continental
wgsextract ancestry admixture --input me.cfa.gz --paint subcontinental
wgsextract ancestry admixture --input me.cram --paint continental
wgsextract ancestry admixture --input 23andme_raw.txt --paint continental
wgsextract ancestry admixture --input 23andme_raw.txt --paint subcontinental
```

**How it works.** A hidden Markov model walks along each chromosome
(`core/painting.py`). Its state is the pair of components the two copies come
from, and it reads the sample's genotypes against the groups' allele
frequencies. Each copy changes ancestry independently, as after one pulse of
admixture T generations ago (1.2 cM per Mb), and a new stretch's group is
drawn from the sample's own shares of the groups. T is chosen
from 2, 4, 8, 16, 32 and 64 by the likelihood. Only components with a share of
at least 1% can appear. Each segment is a run of sites with the same most
probable pair, and its posterior is the mean probability of that pair.

It needs **no phasing**, so the two tracks of a chromosome are "one copy" and
"the other copy", not the mother's and the father's. Where the copies differ,
which colour sits on which track is arbitrary. The tracks are ordered so that
a colour carries on across a change on the other track.

**Inputs go through the consensus FASTA.** Painting reads a BAM/CRAM or a gVCF
through the sample's consensus FASTA (`<stem>.cfa.gz`): BAM/CRAM → gVCF →
cFASTA, or gVCF → cFASTA, as `consensus cfasta` makes it. An existing
`<stem>.cfa.gz` in the output folder or beside the input is reused.
Otherwise it is made first, which takes as long as calling the gVCF, often
an hour or more for a 30x genome, and kept for later runs. With `--paint`,
the mixture shares of that run come from the cFASTA too. A cFASTA, an
ordinary VCF or a microarray file is read directly. So is a BAM/CRAM whose
autosomes are below the depth diploid calls need (`qc_min_diploid_depth`, 15x;
see [genotype-qc.md](genotype-qc.md)): its calls would miss alleles, so both
the shares and the painting use its reads' genotype likelihoods, and no cFASTA
is made. Setting it to 0 turns this off as well as the low-depth warnings.
Painting from shallow reads hasn't been benchmarked.

**Chips paint at the chip sites.** An input with data at fewer than half of
the base sites has chip density: whole genomes cover over 90% of them, and
chips 12–20%. Such an input is painted at the
[painting reference](#the-painting-reference)'s chip sites:
380,000–460,000 sites for a MyHeritage v3 or 23andMe v4 microarray,
instead of about 24,000 (after both drop the A/T and C/G sites whose strand
can't be checked). The global shares still come from the base sites. Nearby chip sites
are in linkage disequilibrium, so they aren't independent evidence: each
site's emission is raised to the power 0.25 (the file's `temper`). Counted in
full, they make the painting overconfident and switch spuriously. The
manifest's `ancestry_painting_reference` says which sites were used (`chip`
or `base`).

| `<stem>.ancestry.painting.tsv` column | Contents |
| :--- | :--- |
| `chromosome`, `start`, `end` | The segment's first and last site (1-based, on the input's build) |
| `sites` | Reference sites with data in it |
| `copy_1`, `copy_2` | The components of the two (unphased) copies |
| `posterior` | Mean posterior probability of that pair over the segment |

The manifest adds `ancestry_painting_view`, `_sites`, `_segments`,
`_generations`, `_mean_posterior`, `_confident_fraction` (the share of the
painted length at posterior ≥ 0.9; the card fades the rest) and
`ancestry_painting_<component>`, each component's share of the painted length.

**Resolution.** On simulated admixed genomes drawn from the reference
frequencies, painting put the right pair of continental groups on 97–98% of
the sites of a whole genome (187,000 sites) for African, Indigenous American
or East Asian admixture with European. On a 23andMe v5 microarray's share of them
(about 23,000 sites), the figure was 83–86%. Neighbouring groups are harder:
European with Middle Eastern was 88% on a whole genome and 72% on the chip.
Two real microarray files
(23andMe v5, AncestryDNA v2) of an unadmixed European painted European
everywhere, at posterior ≥ 0.9.
These are upper bounds, because the simulation matches the model. On real
data, expect continental painting of stretches longer than about 10–20 cM
from a chip, such as a grandparent from another continent, and finer detail
only from a whole genome.
Painting takes about 35 s for a whole genome and 5 s for a chip.

**Chips with the painting reference's chip sites.** A harder test: admixed genomes
were built from the real phased haplotypes of 202 held-out 1000 Genomes
people, in no reference's training set (6 generations after admixture, 3
genomes per mix). Each was written as a 23andMe v4 or MyHeritage v3 file on
GRCh37 and run end to end. The share of microarray sites with the right pair:

| Mix | Base sites (about 24,000) | Chip reference (380,000–460,000) |
| :--- | ---: | ---: |
| European + Sub-Saharan African | 0.82–0.83 | 0.94 |
| European + East Asian | 0.81–0.82 | 0.90–0.93 |
| European + Central and South Asian | 0.65–0.68 | 0.69–0.78 |
| African + European + East Asian | 0.72–0.74 | 0.91–0.92 |

The confident share of a painting (posterior ≥ 0.9) rose from 0.1–0.25 to
0.7–0.9, except for European with Central and South Asian, which stays
uncertain. Painting a chip takes 80–120 s with the chip reference. 1000
Genomes has no unadmixed held-out Middle Eastern, Indigenous American or
Oceanian people, so those mixes weren't tested this way.

## Warnings and errors

| Code | Meaning |
| :--- | :--- |
| `ancestry_few_sites` | Fewer than 10,000 sites have data: the mixture estimates are rough (see their intervals) |

Fewer than 2,000 sites with data is an error: a region subset, or a file
from another species or build.

## Compared with `ancestry relate`

`ancestry relate` ([relate.md](relate.md)) places a sample in one of the five 1000
Genomes superpopulations with somalier. That is a classification, and it
can't describe admixture. `ancestry admixture` estimates mixture shares, uses about ten
times as many sites and has more reference populations (HGDP adds the Middle
East, Oceania, Central Asia and Indigenous Americans).
