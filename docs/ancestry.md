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
`wgsextract ref ancestry --install`. Its SHA-256 is pinned and checked before
every use. `ref ancestry --delete` removes it. It covers GRCh38, GRCh37/hg19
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

The regions come from a second file, `wgsextract-ancestry-regions-hgdp1kg-v1.npz`
(about 10 MB), in release `ancestry-regions-1`. It holds each region's allele
frequencies at the same sites as the first file and pins that file's SHA-256.
`ref ancestry --install` installs both, and `--download` fetches both.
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
training samples.

The reference has no samples from many places, for example Scandinavia,
Germany, Poland, the Balkans, Turkey, Iran, the Caucasus south of the Adygei,
the Arabian Peninsula, the Horn of Africa, the Andes and much of Southeast
Asia. People from there get shares of the nearest regions that are present.

Without a verified local reference, the default command errors without a
connection attempt and asks for `--download`. See [privacy](privacy.md) for
hosts, request data and the `allow_reference_downloads` config setting.

## Inputs

| Input | Genotypes | Notes |
| :--- | :--- | :--- |
| BAM/CRAM | read counts at the sites (`bcftools mpileup`, MAPQ and base quality 20), as genotype likelihoods | Low coverage gives wider intervals, not biased mixture estimates. Needs its index, and the reference FASTA for a CRAM. |
| VCF | the sample's calls (REF and the site's ALT; site- or sample-filtered (`FORMAT/FT`) and other-allele calls are unknown) | `--sample` picks one sample of a multi-sample VCF. A gVCF is read through its reference evidence (below). |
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
| `<stem>.ancestry.manifest.json` | The [result manifest](result-manifest.md). Metrics: `ancestry_k7_<component>`, `ancestry_k12_<component>` and, with the regional view, `ancestry_regions_<region>`, each with `_lower`/`_upper`; `ancestry_regions_version` (empty without the regional view); `ancestry_sites`, `ancestry_sites_available`, `ancestry_depth`, `ancestry_build`, `ancestry_confidence`; for a VCF or microarray file, also the sample's projection onto the reference PCA, `ancestry_pc1`…`ancestry_pc10`, and the share of the sites it used, `ancestry_pca_sites_fraction` (a site without data counts at the reference mean, pulling the PCs toward the centre) |

The 95% intervals come from a block bootstrap over the sites
(`--bootstrap N` replicates, default 100; 0 skips them). Blocks of 500
neighbouring sites are resampled, so linkage between nearby sites widens the
intervals as it should.

The K=7 mixture shares of at least 0.5% are recorded in the
[sample workspace](sample-workspace.md) as the `ancestry` fact, and the
[personal report](personal-report.md) shows each view, the regions largest
first. `wgsextract ref status` lists the regional file, and
`--verify-resource ancestry` checks it against its pin when it is installed.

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
- **Low coverage** (reads simulated from the genotypes): at 0.5x, 1x, 2x and
  4x, the K=7 shares are within 0.009, 0.005, 0.005 and 0.003 RMSE of the 30x
  shares. The 95% intervals cover the 30x value 97-100% of the time. Hard
  genotype calls from the same reads are biased (0.04 RMSE at 4x), which is
  why reads are used as genotype likelihoods. HG00096's real 30x reads,
  subsampled at the sites to 0.5x, give 80% European (77-84%) against 78% at
  30x.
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
